"""Natural-language assistant and temporary session cleanup."""

import asyncio
from contextlib import nullcontext
from functools import partial
import logging
import time

import anyio
from fastapi import APIRouter, Request, Response
from fastapi.responses import StreamingResponse
from langchain_core.messages import AIMessage
from pydantic import BaseModel, Field
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from app.agents.graph import PROFILE_TOOLS, chat
from app.agents.job_search_agent import JobSearchAgent
from app.agents.results import public_tool_step, require_result_data
from app.agents.plan_checkpoint import clarification, continue_after_search, pending_search
from app.agents.tools import require_resume
from app.schemas.agent import AgentInput, AgentResponse
from app.api.context import boss_jobs, store, sessions
from app.core.agent_stream import emit, encode_event, progress, stream_events, wants_agent_stream
from app.core.errors import AppError
from app.core.telemetry import (
    finish_agent, make_receipt, record_error, record_final_result, record_receipt, set_fields,
    trace_content, trace_fields, trace_http_error, trace_reference, trace_request,
)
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


@router.post("/chat", response_model=AgentResponse, responses={200: {"content": {"text/event-stream": {}}}})
async def agent_chat(body: AgentInput, request: Request):
    if wants_agent_stream(request):
        return AgentStreamResponse(chat_events(request, partial(run_chat, body, request), "agent.chat"), media_type="text/event-stream",
                                   headers={"X-Accel-Buffering": "no"})
    return await run_chat(body, request)


async def run_chat(body, request):
    app = request.app.state
    trace_content(input_data=body.model_dump(mode="json", exclude_none=True))
    repository = store(request)
    if body.resume_id and hasattr(repository, "current"):
        # Reject foreign IDs before exposing any context to the model.
        repository.get(body.resume_id, "resume")
    user = getattr(request.state, "user", None)
    result = await chat(
        body, app.settings, app.agent_model, repository, sessions(request), boss_jobs(request), app.model,
        database=app.database, user_id=user.id if user else None, intent_router=app.intent_router,
    )
    trace_content(output_data=result.model_dump(mode="json", exclude_none=True))
    return result


class AgentStreamResponse(StreamingResponse):
    async def stream_response(self, send):
        try:
            await super().stream_response(send)
        finally:
            # A disconnect can happen while sending a frame, with the iterator suspended.
            with anyio.CancelScope(shield=True):
                await self.body_iterator.aclose()


async def chat_events(request, run, trace_name):
    queue = asyncio.Queue(maxsize=64)
    app = request.app.state
    request_id = request.state.request_id
    user = getattr(request.state, "user", None)
    cancel_scope = anyio.CancelScope()

    async def produce():
        trace = (trace_request(app.trace_tracer, app.settings, trace_name, request_id)
                 if app.trace_tracer else nullcontext())
        with cancel_scope, stream_events(queue), trace as root:
            status = 200
            try:
                await progress("prepare", "准备对话上下文")
                result = await run()
                event, data = "done", {"result": result.model_dump(mode="json")}
            except asyncio.CancelledError:
                trace_http_error("AGENT_CANCELLED")
                record_final_result(499)
                raise
            except Exception as exc:
                if isinstance(exc, AppError):
                    status, code, message = exc.status, exc.code, exc.message
                elif isinstance(exc, SQLAlchemyError):
                    status, code, message = 503, "DATABASE_UNAVAILABLE", "数据库暂不可用，请检查服务与迁移状态。"
                else:
                    status, code, message = 500, "INTERNAL_ERROR", "服务处理失败，请使用请求编号排查或稍后重试。"
                    record_error(code, stage="request", exception=exc, unexpected=True)
                    logging.getLogger("jobpilot").error("stream_failed request_id=%s", request_id)
                trace_http_error(code)
                event, data = "error", {"code": code, "message": message, "request_id": request_id,
                                        **trace_reference()}
            if root is not None:
                set_fields(root, http_status=200)
                receipt = make_receipt(app.settings, user.id if user else None, root, trace_name)
                if receipt:
                    data["receipt"] = receipt
            record_final_result(status)
            await emit(event, **data)

    worker = asyncio.create_task(produce())
    terminal = False
    try:
        while True:
            try:
                event, data = await asyncio.wait_for(queue.get(), timeout=15)
            except TimeoutError:
                if worker.done():
                    yield encode_event("error", {"code": "INTERNAL_ERROR", "message": "流式回答意外中断，请重试。",
                                                 "request_id": request_id})
                    break
                yield ": heartbeat\n\n"
                continue
            terminal = event in {"done", "error"}
            yield encode_event(event, data)
            if terminal:
                break
    finally:
        if not terminal:
            cancel_scope.cancel()
        with anyio.CancelScope(shield=True):
            await worker


def continuation_response(session_id, answer, metadata):
    response = AgentResponse(
        session_id=session_id, answer=answer, tool_steps=metadata["tool_steps"],
        job_cards=metadata["job_cards"], pending_clarification=metadata.get("pending_clarification"),
        plan=metadata.get("plan", []), intent_trace=metadata.get("intent_trace", []),
        advice_results=metadata.get("advice_results", []), knowledge_sources=metadata.get("knowledge_sources", []),
        **trace_reference(),
    )
    finish_agent(metadata["tool_steps"], job_count=len(response.job_cards),
                 needs_input=bool(response.pending_clarification), plan=metadata.get("plan", []),
                 advice_count=len(response.advice_results), source_count=len(response.knowledge_sources))
    return response


