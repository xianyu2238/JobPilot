"""Agent advice targets and source-backed result artifacts."""

from typing import Literal

from pydantic import Field, field_validator

from app.schemas.business import EditAdvice, LearningAdvice, Schema
from app.schemas.jobs import canonical_job_url


class AdviceInput(Schema):
    jd_text: str = Field(default="", max_length=15000, description="用户实际粘贴的JD原文，不得编造；与其他目标参数三选一。")
    job_index: int | None = Field(default=None, ge=1, le=3, description="最近搜索结果的岗位序号，1到3；与其他目标参数三选一。")
    target_role: str = Field(default="", max_length=200, description="仅有岗位名称时填写，生成该方向通用建议，不冒充企业JD；与其他目标参数三选一。")


class AdviceResult(Schema):
    kind: Literal["resume", "learning"]
    resume_id: str
    resume_revision: int
    target: str
    basis: Literal["jd", "job_card", "role"]
    overview: str
    resume_suggestions: list[EditAdvice] = Field(default_factory=list)
    learning_suggestions: list[LearningAdvice] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    source_url: str | None = None
    analysis_id: str | None = None

    @field_validator("source_url")
    @classmethod
    def validate_source_url(cls, value):
        return canonical_job_url(value) if value is not None else None
