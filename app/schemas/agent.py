"""Public contracts for the resume-reading assistant."""

from typing import Literal

from pydantic import Field

from app.schemas.business import Schema
from app.schemas.jobs import JobCard
from app.schemas.advice import AdviceResult


class AgentInput(Schema):
    message: str = Field(min_length=1, max_length=4000)
    resume_id: str | None = Field(default=None, min_length=1, max_length=100)
    resume_revision: int | None = Field(default=None, ge=1)
    jd_text: str = Field(default="", max_length=15000)
    session_id: str | None = Field(default=None, min_length=1, max_length=100)


class ToolStep(Schema):
    tool: str
    status: Literal["success", "error"]
    summary: str
    duration_ms: int = Field(ge=0)
    code: str | None = None


class AgentResponse(Schema):
    session_id: str
    answer: str
    tool_steps: list[ToolStep] = Field(default_factory=list)
    context_reset: bool = False
    job_cards: list[JobCard] = Field(default_factory=list, max_length=3)
    advice_results: list[AdviceResult] = Field(default_factory=list, max_length=2)
