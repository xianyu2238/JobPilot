"""RAG text is delivered during generation and reconciled with verified citations."""

import asyncio
import json
from threading import Event

import httpx

from app.core.llm import ModelClient
from app.schemas.jobs import JobSearchResult
from test_agent import provider
from test_agent_knowledge import classify_knowledge, sample_source
from test_agent_stream import STREAM_HEADERS, completion, events, frame, run_asgi_stream
from test_boss_jobs import sample_jobs
from test_frontend import authenticated_page
from test_persistence import account


QUESTION = "根据我的题库，解释滑动窗口记忆"


def setup_knowledge(application, monkeypatch, sources, respond):
    calls, searches = [], []

    def search(database, settings, owner, query, scope, deadline, *, probe=False):
        searches.append((query, probe))
        return ("matched", sources) if sources else ("no_match", [])

    def handler(request):
        body = json.loads(request.content)
        assert body["stream"] is True
        assert '"title": "KnowledgeAnswerDraft"' in body["messages"][0]["content"]
        calls.append(body)
        return respond(body)

    monkeypatch.setattr("app.agents.interview_coach_agent.search_knowledge", search)
    application.state.model = ModelClient(application.state.settings, httpx.MockTransport(handler))
    return calls, searches


def displayed_text(messages):
    text = ""
    for event, data in messages:
        if event == "delta":
            text += data["text"]
        elif event == "reset":
            text = ""
    return text


def test_rag_delta_reaches_client_before_generation_finishes(application, monkeypatch):
    sources = [sample_source(f"doc{index}") for index in range(1, 4)]
    received = Event()

    class WaitingStream(httpx.SyncByteStream):
        def __iter__(self):
            yield frame({"content": '{"answer":"先保留最近的消息'})
            assert received.wait(3), "knowledge answer was buffered until generation ended"
            # Split both a JSON escape and a citation across upstream chunks.
            yield frame({"content": '\\n上下文\\u4e'})
            yield frame({"content": '2d【3'})
            yield frame({"content": '】，再结合历史【1】。"}'})
            yield frame({}, "stop") + b"data: [DONE]\n\n"

    calls, _ = setup_knowledge(application, monkeypatch, sources, lambda _: httpx.Response(
        200, headers={"content-type": "text/event-stream"}, stream=WaitingStream()))

    async def on_delta(_):
        received.set()

    messages = asyncio.run(run_asgi_stream(application, on_delta, payload={"message": QUESTION}))
    assert len(calls) == 1
    deltas = [data["text"] for event, data in messages if event == "delta"]
    assert deltas[:3] == ["先保留最近的消息", "\n上下文", "中"]
    assert all(not text.endswith("【3") for text in deltas)
    result = messages[-1][1]["result"]
    assert result["answer"] == "先保留最近的消息\n上下文中【2】，再结合历史【1】。"
    assert displayed_text(messages) == result["answer"]
    assert [source["document_id"] for source in result["knowledge_sources"]] == ["doc1", "doc3"]


def test_invalid_citation_retracts_preview_before_retry(client, application, monkeypatch):
    attempt = 0

    def respond(_):
        nonlocal attempt
        attempt += 1
        if attempt == 1:
            return completion({"content": '{"answer":"第一版'}, {"content": '无效引用【4】"}'})
        return completion({"content": '{"answer":"重新整理'}, {"content": '资料【1】。"}'})

    calls, _ = setup_knowledge(application, monkeypatch, [sample_source("doc1")], respond)
    response = client.post("/api/agent/chat", json={"message": QUESTION}, headers=STREAM_HEADERS)
    messages = events(response.text)
    assert len(calls) == 2
    assert any(event == "reset" for event, _ in messages)
    assert "【4】" not in response.text
    assert displayed_text(messages) == messages[-1][1]["result"]["answer"] == "重新整理资料【1】。"


def test_failed_rag_generation_replaces_incomplete_preview(client, application, monkeypatch):
    calls, _ = setup_knowledge(application, monkeypatch, [sample_source("doc1")], lambda _: completion(
        {"content": '{"answer":"没有有效引用的内容"}'}))
    response = client.post("/api/agent/chat", json={"message": QUESTION}, headers=STREAM_HEADERS)
    messages = events(response.text)
    assert len(calls) == 2
    result = messages[-1][1]["result"]
    assert displayed_text(messages) == result["answer"]
    assert "暂未能生成完整回答" in result["answer"]
    assert len(result["knowledge_sources"]) == 1


def test_automatic_rag_probe_streams_on_hit_and_keeps_fallback(persistent_app, monkeypatch):
    from fastapi.testclient import TestClient

    question = "滑动窗口记忆如何实现？"
    classify_knowledge(persistent_app, question)
    sources = [sample_source("doc1")]
    calls, searches = setup_knowledge(persistent_app, monkeypatch, sources, lambda _: completion(
        {"content": '{"answer":"保留最近消息'}, {"content": '【1】。"}'}))
    online = provider(persistent_app, lambda _: {"content": "通用解释"})
    with TestClient(persistent_app) as client:
        account(client)
        response = client.post("/api/agent/chat", json={"message": question}, headers=STREAM_HEADERS)
        messages = events(response.text)
        assert searches[-1] == (question, True)
        assert displayed_text(messages) == "保留最近消息【1】。"
        assert len(calls) == 1 and not online
        sources.clear()
        response = client.post("/api/agent/chat", json={"message": question}, headers=STREAM_HEADERS)
        result = events(response.text)[-1][1]["result"]
        assert result["answer"] == "通用解释"
        assert not result["knowledge_sources"] and len(online) == 1 and len(calls) == 1


def test_rag_answer_streams_with_parallel_job_search(client, application, monkeypatch):
    class Boss:
        async def search(self, query):
            return JobSearchResult(**query.model_dump(), jobs=sample_jobs(1))

    application.state.boss_jobs = Boss()
    setup_knowledge(application, monkeypatch, [sample_source("doc1")], lambda _: completion(
        {"content": '{"answer":"Redis 面试题'}, {"content": '【1】。"}'}))
    response = client.post("/api/agent/chat", headers=STREAM_HEADERS,
                           json={"message": "找上海后端实习，同时从我的题库查 Redis 面试题"})
    messages = events(response.text)
    assert displayed_text(messages) == "Redis 面试题【1】。"
    result = messages[-1][1]["result"]
    assert "Redis 面试题【1】。" in result["answer"]
    assert len(result["job_cards"]) == len(result["knowledge_sources"]) == 1


def test_rag_streamlit_displays_final_answer_and_references(frontend_requests, application, monkeypatch):
    setup_knowledge(application, monkeypatch, [sample_source("doc1")], lambda _: completion(
        {"content": '{"answer":"保留最近消息'}, {"content": '【1】。"}'}))
    page = authenticated_page()
    page.button(key="nav_agent").click().run()
    page.chat_input[0].set_value(QUESTION).run()
    assert not page.exception
    assert page.session_state["agent_messages"][-1]["content"] == "保留最近消息【1】。"
    assert any(item.label == "参考来源（1）" for item in page.expander)
