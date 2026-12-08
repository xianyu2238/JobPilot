"""Layered intent recognition, real plan dispatch, and visible execution metadata."""

import asyncio
import json
import time

import httpx
import pytest

from app.agents.intent import EXAMPLES, IntentRouter
from app.core.config import Settings
from app.core.llm import ModelClient
from app.schemas.agent import KnowledgeSource
from app.schemas.jobs import JobSearchResult
from test_advice_tools import advice_model
from test_agent import add_resume
from test_boss_jobs import sample_jobs
from test_frontend import authenticated_page
from test_auth_frontend import page_backend
from test_persistence import account, persistent_app


def test_regex_short_circuit_and_structured_three_lane_fusion():
    settings = Settings(_env_file=None, embedding_base_url="http://127.0.0.1:11435/v1")
    called = []
    kinds = {text: index for index, phrases in enumerate(EXAMPLES.values()) for text in phrases}
    answer = "LangChain 的消息裁剪原理是什么"

    class LocalVectors:
        def configured(self):
            return True

        def embed_documents(self, words, *, deadline):
            called.append(("embedding", words))
            vectors = []
            for word in words:
                vector = [0.0] * len(EXAMPLES)
                vector[kinds.get(word, 4)] = 1
                vectors.append(vector)
            return vectors

    def complete(req):
        body = json.loads(req.content)
        question = json.loads(body["messages"][1]["content"])["question"]
        called.append(("llm", question))
        data = {"candidates": [
            {"intent": "knowledge", "phrase": answer},
            {"intent": "job_search", "phrase": "搜索深圳的招聘"},
        ]}
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(data)}}]})

    settings.llm_base_url = "http://model.example"
    settings.llm_api_key = type(settings.llm_api_key)("synthetic")
    settings.llm_model = "synthetic"
    router = IntentRouter(settings, ModelClient(settings, transport=httpx.MockTransport(complete)), LocalVectors())
    exact = asyncio.run(router.recognize("帮我修改简历", time.monotonic() + 10))
    assert [(item.intent, item.signals) for item in exact] == [("resume_advice", ("正则",))]
    assert not called

    found = asyncio.run(router.recognize(answer, time.monotonic() + 10))
    assert [(item.intent, item.signals) for item in found] == [("knowledge", ("Pattern", "Embedding", "LLM"))]
    assert [kind for kind, _ in called].count("embedding") == 2
    assert ("llm", answer) in called


@pytest.mark.parametrize("num_results", [1, 3])
@pytest.mark.parametrize("reverse_mention", [False, True])
def test_search_then_learning_plan_uses_the_requested_card(client, application, num_results, reverse_mention):
    context = add_resume(application, confirmed=False)
    analysis = advice_model(application)
    collected = []

    class Boss:
        async def search(self, query):
            collected.append(query)
            return JobSearchResult(**query.model_dump(), jobs=sample_jobs(num_results))

    application.state.boss_jobs = Boss()
    message = (
        "根据第二个岗位给我一份学习计划，先找上海 Python 后端实习"
        if reverse_mention else "先找上海 Python 后端实习，再根据第二个岗位给我一份学习计划"
    )
    reply = client.post("/api/agent/chat", json={**context, "message": message})
    assert reply.status_code == 200, reply.text
    result = reply.json()
    assert {item["intent"] for item in result["intent_trace"]} == {"job_search", "learning_plan"}
    assert [item["intent"] for item in result["plan"]] == ["job_search", "learning_plan"]
    assert [item["signals"] for item in result["intent_trace"]] == [["正则"], ["正则"]]
    assert len(collected) == 1
    assert collected[0].model_dump() == {"keyword": "Python 后端", "city": "上海", "job_type": "internship"}
    assert result["plan"][1]["depends_on"] == ["1"]
    assert result["plan"][0]["status"] == "completed"
    if num_results == 3:
        assert result["plan"][1]["status"] == "completed"
        assert result["advice_results"][0]["source_url"] == result["job_cards"][1]["source_url"]
        assert len(analysis) == 1 and "测试公司1" in analysis[0]["jd_text"]
    else:
        assert result["plan"][1]["status"] == "needs_input"
        assert not result["advice_results"] and not analysis
        assert "有效序号" in result["answer"]


@pytest.mark.parametrize("has_resume", [True, False])
def test_resume_then_local_knowledge_obeys_the_dependency(client, application, monkeypatch, has_resume):
    details = []
    context = add_resume(application, confirmed=False) if has_resume else {}

    def local(database, settings, user, query, scope, deadline, *, probe=False):
        details.append(query)
        return "matched", [KnowledgeSource(
            document_id="doc1", chunk_id="chunk1", filename="面试题.pdf",
            section_path=["Python 接口"], page_start=2, page_end=3, excerpt="面试题原文",
        )]

    monkeypatch.setattr("app.agents.interview_coach_agent.search_knowledge", local)
    reply = client.post("/api/agent/chat", json={
        **context, "message": "分析我的简历，然后用我的题库补充适合的面试资料",
    })
    assert reply.status_code == 200, reply.text
    result = reply.json()
    assert [item["intent"] for item in result["plan"]] == ["resume_read", "knowledge"]
    assert result["plan"][1]["depends_on"] == ["1"]
    if has_resume:
        assert [item["status"] for item in result["plan"]] == ["completed", "completed"]
        assert result["knowledge_sources"][0]["page_start"] == 2 and details
        assert "Python" in details[0] or "接口" in details[0]
    else:
        assert [item["status"] for item in result["plan"]] == ["needs_input", "skipped"]
        assert not details and not result["knowledge_sources"]


def test_chat_shows_planning_and_actual_tool_steps(monkeypatch):
    import frontend.agent_chat as frontend_chat

    def request(*_args, **_kwargs):
        return {
            "session_id": "trace", "answer": "已执行计划。",
            "intent_trace": [{"intent": "job_search", "label": "岗位搜索", "signals": ["正则"]}],
            "plan": [{"id": "1", "title": "岗位搜索", "status": "completed", "depends_on": [], "summary": "取得岗位。"}],
            "tool_steps": [{"tool": "search_boss_jobs", "status": "success", "summary": "取得岗位。", "duration_ms": 1}],
        }

    monkeypatch.setattr(frontend_chat, "request", request)
    page = authenticated_page()
    page.button(key="nav_agent").click().run()
    page.chat_input[0].set_value("找上海后端实习").run()
    assert not page.exception
    assert any(item.label == "工具执行记录" for item in page.expander)
    assert any(item.value == "**任务计划**" for item in page.markdown)
    assert any("岗位搜索 · 正则" in item.value for item in page.text)
    assert any("search_boss_jobs" in item.value for item in page.text)


def test_planned_status_is_saved_with_the_conversation(page_backend, persistent_app):
    account(page_backend)

    class Boss:
        async def search(self, query):
            return JobSearchResult(**query.model_dump(), jobs=sample_jobs(1))

    persistent_app.state.boss_jobs = Boss()
    response = page_backend.post("/api/agent/chat", json={
        "message": "先找上海 Python 后端实习，再根据第二个岗位给我一份学习计划",
    })
    assert response.status_code == 200, response.text
    result = response.json()
    conversation = page_backend.get(f"/api/history/sessions/{result['session_id']}").json()
    persisted = conversation["messages"][-1]
    assert persisted["intent_trace"] == result["intent_trace"]
    assert persisted["plan"] == result["plan"]
    assert [step["status"] for step in persisted["plan"]] == ["completed", "needs_input"]
