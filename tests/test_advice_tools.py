"""Actual graph and advice validation with synthetic model/provider responses."""

import json

import httpx
import pytest

from app.core.llm import ModelClient
from app.services.boss_service import BossJobService
from conftest import JD, fake_completion
from test_agent import add_resume, provider, tool_call
from test_boss_jobs import sample_jobs


def advice_model(application, mutate=None):
    calls = []
    def complete(request):
        body = json.loads(request.content)
        if '"title": "MatchDraft"' not in body["messages"][0]["content"]:
            return fake_completion(request)
        data = json.loads(body["messages"][1]["content"])
        calls.append(data)
        quote = "Python" if "Python" in data["jd_text"] else data["jd_text"][:20]
        result = {
            "overview": "基于已保存的个人信息，建议突出已有实践并安排针对性练习。",
            "resume_suggestions": [{"priority": "高", "target": "项目经历", "reason": "说明已有实践。",
                "action": "补充实际承担的接口职责，不编造指标。", "jd_quote": quote,
                "source_ids": [data["sources"][0]["id"]] if data["sources"] else []}],
            "learning_suggestions": [{"priority": "高", "topic": "Python 实践", "task": "完成一个接口练习并编写测试。",
                "deliverable": "可运行接口和测试记录", "jd_quote": quote}], "warnings": [],
        }
        if mutate:
            mutate(result)
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(result)}}]})
    application.state.model = ModelClient(application.state.settings, transport=httpx.MockTransport(complete))
    return calls


def advice_agent(application, names, args):
    def complete(body):
        if body["messages"][-1]["role"] == "tool":
            return {"content": "建议已生成，请查看下方结果。"}
        messages = [tool_call(name, args)["tool_calls"][0] for name in names]
        for index, message in enumerate(messages):
            message["id"] = f"advice_{index}"
        return {"content": None, "tool_calls": messages}
    return provider(application, complete)


def test_resume_advice_uses_saved_profile_without_confirmation(client, application):
    context = add_resume(application, confirmed=False)
    calls = advice_model(application)
    advice_agent(application, ["suggest_resume_changes"], {"jd_text": JD})
    response = client.post("/api/agent/chat", json={"message": "请按以下JD提出修改建议：" + JD, **context})
    assert response.status_code == 200, response.text
    result = response.json()["advice_results"][0]
    assert result["kind"] == "resume" and result["basis"] == "jd"
    assert result["resume_suggestions"][0]["original_quote"]
    assert not result["learning_suggestions"]
    assert result["resume_revision"] == context["resume_revision"]
    assert len(calls) == 1
    assert application.state.store.get(context["resume_id"], "resume").response.confirmed is False


def test_learning_plan_for_role_is_explicitly_general(client, application):
    context = add_resume(application, confirmed=False)
    calls = advice_model(application)
    advice_agent(application, ["create_learning_plan"], {"target_role": "Python 后端工程师"})
    response = client.post("/api/agent/chat", json={"message": "针对Python后端工程师制定学习计划", **context})
    assert response.status_code == 200, response.text
    result = response.json()["advice_results"][0]
    assert result["kind"] == "learning" and result["basis"] == "role"
    assert result["learning_suggestions"][0]["deliverable"]
    assert not result["resume_suggestions"]
    assert any("通用方向" in warning for warning in result["warnings"])
    assert calls[0]["jd_text"] == "目标岗位方向：Python 后端工程师"


def test_both_advice_tools_share_analysis_in_one_turn(client, application):
    context = add_resume(application, confirmed=False)
    calls = advice_model(application)
    advice_agent(application, ["suggest_resume_changes", "create_learning_plan"], {"jd_text": JD})
    response = client.post("/api/agent/chat", json={"message": "给我修改建议和学习计划：" + JD, **context})
    assert response.status_code == 200, response.text
    assert {item["kind"] for item in response.json()["advice_results"]} == {"resume", "learning"}
    assert len(calls) == 1


