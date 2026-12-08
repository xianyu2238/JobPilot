"""Owner-scoped job/analysis history and durable chat with expiring request leases."""

import json
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo
from uuid import uuid4

from langchain_core.messages import AIMessage, HumanMessage
from sqlalchemy import delete, or_, select, update

from app.core.errors import AppError
from app.models.base import utc_now
from app.models.knowledge import KnowledgeDocument
from app.models.persistence import Analysis, ChatMessage, ChatSession, Job, Resume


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
                    description=card.get("requirements", ""), source_url=card.get("source_url"),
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
            query = select(ChatSession).where(ChatSession.user_id == self.user_id)
            query = date_range(query, ChatSession.updated_at, since, until)
            if q:
                query = query.where(ChatSession.title.contains(q, autoescape=True))
            rows = session.scalars(query.order_by(ChatSession.updated_at.desc(), ChatSession.id).offset(offset).limit(limit))
            return [{"id": row.id, "title": row.title, "updated_at": row.updated_at.isoformat()} for row in rows]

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
            return {"id": row.id, "title": row.title, "messages": result}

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


class AgentSessions:
    def __init__(self, db, user_id, timeout):
        self.db, self.user_id, self.timeout = db, user_id, timeout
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
                epoch = uuid4().hex if reset or not row.context else row.context[-1]
                recent = list(session.scalars(select(ChatMessage).where(ChatMessage.session_id == row.id, ChatMessage.user_id == self.user_id)
                    .order_by(ChatMessage.sequence.desc()).limit(24)))
                history = [] if reset else [
                    (HumanMessage if item.role == "user" else AIMessage)(content=item.content, additional_kwargs=item.details)
                    for item in reversed(recent) if item.details.get("context_epoch") == epoch
                ]
            else:
                row = ChatSession(user_id=self.user_id, lease_token=token, lease_expires_at=now + timedelta(seconds=self.timeout + 30))
                session.add(row)
                session.flush()
                reset, epoch, history = False, uuid4().hex, []
            self.leases[row.id] = (token, epoch)
            return row.id, history, reset

    def pending_plan(self, session_id):
        with self.db.transaction() as session:
            details = session.scalar(select(ChatMessage.details).where(
                ChatMessage.session_id == session_id, ChatMessage.user_id == self.user_id, ChatMessage.role == "assistant",
                ChatMessage.details["interview_result"].as_string().is_(None),
            ).order_by(ChatMessage.sequence.desc()).limit(1))
            return details.get("pending_plan") if details else None

    def finish(self, session_id, context, messages, *, new_messages=2):
        token, epoch = self.leases.pop(session_id)
        with self.db.transaction() as session:
            # Compare-and-update prevents a late old worker from committing over a new lease.
            claimed = session.execute(update(ChatSession).where(ChatSession.id == session_id, ChatSession.user_id == self.user_id,
                ChatSession.lease_token == token).values(lease_token=None, lease_expires_at=None))
            if claimed.rowcount != 1:
                raise AppError(409, "AGENT_SESSION_BUSY", "本轮对话处理状态已变化，请重新加载。")
            row = session.get(ChatSession, session_id)
            if messages is not None:
                last = session.scalar(select(ChatMessage.sequence).where(ChatMessage.session_id == session_id).order_by(ChatMessage.sequence.desc()).limit(1)) or 0
                for sequence, message in enumerate(messages[-new_messages:], last + 1):
                    session.add(ChatMessage(session_id=session_id, user_id=self.user_id, sequence=sequence,
                        role="user" if isinstance(message, HumanMessage) else "assistant", content=message.content,
                        details={**message.additional_kwargs, "context_epoch": epoch}))
                if last == 0:
                    row.title = messages[-2].content[:100]
                if context is not None:
                    row.context = json.loads(json.dumps(context)) + [epoch]
                row.updated_at = utc_now()
            elif not session.scalar(select(ChatMessage.id).where(ChatMessage.session_id == session_id).limit(1)):
                session.delete(row)

    def delete(self, session_id):
        with self.db.transaction() as session:
            row = session.scalar(select(ChatSession).where(ChatSession.id == session_id, ChatSession.user_id == self.user_id))
            if row is None:
                raise AppError(404, "AGENT_SESSION_NOT_FOUND", "对话不存在。")
            removed = session.execute(delete(ChatSession).where(ChatSession.id == session_id, ChatSession.user_id == self.user_id,
                or_(ChatSession.lease_token.is_(None), ChatSession.lease_expires_at <= utc_now())).execution_options(synchronize_session=False))
            if removed.rowcount != 1:
                raise AppError(409, "AGENT_SESSION_BUSY", "对话仍在处理中，请稍后删除。")
