"""The specialist protocol is typed and independent of model-visible messages."""

import json

import pytest
from pydantic import ValidationError

from app.agents.results import failure_result, job_search_result, public_tool_step, result_from_message, success_result, tool_message
from app.schemas.advice import AdviceResult
from app.schemas.agent_result import AgentResult, KnowledgeSearchResult
from app.schemas.jobs import JobSearchResult


@pytest.mark.parametrize("action,code,status,waiting", [
    ("read_resume", "RESUME_REQUIRED", "needs_input", "resume"),
    ("create_learning_plan", "ADVICE_TARGET_REQUIRED", "needs_input", "target"),
    ("search_boss_jobs", "BOSS_CONNECT_REQUIRED", "needs_input", "boss_connection"),
    ("search_boss_jobs", "BOSS_FETCH_FAILED", "failed", None),
])
def test_failure_and_clarification_are_unambiguous(action, code, status, waiting):
    result = failure_result(action, code, "请稍后继续。", http_status=409)
    message = tool_message(result, "test-call")
    restored = result_from_message(message)
    assert restored.status == status and restored.code == code
    assert restored.data is None
    assert (restored.clarification.waiting_for if restored.clarification else None) == waiting
    assert (restored.error is not None) == (status == "failed")
    assert message.status == "error" and message.tool_call_id == "test-call"
    assert public_tool_step(restored)["status"] == "error"


def test_success_uses_typed_artifact_and_empty_search_is_success():
    data = JobSearchResult(keyword="Python", city="上海", job_type="internship")
    message = tool_message(job_search_result(data), "search-call")
    result = result_from_message(message)
    assert isinstance(result.data, JobSearchResult)
    assert result.status == "success" and result.data.jobs == []
    assert json.loads(message.content)["data"]["jobs"] == []
    assert message.artifact["error"] is None
    spoofed_content = message.model_copy(update={"content": '{"status":"failed","data":null}'})
    assert result_from_message(spoofed_content).status == "success"
    for invalid in (message.model_copy(update={"artifact": None}), message.model_copy(update={"status": "error"}),
                    message.model_copy(update={"artifact": {**message.artifact, "agent": "career_agent"}})):
        assert result_from_message(invalid).code == "TOOL_INVALID"


def test_result_validation_rejects_inconsistent_status_and_wrong_payload():
    result_type = AgentResult[JobSearchResult]
    with pytest.raises(ValidationError):
        result_type(agent="job_search_agent", action="search_boss_jobs", status="success", message="缺少数据")
    with pytest.raises(ValidationError):
        result_type(agent="job_search_agent", action="search_boss_jobs", status="failed", message="缺少错误")
    with pytest.raises(ValidationError):
        result_type(agent="job_search_agent", action="search_boss_jobs", status="needs_input", message="缺少澄清")
    advice = AdviceResult(kind="learning", resume_id="resume_1", resume_revision=1,
                          target="Python", basis="role", overview="学习建议")
    wrong_advice = tool_message(success_result("suggest_resume_changes", advice, "建议"), "advice-call")
    assert result_from_message(wrong_advice).code == "TOOL_INVALID"
    knowledge = success_result("search_knowledge_base", KnowledgeSearchResult(retrieval_status="no_match", answer="查无结果。"), "未找到资料")
    assert result_from_message(tool_message(knowledge, "knowledge-call")).data.sources == []
