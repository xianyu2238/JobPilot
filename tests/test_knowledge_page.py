"""Knowledge catalog UI and owner-only source access."""

from pathlib import Path

from app.models.knowledge import KnowledgeBase, KnowledgeDocument, KnowledgeIndexJob, KnowledgePage
from test_auth_frontend import login, new_page, page_backend
from test_persistence import account, persistent_app


def add_document(application, owner_id):
    directory = Path(application.state.settings.data_directory)
    key = f"knowledge/{owner_id}/test.pdf"
    source = directory / key
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(b"%PDF-1.7 synthetic source")
    with application.state.database.transaction() as session:
        library = KnowledgeBase(user_id=owner_id, name="Personal")
        session.add(library)
        session.flush()
        document = KnowledgeDocument(
            user_id=owner_id, knowledge_base_id=library.id, filename="RAG 面试题.pdf",
            topic="RAG", storage_key=key, media_type="application/pdf", sha256="a" * 64,
            status="ready", embedding_model="bge-m3", embedding_dimensions=1024, page_count=1,
            chunk_count=2, parse_info={"indexed_chunks": 2},
        )
        session.add(document)
        session.flush()
        session.add(KnowledgePage(
            document_id=document.id, page_number=1, status="needs_review",
            page_type="mixed", extracted_text="A synthetic question.",
        ))
        session.add(KnowledgeIndexJob(document_id=document.id, status="succeeded", progress=100))
        return document.id


def test_knowledge_routes_filter_and_enforce_ownership(page_backend, persistent_app):
    catalog = "/api/knowledge/documents"
    assert page_backend.get(catalog).status_code == 401
    owner = account(page_backend)
    document_id = add_document(persistent_app, owner["user"]["id"])
    route = f"{catalog}/{document_id}"

    result = page_backend.get(catalog, params={"q": "rag", "topic": "RAG", "status": "ready", "limit": 20}).json()
    assert result["counts"] == {"total": 1, "ready": 1}
    assert result["topics"] == ["RAG"]
    assert result["documents"][0]["id"] == document_id
    assert "storage_key" not in result["documents"][0]
    assert page_backend.get(catalog, params={"q": "%"}).json()["total"] == 0
    assert page_backend.get(catalog, params={"topic": ""}).json()["total"] == 0
    assert page_backend.get(catalog, params={"offset": 20}).json()["documents"] == []
    detail = page_backend.get(route).json()
    assert detail["pages"] == [{"number": 1, "status": "needs_review"}]
    assert detail["job"]["progress"] == 100
    assert page_backend.get(route + "/pages/1").json()["text"] == "A synthetic question."
    assert page_backend.get(route + "/pages/2").status_code == 404
    assert page_backend.get(route + "/original").content.startswith(b"%PDF")

    account(page_backend, number=2)
    assert page_backend.get(catalog).json()["documents"] == []
    for path in (route, route + "/pages/1", route + "/original"):
        assert page_backend.get(path).status_code == 404


def test_knowledge_navigation_and_filtering(page_backend, persistent_app):
    owner = account(page_backend)
    document_id = add_document(persistent_app, owner["user"]["id"])
    with persistent_app.state.database.transaction() as session:
        document = session.get(KnowledgeDocument, document_id)
        second = KnowledgeDocument(
            user_id=document.user_id, knowledge_base_id=document.knowledge_base_id,
            filename="Other.pdf", storage_key=f"knowledge/{document.user_id}/other.pdf",
            sha256="b" * 64, media_type="application/pdf", status="pending",
        )
        session.add(second)
        session.flush()
        second_id = second.id
    page_backend.headers.pop("Authorization")

    page = new_page()

    def field(document, field_name, widget):
        prefix = f"kb_edit_{field_name}_{document}_"
        return next(item for item in widget if item.key and item.key.startswith(prefix))

    login(page)
    page.button(key="nav_knowledge").click().run()
    assert not page.exception
    assert page.title[0].value == "知识库"
    assert page.metric[0].value == "2"
    assert not any(button.label == "编辑资料" for button in page.button)
    assert "前端开发" in page.selectbox(key="kb_upload_topic").options
    assert "AI 算法" in page.selectbox(key="kb_upload_topic").options
    assert field(document_id, "filename", page.text_input).value == "RAG 面试题.pdf"
    assert field(document_id, "topic", page.selectbox).value == "RAG"

    field(document_id, "filename", page.text_input).set_value("新的资料名称")
    field(document_id, "topic", page.selectbox).select("前端开发")
    field(second_id, "topic", page.selectbox).select("后端开发")
    page.button(key=f"kb_open_{document_id}").click().run()
    assert not page.exception
    assert page.text_area[0].value == "A synthetic question."
    with persistent_app.state.database.transaction() as session:
        assert session.get(KnowledgeDocument, document_id).filename == "RAG 面试题.pdf"

    page.button(key="kb_save_changes").click().run()
    assert not page.exception
    assert field(document_id, "filename", page.text_input).value == "新的资料名称.pdf"
    assert field(document_id, "topic", page.selectbox).value == "前端开发"
    assert field(second_id, "topic", page.selectbox).value == "后端开发"
    assert any("已保存 2 份" in item.value for item in page.success)
    page.text_input(key="kb_query").set_value("LangChain").run()
    assert not page.exception
    assert page.metric[0].value == "2"
    assert not any(item.key and item.key.startswith("kb_edit_filename_") for item in page.text_input)
    assert any("没有匹配" in item.value for item in page.info)


