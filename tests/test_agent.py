"""Agent integration: actual graph and tools, provider replaced at HTTP boundary."""

import asyncio
import json

import httpx
import pytest
from langchain_core.messages import AIMessage

from app.core.agent_model import AgentModel
from app.repositories.agent_memory import AgentMemory
from app.repositories.memory import ResumeRecord
from app.schemas.business import ParsedResume, ResumeResponse
from conftest import RESUME


@pytest.mark.parametrize("message", ["上海 实习", "上海，实习", "上海市，暑期实习", "实习", "全职", "上海", "我想在杭州找实习"])
def test_short_search_filter_replies_do_not_force_resume_refresh(message):
    from app.agents.graph import needs_resume_refresh
    history = [AIMessage(content="目标城市？全职还是实习？", additional_kwargs={"resume_backed": True})]
    assert not needs_resume_refresh(message, history)


@pytest.mark.parametrize("message", ["我的实习经历", "总结实习经历", "上海实习经历怎么写", "根据我的简历找上海实习", "展开说说"])
def test_personal_experience_followups_still_refresh_resume(message):
    from app.agents.graph import needs_resume_refresh
    history = [AIMessage(content="你的项目使用 Python。", additional_kwargs={"resume_backed": True})]
    assert needs_resume_refresh(message, history)


def add_resume(application, confirmed=True, parse_status="structured"):
    parsed = ParsedResume.model_validate(RESUME)
    parsed.personal_info.email = "private@example.com"
    parsed.personal_info.phone = "13800138000"
    response = ResumeResponse(resume_id="", filename="synthetic.pdf", parsed_data=parsed,
                              pages=[], warnings=[], confirmed=confirmed, parse_status=parse_status)
    resume_id = application.state.store.add("resume", ResumeRecord(response, []))
    return {"resume_id": resume_id, "resume_revision": 1}


def tool_call(name="read_resume", arguments=None, count=1):
    return {"role": "assistant", "content": None, "tool_calls": [
        {"id": f"call_{index}", "type": "function", "function": {
            "name": name, "arguments": json.dumps(arguments if arguments is not None else {"section": "projects"}),
        }} for index in range(count)
    ]}


def provider(application, handler):
    calls = []

    def complete(request):
        body = json.loads(request.content)
        calls.append(body)
        assert "response_format" not in body
        return httpx.Response(200, json={"choices": [{"message": handler(body)}]})

    application.state.agent_model = AgentModel(application.state.settings, transport=httpx.MockTransport(complete))
    return calls


def test_read_resume_graph_roundtrip_followup_and_privacy(client, application):
    context = add_resume(application)

    def respond(body):
        if body["messages"][-1]["role"] == "tool":
            result = json.loads(body["messages"][-1]["content"])
            assert result["data"]["projects"][0]["title"] == "API"
            return {"content": "你的项目使用 Python 和 FastAPI 构建 API。"}
        return tool_call()

    calls = provider(application, respond)
    first = client.post("/api/agent/chat", json={"message": "总结我的项目", **context})
    assert first.status_code == 200, first.text
    result = first.json()
    assert "FastAPI" in result["answer"]
    assert result["tool_steps"][0]["status"] == "success"
    assert result["tool_steps"][0]["tool"] == "read_resume"
    assert len(calls) == 2
    assert all("private@example.com" not in json.dumps(call) and "13800138000" not in json.dumps(call) for call in calls)
    second = client.post("/api/agent/chat", json={"message": "展开说说", "session_id": result["session_id"], **context})
    assert second.status_code == 200
    assert second.json()["session_id"] == result["session_id"]
    assert len(calls[2]["messages"]) == 4  # system, prior user/assistant, current user
    assert calls[2]["tool_choice"] == "required"
    assert not any(message["role"] == "tool" for message in calls[2]["messages"])


def test_followup_refusing_required_read_returns_error_instead_of_fabrication(client, application):
    context = add_resume(application)
    def complete(body):
        if body["tool_choice"] == "required":
            return {"content": "未经读取就编造技能"}
        return {"content": "项目使用 Python。"} if body["messages"][-1]["role"] == "tool" else tool_call()
    provider(application, complete)
    first = client.post("/api/agent/chat", json={"message": "总结项目", **context}).json()
    response = client.post("/api/agent/chat", json={"message": "再看看技能", "session_id": first["session_id"], **context})
    assert response.status_code == 502
    assert response.json()["code"] == "LLM_TOOL_CALL_REQUIRED"
    assert "未经读取就编造技能" not in response.text


def test_greeting_without_resume_does_not_call_tool(client, application):
    calls = provider(application, lambda body: {"content": "你好，我可以帮你梳理简历。"})
    response = client.post("/api/agent/chat", json={"message": "你好"})
    assert response.status_code == 200
    assert response.json()["tool_steps"] == []
    assert len(calls) == 1


