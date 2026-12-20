"""Coordinate session ownership, checkpoints, idempotent controls, and report storage."""

import logging
import time
from threading import RLock
from uuid import uuid4

from langgraph.types import Command

from app.agents.career_agent import CareerAgent
from app.agents.interview_coach_agent import InterviewCoachAgent
from app.agents.interview_graph import active_prompt, elapsed, question_at
from app.agents.tools import require_resume
from app.core.errors import AppError
from app.core.telemetry import observe, record_error
from app.models.base import utc_now
from app.models.interview import InterviewReport, InterviewSession
from app.repositories.interviews import InterviewRepository
from app.schemas.interview import InterviewListItem, InterviewReportSummary, InterviewView
from app.schemas.memory import InterviewWork
from app.services.interview.checkpoint import InterviewCheckpoints
from app.services.resume_service import hide_contacts

logger = logging.getLogger("jobpilot.interview")


class Interviews:
    def __init__(self, database, settings, memory=None):
        self.database, self.settings = database, settings
        self.memory = memory
        self.checkpoints = InterviewCheckpoints(database, settings.data_directory)
        self.sqlite_lock = RLock()

    def repository(self, user_id):
        return InterviewRepository(self.database, user_id, self.settings.data_directory)

    def prepare(self, setup, user_id, store, model):
        repository = self.repository(user_id)
        if existing := repository.existing(setup.request_id):
            return self.visit(existing, user_id, model)
        resume_id = setup.resume_id
        if not resume_id:
            current = store.current()["resume"]
            resume_id = current["resume_id"] if current else None
        resume = require_resume(store, resume_id, setup.resume_revision)
        profile = {}
        for name, limit in (("projects", 8), ("experiences", 6), ("skills", 24)):
            profile[name] = [
                {field: hide_contacts(value[:1200]) if isinstance(value, str) else value
                 for field, value in item.model_dump(exclude={"evidence"}).items()}
                for item in getattr(resume.parsed_data, name)[:limit]
            ]
        session_id = "interview_" + uuid4().hex
        row = InterviewSession(
            id=session_id, thread_id=uuid4().hex, user_id=user_id, request_id=setup.request_id,
            chat_session_id=setup.chat_session_id, resume_id=resume.resume_id, resume_revision=resume.revision,
            role=hide_contacts(setup.role), mode=setup.mode, interview_type=setup.interview_type,
            question_count=setup.question_count, status="paused",
            input_data={"resume": profile, "jd": hide_contacts(setup.jd_text), "topic": setup.topic},
        )
        session_id = repository.create(row)
        return self.visit(session_id, user_id, model, initialize=True)

    def visit(self, interview_id, user_id, model, *, action=None, initialize=False):
        repository = self.repository(user_id)
        # PostgreSQL locks the interview row. SQLite's test-only row locking is process local.
        if self.database.engine.dialect.name == "sqlite":
            with self.sqlite_lock:
                return self._visit(repository, interview_id, model, action, initialize)
        return self._visit(repository, interview_id, model, action, initialize)

    def _visit(self, repository, interview_id, model, action, initialize):
        # Initial saver migration can build indexes concurrently. Finish the
        # ownership read before opening the saver, then lock the row to run.
        with self.database.transaction() as sql:
            repository.get(sql, interview_id)
        with self.checkpoints.open() as saver, self.database.transaction() as sql:
            row = repository.get(sql, interview_id, lock=True)
            graph = InterviewCoachAgent.session_graph(
                saver, self.database, self.settings, model, repository.user_id,
                time.monotonic() + self.settings.parse_budget_seconds,
            )
            config = {"configurable": {"thread_id": row.thread_id}, "recursion_limit": 24}
            snapshot = graph.get_state(config)
            state = snapshot.values
            message = None
            try:
                if action:
                    self.validate_action(row, snapshot, action)
                    if action.kind == "retry":
                        if not state:
                            graph.invoke(self.seed(row), config, durability="sync")
                        elif snapshot.next and not snapshot.interrupts:
                            graph.invoke(None, config, durability="sync")
                    else:
                        command = Command(resume={"kind": action.kind, "answer": action.answer,
                                                  "now": utc_now().isoformat()})
                        graph.invoke(command, config, durability="sync")
                elif initialize and not state:
                    graph.invoke(self.seed(row), config, durability="sync")
            except AppError as error:
                if error.status in {409, 422} and error.code.startswith("INTERVIEW_"):
                    raise
                message = "这一阶段暂时无法完成，可以重试。已提交的进度会保留。"
                self.diagnose(error, interview_id, "workflow")
            if action or initialize:
                snapshot = graph.get_state(config)
                state = snapshot.values

            checkpoint_id = snapshot.config["configurable"].get("checkpoint_id")
            version = [row.thread_id, checkpoint_id]
            cache = self.memory
            cached = cache.read("work", repository.user_id, "interview", row.id,
                version=version, schema=InterviewWork) if cache and not action and not initialize and checkpoint_id else None
            if cached is None or cached.thread_id != row.thread_id or cached.status != row.status:
                repository.sync(sql, row, state)
            try:
                report = repository.save_report(sql, row, state)
            except (AppError, OSError) as error:
                if isinstance(error, AppError) and error.code != "INTERVIEW_PDF_FAILED":
                    raise
                self.diagnose(error, interview_id, "pdf")
                message = "报告评价已保存，PDF 暂时无法生成，可以重试。"
                report = None
            view = self.view(row, snapshot, report, message)
            work = InterviewWork(
                thread_id=row.thread_id,
                current_question_id=repository.question_id(row, view.current_number - 1) if view.current_number else None,
                completed_questions=min(row.question_count, state.get("position", 0) + bool(state.get("question_review"))),
                status=row.status,
            )
        if cache and checkpoint_id:
            if view.status == "completed":
                cache.delete("work", repository.user_id, "interview", interview_id)
            else:
                cache.write("work", repository.user_id, "interview", interview_id, version=version, payload=work)
        return view

    @staticmethod
    def seed(row):
        return {**row.input_data, "role": row.role, "mode": row.mode, "interview_type": row.interview_type,
                "question_count": row.question_count, "status": "paused", "token": row.request_id}

    @staticmethod
    def diagnose(error, interview_id, stage):
        code = error.code if isinstance(error, AppError) else "INTERVIEW_PDF_FAILED"
        logger.warning("interview_failed interview_id=%s stage=%s code=%s", interview_id, stage, code)
        record_error(code, stage=f"interview_{stage}", exception=error)

    @staticmethod
    def validate_action(row, snapshot, action):
        state = snapshot.values
        if action.token != state.get("token", row.request_id):
            raise AppError(409, "INTERVIEW_STALE_ACTION", "面试进度已更新，请重新加载当前题目。")
        if action.kind == "retry":
            return
        if not snapshot.interrupts or row.status == "completed":
            raise AppError(409, "INTERVIEW_ACTION_UNAVAILABLE", "当前步骤暂时无法执行，请刷新或重试。")
        status = state["status"]
        started = bool(state.get("started_at"))
        allowed = {"end"}
        if status == "paused":
            allowed.add("resume" if started else "start")
        elif status == "in_progress":
            allowed.add("pause")
            if state.get("question_review"):
                allowed.add("next")
            elif active_prompt(state):
                allowed.update(("answer", "skip"))
        if action.kind not in allowed:
            raise AppError(409, "INTERVIEW_ACTION_UNAVAILABLE", "当前面试状态不支持这项操作。")

    @staticmethod
    def view(row, snapshot, report, message):
        state = snapshot.values
        waiting = bool(snapshot.interrupts)
        needs_retry = not state or bool(snapshot.next and not waiting) or bool(state.get("report") and report is None)
        in_progress = row.status == "in_progress"
        review = state.get("question_review") if in_progress and waiting else None
        current = active_prompt(state) if in_progress and waiting and not review else None
        turns = state.get("turns") or []
        feedback = (turns[-1]["evaluation"] if turns else None) if row.mode == "practice" else None
        summary = None
        if report:
            details = report.details
            summary = InterviewReportSummary(
                score=details["score"], overview=details["overview"], weak_points=details["weak_points"],
                pdf_url=f"/api/interviews/{row.id}/report.pdf",
            )
        if needs_retry and message is None:
            message = "上一步还未完成，已保存的进度可以继续。"
        return InterviewView(
            **Interviews.list_item(row).model_dump(), token=state.get("token", row.request_id),
            chat_session_id=row.chat_session_id,
            prepared=bool(state.get("questions")), started=bool(state.get("started_at")),
            current_number=state["position"] + 1 if current else None, prompt=current["prompt"] if current else None,
            question_kind=question_at(state)["kind"] if current else None,
            followup_index=state.get("followup_index", 0) if current else 0,
            elapsed_seconds=elapsed(state, utc_now()), report=summary, feedback=feedback,
            question_review=review,
            needs_retry=needs_retry, message=message,
        )

    @staticmethod
    def list_item(row):
        return InterviewListItem(id=row.id, role=row.role, mode=row.mode, interview_type=row.interview_type,
                                 status=row.status, question_count=row.question_count, updated_at=row.updated_at)

    def download(self, interview_id, user_id):
        repository = self.repository(user_id)
        with self.database.transaction() as sql:
            row = repository.get(sql, interview_id)
            report = sql.get(InterviewReport, row.id)
            if report is None:
                raise AppError(404, "INTERVIEW_REPORT_NOT_READY", "面试报告尚未生成。")
            path = repository.path(report.pdf_key)
            if not path.is_file():
                raise AppError(404, "INTERVIEW_REPORT_NOT_READY", "报告文件暂不可用，请重新打开面试恢复。")
            return path

    def learning_plan(self, interview_id, user_id, model):
        with self.database.transaction() as sql:
            row = self.repository(user_id).get(sql, interview_id, lock=True)
            report = sql.get(InterviewReport, row.id)
            if report is None:
                raise AppError(409, "INTERVIEW_REPORT_NOT_READY", "请先完成面试并生成报告。")
            if report.details["score"] is None:
                raise AppError(409, "INTERVIEW_NO_EVALUATION", "这场面试没有已评估的回答，暂时无法制定针对性计划。")
            if report.learning_plan is None:
                with observe("agent.career_agent", specialist="career_agent"):
                    report.learning_plan = CareerAgent.plan_from_interview(
                        model, report.details, deadline=time.monotonic() + self.settings.parse_budget_seconds,
                    ).model_dump()
            return report.learning_plan
