"""Local Agent knowledge turns and PostgreSQL retrieval boundaries."""

import json
from time import monotonic

import pytest
from sqlalchemy import update

from app.agents.intent import IntentRouter
from app.core.errors import AppError
from app.models.knowledge import KnowledgeBase, KnowledgeChunk, KnowledgeDocument
from app.schemas.agent import KnowledgeScope, KnowledgeSource
from app.services.knowledge_search import answer_knowledge, rerank_candidates, search_knowledge
from test_agent import provider
from test_auth_frontend import login, new_page
from test_knowledge_page import add_document
from test_persistence import account


def sample_source(document_id):
    return KnowledgeSource(
        document_id=document_id, chunk_id="source_chunk", filename="RAG 面试题.pdf",
        section_path=["滑动窗口"], page_start=1, page_end=1, excerpt="Local evidence can be opened.",
    )


def test_knowledge_answer_combines_evidence_and_renumbers_citations():
    sources = [sample_source(f"doc{index}") for index in range(1, 4)]

    class AnswerModel:
        def extract(self, schema, instructions, payload, *, validate, **kwargs):
            assert [item["number"] for item in json.loads(payload)["sources"]] == [1, 2, 3]
            for invalid in ("没有引用", "无效引用【4】"):
                with pytest.raises(ValueError):
                    validate(schema(answer=invalid))
            draft = schema(answer="先保留最近的消息【3】，再结合上下文补全信息【1】。")
            validate(draft)
            return draft

    answer, cited = answer_knowledge(AnswerModel(), "如何实现滑动窗口", sources, monotonic() + 10)
    assert answer == "先保留最近的消息【2】，再结合上下文补全信息【1】。"
    assert cited == [sources[0], sources[2]]

    class UnavailableModel:
        def extract(self, *args, **kwargs):
            raise AppError(502, "LLM_UPSTREAM_ERROR", "synthetic")

    answer, cited = answer_knowledge(UnavailableModel(), "如何实现滑动窗口", sources, monotonic() + 10)
    assert "暂未能生成完整回答" in answer and cited == sources


def test_reranker_uses_relevance_scores_and_filters_unrelated_candidates(settings, monkeypatch):
    candidates = [
        {"id": "a", "section_path": ["A"], "excerpt": "first"},
        {"id": "b", "section_path": ["B"], "excerpt": "second"},
        {"id": "c", "section_path": ["C"], "excerpt": "third"},
        {"id": "d", "section_path": ["D"], "excerpt": "fourth"},
    ]

    def score(config, query, passages, *, deadline):
        assert query == "question"
        assert passages == ["A\nfirst", "B\nsecond", "C\nthird", "D\nfourth"]
        return [0.22, 0.99, 0.04, 0.22]

    monkeypatch.setattr("app.services.knowledge_search.score_passages", score)
    assert rerank_candidates(settings, "question", candidates, monotonic() + 10) == [
        {"id": "b", "score": 0.99}, {"id": "a", "score": 0.22}, {"id": "d", "score": 0.22},
    ]


def classify_knowledge(app, question):
    class Classifier:
        def extract(self, schema, instructions, payload, **_options):
            text = json.loads(payload)["question"]
            candidates = [{"intent": "knowledge", "phrase": text}] if text == question else []
            return schema.model_validate({"candidates": candidates})

    app.state.intent_router = IntentRouter(Classifier())