@router.post("/sessions/{session_id}/boss/resume", response_model=AgentResponse,
             responses={200: {"content": {"text/event-stream": {}}}})
async def resume_boss(session_id: str, body: BossSearchInput, request: Request):
    if wants_agent_stream(request):
        run = partial(run_boss_resume, session_id, body, request)
        return AgentStreamResponse(chat_events(request, run, "boss.resume"), media_type="text/event-stream",
                                   headers={"X-Accel-Buffering": "no"})
    return await run_boss_resume(session_id, body, request)


async def run_boss_resume(session_id, body, request):
    repository = sessions(request)
    _, history, _ = await run_in_threadpool(repository.begin, session_id, None)
    committed = None
    try:
        await progress("prepare", "对话上下文已准备", "completed")
        recent = (await run_in_threadpool(repository.latest_assistant, session_id)
                  if hasattr(repository, "latest_assistant") else history[-1] if history else None)
        metadata = recent.additional_kwargs if isinstance(recent, AIMessage) else {}
        trace_fields(previous_trace_id=metadata.get("trace_id"))
        query = body.model_dump()
        if metadata.get("boss_continuation") == query:
            return continuation_response(session_id, recent.content, metadata)
        if not any(step.get("boss_query") == query for step in metadata.get("tool_steps", [])):
            raise AppError(409, "BOSS_QUERY_CHANGED", "该岗位查询已结束或对话有更新，请重新发起查询。")
        app = request.app.state
        owner_store = store(request)
        checkpoint = metadata.get("pending_plan") if metadata.get("plan") else None
        search = pending_search(checkpoint, query)
        if search and checkpoint["resume_id"]:
            resume = await run_in_threadpool(owner_store.get, checkpoint["resume_id"], "resume")
            if resume.response.revision != checkpoint["resume_revision"]:
                raise AppError(409, "RESUME_VERSION_CONFLICT", "简历已更新，请取消计划并用当前简历重新发起。")
        started = time.monotonic()
        deadline = started + app.settings.agent_timeout_seconds
        async with asyncio.timeout(app.settings.agent_timeout_seconds):
            await progress("boss", "继续查询岗位")
            agent_result = await JobSearchAgent.search(boss_jobs(request), body)
            result = require_result_data(agent_result)
            await progress("boss", "岗位查询完成", "completed")
        cards = [job.model_dump(mode="json") for job in result.jobs]
        answer = f"已取得 {len(cards)} 条符合条件的 BOSS 岗位。" if cards else "这次没有找到符合原条件的 BOSS 岗位。"
        steps = [public_tool_step(agent_result, summary=" ".join(result.warnings) or answer)]
        reference = trace_reference()
        recovered = {**metadata, "tool_steps": steps, "job_cards": cards, "boss_continuation": query,
                     "resume_backed": False, "context_reset": False, **reference}
        if search:
            user = getattr(request.state, "user", None)
            async with asyncio.timeout(deadline - time.monotonic()):
                resumed, pending = await continue_after_search(
                    checkpoint, search, cards, steps[0], store=owner_store, model=app.model,
                    settings=app.settings, database=app.database, user_id=user.id if user else None, deadline=deadline,
                    boss_service=boss_jobs(request),
                )
            answer = resumed["answer"]
            recovered.pop("pending_plan", None)
            recovered.pop("pending_clarification", None)
            if pending:
                recovered.update(pending_plan=pending, pending_clarification=clarification(pending))
            recovered.update(plan=resumed["plan"], tool_steps=resumed["tool_steps"], job_search_condition=query)
            if resumed["advice_results"]:
                recovered["advice_results"] = resumed["advice_results"]
                recovered["selected_agent"] = "career_agent"
            recovered["resume_backed"] = any(
                step["tool"] in PROFILE_TOOLS and step["status"] == "success" for step in resumed["tool_steps"]
            )
            if recovered["resume_backed"]:
                await run_in_threadpool(require_resume, owner_store, checkpoint["resume_id"], checkpoint["resume_revision"])
        await progress("save", "校验结果并保存对话")
        response = continuation_response(session_id, answer, recovered)
        if cards and hasattr(owner_store, "save_cards"):
            await run_in_threadpool(owner_store.save_cards, cards)
        committed = history + [AIMessage(content=answer, additional_kwargs=recovered)]
        return response
    except TimeoutError:
        raise AppError(504, "AGENT_TIMEOUT", "恢复计划超时，请稍后重试。") from None
    finally:
        with anyio.CancelScope(shield=True):
            await run_in_threadpool(repository.finish, session_id, None, committed, new_messages=1)


@router.delete("/sessions/{session_id}", status_code=204)
def delete_session(session_id: str, request: Request):
    sessions(request).delete(session_id)
    return Response(status_code=204)
