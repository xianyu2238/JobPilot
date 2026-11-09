"""Analyze a confirmed resume against pasted JD text in one request."""

from fastapi import APIRouter, Request

from app.schemas.business import MatchInput, MatchResponse
from app.services.match_service import MatchService
from app.schemas.jobs import BossSearchInput, JobSearchResult
from app.api.context import store

router = APIRouter(prefix="/api/jobs", tags=["analysis"])


@router.post("/match", response_model=MatchResponse)
def match(body: MatchInput, request: Request) -> MatchResponse:
    return MatchService(store(request), request.app.state.model).analyze(body.resume_id, body.jd_text, body.resume_revision)


@router.post("/boss/search", response_model=JobSearchResult)
async def search_boss(body: BossSearchInput, request: Request):
    result = await request.app.state.boss_jobs.search(body)
    repository = store(request)
    if hasattr(repository, "save_cards"):
        repository.save_cards([item.model_dump(mode="json") for item in result.jobs])
    return result
