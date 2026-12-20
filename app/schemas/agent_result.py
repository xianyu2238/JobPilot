"""Typed results exchanged by specialist agents and the main agent."""

from typing import Generic, Literal, TypeVar

from pydantic import Field, model_validator

from app.schemas.agent import KnowledgeSource
from app.schemas.business import ResumeItem, Schema, Skill


ResumeSection = Literal["all", "education", "experiences", "projects", "skills"]
ResultData = TypeVar("ResultData")


class ResumeReadResult(Schema):
    revision: int = Field(ge=1)
    section: ResumeSection
    education: list[ResumeItem] | None = None
    experiences: list[ResumeItem] | None = None
    projects: list[ResumeItem] | None = None
    skills: list[Skill] | None = None

    @model_validator(mode="after")
    def validate_sections(self):
        sections = {"education", "experiences", "projects", "skills"}
        expected = sections if self.section == "all" else {self.section}
        if {name for name in sections if getattr(self, name) is not None} != expected:
            raise ValueError("Resume data must contain the requested sections.")
        return self


class KnowledgeSearchResult(Schema):
    retrieval_status: Literal["matched", "empty_scope", "no_match"]
    sources: list[KnowledgeSource] = Field(default_factory=list, max_length=3)
    answer: str

    @model_validator(mode="after")
    def validate_sources(self):
        if (self.retrieval_status == "matched") != bool(self.sources):
            raise ValueError("Only a matched retrieval may contain sources.")
        return self


class ResultIssue(Schema):
    code: str
    message: str
    http_status: int | None = Field(default=None, ge=400, le=599)


class ResultClarification(ResultIssue):
    waiting_for: Literal["job_fields", "job_index", "previous_job", "resume", "target", "boss_connection"]


class AgentResult(Schema, Generic[ResultData]):
    agent: Literal["career_agent", "job_search_agent", "interview_coach_agent", "main_agent"]
    action: str
    status: Literal["success", "needs_input", "failed"]
    message: str
    data: ResultData | None = None
    warnings: list[str] = Field(default_factory=list)
    error: ResultIssue | None = None
    clarification: ResultClarification | None = None
    duration_ms: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def validate_status(self):
        expected = {
            "success": (True, False, False),
            "needs_input": (False, False, True),
            "failed": (False, True, False),
        }
        if (self.data is not None, self.error is not None, self.clarification is not None) != expected[self.status]:
            raise ValueError("Result data, error or clarification must match the status.")
        return self

    @property
    def code(self):
        issue = self.error or self.clarification
        return issue.code if issue else None
