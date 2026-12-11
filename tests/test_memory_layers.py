"""Regression coverage for recoverable Redis projections and durable user memory."""

import json
import os
from statistics import median, quantiles
from time import perf_counter
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from redis import Redis
from redis.exceptions import ConnectionError
from sqlalchemy import event, select

from app.core.errors import AppError
from app.models.agent_memory import MemoryNote
from app.models.persistence import ChatMessage, ChatSession, User
from app.repositories.conversation_memory import ConversationMemory
from app.services.context_memory import fit_chat_messages
from test_advice_tools import advice_model
from test_agent import provider, tool_call
from test_interview import InterviewModel, action, save_resume
from test_persistence import account, persistent_app  # noqa: F401
from test_plan_checkpoint import BossResults, create_resume


@pytest.fixture
def redis_memory(persistent_app):
    url = os.environ.get("JOBPILOT_TEST_REDIS_URL")
    if not url:
        pytest.skip("Set JOBPILOT_TEST_REDIS_URL to run Redis integration")
    cache = persistent_app.state.memory
    cache.client = Redis.from_url(url)
    cache.client.ping()
    try:
        yield cache
    finally:
        with persistent_app.state.database.transaction() as sql:
            owners = list(sql.scalars(select(User.id)))
        for user in owners:
            for layer in ("short", "work"):
                keys = list(cache.client.scan_iter(cache.key(layer, user) + ":*"))
                if keys:
                    cache.client.delete(*keys)
        cache.close()


def test_chat_work_survives_missing_cache_and_text_window(persistent_app, redis_memory, monkeypatch):
    persistent_app.state.settings.memory_recent_turns = 1
    boss = BossResults(3)
    persistent_app.state.boss_jobs = boss
    advice_model(persistent_app)
    calls = provider(persistent_app, lambda payload: tool_call() if payload["tool_choice"] == "required"
                     else {"content": "正常回答"})
    with TestClient(persistent_app) as client:
        user = account(client)["user"]["id"]
        resume = create_resume(client)
        body = {"resume_id": resume["resume_id"], "resume_revision": resume["revision"]}
        first = client.post("/api/agent/chat", json={
            **body, "message": "先找 Python 后端实习，再按第二个岗位给我学习计划",
        }).json()
        session_id = first["session_id"]
        body["session_id"] = session_id
        short = redis_memory.key("short", user, session_id)
        work = list(redis_memory.client.scan_iter(redis_memory.key("work", user, "resume_analysis") + ":*"))
        assert len(work) == 1
        assert 0 < redis_memory.client.ttl(short) <= 1800
        assert 0 < redis_memory.client.ttl(work[0]) <= 7200
        assert "jd_text" not in json.loads(redis_memory.client.get(work[0]))["payload"]
        redis_memory.client.delete(short, *work)

        resumed = client.post("/api/agent/chat", json={**body, "message": "上海"})
        assert resumed.status_code == 200, resumed.text
        result = resumed.json()
        assert result["pending_clarification"] is None
        assert result["advice_results"][0]["source_url"] == result["job_cards"][1]["source_url"]
        assert len(boss.calls) == 1
        assert redis_memory.client.exists(work[0]) == 0
        assert len(list(redis_memory.client.scan_iter(redis_memory.key("work", user, "job_search") + ":*"))) == 1
        broken = json.loads(redis_memory.client.get(short))
        broken["payload"]["messages"][-1]["details"]["intent_trace"] = "corrupt"
        redis_memory.client.set(short, json.dumps(broken), ex=60)
        assert client.post("/api/agent/chat", json={**body, "message": "继续说"}).status_code == 200

        with monkeypatch.context() as unavailable:
            def offline(*args, **kwargs):
                raise ConnectionError("synthetic Redis outage")
            unavailable.setattr(redis_memory.client, "get", offline)
            unavailable.setattr(redis_memory.client, "set", offline)
            assert client.post("/api/agent/chat", json={**body, "message": "第二个岗位是什么？"}).status_code == 200
        assert result["job_cards"][1]["title"] in calls[-1]["messages"][0]["content"]
        assert client.delete(f"/api/agent/sessions/{session_id}").status_code == 204
        assert redis_memory.client.exists(short) == 0


def test_interview_work_recovers_the_current_question(persistent_app, redis_memory):
    persistent_app.state.model = InterviewModel()
    with TestClient(persistent_app) as client:
        user = account(client)["user"]["id"]
        save_resume(client)
        created = client.post("/api/interviews", json={
            "role": "后端工程师", "request_id": uuid4().hex, "question_count": 2,
        }).json()
        initial = action(client, created, "start")
        assert initial["current_number"] == 1
        path = f"/api/interviews/{created['id']}"
        key = redis_memory.key("work", user, "interview", created["id"])
        assert json.loads(redis_memory.client.get(key))["payload"]["current_question_id"].endswith("_0")
        assert client.get(path).json()["token"] == initial["token"]
        next_question = action(client, initial, "skip")
        redis_memory.client.delete(key)
        recovered = client.get(path).json()
        assert recovered["current_number"] == next_question["current_number"] == 2
        assert recovered["token"] == next_question["token"]
        assert json.loads(redis_memory.client.get(key))["payload"]["completed_questions"] == 1


