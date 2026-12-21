"""Per-turn events shared by the model, graph and HTTP stream."""

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from functools import partial
import json
import re

import anyio


_events: ContextVar[asyncio.Queue | None] = ContextVar("agent_stream_events", default=None)
_preview: ContextVar[bool] = ContextVar("agent_stream_preview", default=False)


@contextmanager
def stream_events(queue):
    token = _events.set(queue)
    try:
        yield
    finally:
        _events.reset(token)


@contextmanager
def answer_preview(enabled):
    token = _preview.set(enabled)
    try:
        yield
    finally:
        _preview.reset(token)


def streaming():
    return _events.get() is not None


def wants_agent_stream(request):
    path = request.url.path
    agent_route = path == "/api/agent/chat" or bool(re.fullmatch(r"/api/agent/sessions/[^/]+/boss/resume", path))
    return request.method == "POST" and agent_route and any(
        value.split(";", 1)[0].strip().lower() == "text/event-stream"
        for value in request.headers.get("accept", "").split(",")
    )


async def emit(event, **data):
    if (queue := _events.get()) is not None:
        await queue.put((event, data))


def emit_from_thread(event, **data):
    anyio.from_thread.run(partial(emit, event, **data))


async def run_stream_worker(work, *args, **kwargs):
    """Let a synchronous model publish events and notice a cancelled turn."""
    with anyio.CancelScope() as scope:
        try:
            action = partial(work, *args, **kwargs, check_active=anyio.from_thread.check_cancelled)
            return await anyio.to_thread.run_sync(action, abandon_on_cancel=True)
        finally:
            scope.cancel()


async def progress(key, message, status="running"):
    await emit("progress", key=key, message=message, status=status)


async def preview(text):
    if _preview.get():
        await emit("delta", text=text)


def encode_event(event, data):
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


class EventParser:
    """Read SSE frames independently of HTTP chunk boundaries."""

    def __init__(self):
        self.event = "message"
        self.data = []

    def feed(self, line):
        if not line:
            result = (self.event, "\n".join(self.data)) if self.data else None
            self.event, self.data = "message", []
            return result
        field, _, value = line.partition(":")
        value = value.removeprefix(" ")
        if field == "event":
            self.event = value
        elif field == "data":
            self.data.append(value)
        return None
