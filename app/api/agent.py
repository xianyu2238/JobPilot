"""Natural-language assistant and temporary session cleanup."""

from fastapi import APIRouter, Request, Response

from app.agents.graph import chat
from app.schemas.agent import AgentInput, AgentResponse
from app.api.context import store, sessions

router = APIRouter(prefix="/api/agent", tags=["agent"])


@router.post("/chat", response_model=AgentResponse)
async def agent_chat(body: AgentInput, request: Request):
    app = request.app.state
    repository = store(request)
    if body.resume_id and hasattr(repository, "current"):
        # Reject foreign IDs before exposing any context to the model.
        repository.get(body.resume_id, "resume")
    user = getattr(request.state, "user", None)
    return await chat(
        body, app.settings, app.agent_model, repository, sessions(request), app.boss_jobs, app.model,
        database=app.database, user_id=user.id if user else None, intent_router=app.intent_router,
    )


@router.delete("/sessions/{session_id}", status_code=204)
def delete_session(session_id: str, request: Request):
    sessions(request).delete(session_id)
    return Response(status_code=204)
