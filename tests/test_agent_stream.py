"""Streaming chat exercises the actual graph and HTTP event protocol."""

import asyncio
import json

import httpx
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app.core.agent_model import AgentModel
from app.core.agent_stream import EventParser
from conftest import JD
from test_agent import add_resume
from test_frontend import authenticated_page


STREAM_HEADERS = {"Accept": "text/event-stream"}


def frame(delta, finish=None):
    return ("data: " + json.dumps({"choices": [{"delta": delta, "finish_reason": finish}]},
                                  ensure_ascii=False) + "\n\n").encode()


def completion(*chunks, finish="stop"):
    return httpx.Response(200, headers={"content-type": "text/event-stream"},
                          content=b"".join(frame(chunk) for chunk in chunks) + frame({}, finish) + b"data: [DONE]\n\n")


def events(text):
    parser = EventParser()
    return [(event, json.loads(data)) for line in text.splitlines()
            if (parsed := parser.feed(line)) for event, data in [parsed]]


def install_model(application, respond):
    def handler(request):
        return respond(json.loads(request.content))
    application.state.agent_model = AgentModel(application.state.settings, httpx.MockTransport(handler))


def test_stream_text_trace_and_saved_history(client, application):
    exporter = InMemorySpanExporter()
    tracer_provider = TracerProvider(shutdown_on_exit=False)
    tracer_provider.add_span_processor(SimpleSpanProcessor(exporter))
    application.state.trace_tracer = tracer_provider.get_tracer("test")

    def respond(body):
        if body["stream"]:
            return completion({"role": "assistant"}, {"reasoning_content": "private reasoning"},
                              {"content": "你好，"}, {"content": "可以开始了。"})
        assert body["messages"][-2]["content"] == "你好，可以开始了。"
        return httpx.Response(200, json={"choices": [{"message": {"content": "继续"}}]})

    install_model(application, respond)
    response = client.post("/api/agent/chat", json={"message": "你好"}, headers=STREAM_HEADERS)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert "private reasoning" not in response.text
    messages = events(response.text)
    assert [item["text"] for event, item in messages if event == "delta"] == ["你好，", "可以开始了。"]
    event, final = messages[-1]
    assert event == "done"
    result = final["result"]
    assert result["answer"] == "你好，可以开始了。"
    spans = exporter.get_finished_spans()
    root = next(span for span in spans if span.name == "agent.chat")
    assert result["trace_id"] == f"{root.context.trace_id:032x}"
    assert any(span.name == "final_result" and span.attributes["langfuse.observation.metadata.outcome"] == "completed"
               for span in spans)
    followup = client.post("/api/agent/chat", json={"message": "继续", "session_id": result["session_id"]})
    assert followup.json()["answer"] == "继续"


def test_stream_assembles_tool_arguments_and_holds_resume_answer_for_validation(client, application):
    context = add_resume(application)

    def respond(body):
        assert body["stream"]
        if body["messages"][-1]["role"] == "tool":
            assert json.loads(body["messages"][-1]["content"])["data"]["projects"][0]["title"] == "API"
            return completion({"content": "项目使用 "}, {"content": "FastAPI。"})
        return completion({"content": "我先读取"}, {"tool_calls": [
            {"index": 0, "id": "call_0", "function": {"name": "read_resume", "arguments": '{"section":'}}]},
            {"tool_calls": [{"index": 0, "function": {"arguments": '"projects"}'}}]}, finish="tool_calls")

    install_model(application, respond)
    response = client.post("/api/agent/chat", json={"message": "总结我的项目", **context}, headers=STREAM_HEADERS)
    messages = events(response.text)
    assert [event for event, _ in messages].count("reset") == 1
    assert any(event == "progress" and data["message"] == "读取简历" for event, data in messages)
    assert [data["text"] for event, data in messages if event == "delta"] == ["我先读取"]
    assert '"arguments"' not in response.text  # completed tool summaries still accompany the result
    result = messages[-1][1]["result"]
    assert result["answer"] == "项目使用 FastAPI。"
    assert result["tool_steps"][0]["status"] == "success"


