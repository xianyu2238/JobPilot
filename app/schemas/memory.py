"""Validated Redis projections and user-managed preferences."""

from typing import Literal

from pydantic import BaseModel, Field

from app.schemas.jobs import BossSearchInput, JobCard


class Preferences(BaseModel):
    city: str = Field(default="", max_length=30)
    job_type: Literal["", "internship", "fulltime"] = ""
    keyword: str = Field(default="", max_length=80)
    skills: str = Field(default="", max_length=160)


class MemoryIntent(BaseModel):
    intent: str
    label: str
    signals: list[str]


class MemoryScope(BaseModel):
    topic: str | None = None


class MemoryToolStatus(BaseModel):
    code: str


class MemoryRouting(BaseModel):
    resume_backed: bool = False
    knowledge_scope: MemoryScope | None = None
    intent_trace: list[MemoryIntent] = Field(default_factory=list)
    tool_steps: list[MemoryToolStatus] = Field(default_factory=list)


class RecentMessage(BaseModel):
    sequence: int
    role: Literal["user", "assistant"]
    content: str
    details: MemoryRouting = Field(default_factory=MemoryRouting)


class ShortMemory(BaseModel):
    messages: list[RecentMessage]
    summary: dict[str, str] = Field(default_factory=dict)
    last_agent: str | None = None
    tasks: list[str] = Field(default_factory=list)


class JobWork(BaseModel):
    sequence: int
    condition: BossSearchInput | None = None
    cards: list[JobCard] = Field(default_factory=list, max_length=3)


class PlanWork(BaseModel):
    sequence: int
    resume_id: str | None = None
    resume_revision: int | None = None
    steps: dict[str, str] = Field(default_factory=dict)


class InterviewWork(BaseModel):
    thread_id: str
    current_question_id: str | None = None
    completed_questions: int
    status: Literal["paused", "in_progress", "completed"]


class MemorySource(BaseModel):
    id: str
    kind: Literal["task", "interview"]
    source_id: str
    excerpt: str
