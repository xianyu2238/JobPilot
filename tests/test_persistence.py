"""Authenticated end-to-end flows; optionally run against isolated PostgreSQL schemas."""

import os
from pathlib import Path
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import Float, func, inspect, literal, select, update
from sqlalchemy.exc import DataError, IntegrityError
from sqlalchemy.schema import CreateSchema, DropSchema

from app.core.config import Settings
from app.core.database import build_engine, database_url
from app.core.errors import AppError
from app.core.llm import ModelClient
from app.main import create_app
from app.models.base import utc_now
from app.models.knowledge import (
    KnowledgeBase, KnowledgeChunk, KnowledgeDocument, KnowledgeIndexJob, KnowledgePage,
)
from app.models.vector import Vector
from app.models.persistence import Analysis, AuthSession, ChatMessage, ChatSession, Resume, User
from app.repositories.sql_history import AgentSessions
from conftest import FakeOCR, JD, fake_completion, pdf_bytes


@pytest.fixture
def persistent_app(tmp_path):
    raw = os.environ.get("JOBPILOT_TEST_DATABASE_URL")
    admin, schema = None, None
    if raw:
        admin_settings = Settings(_env_file=None, environment="test", database_url=raw)
        admin = build_engine(admin_settings)
        schema = "jobpilot_test_" + uuid4().hex
        with admin.begin() as connection:
            connection.execute(CreateSchema(schema))
        raw = database_url(admin_settings).update_query_dict({"options": "-csearch_path=" + schema}).render_as_string(hide_password=False)
    else:
        raw = f"sqlite:///{tmp_path / 'app.db'}"
    settings = Settings(_env_file=None, environment="test", database_url=raw, data_directory=str(tmp_path / "files"),
        llm_base_url="https://model.example/v1", llm_api_key="test", llm_model="synthetic",
        boss_profile_path=str(tmp_path / "boss"), boss_storage_state_path=str(tmp_path / "boss.json"))
    application = create_app(settings)
    with application.state.database.engine.begin() as connection:
        config = Config("alembic.ini")
        config.attributes["connection"] = connection
        command.upgrade(config, "head")
    application.state.model = ModelClient(settings, transport=httpx.MockTransport(fake_completion))
    application.state.ocr = FakeOCR()
    yield application
    application.state.database.dispose()
    if admin:
        with admin.begin() as connection:
            connection.execute(DropSchema(schema, cascade=True))
        admin.dispose()


def account(client, number=1):
    body = {"email": f"Person{number}@example.com", "display_name": f"Candidate {number}", "password": "test password 123"}
    created = client.post("/api/auth/register", json=body)
    assert created.status_code == 201, created.text
    login = client.post("/api/auth/login", json={key: body[key] for key in ("email", "password")})
    assert login.status_code == 200, login.text
    client.headers["Authorization"] = "Bearer " + login.json()["access_token"]
    return login.json()


def upload(client, revision=None):
    response = client.post("/api/resumes", params={"expected_revision": revision} if revision else {},
                           files={"file": ("resume.pdf", pdf_bytes(), "application/pdf")})
    assert response.status_code == 201, response.text
    return response.json()


def test_accounts_revocation_and_password_hash(persistent_app):
    with TestClient(persistent_app) as client:
        assert client.get("/api/resumes/current").status_code == 401
        first = account(client)
        assert first["user"]["email"] == "person1@example.com"
        assert "password" not in first["user"]
        assert client.get("/api/auth/me").json()["id"] == first["user"]["id"]
        duplicate = client.post("/api/auth/register", json={"email": "PERSON1@example.com", "password": "test password 123", "display_name": "same"})
        assert duplicate.status_code == 409
        assert client.post("/api/auth/login", json={"email": "person1@example.com", "password": "wrong pass"}).status_code == 401
        assert client.patch("/api/auth/me", json={"display_name": "Updated"}).json()["display_name"] == "Updated"
        with persistent_app.state.database.transaction() as session:
            user = session.get(User, first["user"]["id"])
            assert user.password_hash.startswith("$argon2id$")
            assert session.scalar(select(AuthSession.token_digest)) != first["access_token"]
        assert client.post("/api/auth/password", json={"current_password": "wrong pass", "new_password": "updated password"}).status_code == 400
        assert client.post("/api/auth/password", json={"current_password": "test password 123", "new_password": "updated password"}).status_code == 204
        assert client.get("/api/auth/me").status_code == 401
        login = client.post("/api/auth/login", json={"email": "person1@example.com", "password": "updated password"}).json()
        client.headers["Authorization"] = "Bearer " + login["access_token"]
        assert client.post("/api/auth/logout").status_code == 204
        assert client.get("/api/auth/me").status_code == 401