def test_pdf_upload_imports_only_into_the_signed_in_library(page_backend, persistent_app, monkeypatch):
    import httpx
    import pymupdf
    from sqlalchemy import func, select

    from app.core.embeddings import EmbeddingClient
    from app.models.knowledge import KnowledgeChunk

    settings = persistent_app.state.settings
    monkeypatch.setattr(settings, "embedding_base_url", "http://127.0.0.1:11435/v1")
    monkeypatch.setattr(settings, "embedding_api_key", type(settings.embedding_api_key)("test"))
    monkeypatch.setattr(settings, "embedding_model", "bge-m3")
    monkeypatch.setattr(settings, "embedding_dimensions", 1024)

    embedded = []

    def embed(request):
        import json

        texts = json.loads(request.content)["input"]
        embedded.extend(texts)
        return httpx.Response(200, json={"data": [
            {"index": index, "embedding": [1.0] + [0.0] * 1023}
            for index in range(len(texts))
        ]})

    monkeypatch.setattr(
        "app.api.knowledge.EmbeddingClient",
        lambda config: EmbeddingClient(config, transport=httpx.MockTransport(embed)),
    )
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((70, 70), "Unnumbered text to import.")
        original = pdf.tobytes()
    route = "/api/knowledge/documents"

    def upload(filename, contents=original, *, topic=None):
        return page_backend.post(
            route, data={"topic": topic} if topic else None,
            files={"file": (filename, contents, "application/pdf")},
        )

    assert upload("source.pdf").status_code == 401
    owner = account(page_backend)
    assert upload("wrong.txt").status_code == 422
    assert upload("broken.pdf", b"%PDF-1.7\ninvalid content").status_code == 422
    assert upload("invalid-topic.pdf", topic="RAG").status_code == 422
    assert not embedded

    added = upload("source.pdf", topic="后端开发")
    assert added.status_code == 200, added.text
    result = added.json()
    assert result["status"] == "indexed"
    assert result["page_count"] == result["chunk_count"] == result["vector_count"] == 1
    assert "Unnumbered text to import." in embedded[0]
    assert upload("renamed.pdf", topic="Agent 开发").json()["status"] == "duplicate"
    assert len(embedded) == 1
    detail = f"{route}/{result['id']}"
    assert page_backend.get(detail).json()["topic"] == "后端开发"
    assert page_backend.get(detail + "/original").content == original
    assert page_backend.patch(route, json=[
        {"id": result["id"], "filename": "should roll back"}, {"id": "missing", "topic": "AI 算法"},
    ]).status_code == 404
    assert page_backend.get(detail).json()["filename"] == "source.pdf"
    assert page_backend.patch(route, json=[{"id": result["id"], "filename": "../invalid"}]).status_code == 422
    edited = page_backend.patch(route, json=[
        {"id": result["id"], "filename": "Agent 面试题", "topic": "Agent 开发"},
    ])
    assert edited.json() == {"updated": 1}
    assert page_backend.get(detail).json()["filename"] == "Agent 面试题.pdf"
    assert page_backend.get(route, params={"topic": "Agent 开发"}).json()["total"] == 1
    assert page_backend.get(route, params={"topic": "后端开发"}).json()["total"] == 0
    assert page_backend.get(detail + "/original").content == original
    assert len(embedded) == 1

    account(page_backend, number=2)
    assert page_backend.get(route).json()["total"] == 0
    assert page_backend.get(detail).status_code == 404
    assert page_backend.patch(route, json=[{"id": result["id"], "topic": None}]).status_code == 404
    with persistent_app.state.database.transaction() as session:
        document = session.get(KnowledgeDocument, result["id"])
        assert document.user_id == owner["user"]["id"]
        assert session.scalar(select(func.count()).select_from(KnowledgeChunk)) == 1