def test_preferences_are_explicit_and_account_scoped(persistent_app):
    calls = provider(persistent_app, lambda _: {"content": "正常回答"})
    path = "/api/memory/preferences"
    with TestClient(persistent_app) as client:
        first = account(client)
        saved = client.put(path, json={"city": "上海", "keyword": "Python 后端", "job_type": "internship"})
        assert saved.status_code == 200, saved.text
        chat = client.post("/api/agent/chat", json={"message": "你好"}).json()
        assert '"city": "上海"' in calls[-1]["messages"][0]["content"]
        client.post("/api/agent/chat", json={"message": "取消城市限制", "session_id": chat["session_id"]})
        client.post("/api/agent/chat", json={"message": "你好", "session_id": chat["session_id"]})
        assert '"city": "上海"' not in calls[-1]["messages"][0]["content"]
        assert client.get(path).json()["city"] == "上海"
        stated = client.post("/api/agent/chat", json={"message": "长期记住：城市改成杭州"})
        assert stated.status_code == 200 and "已更新" in stated.json()["answer"]
        assert client.get(path).json() == {"city": "杭州", "keyword": "Python 后端", "job_type": "internship", "skills": ""}
        account(client, 2)
        assert client.get(path).json()["city"] == ""
        client.headers["Authorization"] = "Bearer " + first["access_token"]
        assert client.delete(path).status_code == 204
        assert client.get(path).json()["keyword"] == ""


def test_long_memory_pgvector_search_and_erasure(persistent_app, monkeypatch):
    database = persistent_app.state.database
    if database.engine.dialect.name != "postgresql":
        pytest.skip("pgvector requires PostgreSQL")
    settings = persistent_app.state.settings
    settings.embedding_base_url = "http://127.0.0.1:8001/v1"
    settings.embedding_model = "synthetic"
    settings.embedding_dimensions = 1024
    settings.embedding_api_key = "synthetic"
    embedding = [1.0] + [0.0] * 1023
    monkeypatch.setattr("app.repositories.long_memory.EmbeddingClient.embed_documents",
                        lambda self, values, **_: [embedding for value in values])
    monkeypatch.setattr("app.repositories.long_memory.EmbeddingClient.embed_query", lambda *_args, **_: embedding)
    persistent_app.state.model = InterviewModel()
    with TestClient(persistent_app) as client:
        first = account(client)
        save_resume(client)
        interview = client.post("/api/interviews", json={
            "role": "后端工程师", "request_id": uuid4().hex, "question_count": 2,
        }).json()
        action(client, action(client, interview, "start"), "end")
        path = "/api/memory/notes"
        notes = client.get(path, params={"q": "没有字面重合的语义查询"}).json()
        assert [note["source_id"] for note in notes] == [interview["id"]]
        with database.transaction() as sql:
            assert sql.get(MemoryNote, notes[0]["id"]).embedding == embedding
        account(client, 2)
        assert client.get(path, params={"q": "没有字面重合的语义查询"}).json() == []
        client.headers["Authorization"] = "Bearer " + first["access_token"]
        recall = client.post("/api/agent/chat", json={"message": "回顾历史模拟面试"}).json()
        assert recall["memory_sources"][0]["source_id"] == interview["id"]
        assert client.delete(f"{path}/{notes[0]['id']}").status_code == 204
        assert client.get(path, params={"q": "没有字面重合的语义查询"}).json() == []


def test_budget_removes_a_whole_old_exchange_and_keeps_tool_pairs():
    messages = [
        {"role": "system", "content": "系统"},
        {"role": "user", "content": "x" * 1000},
        {"role": "assistant", "content": "旧回答"},
        {"role": "user", "content": "新问题"},
        {"role": "assistant", "tool_calls": [{"id": "t"}]},
        {"role": "tool", "tool_call_id": "t", "content": "结果"},
    ]
    kept, estimated, dropped = fit_chat_messages(messages, [], 400)
    assert kept == messages[:1] + messages[3:]
    assert dropped == 1 and estimated <= 400
    with pytest.raises(AppError, match="AGENT_CONTEXT_TOO_LARGE"):
        fit_chat_messages(messages, [], 90)


def test_short_memory_query_counts(persistent_app, redis_memory):
    database = persistent_app.state.database
    with TestClient(persistent_app) as client:
        owner = account(client)["user"]["id"]
        with database.transaction() as sql:
            row = ChatSession(user_id=owner, context=["bench"], memory_state={"last_sequence": 24})
            sql.add(row)
            sql.flush()
            sql.add_all(ChatMessage(session_id=row.id, user_id=owner, sequence=sequence,
                role="user" if sequence % 2 else "assistant", content="Synthetic context " * 30,
                details={"context_epoch": "bench"}) for sequence in range(1, 25))
        session_id = row.id
        cached = ConversationMemory(owner, redis_memory)
        baseline = ConversationMemory(owner)
        reads = []

        def count(_conn, _cursor, _statement, _args, _context, _many):
            reads.append(1)

        event.listen(database.engine, "before_cursor_execute", count)
        try:
            with database.transaction() as sql:
                row = sql.get(ChatSession, session_id)
                expected = baseline.read(sql, row, "bench", 24)
                key = redis_memory.key("short", owner, session_id)
                for label, memory, queries in (("postgres", baseline, 2), ("cold", cached, 2), ("warm", cached, 0)):
                    if label == "warm":
                        redis_memory.write("short", owner, session_id, version=["bench", 24, 12], payload=expected)
                    elapsed = []
                    for _ in range(60):
                        if label == "cold":
                            redis_memory.client.delete(key)
                        reads.clear()
                        started = perf_counter()
                        snapshot = memory.read(sql, row, "bench", 24)
                        elapsed.append(1000 * (perf_counter() - started))
                        assert snapshot == expected and len(reads) == queries
                    print(f"{label}: P50 {median(elapsed):.3f} ms, P95 {quantiles(elapsed, n=20)[18]:.3f} ms, "
                          f"{queries} history queries per read")
        finally:
            event.remove(database.engine, "before_cursor_execute", count)
