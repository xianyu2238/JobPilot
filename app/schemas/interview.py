"""Validated interview inputs, model outputs, and public views."""

from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.schemas.business import Schema

Mode = Literal["simulation", "practice"]
InterviewType = Literal["mixed", "technical", "project"]
Status = Literal["in_progress", "paused", "completed"]
Score = Annotated[int, Field(ge=0, le=100)]
Point = Annotated[str, Field(min_length=1, max_length=300)]


class InterviewOffer(Schema):
    role: str = Field(default="", max_length=160)
    jd_text: str = Field(default="", max_length=15000)
    topic: str | None = Field(default=None, max_length=100)


class InterviewSetup(InterviewOffer):
    role: str = Field(min_length=1, max_length=160)
    request_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    resume_id: str | None = Field(default=None, max_length=64)
    resume_revision: int | None = Field(default=None, ge=1)
    chat_session_id: str | None = Field(default=None, max_length=64)
    mode: Mode = "simulation"
    interview_type: InterviewType = "mixed"
    question_count: int = Field(default=4, ge=2, le=8)


class InterviewAction(BaseModel):
    # Do not strip or normalize the candidate's original answer.
    model_config = ConfigDict(extra="forbid")
    kind: Literal["start", "answer", "skip", "next", "pause", "resume", "end", "retry"]
    token: str = Field(pattern=r"^[0-9a-f]{32}$")
    answer: str | None = Field(default=None, max_length=6000)

    @model_validator(mode="after")
    def validate_answer(self):
        if self.kind == "answer" and (self.answer is None or not self.answer.strip() or "\0" in self.answer):
            raise ValueError("An answer requires nonblank text.")
        if self.kind != "answer" and self.answer is not None:
            raise ValueError("Only the answer action accepts text.")
        return self


class ProjectFocus(Schema):
    title: Point
    technologies: list[Point] = Field(max_length=12)
    contribution: str = Field(max_length=800)
    challenge: str = Field(max_length=800)


class TechnicalTopic(Schema):
    name: str = Field(min_length=1, max_length=100)
    keywords: list[Point] = Field(min_length=1, max_length=8)


class InterviewProfile(Schema):
    projects: list[ProjectFocus] = Field(max_length=8)
    technical_focus: list[Point] = Field(max_length=16)
    role_requirements: list[Point] = Field(max_length=12)
    retrieval_topics: list[TechnicalTopic] = Field(default_factory=list, max_length=8)


class QuestionAnswer(Schema):
    reference_answer: str = Field(min_length=8, max_length=1800)
    key_points: list[Point] = Field(min_length=1, max_length=8)
    rubric: list[Point] = Field(min_length=1, max_length=8)


class Question(QuestionAnswer):
    prompt: str = Field(min_length=8, max_length=500)
    kind: Literal["technical", "project"]
    difficulty: Literal["basic", "medium", "advanced"]
    source_id: str | None = Field(default=None, max_length=64)
    topic_number: int | None = Field(default=None, ge=1, le=8)


QuestionNumber = Annotated[int, Field(ge=1, le=12)]
RelatedQuestions = Annotated[list[QuestionNumber], Field(min_length=2, max_length=12)]


class QuestionDraft(Schema):
    questions: list[Question] = Field(min_length=1, max_length=12)
    related_answers: list[RelatedQuestions] = Field(default_factory=list, max_length=6)


class AnswerPosition(Schema):
    question_number: QuestionNumber
    statement: str = Field(min_length=1, max_length=600)


class AnswerConflict(Schema):
    point: Point
    positions: list[AnswerPosition] = Field(min_length=2, max_length=12)


class FusedAnswer(QuestionAnswer):
    question_number: QuestionNumber
    conflicts: list[AnswerConflict] = Field(max_length=8)


class AnswerFusion(Schema):
    answers: list[FusedAnswer] = Field(min_length=1, max_length=6)


class Competencies(Schema):
    correctness: Score
    completeness: Score
    logic: Score
    clarity: Score
    technical_depth: Score | None = None
    personal_contribution: Score | None = None


class Evaluation(Schema):
    dimensions: Competencies
    covered: list[Point] = Field(max_length=10)
    missing: list[Point] = Field(max_length=10)
    errors: list[Point] = Field(max_length=10)
    improvements: list[Point] = Field(max_length=10)
    summary: str = Field(min_length=1, max_length=1000)
    followup_kind: Literal["supplement", "technical_depth", "project_experience"] | None = None


class Followup(Schema):
    prompt: str = Field(min_length=1, max_length=500)
    reference_answer: str = Field(min_length=1, max_length=1400)
    key_points: list[Point] = Field(min_length=1, max_length=8)


class ReportNarrative(Schema):
    overview: str = Field(min_length=1, max_length=1500)
    strengths: list[Point] = Field(max_length=8)
    weak_points: list[Point] = Field(max_length=12)
    next_steps: list[Point] = Field(max_length=12)
    review_questions: list[Point] = Field(max_length=10)


class LearningTask(Schema):
    topic: Point
    exercise: Point
    deliverable: Point


class InterviewLearningPlan(Schema):
    overview: str = Field(min_length=1, max_length=900)
    tasks: list[LearningTask] = Field(min_length=1, max_length=8)


class InterviewReportSummary(Schema):
    score: Score | None
    overview: str
    weak_points: list[str]
    pdf_url: str


class InterviewListItem(Schema):
    id: str
    role: str
    mode: Mode
    interview_type: InterviewType
    status: Status
    question_count: int
    updated_at: datetime


class QuestionReview(Schema):
    question_number: int = Field(ge=1)
    summary: str
    improvement: str | None = None


class InterviewView(InterviewListItem):
    chat_session_id: str | None = None
    token: str | None = None
    prepared: bool = False
    started: bool = False
    current_number: int | None = None
    prompt: str | None = None
    question_kind: Literal["technical", "project"] | None = None
    followup_index: int = 0
    elapsed_seconds: int = 0
    report: InterviewReportSummary | None = None
    feedback: dict | None = None
    question_review: QuestionReview | None = None
    needs_retry: bool = False
    message: str | None = None
