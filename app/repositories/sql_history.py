"""Owner-scoped job/analysis history and durable chat with expiring request leases."""

import json
import logging
import re
import time as clock
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo
from uuid import uuid4

from langchain_core.messages import AIMessage, HumanMessage
from sqlalchemy import delete, or_, select, update
from sqlalchemy.exc import SQLAlchemyError

from app.core.errors import AppError
from app.models.base import utc_now
from app.models.knowledge import KnowledgeDocument
from app.models.persistence import Analysis, ChatMessage, ChatSession, Job, Resume
from app.models.agent_memory import MemoryNote
from app.repositories.conversation_memory import ConversationMemory, restored_messages
from app.schemas.memory import JobWork, PlanWork, ShortMemory
from app.services.resume_service import hide_contacts

logger = logging.getLogger("jobpilot.memory")
OPENING_TITLES = {"新对话", "日常问候", "你好", "您好", "嗨", "早上好", "晚上好", "你能做什么"}


def conversation_title(question, details):
    """Build a short topic from the task and its target without an extra model call."""
    offer = details.get("interview_offer")
    search = details.get("job_search_condition") or next(
        (step["boss_query"] for step in details.get("tool_steps", []) if step.get("boss_query")), None
    )
    intents = {item["intent"] for item in details.get("intent_trace", [])}
    advice = details.get("advice_results") or []
    if offer:
        title = f"{offer.get('role') or ''} 模拟面试"
    elif search:
        kind = {"internship": "实习", "fulltime": "全职"}.get(search.get("job_type"), "")
        task = "岗位搜索"
        if "resume_advice" in intents:
            task = "简历优化"
        elif "learning_plan" in intents:
            task = "学习计划"
        title = f"{search.get('city', '')} {search.get('keyword', '')} {kind} · {task}"
    elif advice:
        task = "简历优化" if advice[0]["kind"] == "resume" else "学习计划"
        if len(advice) > 1:
            task = "简历优化与学习计划"
        title = f"{advice[0]['target']} · {task}"
    elif "resume_read" in intents:
        title = "简历梳理 · " + next((word for word in ("项目经历", "实习经历", "技能", "教育背景") if word in question), "个人经历")
    else:
        # Older sessions stored the beginning of the first message as their title.
        title = re.sub(r"^(?:你好|您好|嗨)[，,！!。\s]+(?=.)", "", question.strip())
        title = re.sub(r"^(?:(?:请问|请|帮我|麻烦你|我想|给我|先|根据我的题库|从我的题库|查一下|搜索|找一下|找(?!回|到))[，, ]*)+", "", title)
        title = re.split(r"[。！？!?\n；;]|(?:然后|，再)", title, maxsplit=1)[0]
        if title in OPENING_TITLES:
            return "日常问候" if title != "新对话" else title
        if "knowledge" in intents:
            title = "题库 · " + title
    title = " ".join(hide_contacts(title).split()).strip(" ，,。")
    return (title[:25] + "…" if len(title) > 26 else title) or "新对话"


def date_range(query, column, since, until):
    if since and until and since > until:
        raise AppError(422, "INPUT_INVALID", "开始日期不能晚于结束日期。")
    zone = ZoneInfo("Asia/Shanghai")
    if since:
        query = query.where(column >= datetime.combine(since, time.min, zone).astimezone(timezone.utc))
    if until:
        query = query.where(column < datetime.combine(until + timedelta(days=1), time.min, zone).astimezone(timezone.utc))
    return query


