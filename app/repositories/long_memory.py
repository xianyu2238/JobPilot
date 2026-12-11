"""Owner-scoped preferences and lazy pgvector indexing of durable summaries."""

import logging
import time

from sqlalchemy import Float, delete, func, literal, select, update

from app.core.embeddings import EmbeddingClient, is_local_endpoint
from app.core.errors import AppError
from app.models.agent_memory import MemoryNote, MemoryPreferences
from app.models.persistence import User
from app.models.vector import Vector
from app.schemas.memory import MemorySource, Preferences
from app.services.resume_service import hide_contacts

logger = logging.getLogger("jobpilot.memory")


class LongMemory:
    def __init__(self, database, settings, owner):
        self.database, self.settings, self.owner = database, settings, owner

    def preferences(self):
        with self.database.transaction() as sql:
            row = sql.get(MemoryPreferences, self.owner)
            return Preferences.model_validate(row.values) if row else Preferences()

    def save(self, preferences):
        return self.write_preferences(preferences.model_dump(), replace=True)

    def write_preferences(self, fields, *, replace=False):
        fields = {key: hide_contacts(value.strip()) for key, value in fields.items()}
        with self.database.transaction() as sql:
            sql.scalar(select(User.id).where(User.id == self.owner).with_for_update())
            row = sql.get(MemoryPreferences, self.owner)
            previous = row.values if row and not replace else {}
            preferences = Preferences.model_validate({**previous, **fields})
            values = preferences.model_dump()
            if not any(values.values()):
                if row:
                    sql.delete(row)
            elif row:
                row.values = values
            else:
                sql.add(MemoryPreferences(user_id=self.owner, values=values))
        return preferences

    def remove_note(self, note_id):
        with self.database.transaction() as sql:
            sql.execute(delete(MemoryNote).where(MemoryNote.user_id == self.owner, MemoryNote.id == note_id))

    def search(self, query, deadline=None, *, kind=None, recent_on_miss=False):
        filters = [MemoryNote.user_id == self.owner]
        if kind == "interview":
            filters.append(MemoryNote.interview_id.is_not(None))
        elif kind == "task":
            filters.append(MemoryNote.chat_message_id.is_not(None))
        available = select(MemoryNote).where(*filters)
        deadline = min(deadline or float("inf"), time.monotonic() + 6)
        embedding = EmbeddingClient(self.settings)
        if (self.database.engine.dialect.name == "postgresql" and self.settings.embedding_dimensions == 1024
                and (self.settings.memory_allow_remote_embeddings or is_local_endpoint(self.settings.embedding_base_url))
                and embedding.configured()):
            try:
                model = self.settings.embedding_model
                with self.database.transaction() as sql:
                    pending = list(sql.scalars(available.where(
                        MemoryNote.embedding_model.is_distinct_from(model),
                    ).order_by(MemoryNote.created_at.desc(), MemoryNote.id).limit(12)))
                    if not pending and sql.scalar(available.with_only_columns(MemoryNote.id).limit(1)) is None:
                        return []
                if pending:
                    vectors = embedding.embed_documents([note.content for note in pending], deadline=deadline)
                    with self.database.transaction() as sql:
                        for note, vector in zip(pending, vectors, strict=True):
                            sql.execute(update(MemoryNote).where(
                                MemoryNote.id == note.id, MemoryNote.user_id == self.owner,
                            ).values(embedding=vector, embedding_model=model))
                vector = embedding.embed_query(query, deadline=deadline)
                distance = MemoryNote.embedding.op("OPERATOR(public.<=>)", return_type=Float)(
                    literal(vector, type_=Vector(1024)),
                )
                with self.database.transaction() as sql:
                    rows = list(sql.scalars(available.where(MemoryNote.embedding_model == model,
                        MemoryNote.embedding.is_not(None), distance <= 0.55).order_by(distance, MemoryNote.id).limit(3)))
                    if rows:
                        return [self.source(row) for row in rows]
            except AppError as exc:
                logger.info("memory_search outcome=embedding_unavailable code=%s", exc.code)
        with self.database.transaction() as sql:
            recent = available.order_by(MemoryNote.created_at.desc(), MemoryNote.id).limit(3)
            matches = recent.where(func.lower(MemoryNote.content).contains(query.casefold(), autoescape=True))
            rows = list(sql.scalars(matches))
            if not rows and recent_on_miss:
                rows = list(sql.scalars(recent))
            return [self.source(row) for row in rows]

    @staticmethod
    def source(row):
        return MemorySource(id=row.id, kind="interview" if row.interview_id else "task",
                            source_id=row.interview_id or row.chat_message_id, excerpt=row.content)
