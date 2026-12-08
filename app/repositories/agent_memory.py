"""Bounded, expiring chat sessions with one active request per session."""

from copy import deepcopy
from dataclasses import dataclass, field
from threading import RLock
import time
from uuid import uuid4

from app.core.errors import AppError


@dataclass
class ChatSession:
    context: tuple
    messages: list = field(default_factory=list)
    touched: float = field(default_factory=time.monotonic)
    busy: bool = False


class AgentMemory:
    def __init__(self, capacity: int, ttl: int):
        self.capacity, self.ttl = capacity, ttl
        self._items: dict[str, ChatSession] = {}
        self._lock = RLock()

    def begin(self, session_id: str | None, context: tuple):
        with self._lock:
            now = time.monotonic()
            for key, value in list(self._items.items()):
                if not value.busy and now - value.touched >= self.ttl:
                    del self._items[key]
            if session_id:
                session = self._items.get(session_id)
                if session is None:
                    raise AppError(404, "AGENT_SESSION_NOT_FOUND", "对话已过期或后端已重启，请新建对话。")
                if session.busy:
                    raise AppError(409, "AGENT_SESSION_BUSY", "当前对话正在处理中，请等待完成。")
            else:
                if len(self._items) >= self.capacity:
                    raise AppError(503, "AGENT_STORE_FULL", "临时对话已满，请稍后重试或清理旧对话。")
                session_id = "chat_" + uuid4().hex
                session = self._items[session_id] = ChatSession(context=context)
            if context is None:
                context = session.context
            reset = session.context != context
            history = [] if reset else deepcopy(session.messages)
            session.busy = True
            return session_id, history, reset

    def pending_plan(self, session_id):
        with self._lock:
            messages = self._items[session_id].messages
            return deepcopy(messages[-1].additional_kwargs.get("pending_plan")) if messages else None

    def finish(self, session_id: str, context: tuple | None, messages: list | None, *, new_messages=2):
        with self._lock:
            session = self._items[session_id]
            if messages is not None:
                if context is not None:
                    session.context = context
                # Keep complete user/assistant turns; tool transcripts live only in a request.
                session.messages = deepcopy(messages[-24:])
            session.touched, session.busy = time.monotonic(), False
            if messages is None and not session.messages:
                del self._items[session_id]

    def delete(self, session_id: str):
        with self._lock:
            session = self._items.get(session_id)
            if session and session.busy:
                raise AppError(409, "AGENT_SESSION_BUSY", "对话仍在处理中，请稍后再清理。")
            self._items.pop(session_id, None)
