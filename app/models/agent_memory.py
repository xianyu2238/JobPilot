"""Durable preferences and searchable evidence from completed tasks."""

from sqlalchemy import CheckConstraint, ForeignKey, Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, CreatedAt, Timestamps
from app.models.knowledge import EMBEDDING
from app.models.persistence import DOCUMENT, identifier


class MemoryPreferences(Timestamps, Base):
    __tablename__ = "memory_preferences"

    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    values: Mapped[dict] = mapped_column(DOCUMENT)


class MemoryNote(CreatedAt, Base):
    __tablename__ = "memory_notes"
    __table_args__ = (
        CheckConstraint("(chat_message_id IS NULL) <> (interview_id IS NULL)", name="one_source"),
        Index("ix_memory_notes_owner_created", "user_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=identifier("memory"))
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    chat_message_id: Mapped[str | None] = mapped_column(ForeignKey("chat_messages.id", ondelete="CASCADE"), unique=True)
    interview_id: Mapped[str | None] = mapped_column(ForeignKey("interview_reports.session_id", ondelete="CASCADE"), unique=True)
    content: Mapped[str] = mapped_column(Text)
    embedding_model: Mapped[str | None] = mapped_column(String(200))
    embedding: Mapped[list[float] | None] = mapped_column(EMBEDDING)
