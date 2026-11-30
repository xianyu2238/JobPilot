"""User-owned knowledge documents, their indexed content, and ingestion jobs."""

from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON, CheckConstraint, DateTime, ForeignKey, ForeignKeyConstraint,
    Index, Integer, String, Text, UniqueConstraint, text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, Timestamps
from app.models.persistence import DOCUMENT, identifier
from app.models.vector import Vector

# SQLite supports the schema in isolated tests. Vector search uses PostgreSQL.
EMBEDDING = JSON(none_as_null=True).with_variant(Vector(1024), "postgresql")
ACTIVE_JOB = text("status IN ('queued', 'running')")


class KnowledgeBase(Timestamps, Base):
    __tablename__ = "knowledge_bases"
    __table_args__ = (
        UniqueConstraint("user_id"),
        UniqueConstraint("id", "user_id", name="uq_knowledge_bases_id_user_id"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=identifier("kb"))
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(200))


class KnowledgeDocument(Timestamps, Base):
    __tablename__ = "knowledge_documents"
    __table_args__ = (
        ForeignKeyConstraint(
            ("knowledge_base_id", "user_id"), ("knowledge_bases.id", "knowledge_bases.user_id"),
            ondelete="CASCADE",
        ),
        UniqueConstraint("knowledge_base_id", "sha256", name="uq_knowledge_documents_base_sha256"),
        UniqueConstraint("storage_key"),
        CheckConstraint("status IN ('pending', 'processing', 'ready', 'failed')", name="status"),
        CheckConstraint("page_count >= 0 AND chunk_count >= 0", name="counts"),
        CheckConstraint(
            "(embedding_model IS NULL AND embedding_dimensions IS NULL) OR "
            "(embedding_model IS NOT NULL AND embedding_dimensions IS NOT NULL "
            "AND embedding_dimensions = 1024)",
            name="embedding_config",
        ),
        CheckConstraint("status <> 'ready' OR embedding_model IS NOT NULL", name="ready_model"),
        Index("ix_knowledge_documents_user_status", "user_id", "status"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=identifier("kdoc"))
    knowledge_base_id: Mapped[str] = mapped_column(String(64))
    user_id: Mapped[str] = mapped_column(String(64))
    filename: Mapped[str] = mapped_column(String(255))
    topic: Mapped[str | None] = mapped_column(String(100))
    media_type: Mapped[str] = mapped_column(String(100))
    storage_key: Mapped[str] = mapped_column(String(512))
    sha256: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(20), server_default="pending")
    page_count: Mapped[int] = mapped_column(Integer, server_default="0")
    chunk_count: Mapped[int] = mapped_column(Integer, server_default="0")
    parse_info: Mapped[dict[str, Any]] = mapped_column(DOCUMENT, default=dict)
    embedding_model: Mapped[str | None] = mapped_column(String(200))
    embedding_dimensions: Mapped[int | None] = mapped_column(Integer)
    indexed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_summary: Mapped[str | None] = mapped_column(Text)


class KnowledgePage(Timestamps, Base):
    __tablename__ = "knowledge_pages"
    __table_args__ = (
        UniqueConstraint("document_id", "page_number", name="uq_knowledge_pages_document_page"),
        CheckConstraint("page_number >= 1", name="page_number"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=identifier("kpage"))
    document_id: Mapped[str] = mapped_column(ForeignKey("knowledge_documents.id", ondelete="CASCADE"))
    page_number: Mapped[int]
    page_type: Mapped[str] = mapped_column(String(30))
    status: Mapped[str] = mapped_column(String(20))
    extracted_text: Mapped[str] = mapped_column(Text)
    layout: Mapped[dict[str, Any]] = mapped_column(DOCUMENT, default=dict)


class KnowledgeChunk(Timestamps, Base):
    __tablename__ = "knowledge_chunks"
    __table_args__ = (
        UniqueConstraint("document_id", "chunk_index", name="uq_knowledge_chunks_document_index"),
        UniqueConstraint("document_id", "id", name="uq_knowledge_chunks_document_id"),
        ForeignKeyConstraint(
            ("document_id", "parent_id"), ("knowledge_chunks.document_id", "knowledge_chunks.id"),
            name="fk_knowledge_chunks_document_parent", ondelete="CASCADE",
        ),
        CheckConstraint("chunk_index >= 0", name="chunk_index"),
        CheckConstraint("parent_id IS NULL OR parent_id <> id", name="parent"),
        CheckConstraint(
            "(page_start IS NULL AND page_end IS NULL) OR "
            "(page_start IS NOT NULL AND page_end IS NOT NULL "
            "AND page_start >= 1 AND page_end >= page_start)",
            name="page_range",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=identifier("kchunk"))
    document_id: Mapped[str] = mapped_column(ForeignKey("knowledge_documents.id", ondelete="CASCADE"))
    chunk_index: Mapped[int]
    parent_id: Mapped[str | None] = mapped_column(String(64))
    chunk_type: Mapped[str] = mapped_column(String(30))
    content: Mapped[str] = mapped_column(Text)
    question_number: Mapped[str | None] = mapped_column(String(100))
    section_path: Mapped[list[str]] = mapped_column(DOCUMENT, default=list)
    page_start: Mapped[int | None]
    page_end: Mapped[int | None]
    source_regions: Mapped[list[dict[str, Any]]] = mapped_column(DOCUMENT, default=list)
    chunking_version: Mapped[str] = mapped_column(String(64))
    embedding: Mapped[list[float] | None] = mapped_column(EMBEDDING)


class KnowledgeIndexJob(Timestamps, Base):
    __tablename__ = "knowledge_index_jobs"
    __table_args__ = (
        CheckConstraint("status IN ('queued', 'running', 'succeeded', 'failed')", name="status"),
        CheckConstraint("progress BETWEEN 0 AND 100 AND retry_count >= 0", name="progress"),
        Index("ix_knowledge_index_jobs_document_id", "document_id"),
        Index(
            "uq_knowledge_index_jobs_active_document", "document_id", unique=True,
            postgresql_where=ACTIVE_JOB, sqlite_where=ACTIVE_JOB,
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=identifier("kjob"))
    document_id: Mapped[str] = mapped_column(ForeignKey("knowledge_documents.id", ondelete="CASCADE"))
    status: Mapped[str] = mapped_column(String(20), server_default="queued")
    progress: Mapped[int] = mapped_column(Integer, server_default="0")
    retry_count: Mapped[int] = mapped_column(Integer, server_default="0")
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_summary: Mapped[str | None] = mapped_column(Text)