def test_expired_login_is_rejected(persistent_app):
    with TestClient(persistent_app) as client:
        account(client)
        with persistent_app.state.database.transaction() as session:
            session.execute(update(AuthSession).values(expires_at=utc_now() - timedelta(seconds=1)))
        assert client.get("/api/auth/me").status_code == 401


def test_one_resume_failure_preservation_files_and_restart(persistent_app):
    with TestClient(persistent_app) as client:
        credentials = account(client)
        first = upload(client)
        assert first["parse_status"] == "structured"
        assert client.get(f"/api/resumes/{first['resume_id']}/original").content.startswith(b"%PDF")
        assert client.get(f"/api/resumes/{first['resume_id']}/pages/1/preview").status_code == 200
        paths = [path for path in Path(persistent_app.state.settings.data_directory).rglob("*") if path.is_file()]
        bad = client.post("/api/resumes", params={"expected_revision": first["revision"]}, files={"file": ("bad.pdf", b"broken")})
        assert bad.status_code >= 400
        assert client.get("/api/resumes/current").json()["resume"] == first
        model = persistent_app.state.model
        class Unavailable:
            def extract(self, *args, **kwargs):
                raise AppError(504, "LLM_TIMEOUT", "Synthetic unavailable")
        persistent_app.state.model = Unavailable()
        response = client.post("/api/resumes", params={"expected_revision": first["revision"]}, files={"file": ("resume.pdf", pdf_bytes())})
        assert response.json()["code"] == "RESUME_STRUCTURE_FAILED"
        assert client.get("/api/resumes/current").json()["resume"] == first
        persistent_app.state.model = model
        second = upload(client, first["revision"])
        assert first["resume_id"] == second["resume_id"] and second["revision"] == first["revision"] + 1
        with persistent_app.state.database.transaction() as session:
            assert session.scalar(select(func.count()).select_from(Resume)) == 1
        assert all(not path.exists() for path in paths)
        stale = client.put(f"/api/resumes/{first['resume_id']}", json={"expected_revision": first["revision"], "parsed_data": {"personal_info": {"name": "Stale"}}})
        assert stale.status_code == 409
    restarted = create_app(persistent_app.state.settings)
    with TestClient(restarted) as client:
        client.headers["Authorization"] = "Bearer " + credentials["access_token"]
        assert client.get("/api/resumes/current").json()["resume"] == second
        assert client.get(f"/api/resumes/{second['resume_id']}/pages/1/preview").status_code == 200


