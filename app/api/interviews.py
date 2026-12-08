"""Authenticated preparation, interview actions, report delivery, and learning plans."""

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, Response

from app.api.context import store
from app.core.errors import AppError
from app.schemas.interview import InterviewAction, InterviewLearningPlan, InterviewListItem, InterviewSetup, InterviewView

router = APIRouter(prefix="/api/interviews", tags=["interviews"])


def resources(request):
    user = getattr(request.state, "user", None)
    if user is None:
        raise AppError(401, "AUTH_REQUIRED", "请先登录 JobPilot。")
    app = request.app.state
    return app.interviews, user.id, app.model


@router.post("", response_model=InterviewView, status_code=201)
def prepare(body: InterviewSetup, request: Request):
    service, user, model = resources(request)
    return service.prepare(body, user, store(request), model)


@router.get("", response_model=list[InterviewListItem])
def list_interviews(request: Request, offset: int = 0, limit: int = 20):
    service, user, _ = resources(request)
    return [service.list_item(row) for row in service.repository(user).list(max(0, offset), min(100, max(1, limit)))]


@router.get("/{interview_id}", response_model=InterviewView)
def current(interview_id: str, request: Request):
    service, user, model = resources(request)
    return service.visit(interview_id, user, model)


@router.post("/{interview_id}/actions", response_model=InterviewView)
def action(interview_id: str, body: InterviewAction, request: Request):
    service, user, model = resources(request)
    return service.visit(interview_id, user, model, action=body)


@router.get("/{interview_id}/report.pdf", response_class=FileResponse)
def download(interview_id: str, request: Request) -> Response:
    service, user, _ = resources(request)
    return FileResponse(service.download(interview_id, user), media_type="application/pdf", filename="JobPilot-Interview.pdf")


@router.post("/{interview_id}/learning-plan", response_model=InterviewLearningPlan)
def learning_plan(interview_id: str, request: Request):
    service, user, model = resources(request)
    return service.learning_plan(interview_id, user, model)
