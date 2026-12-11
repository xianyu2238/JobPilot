"""Project the durable interview graph state into owner-scoped business records."""

from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.core.errors import AppError
from app.models.base import utc_now
from app.models.interview import InterviewAnswer, InterviewEvaluation, InterviewQuestion, InterviewReport, InterviewSession
from app.models.persistence import ChatMessage, ChatSession
from app.models.agent_memory import MemoryNote
from app.services.interview.report import render_report
from app.services.resume_service import hide_contacts


class InterviewRepository:
    def __init__(self, database, user_id, directory):
        self.database, self.user_id, self.directory = database, user_id, Path(directory).resolve()

    def get(self, sql, interview_id, *, lock=False):
        stmt = select(InterviewSession).where(InterviewSession.id == interview_id, InterviewSession.user_id == self.user_id)
        row = sql.scalar(stmt.with_for_update() if lock else stmt)
        if row is None:
            raise AppError(404, "INTERVIEW_NOT_FOUND", "未找到这场面试。")
        return row

    def existing(self, request_id):
        with self.database.transaction() as sql:
            return sql.scalar(select(InterviewSession.id).where(
                InterviewSession.user_id == self.user_id, InterviewSession.request_id == request_id,
            ))

    def create(self, record):
        try:
            with self.database.transaction() as sql:
                if record.chat_session_id:
                    owns_chat = sql.scalar(select(ChatSession.id).where(
                        ChatSession.id == record.chat_session_id, ChatSession.user_id == self.user_id,
                    ))
                    if not owns_chat:
                        raise AppError(404, "AGENT_SESSION_NOT_FOUND", "来源对话不存在。")
                sql.add(record)
            return record.id
        except IntegrityError:
            existing = self.existing(record.request_id)
            if existing:
                return existing
            raise

    def list(self, offset, limit):
        with self.database.transaction() as sql:
            return list(sql.scalars(select(InterviewSession).where(InterviewSession.user_id == self.user_id)
                         .order_by(InterviewSession.updated_at.desc(), InterviewSession.id).offset(offset).limit(limit)))

    def sync(self, sql, row, state):
        # Always project from the latest checkpoint. If a worker exits after a graph
        # write, a later request can safely finish projecting the same records.
        if not state:
            return
        row.status = state.get("status", row.status)
        row.elapsed_seconds = state.get("elapsed_seconds", 0)
        for attr in ("started_at", "ended_at"):
            if getattr(row, attr) is None and state.get(attr):
                setattr(row, attr, datetime.fromisoformat(state[attr]))
        questions = state.get("questions", [])
        existing = set(sql.scalars(select(InterviewQuestion.position).where(InterviewQuestion.session_id == row.id)))
        for position, question in enumerate(questions):
            if position not in existing:
                sql.add(InterviewQuestion(id=self.question_id(row, position), session_id=row.id, position=position,
                                          prompt=question["prompt"], source=question["source"], details=question))
        sql.flush()

        turns = state.get("turns", [])
        ids = [turn["id"] for turn in turns]
        if not ids:
            return
        saved = set(sql.scalars(select(InterviewAnswer.id).where(InterviewAnswer.id.in_(ids))))
        for turn in turns:
            if turn["id"] not in saved:
                sql.add(InterviewAnswer(
                    id=turn["id"], question_id=self.question_id(row, turn["position"]), prompt=turn["prompt"],
                    followup_index=turn["followup_index"], kind=turn["followup_kind"] or "main",
                    outcome=turn["outcome"], original_answer=turn["answer"], created_at=datetime.fromisoformat(turn["submitted_at"]),
                ))
        sql.flush()
        evaluated = set(sql.scalars(select(InterviewEvaluation.answer_id).where(InterviewEvaluation.answer_id.in_(ids))))
        for turn in turns:
            evaluation = turn["evaluation"]
            if evaluation and turn["id"] not in evaluated:
                sql.add(InterviewEvaluation(answer_id=turn["id"], score=evaluation["score"], details=evaluation))

    @staticmethod
    def question_id(row, position):
        return f"{row.id}_{position}"

    def path(self, key):
        path = (self.directory / key).resolve()
        owner_directory = self.directory / self.user_id / "interviews"
        if not path.is_relative_to(owner_directory):
            raise AppError(500, "INTERVIEW_FILE_INVALID", "面试报告暂不可用。")
        return path

    def save_report(self, sql, row, state):
        existing = sql.get(InterviewReport, row.id)
        if "report" not in state:
            return existing
        key = f"{self.user_id}/interviews/{row.id}.pdf"
        path = self.path(key)
        if not path.is_file():
            try:
                data = render_report(state["report"], state["questions"], state["turns"])
            except Exception as exc:
                raise AppError(500, "INTERVIEW_PDF_FAILED", "面试报告暂时无法生成。") from exc
            path.parent.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as temporary:
                temporary_path = Path(temporary.name)
                try:
                    temporary.write(data)
                except BaseException:
                    temporary.close()
                    temporary_path.unlink(missing_ok=True)
                    raise
            try:
                temporary_path.replace(path)
            finally:
                temporary_path.unlink(missing_ok=True)
        if existing is None:
            existing = InterviewReport(session_id=row.id, details=state["report"], pdf_key=key)
            sql.add(existing)
            sql.flush()
            details = existing.details
            points = "；".join(details.get("weak_points") or [])
            sql.add(MemoryNote(user_id=row.user_id, interview_id=row.id,
                               content=hide_contacts(f"{row.role}模拟面试。{details['overview']} {points}")[:1200]))
        self.post_to_chat(sql, row, existing.details)
        return existing

    def post_to_chat(self, sql, row, report):
        if not row.chat_session_id:
            return
        message_id = f"result_{row.id}"
        if sql.get(ChatMessage, message_id) is not None:
            return
        chat = sql.scalar(select(ChatSession).where(
            ChatSession.id == row.chat_session_id, ChatSession.user_id == self.user_id,
        ).with_for_update())
        if chat is None:
            return
        expires = chat.lease_expires_at
        if chat.lease_token and expires and expires.replace(tzinfo=expires.tzinfo or timezone.utc) > utc_now():
            return  # The next read will publish after the concurrent chat releases its lease.
        last = sql.scalar(select(ChatMessage.sequence).where(ChatMessage.session_id == chat.id)
                          .order_by(ChatMessage.sequence.desc()).limit(1)) or 0
        score = report["score"]
        score_text = f"总分 {score}/100。" if score is not None else "本场未评分。"
        content = f'{row.role}模拟面试已结束。{score_text}{report["overview"]}'
        sql.add(ChatMessage(id=message_id, session_id=chat.id, user_id=self.user_id, sequence=last + 1,
                            role="assistant", content=content,
                            details={"context_epoch": chat.context[-1] if chat.context else None, "interview_result": row.id}))
        if chat.memory_state:
            chat.memory_state = {**chat.memory_state, "last_sequence": last + 1}
        chat.updated_at = utc_now()
