"""Public contracts for the resume-reading assistant."""

from typing import Literal

from pydantic import Field

from app.schemas.business import Schema
from app.schemas.jobs import BossSearchInput, JobCard
from app.schemas.advice import AdviceResult
from app.schemas.interview import InterviewOffer
from app.schemas.memory import MemorySource


class KnowledgeScope(Schema):
    topic: str | None = Field(default=None, max_length=100)


class KnowledgeSource(Schema):
    document_id: str
    chunk_id: str
    filename: str
    section_path: list[str]
    page_start: int | None
    page_end: int | None
    line_start: int | None = None
    line_end: int | None = None
    excerpt: str
    parent_excerpt: str | None = None
    parent_page_start: int | None = None
    parent_page_end: int | None = None
    parent_line_start: int | None = None
    parent_line_end: int | None = None
    available: bool = True


class AgentInput(Schema):
    message: str = Field(min_length=1, max_length=4000)
    resume_id: str | None = Field(default=None, min_length=1, max_length=100)
    resume_revision: int | None = Field(default=None, ge=1)
    jd_text: str = Field(default="", max_length=15000)
    knowledge_scope: KnowledgeScope | None = None
    knowledge_topic: str | None = Field(default=None, max_length=100)
    session_id: str | None = Field(default=None, min_length=1, max_length=100)


class ToolStep(Schema):
    tool: str
    status: Literal["success", "error"]
    summary: str
    duration_ms: int = Field(ge=0)
    code: str | None = None
    boss_query: BossSearchInput | None = None


class IntentTrace(Schema):
    intent: str
    label: str
    signals: list[str]


class PlanStep(Schema):
    id: str
    intent: str
    title: str
    depends_on: list[str]
    status: Literal["completed", "failed", "skipped", "needs_input"]
    summary: str


class AgentResponse(Schema):
    session_id: str
    answer: str
    trace_id: str | None = None
    trace_url: str | None = None
    tool_steps: list[ToolStep] = Field(default_factory=list)
    context_reset: bool = False
    job_cards: list[JobCard] = Field(default_factory=list, max_length=3)
    advice_results: list[AdviceResult] = Field(default_factory=list, max_length=2)
    knowledge_sources: list[KnowledgeSource] = Field(default_factory=list, max_length=3)
    intent_trace: list[IntentTrace] = Field(default_factory=list)
    plan: list[PlanStep] = Field(default_factory=list)
    pending_clarification: str | None = None
    interview_offer: InterviewOffer | None = None
    memory_sources: list[MemorySource] = Field(default_factory=list, max_length=3)
