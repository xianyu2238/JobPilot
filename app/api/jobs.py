"""Analyze a confirmed resume against pasted JD text in one request."""

from typing import Literal

from fastapi import APIRouter, Request

from app.schemas.business import MatchInput, MatchResponse
from app.agents.job_search_agent import JobSearchAgent
from app.agents.results import require_result_data
from app.schemas.jobs import BossSearchInput, JobSearchResult
from app.api.context import boss_jobs, boss_owner, store
from app.core.telemetry import trace_fields

router = APIRouter(prefix="/api/jobs", tags=["analysis"])


@router.post("/match", response_model=MatchResponse)
def match(body: MatchInput, request: Request) -> MatchResponse:
    return JobSearchAgent.match(store(request), request.app.state.model, body)


@router.post("/boss/search", response_model=JobSearchResult)
async def search_boss(body: BossSearchInput, request: Request):
    result = require_result_data(await JobSearchAgent.search(boss_jobs(request), body))
    repository = store(request)
    if hasattr(repository, "save_cards"):
        repository.save_cards([item.model_dump(mode="json") for item in result.jobs])
    return result


@router.get("/boss/connection")
def boss_status(request: Request):
    return request.app.state.boss_connections.status(boss_owner(request))


@router.post("/boss/connection")
def boss_start(body: BossSearchInput, request: Request):
    result = request.app.state.boss_connections.start(boss_owner(request), body)
    trace_fields(boss_operation_id=result["operation_id"], connection_state=result["state"])
    return result


@router.post("/boss/connection/{operation_id}/{action}")
def boss_update(operation_id: str, action: Literal["confirm", "cancel"], request: Request):
    result = request.app.state.boss_connections.update(boss_owner(request), operation_id, action)
    trace_fields(boss_operation_id=result["operation_id"], connection_state=result["state"])
    return result


@router.delete("/boss/connection")
def boss_disconnect(request: Request):
    return request.app.state.boss_connections.disconnect(boss_owner(request))
