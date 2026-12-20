"""Knowledge catalog UI and owner-only source access."""

from pathlib import Path

from app.models.knowledge import KnowledgeBase, KnowledgeDocument, KnowledgeIndexJob, KnowledgePage
from test_auth_frontend import login, new_page
from test_persistence import account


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


def test_markdown_upload_indexes_headings_and_opens_original_lines(page_backend, persistent_app, monkeypatch):
    from time import monotonic

    from sqlalchemy import select

    from app.models.knowledge import KnowledgeChunk
    from app.schemas.agent import KnowledgeScope
    from app.services.knowledge_search import search_knowledge

    settings = persistent_app.state.settings
    monkeypatch.setattr(settings, "embedding_base_url", "http://127.0.0.1:11435/v1")
    monkeypatch.setattr(settings, "embedding_model", "bge-m3")
    monkeypatch.setattr(settings, "embedding_dimensions", 1024)
    monkeypatch.setattr(settings, "embedding_max_text_chars", 120)
    indexed = []
    vector = [1.0] + [0.0] * 1023

    class Embedder:
        def __init__(self, config):
            self.settings = config

        def configured(self):
            return True

        def embed_documents(self, texts):
            indexed.extend(texts)
            return [vector] * len(texts)

        def embed_query(self, query, *, deadline):
            return vector

    monkeypatch.setattr("app.api.knowledge.EmbeddingClient", Embedder)
    monkeypatch.setattr("app.services.knowledge_search.EmbeddingClient", Embedder)
    monkeypatch.setattr("app.services.knowledge_search.score_passages",
                        lambda settings, query, passages, **kwargs: [0.9] * len(passages))
    route = "/api/knowledge/documents"
    owner = account(page_backend)["user"]["id"]
    markdown = (
        "# 面试题\r\n\r\n## 1. LangGraph\r\n"
        "正文中保留代码和行号。\r\n\r\n~~~python\r\n# 这行是 Python 注释\r\n~~~\r\n\r\n"
        "事务隔离\r\n--------\r\n" + "事务" * 130 + "\r\n"
    )
    payload = markdown.encode("utf-8-sig")
    for bad in (b"\xff\xfe", b"\x00binary", b" \n"):
        response = page_backend.post(route, files={"file": ("invalid.md", bad, "text/markdown")})
        assert response.json()["code"] == "KNOWLEDGE_IMPORT_FAILED"
    assert not indexed

    authorization = page_backend.headers.pop("Authorization")
    page = new_page()
    login(page)
    page.button(key="nav_knowledge").click().run()
    page.selectbox(key="kb_upload_topic").select("后端开发").run()
    page.file_uploader[0].upload("题库.MD", payload, "text/markdown").run()
    page.button(key="kb_import").click().run()
    assert not page.exception, page.exception
    assert any("导入成功" in item.value for item in page.text)

    page_backend.headers["Authorization"] = authorization
    document = page_backend.get(route).json()["documents"][0]
    assert document["media_type"] == "text/markdown" and document["line_count"] == 12
    assert document["page_count"] == 0 and document["topic"] == "后端开发"
    document_id = document["id"]
    detail = f"{route}/{document_id}"
    assert page_backend.get(detail + "/original").content == payload
    assert page_backend.get(detail + "/text", params={"start": 6, "limit": 3}).json() == {
        "text": "~~~python\n# 这行是 Python 注释\n~~~", "line_start": 6, "line_end": 8,
    }
    page.button(key=f"kb_open_{document_id}").click().run()
    assert not page.exception and page.text_area[0].value.startswith("# 面试题\n")
    assert page_backend.patch(route, json=[{"id": document_id, "filename": "知识库题库"}]).status_code == 200
    assert page_backend.get(detail).json()["filename"] == "知识库题库.md"
    count = len(indexed)
    assert page_backend.post(route, files={"file": ("renamed.md", payload, "text/markdown")}).json()["status"] == "duplicate"
    assert len(indexed) == count
    assert all(len(item) <= 120 for item in indexed)

    database = persistent_app.state.database
    with database.transaction() as session:
        chunks = list(session.scalars(select(KnowledgeChunk).where(
            KnowledgeChunk.document_id == document_id,
        ).order_by(KnowledgeChunk.chunk_index)))
        intro, parent, *children = chunks
        assert intro.section_path == ["面试题", "1. LangGraph"] and intro.question_number == "1"
        assert intro.source_regions == [{"line_start": 3, "line_end": 9}]
        assert "# 这行是 Python 注释" in intro.content
        assert parent.section_path == ["面试题", "事务隔离"] and parent.embedding is None
        assert len(children) > 1 and all(child.parent_id == parent.id for child in children)
        assert all(child.source_regions == [{"line_start": 12, "line_end": 12}] for child in children)

    if database.engine.dialect.name == "postgresql":
        status, sources = search_knowledge(database, settings, owner, "事务隔离", KnowledgeScope(), monotonic() + 5)
        assert status == "matched"
        assert {(source.line_start, source.line_end) for source in sources} == {(3, 9), (12, 12)}
        assert all(source.page_start is None for source in sources)
        assert next(source for source in sources if source.line_start == 12).parent_line_start == 10
        page.button(key="nav_agent").click().run()
        page.chat_input[0].set_value("请从我的知识库查找事务隔离").run()
        assert not page.exception
        assert any("参考来源" in item.label for item in page.expander)
        assert any("第 3–9 行" in item.value for item in page.caption)
        original = next(button for button in page.button if button.label == "查看 Markdown 原文")
        original.click().run()
        assert not page.exception
        assert any("第 3–9 行" in item.value or "第 12 行" in item.value for item in page.caption)

    account(page_backend, number=2)
    assert page_backend.get(detail + "/text").status_code == 404
    assert page_backend.get(detail + "/original").status_code == 404