def test_manual_profile_and_analysis_history_isolation(persistent_app):
    with TestClient(persistent_app) as client:
        one = account(client)
        manual = client.post("/api/resumes/manual", json={"personal_info": {"name": "Manual candidate"}})
        assert manual.status_code == 201, manual.text
        resume = manual.json()
        assert client.post("/api/resumes/manual", json={"personal_info": {"name": "Second"}}).status_code == 409
        result = client.post("/api/jobs/match", json={"resume_id": resume["resume_id"], "jd_text": JD})
        assert result.status_code == 200, result.text
        analysis_id = result.json()["analysis_id"]
        with persistent_app.state.database.transaction() as session:
            session.execute(update(Analysis).where(Analysis.id == analysis_id).values(created_at=datetime(2026, 11, 9, 16, 30, tzinfo=timezone.utc)))
        assert len(client.get("/api/history/analyses", params={"since": "2026-11-10", "until": "2026-11-10"}).json()) == 1
        assert client.get("/api/history/analyses", params={"since": "2026-11-09", "until": "2026-11-09"}).json() == []
        assert client.get("/api/history/analyses", params={"since": "2026-11-10", "until": "2026-11-09"}).status_code == 422
        assert len(client.get("/api/history/analyses").json()) == 1
        assert not client.get(f"/api/history/analyses/{analysis_id}").json()["stale"]
        saved = client.put(f"/api/resumes/{resume['resume_id']}", json={"expected_revision": resume["revision"], "parsed_data": {"personal_info": {"name": "Updated"}}})
        assert saved.status_code == 200
        assert client.get(f"/api/history/analyses/{analysis_id}").json()["stale"]
        assert client.post(f"/api/history/analyses/{analysis_id}/rerun").status_code == 200
        account(client, 2)
        assert client.get("/api/resumes/current").json()["resume"] is None
        assert client.get("/api/history/analyses").json() == []
        for path in (f"/api/resumes/{resume['resume_id']}", f"/api/resumes/{resume['resume_id']}/pages/1/preview", f"/api/resumes/{resume['resume_id']}/original", f"/api/history/analyses/{analysis_id}"):
            assert client.get(path).status_code == 404
        assert client.post("/api/agent/chat", json={"message": "读取", "resume_id": resume["resume_id"]}).status_code == 404
        assert client.delete(f"/api/resumes/{resume['resume_id']}").status_code == 404
        assert client.post(f"/api/history/analyses/{analysis_id}/rerun").status_code == 404
        assert client.put(f"/api/resumes/{resume['resume_id']}", json={"expected_revision": 2, "parsed_data": {"personal_info": {"name": "Foreign"}}}).status_code == 404


def test_both_agent_advice_tools_save_one_analysis_with_owned_references(persistent_app):
    from test_advice_tools import advice_agent, advice_model
    with TestClient(persistent_app) as client:
        account(client)
        resume = upload(client)
        calls = advice_model(persistent_app)
        advice_agent(persistent_app, ["suggest_resume_changes", "create_learning_plan"], {"jd_text": JD})
        response = client.post("/api/agent/chat", json={"message": JD, "resume_id": resume["resume_id"]})
        assert response.status_code == 200, response.text
        results = response.json()["advice_results"]
        assert len(calls) == 1 and len(results) == 2
        assert results[0]["analysis_id"] == results[1]["analysis_id"]
        assert len(client.get("/api/history/analyses").json()) == 1
        detail = client.get("/api/history/sessions/" + response.json()["session_id"]).json()
        assert len(detail["messages"][-1]["advice_results"]) == 2
        assert detail["messages"][-1]["tool_steps"]


def test_generated_html_survives_restart_and_edit_invalidates_it(persistent_app):
    def complete(request):
        document = '<html><head><style>body{color:navy}</style></head><body>Candidate Example Python FastAPI project</body></html>'
        return httpx.Response(200, json={"choices": [{"message": {"content": document}}]})
    persistent_app.state.settings.resume_generation_api_key = "synthetic-test-key"
    persistent_app.state.resume_generator.transport = httpx.MockTransport(complete)
    with TestClient(persistent_app) as client:
        credentials = account(client)
        resume = upload(client)
        generated = client.post(f"/api/resumes/{resume['resume_id']}/generate", json={"expected_revision": resume["revision"]})
        assert generated.status_code == 200, generated.text
        path = generated.json()["preview_path"]
        assert "Content-Security-Policy" in client.get(path).text
        assert client.get("/api/resumes/current").json()["generation"]["preview_path"] == path
        account(client, 2)
        assert client.get(path).status_code == 404
    restarted = create_app(persistent_app.state.settings)
    with TestClient(restarted) as client:
        client.headers["Authorization"] = "Bearer " + credentials["access_token"]
        assert client.get(path).status_code == 200
        assert client.get("/api/resumes/current").json()["generation"] is not None
        assert client.put(f"/api/resumes/{resume['resume_id']}", json={"expected_revision": resume["revision"], "parsed_data": {"personal_info": {"name": "Changed"}}}).status_code == 200
        assert client.get(path).status_code == 404
        assert client.get("/api/resumes/current").json()["generation"] is None


