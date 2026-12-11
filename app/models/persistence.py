"""Stage 3 schema. Each user owns at most one mutable resume, without snapshots."""

from datetime import datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import (
    JSON, CheckConstraint, DateTime, ForeignKey, ForeignKeyConstraint,
    Index, Integer, String, Text, UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, CreatedAt, Timestamps

# SQLite is used only by isolated tests; production PostgreSQL uses native JSONB.
DOCUMENT = JSON().with_variant(JSONB(), "postgresql")


def identifier(prefix: str):
    return lambda: prefix + "_" + uuid4().hex


class User(Timestamps, Base):
    __tablename__ = "users"
    __table_args__ = (
        UniqueConstraint("email"),
        CheckConstraint("email = lower(trim(email))", name="normalized_email"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=identifier("user"))
    email: Mapped[str] = mapped_column(String(254))
    display_name: Mapped[str] = mapped_column(String(100))
    password_hash: Mapped[str] = mapped_column(String(512))


class AuthSession(CreatedAt, Base):
    __tablename__ = "auth_sessions"
    __table_args__ = (
        UniqueConstraint("token_digest"),
        Index("ix_auth_sessions_user_expires", "user_id", "expires_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=identifier("auth"))
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    token_digest: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Resume(Timestamps, Base):
    __tablename__ = "resumes"
    __table_args__ = (
        UniqueConstraint("user_id"),
        UniqueConstraint("id", "user_id", name="uq_resumes_id_user_id"),
        CheckConstraint("revision >= 1", name="positive_revision"),
        CheckConstraint("parse_status IN ('text_ready', 'structured', 'edited')", name="parse_status"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=identifier("resume"))
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    filename: Mapped[str] = mapped_column(String(200), default="")
    revision: Mapped[int] = mapped_column(Integer, default=1)
    parse_status: Mapped[str] = mapped_column(String(20), default="text_ready")
    parsed_data: Mapped[dict[str, Any]] = mapped_column(DOCUMENT, default=dict)
    pages: Mapped[list[dict[str, Any]]] = mapped_column(DOCUMENT, default=list)
    warnings: Mapped[list[str]] = mapped_column(DOCUMENT, default=list)
    document_warnings: Mapped[list[str]] = mapped_column(DOCUMENT, default=list)
    fingerprint: Mapped[str] = mapped_column(String(64), default="")


class DocumentFile(CreatedAt, Base):
    __tablename__ = "document_files"
    __table_args__ = (
        UniqueConstraint("resume_id", "purpose", "page"),
        UniqueConstraint("storage_key"),
        CheckConstraint("purpose IN ('original', 'preview', 'generated')", name="purpose"),
        CheckConstraint("page >= 0 AND revision >= 1", name="page_revision"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=identifier("file"))
    resume_id: Mapped[str] = mapped_column(ForeignKey("resumes.id", ondelete="CASCADE"))
    purpose: Mapped[str] = mapped_column(String(20))
    page: Mapped[int] = mapped_column(Integer, default=0)
    revision: Mapped[int] = mapped_column(Integer)
    storage_key: Mapped[str] = mapped_column(String(512))
    media_type: Mapped[str] = mapped_column(String(100))
    fingerprint: Mapped[str] = mapped_column(String(64))
    details: Mapped[dict[str, Any]] = mapped_column(DOCUMENT, default=dict)


class Job(Timestamps, Base):
    __tablename__ = "jobs"
    __table_args__ = (
        UniqueConstraint("id", "user_id", name="uq_jobs_id_user_id"),
        CheckConstraint("basis IN ('jd', 'job_card', 'role')", name="basis"),
        Index("ix_jobs_user_created", "user_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=identifier("job"))
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    basis: Mapped[str] = mapped_column(String(20))
    title: Mapped[str] = mapped_column(String(300))
    description: Mapped[str] = mapped_column(Text)
    source_url: Mapped[str | None] = mapped_column(Text)
    city: Mapped[str | None] = mapped_column(String(100))
    collected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    snapshot: Mapped[dict[str, Any]] = mapped_column(DOCUMENT, default=dict)


class Analysis(CreatedAt, Base):
    __tablename__ = "analyses"
    __table_args__ = (
        UniqueConstraint("id", "user_id", name="uq_analyses_id_user_id"),
        ForeignKeyConstraint(["resume_id", "user_id"], ["resumes.id", "resumes.user_id"]),
        ForeignKeyConstraint(["job_id", "user_id"], ["jobs.id", "jobs.user_id"]),
        CheckConstraint("resume_revision >= 1", name="positive_revision"),
        Index("ix_analyses_user_created", "user_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=identifier("analysis"))
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    resume_id: Mapped[str] = mapped_column(String(64))
    resume_revision: Mapped[int] = mapped_column(Integer)
    job_id: Mapped[str] = mapped_column(String(64))
    model_name: Mapped[str] = mapped_column(String(200))
    result: Mapped[dict[str, Any]] = mapped_column(DOCUMENT)


class ChatSession(Timestamps, Base):
    __tablename__ = "chat_sessions"
    __table_args__ = (
        UniqueConstraint("id", "user_id", name="uq_chat_sessions_id_user_id"),
        Index("ix_chat_sessions_user_updated", "user_id", "updated_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=identifier("chat"))
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    title: Mapped[str] = mapped_column(String(200), default="新对话")
    context: Mapped[list[Any]] = mapped_column(DOCUMENT, default=list)
    memory_state: Mapped[dict[str, Any] | None] = mapped_column(DOCUMENT)
    # Expiring request leases can recover from a crashed worker or service restart.
    lease_token: Mapped[str | None] = mapped_column(String(64))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ChatMessage(CreatedAt, Base):
    __tablename__ = "chat_messages"
    __table_args__ = (
        ForeignKeyConstraint(["session_id", "user_id"], ["chat_sessions.id", "chat_sessions.user_id"], ondelete="CASCADE"),
        UniqueConstraint("session_id", "sequence"),
        CheckConstraint("sequence >= 1", name="positive_sequence"),
        CheckConstraint("role IN ('user', 'assistant')", name="role"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=identifier("message"))
    session_id: Mapped[str] = mapped_column(String(64))
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    sequence: Mapped[int] = mapped_column(Integer)
    role: Mapped[str] = mapped_column(String(20))
    content: Mapped[str] = mapped_column(Text)
    details: Mapped[dict[str, Any]] = mapped_column(DOCUMENT, default=dict)
