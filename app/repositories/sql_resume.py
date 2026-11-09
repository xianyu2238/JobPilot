"""One mutable resume per owner; files are committed before old files are removed."""

import hashlib
import logging
import mimetypes
from datetime import timezone
from pathlib import Path
from uuid import uuid4

from sqlalchemy import delete, select, update

from app.core.errors import AppError
from app.models.base import utc_now
from app.models.persistence import Analysis, DocumentFile, Resume, User
from app.repositories.memory import ResumeRecord
from app.schemas.business import ResumeResponse
from app.schemas.resume_generation import GeneratedResume
from app.repositories.sql_history import HistoryRepository

logger = logging.getLogger("jobpilot.files")


def conflict():
    return AppError(409, "RESUME_VERSION_CONFLICT", "个人信息已更新，请重新加载后再保存。")


class ResumeRepository:
    def __init__(self, db, user_id, directory):
        self.db, self.user_id = db, user_id
        self.directory = Path(directory).resolve()
        self.history = HistoryRepository(db, user_id)

    def record_analysis(self, *args):
        return self.history.record_analysis(*args)

    def save_cards(self, cards):
        return self.history.save_cards(cards)

    def row(self, session, resume_id=None):
        query = select(Resume).where(Resume.user_id == self.user_id)
        if resume_id:
            query = query.where(Resume.id == resume_id)
        record = session.scalar(query)
        if record is None:
            raise AppError(404, "RESUME_NOT_FOUND", "尚未保存个人信息，请先上传或手动填写。")
        return record

    @staticmethod
    def response(row):
        updated = row.updated_at
        if updated and updated.tzinfo is None:
            updated = updated.replace(tzinfo=timezone.utc)
        return ResumeResponse(resume_id=row.id, filename=row.filename, parsed_data=row.parsed_data,
                              pages=row.pages, warnings=row.warnings, parse_status=row.parse_status, revision=row.revision,
                              updated_at=updated.astimezone(timezone.utc) if updated else None)

    def current(self):
        with self.db.transaction() as session:
            row = session.scalar(select(Resume).where(Resume.user_id == self.user_id))
            generated = session.scalar(select(DocumentFile).where(DocumentFile.resume_id == row.id,
                DocumentFile.purpose == "generated", DocumentFile.revision == row.revision)) if row else None
            generation = None
            if generated:
                generation_id = generated.details["generation_id"]
                generation = {"generation_id": generation_id, "resume_id": row.id, "revision": row.revision,
                    "model": generated.details["model"], "preview_path": f"/api/resumes/{row.id}/generations/{generation_id}/preview"}
            return {"resume": self.response(row).model_dump(mode="json") if row else None,
                    "updated_at": row.updated_at.isoformat() if row else None, "generation": generation}

    def path(self, key):
        result = (self.directory / key).resolve()
        if not result.is_relative_to(self.directory):
            raise AppError(500, "FILE_PATH_INVALID", "文件路径无效。")
        return result

    def remove_files(self, keys):
        for key in keys:
            try:
                self.path(key).unlink(missing_ok=True)
            except OSError:
                logger.warning("old_file_cleanup_failed")

    def write_file(self, data, purpose, revision, page=0, media_type="application/octet-stream", details=None):
        key = self.user_id + "/" + uuid4().hex
        path = self.path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with path.open("xb") as handle:
                handle.write(data)
        except OSError:
            path.unlink(missing_ok=True)
            raise AppError(503, "FILE_STORE_UNAVAILABLE", "无法保存文件，原有资料未替换。") from None
        return DocumentFile(purpose=purpose, revision=revision, page=page, storage_key=key,
                            media_type=media_type, fingerprint=hashlib.sha256(data).hexdigest(), details=details or {})

    def read_file(self, file):
        try:
            return self.path(file.storage_key).read_bytes()
        except OSError:
            raise AppError(404, "FILE_NOT_FOUND", "文件不存在，请检查持久目录或重新上传。") from None

    def get(self, key, kind):
        with self.db.transaction() as session:
            row = self.row(session, key)
            files = list(session.scalars(select(DocumentFile).where(DocumentFile.resume_id == row.id).order_by(DocumentFile.page)))
            previews = [self.read_file(item) for item in files if item.purpose == "preview"]
            generated = next((item for item in files if item.purpose == "generated" and item.revision == row.revision), None)
            generation = GeneratedResume(**{**generated.details, "html": self.read_file(generated).decode("utf-8")}) if generated else None
            return ResumeRecord(self.response(row), previews, row.fingerprint, row.document_warnings, generation)

    def original_file(self, key):
        with self.db.transaction() as session:
            row = self.row(session, key)
            file = session.scalar(select(DocumentFile).where(DocumentFile.resume_id == row.id, DocumentFile.purpose == "original"))
            if file is None:
                raise AppError(404, "FILE_NOT_FOUND", "当前个人信息没有上传原文件。")
            return self.read_file(file), file.media_type

    def find_document(self, fingerprint):
        # Cache lookups must never return another user's original or OCR data.
        with self.db.transaction() as session:
            row = session.scalar(select(Resume).where(Resume.user_id == self.user_id, Resume.fingerprint == fingerprint))
            key = row.id if row else None
        return self.get(key, "resume") if key else None

    def save_upload(self, record, expected_revision=None):
        new_files, old_keys = [], []
        try:
            with self.db.transaction() as session:
                # Serialize first-save/replace operations for this owner across workers.
                session.scalar(select(User).where(User.id == self.user_id).with_for_update())
                row = session.scalar(select(Resume).where(Resume.user_id == self.user_id).with_for_update())
                if row is not None and row.revision != expected_revision:
                    raise conflict()
                if row is None and expected_revision not in (None, 0):
                    raise conflict()
                revision = row.revision + 1 if row else 1
                if row is None:
                    row = Resume(user_id=self.user_id)
                    session.add(row)
                    session.flush()
                old_keys = list(session.scalars(select(DocumentFile.storage_key).where(DocumentFile.resume_id == row.id)))
                session.execute(delete(DocumentFile).where(DocumentFile.resume_id == row.id))
                row.filename, row.revision = record.response.filename, revision
                row.parsed_data = record.response.parsed_data.model_dump(mode="json")
                row.pages = [item.model_dump(mode="json") for item in record.response.pages]
                row.parse_status, row.warnings = record.response.parse_status, record.response.warnings
                row.document_warnings, row.fingerprint = record.document_warnings, record.fingerprint
                row.updated_at = utc_now()
                if record.original:
                    new_files.append(self.write_file(record.original, "original", revision,
                        media_type=mimetypes.guess_type(row.filename)[0] or "application/octet-stream"))
                for page, data in enumerate(record.previews, 1):
                    new_files.append(self.write_file(data, "preview", revision, page, "image/png"))
                for file in new_files:
                    file.resume_id = row.id
                    session.add(file)
                session.flush()
                result = self.response(row)
        except Exception:
            self.remove_files([file.storage_key for file in new_files])
            raise
        self.remove_files(old_keys)
        return result

    def replace(self, key, response, expected_revision):
        with self.db.transaction() as session:
            row = self.row(session, key)
            statement = update(Resume).where(Resume.id == key, Resume.user_id == self.user_id, Resume.revision == expected_revision).values(
                parsed_data=response.parsed_data.model_dump(mode="json"),
                pages=[item.model_dump(mode="json") for item in response.pages], warnings=response.warnings,
                parse_status=response.parse_status, revision=expected_revision + 1, updated_at=utc_now(),
            )
            if session.execute(statement).rowcount != 1:
                raise conflict()
            keys = list(session.scalars(select(DocumentFile.storage_key).where(DocumentFile.resume_id == key, DocumentFile.purpose == "generated")))
            session.execute(delete(DocumentFile).where(DocumentFile.resume_id == key, DocumentFile.purpose == "generated"))
            session.expire(row)
            result = self.response(row)
        self.remove_files(keys)
        return result

    def save_generation(self, key, generation):
        new = None
        try:
            with self.db.transaction() as session:
                row = session.scalar(select(Resume).where(Resume.id == key, Resume.user_id == self.user_id).with_for_update())
                if row is None:
                    raise AppError(404, "RESUME_NOT_FOUND", "个人信息不存在。")
                if row.revision != generation.revision:
                    raise conflict()
                old = list(session.scalars(select(DocumentFile.storage_key).where(DocumentFile.resume_id == key, DocumentFile.purpose == "generated")))
                new = self.write_file(generation.html.encode("utf-8"), "generated", row.revision, media_type="text/html", details={
                    "generation_id": generation.generation_id, "revision": generation.revision,
                    "fingerprint": generation.fingerprint, "model": generation.model,
                })
                new.resume_id = key
                session.execute(delete(DocumentFile).where(DocumentFile.resume_id == key, DocumentFile.purpose == "generated"))
                session.add(new)
        except Exception:
            if new:
                self.remove_files([new.storage_key])
            raise
        self.remove_files(old)

    def confirm(self, key, confirmed, expected_revision=None):
        # Kept only for old clients; saved current data no longer needs confirmation.
        result = self.get(key, "resume").response
        if expected_revision is not None and expected_revision != result.revision:
            raise conflict()
        return result

    def delete(self, key, kind):
        with self.db.transaction() as session:
            row = self.row(session, key)
            keys = list(session.scalars(select(DocumentFile.storage_key).where(DocumentFile.resume_id == key)))
            session.execute(delete(Analysis).where(Analysis.resume_id == key, Analysis.user_id == self.user_id))
            session.delete(row)
        self.remove_files(keys)