def test_save_text_only_and_file_failure_keeps_current_data(persistent_app, monkeypatch):
    from app.repositories.sql_resume import ResumeRepository
    with TestClient(persistent_app) as client:
        account(client)
        resume = upload(client)
        original_write = ResumeRepository.write_file
        def fail_preview(self, data, purpose, *args, **kwargs):
            if purpose == "preview":
                raise AppError(503, "FILE_STORE_UNAVAILABLE", "Synthetic full disk")
            return original_write(self, data, purpose, *args, **kwargs)
        with monkeypatch.context() as patch:
            patch.setattr(ResumeRepository, "write_file", fail_preview)
            result = client.post("/api/resumes", params={"expected_revision": resume["revision"]}, files={"file": ("new.pdf", pdf_bytes())})
            assert result.status_code == 503
        assert client.get("/api/resumes/current").json()["resume"] == resume
        files = [item for item in Path(persistent_app.state.settings.data_directory).rglob("*") if item.is_file()]
        assert len(files) == 2
        result = client.post("/api/resumes", params={"expected_revision": resume["revision"], "save_text_only": True}, files={"file": ("new.pdf", pdf_bytes())})
        assert result.status_code == 201
        assert result.json()["parse_status"] == "text_ready" and result.json()["pages"]


def test_chat_restart_history_context_reset_and_owner_isolation(persistent_app):
    from test_agent import provider, tool_call
    with TestClient(persistent_app) as client:
        first = account(client)
        resume = upload(client)
        provider(persistent_app, lambda body: {"content": "Python project"} if body["messages"][-1]["role"] == "tool" else tool_call())
        response = client.post("/api/agent/chat", json={"message": "总结项目", "resume_id": resume["resume_id"]})
        assert response.status_code == 200, response.text
        session_id = response.json()["session_id"]
        assert len(client.get(f"/api/history/sessions/{session_id}").json()["messages"]) == 2
        assert client.get("/api/history/sessions").json()[0]["id"] == session_id
        account(client, 2)
        assert client.get(f"/api/history/sessions/{session_id}").status_code == 404
        assert client.delete(f"/api/agent/sessions/{session_id}").status_code == 404
        assert client.post("/api/agent/chat", json={"message": "继续", "session_id": session_id}).status_code == 404
    restarted = create_app(persistent_app.state.settings)
    calls = provider(restarted, lambda body: {"content": "Python followup"} if body["messages"][-1]["role"] == "tool" else tool_call())
    with TestClient(restarted) as client:
        client.headers["Authorization"] = "Bearer " + first["access_token"]
        followup = client.post("/api/agent/chat", json={"message": "展开说说", "session_id": session_id, "resume_id": resume["resume_id"]})
        assert followup.status_code == 200, followup.text
        assert not followup.json()["context_reset"]
        assert calls[0]["tool_choice"] == "required"
        assert len(client.get(f"/api/history/sessions/{session_id}").json()["messages"]) == 4
        changed = client.put(f"/api/resumes/{resume['resume_id']}", json={"expected_revision": resume["revision"], "parsed_data": {"personal_info": {"name": "Changed"}}})
        assert changed.status_code == 200
        current = client.post("/api/agent/chat", json={"message": "你好", "session_id": session_id, "resume_id": resume["resume_id"]})
        assert current.json()["context_reset"]
        assert len(client.get(f"/api/history/sessions/{session_id}").json()["messages"]) == 6


def test_expired_chat_lease_can_recover_and_old_worker_cannot_commit(persistent_app):
    with TestClient(persistent_app) as client:
        first = account(client)
        one = AgentSessions(persistent_app.state.database, first["user"]["id"], 1)
        two = AgentSessions(persistent_app.state.database, first["user"]["id"], 1)
        key, _, _ = one.begin(None, (None,))
        with pytest.raises(AppError, match="AGENT_SESSION_BUSY"):
            two.begin(key, (None,))
        with persistent_app.state.database.transaction() as session:
            session.execute(update(ChatSession).where(ChatSession.id == key).values(lease_expires_at=utc_now() - timedelta(seconds=1)))
        two.begin(key, (None,))
        with pytest.raises(AppError, match="AGENT_SESSION_BUSY"):
            one.finish(key, (None,), None)
        two.finish(key, (None,), None)


