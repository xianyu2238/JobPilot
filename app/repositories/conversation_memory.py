"""Project persisted messages into short-term and working memory."""

from langchain_core.messages import AIMessage, HumanMessage
from sqlalchemy import select

from app.models.persistence import ChatMessage
from app.schemas.memory import JobWork, PlanWork, RecentMessage, ShortMemory
from app.services.context_memory import session_facts
from app.services.resume_service import hide_contacts


def project_message(sequence, role, content, details):
    routing = {key: details[key] for key in ("resume_backed", "knowledge_scope", "intent_trace") if key in details}
    if details.get("tool_steps"):
        routing["tool_steps"] = [{"code": step["code"]} for step in details["tool_steps"] if step.get("code")]
    # Knowledge excerpts remain in history and are retrieved again when needed.
    text = "" if role == "assistant" and ("knowledge_scope" in details or details.get("memory_recall")) else hide_contacts(content)
    return RecentMessage(sequence=sequence, role=role, content=text, details=routing)


def restored_messages(snapshot):
    return [
        (HumanMessage if item.role == "user" else AIMessage)(
            content=item.content, additional_kwargs=item.details.model_dump(exclude_unset=True),
        )
        for item in snapshot.messages
    ]


class ConversationMemory:
    def __init__(self, owner, redis=None):
        self.owner = owner
        self.redis = redis
        self.window = redis.settings.memory_recent_turns if redis else 12

    def messages(self, session_id):
        return select(ChatMessage).where(ChatMessage.session_id == session_id, ChatMessage.user_id == self.owner)

    def recent(self, sql, session_id, epoch):
        scoped = self.messages(session_id).where(ChatMessage.details["context_epoch"].as_string() == epoch)
        starts = list(sql.scalars(scoped.with_only_columns(ChatMessage.sequence).where(ChatMessage.role == "user")
                                  .order_by(ChatMessage.sequence.desc()).limit(self.window)))
        if not starts:
            return []
        rows = sql.scalars(scoped.where(ChatMessage.sequence >= starts[-1]).order_by(ChatMessage.sequence))
        return [project_message(row.sequence, row.role, row.content, row.details) for row in rows]

    def read(self, sql, row, epoch, last):
        state = row.memory_state or {}
        version = [epoch, last, self.window]
        cached = self.redis.read("short", self.owner, row.id, version=version, schema=ShortMemory) if self.redis else None
        if cached is not None:
            return cached
        return ShortMemory(messages=self.recent(sql, row.id, epoch), summary=state.get("summary", {}),
                           last_agent=state.get("last_agent"), tasks=self.tasks(state))

    @staticmethod
    def tasks(state):
        return [f"{kind}:{state[field]}" for kind, field in (("job_search", "jobs"), ("resume_analysis", "plan_id"))
                if state.get(field)]

    def advance(self, state, snapshot, appended):
        messages = list(snapshot.messages)
        for item in appended:
            details = item.details
            messages.append(project_message(item.sequence, item.role, item.content, details))
            if item.role == "user":
                state["summary"] = session_facts({**state.get("summary", {}), **details.get("job_facts", {})},
                                                 hide_contacts(item.content))
                continue
            if "job_cards" in details:
                state["jobs"] = item.sequence
            if "advice_results" in details and "knowledge_scope" not in details:
                state["advice"] = item.sequence
            if "interview_result" not in details:
                checkpoint = details.get("pending_plan")
                state["plan"] = item.sequence if checkpoint else None
                state["plan_id"] = (checkpoint.get("task_id") or str(item.sequence)) if checkpoint else None
            state["last_agent"] = details.get("selected_agent", state.get("last_agent"))
        state["last_sequence"] = appended[-1].sequence
        positions = [index for index, message in enumerate(messages) if message.role == "user"]
        recent = messages[positions[-self.window]:] if len(positions) > self.window else messages
        return ShortMemory(messages=recent, summary=state.get("summary", {}),
                           last_agent=state.get("last_agent"), tasks=self.tasks(state))

    def job_work(self, details, sequence):
        query = details.get("boss_continuation") or details.get("job_search_condition") or next(
            (step["boss_query"] for step in details.get("tool_steps", []) if step.get("boss_query")), None,
        )
        descriptions = {"title", "company", "salary", "location", "experience", "education", "requirements", "job_description", "company_info"}
        cards = [{key: hide_contacts(value) if key in descriptions and isinstance(value, str) else value for key, value in card.items()}
                 for card in details["job_cards"]]
        return JobWork(sequence=sequence, condition=query, cards=cards)

    @staticmethod
    def plan_work(checkpoint, sequence):
        return PlanWork(sequence=sequence, resume_id=checkpoint.get("resume_id"),
                        resume_revision=checkpoint.get("resume_revision"),
                        steps={item["id"]: item["status"] for item in checkpoint["plan"]})

    def publish(self, session_id, epoch, version, snapshot, appended):
        if not self.redis:
            return
        self.redis.write("short", self.owner, session_id, version=[epoch, version, self.window], payload=snapshot)
        for item in appended:
            if "job_cards" in item.details:
                self.publish_jobs(session_id, epoch, item.sequence, item.details)
            if checkpoint := item.details.get("pending_plan"):
                task_id = checkpoint.get("task_id") or str(item.sequence)
                self.redis.write("work", self.owner, "resume_analysis", f"{session_id}:{task_id}",
                                 version=item.sequence, payload=self.plan_work(checkpoint, item.sequence))

    def publish_jobs(self, session_id, epoch, sequence, details):
        if self.redis:
            self.redis.write("work", self.owner, "job_search", f"{session_id}:{sequence}",
                             version=[epoch, sequence], payload=self.job_work(details, sequence))