def test_knowledge_turns_keep_citations_and_stay_out_of_online_context(page_backend, persistent_app, monkeypatch):
    owner = account(page_backend)
    document_id = add_document(persistent_app, owner["user"]["id"])
    queries, online_requests = [], []

    def local_search(database, settings, owner_id, query, scope, deadline, *, probe=False):
        assert owner_id == owner["user"]["id"]
        queries.append((query, scope.topic))
        return ("matched", [sample_source(document_id)]) if scope.topic != "前端开发" else ("empty_scope", [])

    def online(body):
        online_requests.append(body)
        return {"content": "普通求职回复"}

    monkeypatch.setattr("app.agents.interview_coach_agent.search_knowledge", local_search)
    provider(persistent_app, online)
    endpoint = "/api/agent/chat"
    question = "根据我的题库，解释滑动窗口记忆"
    first = page_backend.post(endpoint, json={"message": question})
    assert first.status_code == 200, first.text
    result = first.json()
    assert result["tool_steps"][0]["tool"] == "search_knowledge_base"
    assert result["knowledge_sources"][0]["document_id"] == document_id
    assert result["answer"] == "根据资料，Local evidence can be opened.【1】"
    assert not online_requests

    def follow_up(message, **fields):
        response = page_backend.post(endpoint, json={"message": message, "session_id": result["session_id"], **fields})
        assert response.status_code == 200, response.text
        return response.json()

    follow_up("继续展开", knowledge_scope={})
    assert question in queries[-1][0]
    empty = follow_up("滑动窗口记忆", knowledge_scope={"topic": "前端开发"})
    assert not empty["knowledge_sources"] and "当前范围" in empty["answer"]
    assert queries[-1][1] == "前端开发"
    assert not online_requests

    assert follow_up("你好")["answer"] == "普通求职回复"
    assert len(online_requests) == 1
    data = json.dumps(online_requests[0]["messages"], ensure_ascii=False)
    assert question not in data and "Local evidence" not in data and "继续展开" not in data

    history = "/api/history/sessions/" + result["session_id"]
    assert page_backend.get(history).json()["messages"][1]["knowledge_sources"][0]["available"]
    with persistent_app.state.database.transaction() as session:
        session.execute(update(KnowledgeDocument).where(KnowledgeDocument.id == document_id).values(status="failed"))
    after = page_backend.get(history).json()["messages"][1]["knowledge_sources"][0]
    assert not after["available"] and after["excerpt"] == "Local evidence can be opened."
    account(page_backend, number=2)
    assert page_backend.get(history).status_code == 404


def test_agent_ui_selects_scope_and_opens_original_page(page_backend, persistent_app, monkeypatch):
    owner = account(page_backend)
    document_id = add_document(persistent_app, owner["user"]["id"])
    page_backend.headers.pop("Authorization")

    def local_search(database, settings, owner_id, query, scope, deadline, *, probe=False):
        assert scope.topic == "RAG"
        return "matched", [sample_source(document_id)]

    monkeypatch.setattr("app.agents.interview_coach_agent.search_knowledge", local_search)
    question = "滑动窗口是什么"
    classify_knowledge(persistent_app, question)
    page = new_page()
    login(page)
    page.button(key="nav_agent").click().run()
    assert not page.radio
    page.toggle(key="agent_filter_knowledge").set_value(True).run()
    page.selectbox(key="agent_knowledge_topic").select("RAG").run()
    page.chat_input[0].set_value(question).run()
    assert not page.exception
    assert any(item.label == "参考来源（1）" for item in page.expander)
    assert any("【1】RAG 面试题.pdf" in item.value and "第 1 页" in item.value for item in page.caption)
    next(button for button in page.button if button.label == "查看原文第 1 页").click().run()
    assert not page.exception
    assert any(item.value == "A synthetic question." for item in page.text)
    session = page.session_state.agent_session_id
    page.button(key="agent_new_chat").click().run()
    assert not page.chat_message and not page.toggle(key="agent_filter_knowledge").value
    page.button(key="thread_" + session).click().run()
    assert any("【1】RAG 面试题.pdf" in item.value for item in page.caption)
    assert not page.exception
    assert page.toggle(key="agent_filter_knowledge").value
    assert page.selectbox(key="agent_knowledge_topic").value == "RAG"