def test_pdf_visual_description_and_structured_table_are_indexed(page_backend, persistent_app, monkeypatch):
    from io import BytesIO
    import pymupdf
    from PIL import Image
    from sqlalchemy import select
    from app.core.errors import AppError
    from app.models.knowledge import KnowledgeChunk

    settings = persistent_app.state.settings
    monkeypatch.setattr(settings, "embedding_base_url", "http://127.0.0.1:11435/v1")
    monkeypatch.setattr(settings, "embedding_model", "bge-m3")
    monkeypatch.setattr(settings, "embedding_dimensions", 1024)
    embedded = []

    class Embedder:
        def __init__(self, config):
            self.settings = config

        def configured(self):
            return True

        def embed_documents(self, texts):
            embedded.extend(texts)
            return [[1.0] + [0.0] * 1023 for _ in texts]

    class Vision:
        fail = False
        calls = 0

        def extract(self, schema, instructions, payload, *, images, **kwargs):
            self.calls += 1
            assert len(images) == 1 and images[0].startswith(b"\x89PNG")
            with Image.open(BytesIO(images[0])) as image:
                assert image.width < 1000 and image.height < 1000
            if self.fail:
                raise AppError(502, "LLM_UPSTREAM_ERROR", "synthetic")
            return schema(kind="figure", title="Retrieval pipeline", content="Query points to vector search, then reranking.")

    vision = Vision()
    monkeypatch.setattr("app.api.knowledge.EmbeddingClient", Embedder)
    persistent_app.state.model = vision
    account(page_backend)
    photo = BytesIO()
    Image.new("RGB", (200, 80), "white").save(photo, format="PNG")
    with pymupdf.open() as document:
        page = document.new_page()
        page.insert_text((50, 45), "1. Retrieval", fontname="hebo", fontsize=12)
        page.insert_text((50, 65), "Search evidence.")
        page.insert_image(pymupdf.Rect(50, 80, 250, 160), stream=photo.getvalue())
        for x in (50, 150, 300):
            page.draw_line((x, 200), (x, 260))
        for y in (200, 230, 260):
            page.draw_line((50, y), (300, y))
        for x, y, text in [(55, 217, "Method"), (155, 217, "Purpose"),
                           (55, 247, "BM25"), (155, 247, "Keyword search")]:
            page.insert_text((x, y), text)
        original = document.tobytes()

    def upload(**data):
        return page_backend.post("/api/knowledge/documents", data=data,
                                 files={"file": ("visual.pdf", original, "application/pdf")})

    response = upload()
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["image_described_count"] == 1
    assert result["table_count"] == 1
    assert result["image_review_pages"] == []
    document_id = result["id"]
    path = f"/api/knowledge/documents/{document_id}/pages/1"
    page = page_backend.get(path).json()
    assert page["status"] == "ready"
    assert "Query points to vector search" in page["text"]
    assert "|BM25|Keyword search|" in page["text"]
    assert any(block["method"] == "vision" and block["bbox"] for block in page["visual_blocks"])
    assert any("Query points to vector search" in text for text in embedded)
    assert any("|BM25|Keyword search|" in text for text in embedded)
    with persistent_app.state.database.transaction() as session:
        chunks = list(session.scalars(select(KnowledgeChunk).where(KnowledgeChunk.document_id == document_id)))
        figure = next(chunk for chunk in chunks if "Query points to vector search" in chunk.content)
        assert figure.page_start == 1 and figure.source_regions[0]["bbox"] == [50.0, 80.0, 250.0, 160.0]
    assert upload().json()["status"] == "duplicate" and vision.calls == 1
    refreshed = upload(reindex="true")
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["id"] == document_id and refreshed.json()["status"] == "reindexed"
    vision.fail = True
    failed = upload(reindex="true")
    assert failed.status_code == 502
    assert failed.json()["code"] == "KNOWLEDGE_REINDEX_INCOMPLETE"
    assert page_backend.get(path).json()["text"] == page["text"]
