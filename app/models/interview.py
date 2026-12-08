"""Durable, owner-scoped interview records."""

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, CreatedAt, Timestamps
from app.models.persistence import DOCUMENT


class InterviewSession(Timestamps, Base):
    __tablename__ = "interview_sessions"
    __table_args__ = (
        UniqueConstraint("user_id", "request_id"),
        Index("ix_interview_sessions_owner_updated", "user_id", "updated_at"),
        CheckConstraint("status IN ('in_progress', 'paused', 'completed')", name="status"),
        CheckConstraint("mode IN ('simulation', 'practice')", name="mode"),
        CheckConstraint("interview_type IN ('mixed', 'technical', 'project')", name="interview_type"),
        CheckConstraint("question_count BETWEEN 2 AND 8", name="question_count"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    thread_id: Mapped[str] = mapped_column(String(64), unique=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    request_id: Mapped[str] = mapped_column(String(32))
    chat_session_id: Mapped[str | None] = mapped_column(String(64))
    resume_id: Mapped[str] = mapped_column(String(64))
    resume_revision: Mapped[int]
    role: Mapped[str] = mapped_column(String(160))
    mode: Mapped[str] = mapped_column(String(20))
    interview_type: Mapped[str] = mapped_column(String(20))
    question_count: Mapped[int]
    status: Mapped[str] = mapped_column(String(20))
    input_data: Mapped[dict] = mapped_column(DOCUMENT)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    elapsed_seconds: Mapped[int] = mapped_column(default=0)


class InterviewQuestion(CreatedAt, Base):
    __tablename__ = "interview_questions"
    __table_args__ = (UniqueConstraint("session_id", "position"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_id: Mapped[str] = mapped_column(ForeignKey("interview_sessions.id", ondelete="CASCADE"))
    position: Mapped[int]
    prompt: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(String(10))
    details: Mapped[dict] = mapped_column(DOCUMENT)


class InterviewAnswer(CreatedAt, Base):
    __tablename__ = "interview_answers"
    __table_args__ = (
        UniqueConstraint("question_id", "followup_index"),
        CheckConstraint("outcome IN ('answered', 'skipped', 'unanswered')", name="outcome"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    question_id: Mapped[str] = mapped_column(ForeignKey("interview_questions.id", ondelete="CASCADE"))
    followup_index: Mapped[int]
    prompt: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(String(32))
    outcome: Mapped[str] = mapped_column(String(20))
    original_answer: Mapped[str | None] = mapped_column(Text)


class InterviewEvaluation(CreatedAt, Base):
    __tablename__ = "interview_evaluations"

    answer_id: Mapped[str] = mapped_column(ForeignKey("interview_answers.id", ondelete="CASCADE"), primary_key=True)
    score: Mapped[int]
    details: Mapped[dict] = mapped_column(DOCUMENT)


class InterviewReport(CreatedAt, Base):
    __tablename__ = "interview_reports"

    session_id: Mapped[str] = mapped_column(ForeignKey("interview_sessions.id", ondelete="CASCADE"), primary_key=True)
    details: Mapped[dict] = mapped_column(DOCUMENT)
    pdf_key: Mapped[str] = mapped_column(String(200))
    learning_plan: Mapped[dict | None] = mapped_column(DOCUMENT)