def test_resume_version_conflict_does_not_publish_stale_answer(client, application):
    context = add_resume(application)

    def respond(body):
        if body["messages"][-1]["role"] == "tool":
            record = application.state.store.get(context["resume_id"], "resume")
            application.state.store.replace(context["resume_id"], record.response, context["resume_revision"])
            return completion({"content": "旧版本结论"})
        return completion({"tool_calls": [{"index": 0, "id": "call_0", "function": {
            "name": "read_resume", "arguments": '{"section":"projects"}'}}]}, finish="tool_calls")

    install_model(application, respond)
    response = client.post("/api/agent/chat", json={"message": "总结我的项目", **context}, headers=STREAM_HEADERS)
    messages = events(response.text)
    assert "旧版本结论" not in response.text
    assert messages[-1][0] == "error"
    assert messages[-1][1]["code"] == "RESUME_VERSION_CONFLICT"
    assert not application.state.agent_sessions._items


def test_incomplete_stream_reports_error_and_releases_new_session(client, application):
    install_model(application, lambda _: httpx.Response(200, headers={"content-type": "text/event-stream"},
                                                        content=frame({"content": "未完成"})))
    response = client.post("/api/agent/chat", json={"message": "你好"}, headers=STREAM_HEADERS)
    messages = events(response.text)
    assert messages[-1][0] == "error"
    assert messages[-1][1]["code"] == "LLM_OUTPUT_INVALID"
    assert not application.state.agent_sessions._items


def test_plan_stream_publishes_step_status_and_complete_structured_results(client, application):
    context = add_resume(application)
    response = client.post("/api/agent/chat", json={"message": "给我修改建议和学习计划：" + JD, **context},
                           headers=STREAM_HEADERS)
    messages = events(response.text)
    finished = [data for event, data in messages if event == "progress" and data["key"].startswith("plan:")
                and data["status"] == "completed"]
    assert {data["message"] for data in finished} == {"简历修改建议", "学习计划"}
    assert {item["kind"] for item in messages[-1][1]["result"]["advice_results"]} == {"resume", "learning"}


async def run_asgi_stream(application, on_delta, *, payload=None, event_name="delta"):
    incoming = asyncio.Queue()
    await incoming.put({"type": "http.request", "body": json.dumps(payload or {"message": "hello"}).encode(), "more_body": False})
    parts = []

    async def send(message):
        if message["type"] == "http.response.body":
            body = message.get("body", b"")
            parts.append(body)
            if body.startswith(f"event: {event_name}\n".encode()):
                await on_delta(incoming)

    scope = {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1",
        "method": "POST", "scheme": "http", "path": "/api/agent/chat", "root_path": "", "query_string": b"",
        "headers": [(b"content-type", b"application/json"), (b"accept", b"text/event-stream")],
        "client": ("127.0.0.1", 12345), "server": ("localhost", 8000),
    }
    await asyncio.wait_for(application(scope, incoming.get, send), timeout=5)
    return events(b"".join(parts).decode())


def test_delta_is_delivered_before_upstream_finishes(application):
    async def exercise():
        received = asyncio.Event()

        class PausingStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield frame({"content": "first"})
                await received.wait()
                yield frame({"content": " second"}) + frame({}, "stop") + b"data: [DONE]\n\n"

        install_model(application, lambda _: httpx.Response(200, headers={"content-type": "text/event-stream"},
                                                            stream=PausingStream()))

        async def on_delta(_):
            received.set()

        messages = await run_asgi_stream(application, on_delta)
        assert messages[-1][1]["result"]["answer"] == "first second"

    asyncio.run(exercise())


def test_disconnect_cancels_model_and_releases_session(application):
    async def exercise():
        closed = asyncio.Event()

        class WaitingStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield frame({"content": "first"})
                await asyncio.Event().wait()

            async def aclose(self):
                closed.set()

        install_model(application, lambda _: httpx.Response(200, headers={"content-type": "text/event-stream"},
                                                            stream=WaitingStream()))

        async def on_delta(incoming):
            await incoming.put({"type": "http.disconnect"})

        await run_asgi_stream(application, on_delta)
        assert closed.is_set()
        assert not application.state.agent_sessions._items

    asyncio.run(exercise())


def test_streamlit_consumes_sse_and_saves_final_message(frontend_requests, application):
    install_model(application, lambda body: completion({"content": "你好"}, {"content": "，欢迎使用。"}))
    page = authenticated_page()
    page.button(key="nav_agent").click().run()
    page.chat_input[0].set_value("你好").run()
    assert not page.exception
    assert len(page.chat_message) == 2
    assert page.session_state["agent_messages"][-1]["content"] == "你好，欢迎使用。"
    assert "agent_pending_request" not in page.session_state
