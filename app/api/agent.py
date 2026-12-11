"""Natural-language assistant and temporary session cleanup."""

import time

from fastapi import APIRouter, Request, Response
from langchain_core.messages import AIMessage
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from app.agents.graph import chat
from app.agents.job_search_agent import JobSearchAgent
from app.schemas.agent import AgentInput, AgentResponse
from app.api.context import boss_jobs, store, sessions
from app.core.errors import AppError
from app.core.telemetry import finish_agent, record_receipt, trace_fields, trace_reference
from app.schemas.jobs import BossSearchInput

router = APIRouter(prefix="/api/agent", tags=["agent"])


class TraceReceipt(BaseModel):
    token: str = Field(min_length=1, max_length=160)


@router.post("/trace-receipt", status_code=204)
def trace_receipt(body: TraceReceipt, request: Request):
    app = request.app.state
    user = getattr(request.state, "user", None)
    if not record_receipt(app.trace_tracer, app.settings, user.id if user else None, body.token):
        raise AppError(400, "TRACE_RECEIPT_INVALID", "无法确认这一条 Trace 的接收状态。")
    return Response(status_code=204)


@router.post("/chat", response_model=AgentResponse)
async def agent_chat(body: AgentInput, request: Request):
    app = request.app.state
    repository = store(request)
    if body.resume_id and hasattr(repository, "current"):
        # Reject foreign IDs before exposing any context to the model.
        repository.get(body.resume_id, "resume")
    user = getattr(request.state, "user", None)
    return await chat(
        body, app.settings, app.agent_model, repository, sessions(request), boss_jobs(request), app.model,
        database=app.database, user_id=user.id if user else None, intent_router=app.intent_router,
    )


@router.post("/sessions/{session_id}/boss/resume", response_model=AgentResponse)
async def resume_boss(session_id: str, body: BossSearchInput, request: Request):
    repository = sessions(request)
    _, history, _ = await run_in_threadpool(repository.begin, session_id, None)
    committed = None
    try:
        recent = (await run_in_threadpool(repository.latest_assistant, session_id)
                  if hasattr(repository, "latest_assistant") else history[-1] if history else None)
        metadata = recent.additional_kwargs if isinstance(recent, AIMessage) else {}
        trace_fields(previous_trace_id=metadata.get("trace_id"))
        query = body.model_dump()
        clarification = metadata.get("pending_clarification")
        if metadata.get("boss_continuation") == query:
            finish_agent(metadata["tool_steps"], job_count=len(metadata["job_cards"]))
            return AgentResponse(session_id=session_id, answer=recent.content, tool_steps=metadata["tool_steps"],
                                 job_cards=metadata["job_cards"], pending_clarification=clarification,
                                 **trace_reference())
        if not any(step.get("boss_query") == query for step in metadata.get("tool_steps", [])):
            raise AppError(409, "BOSS_QUERY_CHANGED", "该岗位查询已结束或对话有更新，请重新发起查询。")
        started = time.monotonic()
        result = await JobSearchAgent.search(boss_jobs(request), body)
        cards = [job.model_dump(mode="json") for job in result.jobs]
        owner_store = store(request)
        if cards and hasattr(owner_store, "save_cards"):
            owner_store.save_cards(cards)
        answer = f"已取得 {len(cards)} 条符合条件的 BOSS 岗位。" if cards else "这次没有找到符合原条件的 BOSS 岗位。"
        steps = [{
            "tool": "search_boss_jobs", "status": "success",
            "summary": " ".join(result.warnings) or answer,
            "duration_ms": round((time.monotonic() - started) * 1000),
        }]
        reference = trace_reference()
        recovered = {**metadata, "tool_steps": steps, "job_cards": cards, "boss_continuation": query,
                     "resume_backed": False, "context_reset": False, **reference}
        committed = history + [AIMessage(content=answer, additional_kwargs=recovered)]
        finish_agent(steps, job_count=len(cards), needs_input=bool(clarification))
        return AgentResponse(session_id=session_id, answer=answer, tool_steps=steps, job_cards=result.jobs,
                             pending_clarification=clarification, **reference)
    finally:
        await run_in_threadpool(repository.finish, session_id, None, committed, new_messages=1)


@router.delete("/sessions/{session_id}", status_code=204)
def delete_session(session_id: str, request: Request):
    sessions(request).delete(session_id)
    return Response(status_code=204)
