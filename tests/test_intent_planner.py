"""Layered intent recognition, real plan dispatch, and visible execution metadata."""

import asyncio
import json
import time

import httpx
import pytest

from app.agents.intent import IntentRouter
from app.agents.results import success_result
from app.core.config import Settings
from app.core.llm import ModelClient
from app.schemas.agent import KnowledgeSource
from app.schemas.agent_result import KnowledgeSearchResult
from app.schemas.jobs import JobSearchResult
from test_advice_tools import advice_model
from test_agent import add_resume
from test_boss_jobs import sample_jobs
from test_frontend import authenticated_page
from test_persistence import account


def intent_router(reply):
    settings = Settings(
        _env_file=None, llm_base_url="https://model.example/v1", llm_api_key="synthetic", llm_model="synthetic",
        embedding_base_url="http://127.0.0.1:11435/v1",
    )
    requests = []

    def complete(request):
        assert request.url.path == "/v1/chat/completions"
        body = json.loads(request.content)
        requests.append(json.loads(body["messages"][1]["content"]))
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({"candidates": reply})}}]})

    llm = ModelClient(settings, transport=httpx.MockTransport(complete))
    return IntentRouter(llm), requests


def test_rules_short_circuit_and_model_fills_only_unmatched_clauses():
    rule = "帮我修改简历"
    query = "LangChain 的消息裁剪原理是什么"
    router, requests = intent_router([
        {"intent": "knowledge", "phrase": query},
        {"intent": "knowledge", "phrase": query},
        {"intent": "learning_plan", "phrase": rule},
        {"intent": "job_search", "phrase": "搜索深圳的招聘"},
    ])
    exact = asyncio.run(router.recognize(rule, time.monotonic() + 10))
    assert [(item.intent, item.signals) for item in exact] == [("resume_advice", ("正则",))]
    assert not requests

    matches = asyncio.run(router.recognize(f"{rule}；{query}", time.monotonic() + 10))
    assert [(item.intent, item.phrase, item.signals) for item in matches] == [
        ("resume_advice", rule, ("正则",)), ("knowledge", query, ("LLM",)),
    ]
    assert requests == [{"question": f"{rule}；{query}", "unresolved": [query], "last_intent": None}]


def test_overlapping_model_intents_require_clarification(client, application):
    query = "这段经历能怎么处理"
    router, _ = intent_router([
        {"intent": "resume_read", "phrase": query},
        {"intent": "resume_advice", "phrase": "这段经历"},
    ])
    application.state.intent_router = router
    response = client.post("/api/agent/chat", json={"message": query})
    assert response.status_code == 200, response.text
    result = response.json()
    assert [item["signals"] for item in result["intent_trace"]] == [["LLM", "待澄清"]] * 2
    assert "先做哪一项" in result["answer"]
    assert result["plan"] == result["tool_steps"] == []


def test_unknown_model_label_keeps_rule_matches():
    router, requests = intent_router([{"intent": "other", "phrase": "这份材料"}])
    matches = asyncio.run(router.recognize("帮我修改简历；这份材料", time.monotonic() + 10))
    assert [item.intent for item in matches] == ["resume_advice"]
    assert requests


def test_independent_search_and_knowledge_steps_run_concurrently(client, application, monkeypatch):
    search_started = asyncio.Event()
    knowledge_finished = asyncio.Event()

    class Boss:
        async def search(self, query):
            search_started.set()
            await asyncio.wait_for(knowledge_finished.wait(), timeout=3)
            return JobSearchResult(**query.model_dump(), jobs=sample_jobs(1))

    async def retrieve(self, query):
        await asyncio.wait_for(search_started.wait(), timeout=3)
        assert "Redis" in query
        knowledge_finished.set()
        source = KnowledgeSource(
            document_id="doc1", chunk_id="chunk1", filename="面试题.pdf",
            section_path=["Redis"], page_start=1, page_end=1, excerpt="Redis 面试题原文",
        )
        return success_result("search_knowledge_base",
                              KnowledgeSearchResult(retrieval_status="matched", sources=[source], answer="取得面试题。"),
                              "取得面试题。")

    application.state.boss_jobs = Boss()
    monkeypatch.setattr("app.agents.interview_coach_agent.InterviewCoachAgent.retrieve", retrieve)
    reply = client.post("/api/agent/chat", json={
        "message": "找上海后端实习，同时从我的题库查 Redis 面试题",
    })
    assert reply.status_code == 200, reply.text
    result = reply.json()
    assert [(step["intent"], step["depends_on"], step["status"]) for step in result["plan"]] == [
        ("job_search", [], "completed"), ("knowledge", [], "completed"),
    ]
    assert [step["tool"] for step in result["tool_steps"]] == ["search_boss_jobs", "search_knowledge_base"]
    assert len(result["job_cards"]) == 1
    assert result["knowledge_sources"][0]["excerpt"] == "Redis 面试题原文"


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
        assert len(analysis) == 1 and analysis[0]["jd_text"] == result["job_cards"][1]["job_description"]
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


def test_chat_shows_answer_without_internal_execution_details(monkeypatch):
    import frontend.agent_chat as frontend_chat
    monkeypatch.setattr("frontend.history.session_list", lambda base, params: [])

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
    assert any(item.value == "已执行计划。" for item in page.markdown)
    assert not any(item.label == "工具执行记录" for item in page.expander)
    assert not any("search_boss_jobs" in item.value for item in page.text)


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