@pytest.mark.parametrize("state,code", [
    ("missing", "RESUME_REQUIRED"), ("unstructured", "RESUME_NOT_STRUCTURED"),
    ("expired", "RESUME_NOT_FOUND"), ("stale", "RESUME_VERSION_CONFLICT"),
])
def test_resume_errors_return_explicit_answer(client, application, state, code):
    context = {} if state == "missing" else add_resume(application, confirmed=False, parse_status="text_ready" if state == "unstructured" else "structured")
    if state == "expired":
        application.state.store.delete(context["resume_id"], "resume")
    if state == "stale":
        context["resume_revision"] = 99
    calls = provider(application, lambda body: tool_call())
    response = client.post("/api/agent/chat", json={"message": "读取我的项目", **context})
    assert response.status_code == 200, response.text
    assert response.json()["tool_steps"][0]["code"] == code
    assert response.json()["answer"]
    assert len(calls) == 1  # failures never become a fabricated model summary


@pytest.mark.parametrize("name,args", [("delete_resume", {}), ("read_resume", {"section": "secret"}),
                                        ("read_resume", {"resume_id": "other_resume"})])
def test_unknown_tools_and_invalid_arguments_fail_safely(client, application, name, args):
    context = add_resume(application)
    provider(application, lambda body: tool_call(name, args))
    response = client.post("/api/agent/chat", json={"message": "读取简历", **context})
    assert response.status_code == 200, response.text
    assert response.json()["tool_steps"][0]["status"] == "error"
    assert application.state.store.get(context["resume_id"], "resume")


@pytest.mark.parametrize("batch", [1, 5])
def test_tool_call_budget_counts_calls_including_batches(client, application, batch):
    context = add_resume(application)
    application.state.settings.agent_max_tool_calls = 2
    calls = provider(application, lambda body: tool_call(count=batch))
    response = client.post("/api/agent/chat", json={"message": "读取简历", **context})
    assert response.status_code == 200, response.text
    assert "上限" in response.json()["answer"]
    assert len(response.json()["tool_steps"]) == (2 if batch == 1 else 0)
    assert len(calls) <= 3


def test_context_change_discards_old_history(client, application):
    context = add_resume(application)
    calls = provider(application, lambda body: {"content": "可以继续。"})
    first = client.post("/api/agent/chat", json={"message": "你好", **context}).json()
    response = client.post("/api/agent/chat", json={"message": "继续", "session_id": first["session_id"],
                                                   "jd_text": "New target job", **context})
    assert response.status_code == 200
    assert response.json()["context_reset"]
    assert len(calls[-1]["messages"]) == 2


def test_changed_resume_during_generation_is_not_returned(client, application):
    context = add_resume(application)

    def respond(body):
        if body["messages"][-1]["role"] == "tool":
            record = application.state.store.get(context["resume_id"], "resume")
            application.state.store.replace(context["resume_id"], record.response, context["resume_revision"])
            return {"content": "旧版本结论"}
        return tool_call()

    provider(application, respond)
    response = client.post("/api/agent/chat", json={"message": "总结项目", **context})
    assert response.status_code == 409
    assert response.json()["code"] == "RESUME_VERSION_CONFLICT"
    assert "旧版本结论" not in response.text


@pytest.mark.parametrize("kind,expected", [("invalid", "LLM_OUTPUT_INVALID"), ("http", "LLM_UPSTREAM_ERROR"),
                                           ("timeout", "AGENT_TIMEOUT"), ("empty", "LLM_OUTPUT_INVALID")])
def test_provider_errors_and_failed_sessions_do_not_leak_capacity(client, application, kind, expected):
    application.state.agent_sessions = AgentMemory(1, 3600)

    def fail(request):
        if kind == "http":
            return httpx.Response(400, text="private upstream body")
        if kind == "timeout":
            raise httpx.ReadTimeout("private upstream body")
        message = {"content": ""} if kind == "empty" else tool_call(arguments={})
        if kind == "invalid":
            message["tool_calls"][0]["function"]["arguments"] = "broken json"
        return httpx.Response(200, json={"choices": [{"message": message}]})

    application.state.agent_model = AgentModel(application.state.settings, transport=httpx.MockTransport(fail))
    for _ in range(2):
        response = client.post("/api/agent/chat", json={"message": "你好"})
        assert response.json()["code"] == expected
        assert "private upstream body" not in response.text


def test_total_timeout_cancels_execution_and_releases_session(client, application):
    class SlowModel:
        async def chat(self, *args):
            await asyncio.sleep(5)

    application.state.agent_model = SlowModel()
    application.state.settings.agent_timeout_seconds = 1
    response = client.post("/api/agent/chat", json={"message": "你好"})
    assert response.status_code == 504
    assert response.json()["code"] == "AGENT_TIMEOUT"
    assert not application.state.agent_sessions._items


def test_session_cleanup_and_input_validation(client, application):
    provider(application, lambda body: {"content": "你好"})
    first = client.post("/api/agent/chat", json={"message": "你好"}).json()
    assert client.delete("/api/agent/sessions/" + first["session_id"]).status_code == 204
    stale = client.post("/api/agent/chat", json={"message": "继续", "session_id": first["session_id"]})
    assert stale.status_code == 404
    assert stale.json()["code"] == "AGENT_SESSION_NOT_FOUND"
    assert client.post("/api/agent/chat", json={"message": "   "}).status_code == 422
    assert client.post("/api/agent/chat", json={"message": "x" * 4001}).status_code == 422
