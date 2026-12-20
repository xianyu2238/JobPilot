"""The single adapter between typed agent results and LangGraph ToolMessages."""

import time

from langchain_core.messages import ToolMessage
from pydantic import ValidationError

from app.core.errors import AppError
from app.schemas.advice import AdviceResult
from app.schemas.agent_result import AgentResult, KnowledgeSearchResult, ResumeReadResult, ResultClarification, ResultIssue
from app.schemas.jobs import BOSS_CONTINUABLE_ERRORS, JobSearchResult


INVALID_TOOL = "工具名称或参数无效，请使用已提供的工具及约定参数。"
RESULT_CONTRACTS = {
    "read_resume": ("career_agent", AgentResult[ResumeReadResult]),
    "suggest_resume_changes": ("career_agent", AgentResult[AdviceResult]),
    "create_learning_plan": ("career_agent", AgentResult[AdviceResult]),
    "search_boss_jobs": ("job_search_agent", AgentResult[JobSearchResult]),
    "search_knowledge_base": ("interview_coach_agent", AgentResult[KnowledgeSearchResult]),
}


def elapsed_ms(started):
    return max(0, round((time.monotonic() - started) * 1000)) if started is not None else 0


def waiting_for(action, code):
    if action == "search_boss_jobs" and code in BOSS_CONTINUABLE_ERRORS:
        return "boss_connection"
    return {
        "PLAN_JOB_REFERENCE_MISSING": "job_index",
        "RESUME_REQUIRED": "resume",
        "RESUME_NOT_STRUCTURED": "resume",
        "ADVICE_TARGET_REQUIRED": "target",
        "ADVICE_JD_REQUIRED": "target",
        "ADVICE_JOB_NOT_FOUND": "previous_job",
    }.get(code, "")


def success_result(action, data, message, *, warnings=(), started=None):
    agent, contract = RESULT_CONTRACTS[action]
    return contract(agent=agent, action=action, status="success", data=data, message=message,
                    warnings=list(warnings), duration_ms=elapsed_ms(started))


def job_search_result(data, *, started=None):
    message = f"取得 {len(data.jobs)} 条岗位" + (" · 缓存结果" if data.cached else "")
    if data.warnings:
        message += "；" + "；".join(data.warnings)
    return success_result("search_boss_jobs", data, message, warnings=data.warnings, started=started)


def failure_result(action, code, message, *, started=None, http_status=None):
    agent, contract = RESULT_CONTRACTS.get(action, ("main_agent", AgentResult[None]))
    waiting = waiting_for(action, code)
    issue = ResultIssue(code=code, message=message, http_status=http_status)
    return contract(
        agent=agent, action=action, status="needs_input" if waiting else "failed", message=message,
        error=None if waiting else issue,
        clarification=ResultClarification(**issue.model_dump(), waiting_for=waiting) if waiting else None,
        duration_ms=elapsed_ms(started),
    )


def tool_response(result):
    return result.model_dump_json(exclude_none=True), result.model_dump(mode="json")


def tool_message(result, call_id, original=None):
    content, artifact = tool_response(result)
    fields = {"content": content, "artifact": artifact, "name": result.action, "tool_call_id": call_id,
              "status": "success" if result.status == "success" else "error"}
    return original.model_copy(update=fields) if original is not None else ToolMessage(**fields)


def result_from_message(message, action=None):
    action = action or message.name or "unknown"
    agent, contract = RESULT_CONTRACTS.get(action, ("main_agent", AgentResult[None]))
    try:
        result = contract.model_validate(message.artifact)
        if result.agent != agent or result.action != action or message.name != action:
            raise ValueError("Result identity does not match the tool call.")
        if message.status == "error" and result.status == "success":
            raise ValueError("Tool transport failed.")
        if action in {"suggest_resume_changes", "create_learning_plan"} and result.status == "success":
            expected = "resume" if action == "suggest_resume_changes" else "learning"
            if result.data.kind != expected:
                raise ValueError("Advice result kind does not match the tool call.")
        return result
    except (ValidationError, ValueError, TypeError):
        return failure_result(action, "TOOL_INVALID", INVALID_TOOL)


def public_tool_step(result, *, summary=None):
    return {"tool": result.action, "status": "success" if result.status == "success" else "error",
            "summary": result.message if summary is None else summary, "code": result.code,
            "duration_ms": result.duration_ms}


def require_result_data(result):
    if result.status == "success":
        return result.data
    issue = result.error or result.clarification
    raise AppError(issue.http_status or 422, issue.code, issue.message)
