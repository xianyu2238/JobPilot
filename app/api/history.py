"""Bounded history queries and explicit re-analysis using current personal data."""

from fastapi import APIRouter, Query, Request
from datetime import date

from app.services.match_service import MatchService
from app.api.context import store

router = APIRouter(prefix="/api/history", tags=["history"])


@router.get("/sessions")
def sessions(request: Request, q: str = Query("", max_length=100), offset: int = Query(0, ge=0), limit: int = Query(20, ge=1, le=100), since: date | None = None, until: date | None = None):
    return request.state.history.sessions(q, offset, limit, since, until)


@router.get("/sessions/{session_id}")
def session_detail(session_id: str, request: Request, offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=100)):
    return request.state.history.conversation(session_id, offset, limit)


@router.get("/analyses")
def analyses(request: Request, q: str = Query("", max_length=100), offset: int = Query(0, ge=0), limit: int = Query(20, ge=1, le=100), since: date | None = None, until: date | None = None):
    return request.state.history.analyses(q, offset, limit, since, until)


@router.get("/analyses/{analysis_id}")
def analysis(analysis_id: str, request: Request):
    return request.state.history.analysis(analysis_id)


@router.post("/analyses/{analysis_id}/rerun")
def rerun(analysis_id: str, request: Request):
    old = request.state.history.analysis(analysis_id)
    return MatchService(store(request), request.app.state.model).analyze(old["resume_id"], old["description"],
        general_role=old["basis"] == "role", target_basis=old["basis"], target_label=old["title"], source_url=old["source_url"],
        advice_kind=old["result"].get("advice_kind", "both"))