def test_pgvector_filters_owner_and_topic_and_deduplicates_parent(page_backend, persistent_app, monkeypatch):
    database = persistent_app.state.database
    if database.engine.dialect.name != "postgresql":
        pytest.skip("requires PostgreSQL and pgvector")
    owner = account(page_backend)["user"]["id"]
    other = account(page_backend, number=2)["user"]["id"]
    settings = persistent_app.state.settings
    monkeypatch.setattr(settings, "embedding_base_url", "http://127.0.0.1:11435/v1")
    monkeypatch.setattr(settings, "embedding_dimensions", 1024)
    monkeypatch.setattr(settings, "embedding_model", "bge-m3")
    vector = [1.0] + [0.0] * 1023
    unrelated = [0.0, 1.0] + [0.0] * 1022

    class Embedder:
        def __init__(self, _settings):
            pass

        def configured(self):
            return True

        def embed_query(self, query, *, deadline):
            if query == "keyword-only":
                return [0.0, 0.0, 0.0, 1.0] + [0.0] * 1020
            return unrelated if query == "unrelated" else vector

    monkeypatch.setattr("app.services.knowledge_search.EmbeddingClient", Embedder)
    monkeypatch.setattr("app.services.knowledge_search.score_passages",
                        lambda settings, query, passages, **kwargs: [0.9] * len(passages))
    with database.transaction() as session:
        for user_id, filename in ((owner, "owned.pdf"), (other, "other.pdf")):
            base = KnowledgeBase(user_id=user_id, name="Knowledge")
            session.add(base)
            session.flush()
            document = KnowledgeDocument(
                knowledge_base_id=base.id, user_id=user_id, filename=filename, topic="后端开发",
                status="ready", embedding_model="bge-m3", embedding_dimensions=1024,
                media_type="application/pdf", storage_key=filename, sha256="1" * 64,
            )
            session.add(document)
            session.flush()
            parent = KnowledgeChunk(
                document_id=document.id, chunk_index=0, chunk_type="parent", content="Full section",
                page_start=1, page_end=3, chunking_version="test",
            )
            session.add(parent)
            session.flush()
            for index in (1, 2):
                session.add(KnowledgeChunk(
                    document_id=document.id, chunk_index=index, chunk_type="child", parent_id=parent.id,
                    content=f"Evidence {index}", page_start=index, page_end=index, embedding=vector,
                    chunking_version="test",
                ))
            session.add(KnowledgeChunk(
                document_id=document.id, chunk_index=3, chunk_type="section",
                content="keyword-only RAG 关键词匹配", page_start=4, page_end=4,
                embedding=[0.0, 0.0, 1.0] + [0.0] * 1021, chunking_version="test",
            ))
    deadline = monotonic() + 30
    status, hits = search_knowledge(database, settings, owner, "related", KnowledgeScope(topic="后端开发"), deadline)
    assert status == "matched" and len(hits) == 1 and hits[0].filename == "owned.pdf"
    assert hits[0].parent_excerpt == "Full section" and hits[0].parent_page_end == 3
    assert search_knowledge(database, settings, owner, "related", KnowledgeScope(topic="前端开发"), deadline) == ("empty_scope", [])
    assert search_knowledge(database, settings, owner, "unrelated", KnowledgeScope(), deadline) == ("no_match", [])

    def rerank_keyword(settings, query, passages, **kwargs):
        assert query == "keyword-only"
        assert len(passages) == 1 and "keyword-only" in passages[0]
        return [0.95]

    monkeypatch.setattr("app.services.knowledge_search.score_passages", rerank_keyword)
    status, hits = search_knowledge(database, settings, owner, "keyword-only", KnowledgeScope(), deadline)
    assert status == "matched" and len(hits) == 1 and hits[0].page_start == 4
    assert search_knowledge(database, settings, owner, "keyword-only", KnowledgeScope(), deadline,
                            probe=True) == ("no_match", [])


def test_classified_knowledge_uses_local_evidence(page_backend, persistent_app, monkeypatch):
    owner = account(page_backend)
    document_id = add_document(persistent_app, owner["user"]["id"])
    attempted, online = [], []

    def local(database, settings, owner_id, query, scope, deadline, *, probe=False):
        attempted.append((query, scope.topic, probe))
        if "滑动窗口" in query and scope.topic in (None, "RAG"):
            return "matched", [sample_source(document_id)]
        return "no_match", []

    def ordinary(body):
        online.append(body)
        return {"content": "普通求职回复"}

    monkeypatch.setattr("app.agents.interview_coach_agent.search_knowledge", local)
    provider(persistent_app, ordinary)
    question = "滑动窗口记忆怎么只保留最近一轮对话？"
    classify_knowledge(persistent_app, question)
    endpoint = "/api/agent/chat"

    def ask(message, **extra):
        result = page_backend.post(endpoint, json={"message": message, **extra})
        assert result.status_code == 200, result.text
        return result.json()

    first = ask(question, knowledge_topic="RAG")
    assert first["knowledge_sources"] and attempted[-1] == (question, "RAG", True)
    assert not online

    follow_up = ask("继续展开", session_id=first["session_id"])
    assert follow_up["knowledge_sources"]
    assert question in attempted[-1][0] and attempted[-1][1:] == ("RAG", False)
    assert not online

    count = len(attempted)
    for message in ("查一下上海 Python 后端全职岗位的薪资", "帮我修改简历", "制定 AI 算法学习计划"):
        response = ask(message, knowledge_topic="RAG")
        assert response["answer"] == "普通求职回复" and not response["knowledge_sources"]
    assert len(attempted) == count

    fallback = ask("巴黎铁塔是谁设计的？", session_id=first["session_id"])
    assert len(attempted) == count and fallback["answer"] == "普通求职回复"
    assert question not in json.dumps(online[-1]["messages"], ensure_ascii=False)

    explicit = ask("只根据我上传的pdf，解释巴黎铁塔的设计")
    assert attempted[-1][2] is False
    assert not explicit["knowledge_sources"] and "没有找到" in explicit["answer"]
    assert len(online) == 4
