"""Read, confirm, and remove the signed-in user's long-term memory."""

from typing import Literal

from fastapi import APIRouter, Query, Request, Response

from app.core.errors import AppError
from app.repositories.long_memory import LongMemory
from app.schemas.memory import MemorySource, Preferences

router = APIRouter(prefix="/api/memory", tags=["memory"])


def repository(request):
    user = getattr(request.state, "user", None)
    if user is None:
        raise AppError(401, "AUTH_REQUIRED", "请先登录 JobPilot。")
    return LongMemory(request.app.state.database, request.app.state.settings, user.id)


@router.get("/preferences", response_model=Preferences)
def preferences(request: Request):
    return repository(request).preferences()


@router.put("/preferences", response_model=Preferences)
def save_preferences(body: Preferences, request: Request):
    return repository(request).save(body)


@router.delete("/preferences", status_code=204)
def clear_preferences(request: Request):
    repository(request).save(Preferences())
    return Response(status_code=204)


@router.get("/notes", response_model=list[MemorySource])
def search(request: Request, q: str = Query(min_length=1, max_length=500),
           kind: Literal["task", "interview"] | None = None):
    return repository(request).search(q.strip(), kind=kind) if q.strip() else []


@router.delete("/notes/{note_id}", status_code=204)
def remove_note(note_id: str, request: Request):
    repository(request).remove_note(note_id)
    return Response(status_code=204)
