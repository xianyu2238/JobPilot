"""Natural-language assistant and temporary session cleanup."""

from fastapi import APIRouter, Request, Response

from app.agents.graph import chat
from app.schemas.agent import AgentInput, AgentResponse

router = APIRouter(prefix="/api/agent", tags=["agent"])


@router.post("/chat", response_model=AgentResponse)
async def agent_chat(body: AgentInput, request: Request):
    app = request.app.state
    return await chat(body, app.settings, app.agent_model, app.store, app.agent_sessions, app.boss_jobs, app.model)


@router.delete("/sessions/{session_id}", status_code=204)
def delete_session(session_id: str, request: Request):
    request.app.state.agent_sessions.delete(session_id)
    return Response(status_code=204)
