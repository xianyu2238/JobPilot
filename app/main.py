"""Application factory and ASGI entry point."""

import logging
from contextlib import asynccontextmanager
import time
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException
from starlette.concurrency import run_in_threadpool
from sqlalchemy.exc import SQLAlchemyError

from app.api.health import router as health_router
from app.api.agent import router as agent_router
from app.api.jobs import router as jobs_router
from app.api.interviews import router as interviews_router
from app.api.resumes import router as resumes_router
from app.core.config import Settings
from app.core.errors import AppError
from app.core.llm import ModelClient
from app.core.agent_model import AgentModel
from app.core.agent_stream import wants_agent_stream
from app.agents.intent import IntentRouter
from app.repositories.agent_memory import AgentMemory
from app.core.logging import configure_logging
from app.core.telemetry import (
    agent_trace_name, make_receipt, record_error, record_final_result, set_fields,
    trace_http_error, trace_provider, trace_reference, trace_request,
)
from app.repositories.memory import MemoryRepository
from app.services.ocr_service import LocalOCR
from app.services.resume_generation_service import ResumeGenerationService
from app.services.boss_service import BossJobService
from app.services.boss_connection import BossConnections
from app.services.interview.session import Interviews
from app.api.auth import BROWSER_SESSION_PATH, router as auth_router
from app.api.history import router as history_router
from app.api.knowledge import router as knowledge_router
from app.api.memory import router as memory_router
from app.core.database import Database
from app.services.auth_service import AuthService
from app.repositories.sql_resume import ResumeRepository
from app.repositories.sql_history import AgentSessions, HistoryRepository
from app.repositories.redis_memory import RedisMemory


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings if settings is not None else Settings()
    configure_logging(settings.log_level)
    database = Database(settings) if settings.database_url.get_secret_value() else None
    provider = trace_provider(settings)
    tracer = provider.get_tracer("jobpilot.agent") if provider else None
    memory = RedisMemory(settings)

    @asynccontextmanager
    async def lifespan(_):
        try:
            yield
        finally:
            application.state.boss_connections.close()
            await run_in_threadpool(memory.close)
            if provider:
                await run_in_threadpool(provider.shutdown)
            if database:
                database.dispose()

    application = FastAPI(
        title=settings.app_name,
        version="0.1.0",
        description="JobPilot：PDF/PNG/JPG 简历解析与修改学习建议",
        lifespan=lifespan,
    )
    application.state.settings = settings
    application.state.trace_tracer = tracer
    application.state.database = database
    application.state.memory = memory
    application.state.interviews = Interviews(database, settings, memory) if database else None
    application.state.auth = AuthService(database, settings) if database else None
    application.state.store = MemoryRepository(settings.store_capacity, settings.store_ttl_seconds)
    application.state.model = ModelClient(settings)
    application.state.agent_model = AgentModel(settings)
    application.state.intent_router = IntentRouter(application.state.model if settings.environment != "test" else None)
    application.state.agent_sessions = AgentMemory(settings.store_capacity, settings.store_ttl_seconds)
    application.state.boss_jobs = BossJobService(settings)
    application.state.boss_connections = BossConnections(settings)
    application.state.ocr = LocalOCR(settings)
    application.state.resume_generator = ResumeGenerationService(settings, application.state.store)

    def error(request: Request, status: int, code: str, message: str):
        trace_http_error(code)
        return JSONResponse(status_code=status, content={
            "code": code, "message": message, "request_id": getattr(request.state, "request_id", "")
        })

    @application.exception_handler(AppError)
    async def app_error(request: Request, exc: AppError):
        return error(request, exc.status, exc.code, exc.message)

    @application.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        return error(request, 422, "INPUT_INVALID", "参数缺失、类型错误或长度超限，请检查输入。")

    @application.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        return error(request, exc.status_code, "HTTP_ERROR", "请求地址、方法或上传格式不正确。")

    async def handle_request(request: Request, call_next):
        started = time.monotonic()
        try:
            length = request.headers.get("content-length", "0")
            if not length.isdigit():
                response = error(request, 400, "INPUT_INVALID", "请求长度无效。")
            elif int(length) > settings.max_file_mb * 1024 * 1024 + 1024 * 1024:
                response = error(request, 413, "FILE_TOO_LARGE", "请求内容超过上传限制。")
            else:
                if request.url.path.startswith("/api/"):
                    public = request.method == "POST" and request.url.path in {"/api/auth/register", "/api/auth/login"}
                    browser_bridge = request.url.path == BROWSER_SESSION_PATH
                    legacy_test = settings.environment == "test" and database is None
                    if not public and not browser_bridge and not legacy_test:
                        if database is None:
                            raise AppError(503, "DATABASE_NOT_CONFIGURED", "请配置数据库并执行迁移后使用。")
                        user = await run_in_threadpool(application.state.auth.authenticate, request.headers.get("authorization", ""))
                        request.state.user = user
                        request.state.store = ResumeRepository(database, user.id, settings.data_directory)
                        request.state.history = HistoryRepository(database, user.id)
                        request.state.sessions = AgentSessions(database, user.id, settings.agent_timeout_seconds, memory)
                        request.state.generator = ResumeGenerationService(settings, request.state.store)
                        request.state.generator.transport = application.state.resume_generator.transport
                        request.state.generator._lock = application.state.resume_generator._lock
                response = await call_next(request)
        except AppError as exc:
            response = error(request, exc.status, exc.code, exc.message)
        except SQLAlchemyError:
            logging.getLogger("jobpilot").error("database_unavailable request_id=%s", request.state.request_id)
            response = error(request, 503, "DATABASE_UNAVAILABLE", "数据库暂不可用，请检查服务与迁移状态。")
        except Exception as exc:
            record_error("INTERNAL_ERROR", stage="request", exception=exc, unexpected=True)
            logging.getLogger("jobpilot").error("request_failed request_id=%s", request.state.request_id)
            response = error(request, 500, "INTERNAL_ERROR", "服务处理失败，请使用请求编号排查或稍后重试。")
        response.headers["X-Request-ID"] = request.state.request_id
        response.headers["Cache-Control"] = "no-store"
        logging.getLogger("jobpilot").info(
            "request_id=%s method=%s status=%s duration_ms=%.0f",
            request.state.request_id, request.method, response.status_code, (time.monotonic() - started) * 1000,
        )
        return response

    @application.middleware("http")
    async def request_context(request: Request, call_next):
        request.state.request_id = uuid4().hex
        name = agent_trace_name(request.method, request.url.path) if tracer else None
        # Streamed requests own their trace until the terminal event is produced.
        if not name or wants_agent_stream(request):
            return await handle_request(request, call_next)
        with trace_request(tracer, settings, name, request.state.request_id) as root:
            response = await handle_request(request, call_next)
            set_fields(root, http_status=response.status_code)
            if name.startswith("boss.connection.") and response.status_code < 400:
                set_fields(root, outcome="completed")
            record_final_result(response.status_code)
            user = getattr(request.state, "user", None)
            receipt = make_receipt(settings, user.id if user else None, root, name)
            if receipt:
                response.headers["X-Trace-Receipt"] = receipt
            reference = trace_reference()
            response.headers["X-Trace-ID"] = reference["trace_id"]
            if "trace_url" in reference:
                response.headers["X-Trace-URL"] = reference["trace_url"]
            return response

    application.include_router(health_router)
    application.include_router(resumes_router)
    application.include_router(jobs_router)
    application.include_router(agent_router)
    application.include_router(auth_router)
    application.include_router(history_router)
    application.include_router(knowledge_router)
    application.include_router(interviews_router)
    application.include_router(memory_router)
    return application


app = create_app()