def test_advice_uses_server_side_job_card_and_survives_followup(client, application):
    context = add_resume(application, confirmed=False)
    calls = advice_model(application)
    application.state.boss_jobs = BossJobService(application.state.settings, collector=lambda *_: (sample_jobs(3), []))
    def complete(body):
        last = body["messages"][-1]
        if last["role"] == "tool":
            return {"content": "已完成，请查看结果。"}
        if last["content"] == "先搜索上海Python后端全职岗位":
            return tool_call("search_boss_jobs", {"keyword": "Python", "city": "上海", "job_type": "fulltime"})
        if last["content"] == "第二个岗位制定学习计划":
            return tool_call("create_learning_plan", {"job_index": 2})
        assert "可运行接口和测试记录" in body["messages"][0]["content"]
        return {"content": "这项练习的成果是接口与测试记录。"}
    provider(application, complete)
    first = client.post("/api/agent/chat", json={"message": "先搜索上海Python后端全职岗位", **context}).json()
    second = client.post("/api/agent/chat", json={"message": "第二个岗位制定学习计划", "session_id": first["session_id"], **context})
    assert second.status_code == 200, second.text
    result = second.json()["advice_results"][0]
    assert result["basis"] == "job_card"
    assert result["source_url"] == first["job_cards"][1]["source_url"]
    assert "测试公司1" in calls[0]["jd_text"]
    followup = client.post("/api/agent/chat", json={"message": "第二个岗位的计划成果是什么", "session_id": first["session_id"], **context})
    assert followup.status_code == 200, followup.text
    assert len(calls) == 1


def test_search_then_advice_in_same_graph_uses_new_card(client, application):
    context = add_resume(application, confirmed=False)
    calls = advice_model(application, mutate=lambda draft: draft["learning_suggestions"][0].update(jd_quote="编造的岗位要求"))
    application.state.boss_jobs = BossJobService(application.state.settings, collector=lambda *_: (sample_jobs(3), []))
    def complete(body):
        last = body["messages"][-1]
        if last["role"] != "tool":
            return tool_call("search_boss_jobs", {"keyword": "Python", "city": "上海", "job_type": "fulltime"})
        if last.get("name") == "search_boss_jobs":
            return tool_call("suggest_resume_changes", {"job_index": 2})
        return {"content": "建议已生成。"}
    provider(application, complete)
    response = client.post("/api/agent/chat", json={"message": "查上海Python后端全职岗位，并按第二个给简历建议", **context})
    assert response.status_code == 200, response.text
    assert len(response.json()["job_cards"]) == 3
    result = response.json()["advice_results"][0]
    assert result["basis"] == "job_card"
    assert result["source_url"] == response.json()["job_cards"][1]["source_url"]
    assert result["resume_suggestions"][0]["target"] == "项目经历"
    assert result["resume_suggestions"][0]["jd_quote"] == "Python"
    assert len(calls) == 1


@pytest.mark.parametrize("args,code", [
    ({}, "ADVICE_TARGET_REQUIRED"), ({"job_index": 2}, "ADVICE_JOB_NOT_FOUND"),
    ({"jd_text": "这是模型自己编造的企业JD"}, "ADVICE_JD_NOT_PROVIDED"),
    ({"target_role": "Python", "jd_text": JD}, "ADVICE_TARGET_AMBIGUOUS"),
])
def test_invalid_advice_target_is_not_sent_to_analysis(client, application, args, code):
    context = add_resume(application, confirmed=False)
    calls = advice_model(application)
    advice_agent(application, ["suggest_resume_changes"], args)
    response = client.post("/api/agent/chat", json={"message": "给我修改建议", **context})
    assert response.status_code == 200
    assert not response.json()["advice_results"]
    assert response.json()["tool_steps"][0]["code"] == code
    assert not calls


def test_advice_cannot_invent_jd_citations(client, application):
    context = add_resume(application, confirmed=False)
    calls = advice_model(application, mutate=lambda draft: draft["resume_suggestions"][0].update(jd_quote="编造的岗位要求"))
    advice_agent(application, ["suggest_resume_changes"], {"jd_text": JD})
    response = client.post("/api/agent/chat", json={"message": JD, **context})
    assert response.status_code == 200
    assert response.json()["tool_steps"][0]["status"] == "success"
    suggestion = response.json()["advice_results"][0]["resume_suggestions"][0]
    assert suggestion["jd_quote"] is None
    assert suggestion["original_quote"]
    assert len(calls) == 1


def test_advice_rejects_version_changed_during_analysis(client, application):
    context = add_resume(application, confirmed=False)
    def change(_):
        record = application.state.store.get(context["resume_id"], "resume")
        application.state.store.replace(context["resume_id"], record.response, record.response.revision)
    advice_model(application, mutate=change)
    advice_agent(application, ["create_learning_plan"], {"target_role": "Python 后端"})
    response = client.post("/api/agent/chat", json={"message": "给Python后端学习计划", **context})
    assert response.status_code == 200
    assert not response.json()["advice_results"]
    assert response.json()["tool_steps"][0]["code"] == "RESUME_VERSION_CONFLICT"