class HistoryRepository:
    def __init__(self, db, user_id):
        self.db, self.user_id = db, user_id

    def save_cards(self, cards):
        with self.db.transaction() as session:
            for card in cards:
                session.add(Job(user_id=self.user_id, basis="job_card", title=card["title"],
                    description=card.get("job_description") or card.get("requirements", ""), source_url=card.get("source_url"),
                    city=card.get("location"), snapshot=card))

    def record_analysis(self, resume_id, revision, description, result, model_name, basis, title, source_url):
        with self.db.transaction() as session:
            resume = session.scalar(select(Resume).where(Resume.id == resume_id, Resume.user_id == self.user_id).with_for_update())
            if resume is None or resume.revision != revision:
                raise AppError(409, "RESUME_VERSION_CONFLICT", "个人信息已更新，本次分析未保存，请重新分析。")
            job = Job(user_id=self.user_id, basis=basis, title=title[:300], description=description, source_url=source_url)
            session.add(job)
            session.flush()
            analysis = Analysis(user_id=self.user_id, resume_id=resume_id, resume_revision=revision,
                                job_id=job.id, model_name=model_name, result=result)
            session.add(analysis)
            session.flush()
            return analysis.id

    def sessions(self, q="", offset=0, limit=20, since=None, until=None):
        with self.db.transaction() as session:
            query = select(ChatSession.id, ChatSession.title, ChatSession.updated_at).where(
                ChatSession.user_id == self.user_id,
                select(ChatMessage.id).where(ChatMessage.session_id == ChatSession.id).exists(),
            )
            query = date_range(query, ChatSession.updated_at, since, until)
            if q:
                query = query.where(ChatSession.title.contains(q, autoescape=True))
            rows = session.execute(query.order_by(ChatSession.updated_at.desc(), ChatSession.id).offset(offset).limit(limit))
            return [{"id": row.id, "title": conversation_title(row.title, {}), "updated_at": row.updated_at.isoformat()} for row in rows]

    def conversation(self, session_id, offset=0, limit=100):
        with self.db.transaction() as session:
            row = session.scalar(select(ChatSession).where(ChatSession.id == session_id, ChatSession.user_id == self.user_id))
            if row is None:
                raise AppError(404, "AGENT_SESSION_NOT_FOUND", "对话不存在。")
            # Most recent page, displayed in chronological order.
            messages = list(session.scalars(select(ChatMessage).where(ChatMessage.session_id == session_id, ChatMessage.user_id == self.user_id)
                .order_by(ChatMessage.sequence.desc()).offset(offset).limit(limit)))
            documents = {source["document_id"] for item in messages
                         for source in item.details.get("knowledge_sources", [])}
            active = set(session.scalars(select(KnowledgeDocument.id).where(
                KnowledgeDocument.user_id == self.user_id, KnowledgeDocument.status == "ready",
                KnowledgeDocument.id.in_(documents),
            ))) if documents else set()

            result = []
            for item in reversed(messages):
                details = {key: value for key, value in item.details.items() if key not in {"context_epoch", "pending_plan"}}
                if "knowledge_sources" in details:
                    details["knowledge_sources"] = [
                        {**source, "available": source["document_id"] in active}
                        for source in details["knowledge_sources"]
                    ]
                result.append({"role": item.role, "content": item.content, **details})
            return {"id": row.id, "title": conversation_title(row.title, {}), "messages": result,
                    "jd_text": row.context[3] if len(row.context or []) >= 5 else "",
                    "has_earlier": bool(messages and messages[-1].sequence > 1)}

    def analyses(self, q="", offset=0, limit=20, since=None, until=None):
        with self.db.transaction() as session:
            query = select(Analysis, Job.title, Resume.revision).join(Job, Job.id == Analysis.job_id).join(Resume, Resume.id == Analysis.resume_id).where(Analysis.user_id == self.user_id)
            query = date_range(query, Analysis.created_at, since, until)
            if q:
                query = query.where(Job.title.contains(q, autoescape=True))
            return [{"id": row.id, "title": title, "created_at": row.created_at.isoformat(), "stale": row.resume_revision != current}
                    for row, title, current in session.execute(query.order_by(Analysis.created_at.desc(), Analysis.id).offset(offset).limit(limit))]

    def analysis(self, analysis_id):
        with self.db.transaction() as session:
            found = session.execute(select(Analysis, Job, Resume.revision).join(Job, Job.id == Analysis.job_id)
                .join(Resume, Resume.id == Analysis.resume_id).where(Analysis.id == analysis_id, Analysis.user_id == self.user_id)).first()
            if found is None:
                raise AppError(404, "ANALYSIS_NOT_FOUND", "分析记录不存在。")
            row, job, revision = found
            return {"id": row.id, "resume_id": row.resume_id, "stale": row.resume_revision != revision,
                    "title": job.title, "basis": job.basis, "description": job.description, "source_url": job.source_url,
                    "created_at": row.created_at.isoformat(), "result": row.result}