def test_demo_seed_creates_synthetic_profile_and_does_not_overwrite(persistent_app, monkeypatch):
    import scripts.seed_demo as seed
    monkeypatch.setattr(seed, "Settings", lambda: persistent_app.state.settings)
    monkeypatch.setattr(seed.getpass, "getpass", lambda prompt: "demo test password")
    monkeypatch.setattr(seed.sys, "argv", ["seed_demo.py", "--email", "demo@example.com"])
    assert seed.main() == 0
    assert seed.main() == 1
    with TestClient(persistent_app) as client:
        login = client.post("/api/auth/login", json={"email": "demo@example.com", "password": "demo test password"})
        assert login.status_code == 200
        client.headers["Authorization"] = "Bearer " + login.json()["access_token"]
        assert client.get("/api/resumes/current").json()["resume"]["parsed_data"]["projects"]
        assert len(client.get("/api/history/analyses").json()) == 1
        assert len(client.get("/api/history/sessions").json()) == 1


def test_knowledge_schema_constraints_and_vector_round_trip(persistent_app):
    database = persistent_app.state.database
    with database.transaction() as session:
        owner = User(email="owner@example.com", display_name="Owner", password_hash="unused")
        other = User(email="other@example.com", display_name="Other", password_hash="unused")
        session.add_all([owner, other])
        session.flush()

        base = KnowledgeBase(user_id=owner.id, name="Personal")
        session.add(base)
        session.flush()

        def document(storage_key, user_id=owner.id, sha256="a" * 64):
            return KnowledgeDocument(
                knowledge_base_id=base.id, user_id=user_id, filename="sample.pdf",
                media_type="application/pdf", storage_key=storage_key, sha256=sha256,
            )

        def rejects(record, error_type=IntegrityError):
            with pytest.raises(error_type), session.begin_nested():
                session.add(record)
                session.flush()

        sample = document("sample")
        another = document("another", sha256="b" * 64)
        session.add_all([sample, another])
        session.flush()
        rejects(KnowledgeBase(user_id=owner.id, name="Duplicate base"))
        rejects(document("duplicate"))
        rejects(document("wrong-owner", user_id=other.id, sha256="c" * 64))

        parent = KnowledgeChunk(
            document_id=sample.id, chunk_index=0, chunk_type="parent",
            content="Complete question and answer", chunking_version="test",
            page_start=1, page_end=2,
        )
        vector = [1.0] + [0.0] * 1023
        session.add_all([
            parent,
            KnowledgePage(document_id=sample.id, page_number=1, page_type="text",
                          status="ready", extracted_text="Sample text"),
            KnowledgeIndexJob(document_id=sample.id),
        ])
        session.flush()
        rejects(KnowledgeIndexJob(document_id=sample.id, status="running"))
        rejects(KnowledgeChunk(
            document_id=another.id, chunk_index=0, parent_id=parent.id,
            chunk_type="child", content="Wrong document", chunking_version="test",
        ))
        child = KnowledgeChunk(
            document_id=sample.id, chunk_index=1, parent_id=parent.id,
            chunk_type="child", content="Sample answer", chunking_version="test",
            embedding=vector,
        )
        session.add(child)
        session.flush()
        session.refresh(child)
        assert child.embedding == vector

        if database.engine.dialect.name == "postgresql":
            distance = KnowledgeChunk.embedding.op("OPERATOR(public.<=>)", return_type=Float)(
                literal(vector, type_=Vector(1024)),
            )
            assert session.scalar(select(distance).where(KnowledgeChunk.id == child.id)) == 0.0
            rejects(KnowledgeChunk(
                document_id=sample.id, chunk_index=2, chunk_type="child",
                content="Wrong dimensions", chunking_version="test", embedding=[1.0, 0.0],
            ), DataError)

        session.delete(sample)
        session.flush()
        for related in (KnowledgePage, KnowledgeChunk, KnowledgeIndexJob):
            assert session.scalar(select(func.count()).select_from(related)) == 0
        assert session.get(KnowledgeDocument, another.id) is not None


def test_knowledge_migration_can_downgrade_and_upgrade(persistent_app):
    with persistent_app.state.database.engine.begin() as connection:
        config = Config("alembic.ini")
        config.attributes["connection"] = connection
        command.downgrade(config, "0001_stage3")
        tables = inspect(connection).get_table_names()
        assert "users" in tables
        assert not any(name.startswith("knowledge_") for name in tables)
        command.upgrade(config, "head")
        assert sum(name.startswith("knowledge_") for name in inspect(connection).get_table_names()) == 5
