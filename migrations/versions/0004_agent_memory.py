"""Add durable chat memory, confirmed preferences and searchable summaries."""

from uuid import uuid4

from alembic import context, op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from app.models.vector import Vector

revision = "0004_agent_memory"
down_revision = "0003_interviews"
branch_labels = None
depends_on = None


def upgrade():
    document = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
    embedding = sa.JSON().with_variant(Vector(1024), "postgresql")
    op.add_column("chat_sessions", sa.Column("memory_state", document))
    op.create_table(
        "memory_preferences",
        sa.Column("user_id", sa.String(64), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("values", document, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_table(
        "memory_notes",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("user_id", sa.String(64), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("chat_message_id", sa.String(64), sa.ForeignKey("chat_messages.id", ondelete="CASCADE"), unique=True),
        sa.Column("interview_id", sa.String(64), sa.ForeignKey("interview_reports.session_id", ondelete="CASCADE"), unique=True),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("embedding_model", sa.String(200)),
        sa.Column("embedding", embedding),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("(chat_message_id IS NULL) <> (interview_id IS NULL)", name=op.f("ck_memory_notes_one_source")),
    )
    op.create_index("ix_memory_notes_owner_created", "memory_notes", ["user_id", "created_at"])
    if not context.is_offline_mode():
        backfill_interviews(document)


def backfill_interviews(document):
    from app.services.resume_service import hide_contacts

    interviews = sa.table("interview_sessions", sa.column("id"), sa.column("user_id"), sa.column("role"))
    reports = sa.table("interview_reports", sa.column("session_id"), sa.column("details", document))
    notes = sa.table("memory_notes", sa.column("id"), sa.column("user_id"),
                     sa.column("interview_id"), sa.column("content"))
    connection = op.get_bind()
    rows = connection.execute(sa.select(interviews, reports.c.details).join(
        reports, reports.c.session_id == interviews.c.id,
    ))
    for batch in rows.partitions(100):
        connection.execute(sa.insert(notes), [
            {"id": "memory_" + uuid4().hex, "user_id": row.user_id, "interview_id": row.id,
             "content": hide_contacts(f"{row.role}模拟面试。{row.details.get('overview', '')} "
                                      + "；".join(row.details.get("weak_points") or []))[:1200]}
            for row in batch
        ])


def downgrade():
    op.drop_table("memory_notes")
    op.drop_table("memory_preferences")
    op.drop_column("chat_sessions", "memory_state")