@dataclass
class ChatLease:
    token: str
    epoch: str
    previous_epoch: str | None
    last: int
    state: dict
    snapshot: ShortMemory


class AgentSessions:
    def __init__(self, db, user_id, timeout, redis=None):
        self.db, self.user_id, self.timeout = db, user_id, timeout
        self.memory = ConversationMemory(user_id, redis)
        self.leases = {}

    def begin(self, session_id, context):
        normalized = json.loads(json.dumps(context))
        now, token = utc_now(), uuid4().hex
        with self.db.transaction() as session:
            if session_id:
                row = session.scalar(select(ChatSession).where(ChatSession.id == session_id, ChatSession.user_id == self.user_id))
                if row is None:
                    raise AppError(404, "AGENT_SESSION_NOT_FOUND", "对话不存在，请新建对话。")
                claimed = session.execute(update(ChatSession).where(ChatSession.id == session_id, ChatSession.user_id == self.user_id,
                    or_(ChatSession.lease_token.is_(None), ChatSession.lease_expires_at <= now)).values(
                        lease_token=token, lease_expires_at=now + timedelta(seconds=self.timeout + 30)).execution_options(synchronize_session=False))
                if claimed.rowcount != 1:
                    raise AppError(409, "AGENT_SESSION_BUSY", "当前对话正在处理中，请等待完成。")
                session.refresh(row)
                reset = context is not None and row.context[:-1] != normalized
                previous = row.context[-1] if row.context else None
                epoch = uuid4().hex if reset or not previous else previous
                state = dict(row.memory_state or {})
                last = state.get("last_sequence")
                if last is None:
                    last = session.scalar(self.memory.messages(row.id).with_only_columns(ChatMessage.sequence)
                                          .order_by(ChatMessage.sequence.desc()).limit(1)) or 0
                started = clock.perf_counter()
                snapshot = ShortMemory(messages=[]) if reset else self.memory.read(session, row, epoch, last)
                logger.debug("memory_context duration_ms=%.2f messages=%s reset=%s",
                             (clock.perf_counter() - started) * 1000, len(snapshot.messages), reset)
            else:
                row = ChatSession(user_id=self.user_id, lease_token=token, lease_expires_at=now + timedelta(seconds=self.timeout + 30))
                session.add(row)
                session.flush()
                reset, epoch, previous = False, uuid4().hex, None
                last, state, snapshot = 0, {}, ShortMemory(messages=[])
            self.leases[row.id] = ChatLease(token, epoch, previous, last, state, snapshot)
            return row.id, restored_messages(snapshot), reset

    def summary(self, session_id):
        return self.leases[session_id].snapshot.summary

    def latest_assistant(self, session_id):
        lease = self.leases[session_id]
        with self.db.transaction() as session:
            item = session.scalar(self.memory.messages(session_id).where(
                ChatMessage.sequence == lease.last, ChatMessage.role == "assistant",
                ChatMessage.details["context_epoch"].as_string() == lease.epoch,
            ))
            return AIMessage(content=item.content, additional_kwargs=item.details) if item else None

    def previous_jobs(self, session_id):
        lease = self.leases[session_id]
        if lease.previous_epoch != lease.epoch:
            return []
        redis = self.memory.redis
        sequence = lease.state.get("jobs")
        if sequence and redis:
            cached = redis.read("work", self.user_id, "job_search", f"{session_id}:{sequence}",
                                version=[lease.epoch, sequence], schema=JobWork)
            if cached is not None:
                return [card.model_dump(mode="json") for card in cached.cards]
        with self.db.transaction() as session:
            query = self.memory.messages(session_id).where(
                ChatMessage.details["context_epoch"].as_string() == lease.epoch,
                ChatMessage.details["job_cards"].as_string().is_not(None),
            )
            if sequence:
                query = query.where(ChatMessage.sequence == sequence)
            item = session.scalar(query.order_by(ChatMessage.sequence.desc()).limit(1))
            if item is None:
                return []
            lease.state["jobs"] = item.sequence
            self.memory.publish_jobs(session_id, lease.epoch, item.sequence, item.details)
            return [card.model_dump(mode="json") for card in self.memory.job_work(item.details, item.sequence).cards]

    def previous_advice(self, session_id):
        lease = self.leases[session_id]
        recent = lease.snapshot.messages
        if not recent:
            return []
        sequence = lease.state.get("advice")
        if sequence is not None and sequence < recent[0].sequence:
            return []
        with self.db.transaction() as session:
            query = self.memory.messages(session_id).with_only_columns(ChatMessage.details).where(
                ChatMessage.sequence >= recent[0].sequence,
                ChatMessage.details["context_epoch"].as_string() == lease.epoch,
                ChatMessage.details["advice_results"].as_string().is_not(None),
                ChatMessage.details["knowledge_scope"].as_string().is_(None),
            )
            if sequence is not None:
                query = query.where(ChatMessage.sequence == sequence)
            details = session.scalar(query.order_by(ChatMessage.sequence.desc()).limit(1))
            return details.get("advice_results", []) if details else []

    def pending_plan(self, session_id):
        lease = self.leases[session_id]
        sequence = lease.state.get("plan")
        if "plan" in lease.state and sequence is None:
            return None
        redis = self.memory.redis
        task_id = lease.state.get("plan_id") or str(sequence)
        work = redis.read("work", self.user_id, "resume_analysis", f"{session_id}:{task_id}",
                          version=sequence, schema=PlanWork) if redis and sequence else None
        with self.db.transaction() as session:
            query = self.memory.messages(session_id).where(
                ChatMessage.role == "assistant",
                ChatMessage.details["interview_result"].as_string().is_(None),
            )
            if sequence:
                query = query.where(ChatMessage.sequence == (work.sequence if work and work.sequence == sequence else sequence))
            item = session.scalar(query.order_by(ChatMessage.sequence.desc()).limit(1))
            checkpoint = item.details.get("pending_plan") if item else None
            if checkpoint:
                lease.state["plan"] = item.sequence
                lease.state["plan_id"] = checkpoint.get("task_id") or str(item.sequence)
                if redis and not work:
                    redis.write("work", self.user_id, "resume_analysis", f"{session_id}:{lease.state['plan_id']}",
                                version=item.sequence, payload=self.memory.plan_work(checkpoint, item.sequence))
            return checkpoint

    def finish(self, session_id, context, messages, *, new_messages=2):
        lease = self.leases.pop(session_id)
        epoch = lease.epoch
        appended = []
        with self.db.transaction() as session:
            # Compare-and-update prevents a late old worker from committing over a new lease.
            claimed = session.execute(update(ChatSession).where(ChatSession.id == session_id, ChatSession.user_id == self.user_id,
                ChatSession.lease_token == lease.token, ChatSession.lease_expires_at > utc_now())
                .values(lease_token=None, lease_expires_at=None))
            if claimed.rowcount != 1:
                raise AppError(409, "AGENT_SESSION_BUSY", "本轮对话处理状态已变化，请重新加载。")
            row = session.get(ChatSession, session_id)
            if messages is not None:
                for sequence, message in enumerate(messages[-new_messages:], lease.last + 1):
                    appended.append(ChatMessage(session_id=session_id, user_id=self.user_id, sequence=sequence,
                        role="user" if isinstance(message, HumanMessage) else "assistant", content=message.content,
                        details={**message.additional_kwargs, "context_epoch": epoch}))
                session.add_all(appended)
                if new_messages == 2 and (lease.last == 0 or row.title in OPENING_TITLES):
                    row.title = conversation_title(messages[-2].content, appended[-1].details)
                if context is not None:
                    row.context = json.loads(json.dumps(context)) + [epoch]
                state = dict(lease.state) if lease.previous_epoch == epoch else {
                    key: value for key, value in lease.state.items() if key in {"plan", "plan_id"}
                }
                snapshot = self.memory.advance(state, lease.snapshot, appended)
                row.memory_state = state
                row.updated_at = utc_now()
                self.save_note(session, appended[-1])
            elif not session.scalar(select(ChatMessage.id).where(ChatMessage.session_id == session_id).limit(1)):
                session.delete(row)
        if appended and self.memory.redis and self.memory.redis.client is not None:
            # Serialize publication with deletion and subsequent request claims.
            try:
                with self.db.transaction() as session:
                    current = session.scalar(select(ChatSession).where(ChatSession.id == session_id,
                        ChatSession.user_id == self.user_id).with_for_update())
                    if current and (current.memory_state or {}).get("last_sequence") == appended[-1].sequence:
                        self.memory.publish(session_id, epoch, appended[-1].sequence, snapshot, appended)
                        previous_plan_id = lease.state.get("plan_id")
                        if previous_plan_id and previous_plan_id != current.memory_state.get("plan_id"):
                            self.memory.redis.delete("work", self.user_id, "resume_analysis",
                                                     f"{session_id}:{previous_plan_id}")
            except SQLAlchemyError:
                logger.warning("memory_cache layer=short outcome=publish_check_failed")

    def save_note(self, session, message):
        tool_labels = {"search_boss_jobs": "岗位搜索", "suggest_resume_changes": "简历修改建议",
                       "create_learning_plan": "求职学习计划"}
        labels = [tool_labels[step["tool"]] for step in message.details.get("tool_steps", [])
                  if step.get("status") == "success" and step.get("tool") in tool_labels]
        if not labels or message.details.get("pending_plan") or message.details.get("knowledge_scope"):
            return
        cards = message.details.get("job_cards") or []
        if cards:
            labels.append("岗位 " + "、".join(card["title"] for card in cards))
        for result in message.details.get("advice_results", []):
            if result.get("basis") in {"role", "job_card"} and result.get("target"):
                labels.append("目标 " + result["target"])
        session.flush()
        session.add(MemoryNote(user_id=self.user_id, chat_message_id=message.id,
                               content=hide_contacts("；".join(labels))[:1200]))

    def delete(self, session_id):
        with self.db.transaction() as session:
            row = session.scalar(select(ChatSession).where(ChatSession.id == session_id, ChatSession.user_id == self.user_id))
            if row is None:
                raise AppError(404, "AGENT_SESSION_NOT_FOUND", "对话不存在。")
            removed = session.execute(delete(ChatSession).where(ChatSession.id == session_id, ChatSession.user_id == self.user_id,
                or_(ChatSession.lease_token.is_(None), ChatSession.lease_expires_at <= utc_now())).execution_options(synchronize_session=False))
            if removed.rowcount != 1:
                raise AppError(409, "AGENT_SESSION_BUSY", "对话仍在处理中，请稍后删除。")
        if redis := self.memory.redis:
            redis.delete("short", self.user_id, session_id)
            state = row.memory_state or {}
            if sequence := state.get("jobs"):
                redis.delete("work", self.user_id, "job_search", f"{session_id}:{sequence}")
            if task_id := state.get("plan_id"):
                redis.delete("work", self.user_id, "resume_analysis", f"{session_id}:{task_id}")
