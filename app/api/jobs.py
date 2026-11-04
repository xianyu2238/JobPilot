"""Analyze a confirmed resume against pasted JD text in one request."""

from fastapi import APIRouter, Request

from app.schemas.business import MatchInput, MatchResponse
from app.services.match_service import MatchService
from app.schemas.jobs import BossSearchInput, JobSearchResult

router = APIRouter(prefix="/api/jobs", tags=["analysis"])


@router.post("/match", response_model=MatchResponse)
def match(body: MatchInput, request: Request) -> MatchResponse:
    return MatchService(request.app.state.store, request.app.state.model).analyze(body.resume_id, body.jd_text, body.resume_revision)


@router.post("/boss/search", response_model=JobSearchResult)
async def search_boss(body: BossSearchInput, request: Request):
    return await request.app.state.boss_jobs.search(body)
