"""Advice previews are emitted from complete, reference-checked JSON items."""

import asyncio
import json
from threading import Event

import httpx

from app.core.llm import ModelClient
from conftest import JD
from test_agent import add_resume
from test_advice_tools import advice_agent
from test_agent_stream import STREAM_HEADERS, completion, events, frame, run_asgi_stream
from test_frontend import authenticated_page
from test_plan_checkpoint import BossResults, pause_search
from test_persistence import account


def install_analysis(application, respond):
    calls = []

    def handler(request):
        body = json.loads(request.content)
        assert body["stream"] is True
        calls.append(body)
        return respond(body)

    application.state.model = ModelClient(application.state.settings, httpx.MockTransport(handler))
    return calls


def edit(target, jd="j1", sources=None):
    return {"priority": "高", "target": target, "reason": "核对已有实践。", "action": '补充实际职责，例如 "API {接口}"。',
            "source_ids": sources or [], "jd_source_id": jd}


def learning(topic, jd="j1"):
    return {"priority": "高", "topic": topic, "task": "完成可执行练习。", "deliverable": "测试记录", "jd_source_id": jd}


def dump(data):
    return json.dumps(data, ensure_ascii=False)


def preview_results(messages):
    return [data["results"] for event, data in messages if event == "advice"]


def question(context):
    return {"message": "给我修改建议和学习计划：" + JD, **context}


def test_advice_items_arrive_before_model_finishes_and_combined_analysis_runs_once(application):
    context = add_resume(application)
    first_received = Event()
    first = dump(edit("项目经历", sources=["r1"]))
    second = dump(edit("课程实践"))
    bad = dump(edit("无效建议", jd="missing"))
    plan = dump(learning("Python 练习"))

    class WaitingStream(httpx.SyncByteStream):
        def __iter__(self):
            # Deliver the closing brace separately from the rest of the item.
            yield frame({"content": '{"overview":"分析","resume_suggestions":[' + first[:-1]})
            assert not first_received.is_set()
            yield frame({"content": first[-1:]})
            assert first_received.wait(3), "first advice item was buffered until the end"
            yield frame({"content": "," + bad + "," + second + '],"learning_suggestions":[' + plan})
            yield frame({"content": '],"warnings":[]}'}) + frame({}, "stop") + b"data: [DONE]\n\n"

    calls = install_analysis(application, lambda _: httpx.Response(200, headers={"content-type": "text/event-stream"},
                                                                   stream=WaitingStream()))

    async def receive_preview(_):
        first_received.set()

    messages = asyncio.run(run_asgi_stream(application, receive_preview, payload=question(context), event_name="advice"))
    assert len(calls) == 1
    previews = preview_results(messages)
    assert [sum(len(item["resume_suggestions"]) + len(item["learning_suggestions"]) for item in batch)
            for batch in previews] == [1, 2, 3]
    assert previews[0][0]["resume_suggestions"][0]["original_quote"]
    assert "无效建议" not in dump(previews)
    final = {result["kind"]: result for result in messages[-1][1]["result"]["advice_results"]}
    assert final["resume"]["resume_suggestions"] == previews[-1][0]["resume_suggestions"]
    assert final["learning"]["learning_suggestions"] == previews[-1][1]["learning_suggestions"]


def test_invalid_attempt_clears_preview_before_retry(client, application):
    context = add_resume(application)
    attempt = 0

    def respond(_):
        nonlocal attempt
        attempt += 1
        if attempt == 1:
            return completion({"content": '{"resume_suggestions":[' + dump(edit("旧建议")) + "]}"})
        return completion({"content": dump({"overview": "新结果", "resume_suggestions": [edit("新建议")]})})

    install_analysis(application, respond)
    advice_agent(application, ["suggest_resume_changes"], {"jd_text": JD})
    messages = events(client.post("/api/agent/chat", json={"message": "请按以下JD提出修改建议：" + JD, **context},
                                  headers=STREAM_HEADERS).text)
    previews = preview_results(messages)
    assert previews[0][0]["resume_suggestions"][0]["target"] == "旧建议"
    assert previews[1] == []
    assert previews[2][0]["resume_suggestions"][0]["target"] == "新建议"
    assert messages[-1][1]["result"]["advice_results"][0]["resume_suggestions"][0]["target"] == "新建议"


def test_independent_learning_plan_streams_items_in_order(client, application):
    context = add_resume(application)
    install_analysis(application, lambda _: completion({"content": '{"overview":"学习方向","learning_suggestions":['
        + dump(learning("基础练习"))}, {"content": "," + dump(learning("项目实践")) + "]}"}))
    advice_agent(application, ["create_learning_plan"], {"target_role": "Python 后端工程师"})
    response = client.post("/api/agent/chat", json={"message": "针对Python后端工程师制定学习计划", **context},
                           headers=STREAM_HEADERS)
    messages = events(response.text)
    previews = preview_results(messages)
    assert [[item["topic"] for item in batch[0]["learning_suggestions"]] for batch in previews] == [
        ["基础练习"], ["基础练习", "项目实践"],
    ]
    assert all(batch[0]["kind"] == "learning" for batch in previews)
    assert messages[-1][1]["result"]["advice_results"][0]["learning_suggestions"] == previews[-1][0]["learning_suggestions"]


def test_resume_change_clears_advice_preview(client, application):
    context = add_resume(application)

    class ChangingStream(httpx.SyncByteStream):
        def __iter__(self):
            yield frame({"content": '{"overview":"分析","resume_suggestions":[' + dump(edit("原版本建议"))})
            record = application.state.store.get(context["resume_id"], "resume")
            application.state.store.replace(context["resume_id"], record.response, context["resume_revision"])
            yield frame({"content": "," + dump(edit("版本变化后的建议")) + "]}"})
            yield frame({}, "stop") + b"data: [DONE]\n\n"

    install_analysis(application, lambda _: httpx.Response(200, headers={"content-type": "text/event-stream"},
                                                            stream=ChangingStream()))
    advice_agent(application, ["suggest_resume_changes"], {"jd_text": JD})
    messages = events(client.post("/api/agent/chat", json={"message": "请按以下JD提出修改建议：" + JD, **context},
                                  headers=STREAM_HEADERS).text)
    previews = preview_results(messages)
    assert previews[0][0]["resume_suggestions"][0]["target"] == "原版本建议"
    assert previews[-1] == []
    assert "版本变化后的建议" not in dump(previews)
    assert not messages[-1][1]["result"]["advice_results"]
    assert messages[-1][1]["result"]["tool_steps"][0]["code"] == "RESUME_VERSION_CONFLICT"


def test_disconnected_advice_stream_releases_session_and_stops_publishing(application):
    context = add_resume(application)
    release, closed = Event(), Event()

    class WaitingStream(httpx.SyncByteStream):
        def __iter__(self):
            yield frame({"content": '{"overview":"分析","resume_suggestions":[' + dump(edit("第一条"))})
            assert release.wait(3)
            yield frame({"content": "," + dump(edit("第二条")) + '],"learning_suggestions":[]}'})
            yield frame({}, "stop") + b"data: [DONE]\n\n"

        def close(self):
            closed.set()

    install_analysis(application, lambda _: httpx.Response(200, headers={"content-type": "text/event-stream"},
                                                            stream=WaitingStream()))

    async def exercise():
        async def disconnect(incoming):
            await incoming.put({"type": "http.disconnect"})

        try:
            messages = await run_asgi_stream(application, disconnect, payload=question(context), event_name="advice")
            assert not application.state.agent_sessions._items
            assert "第二条" not in dump(messages)
        finally:
            release.set()
            assert await asyncio.to_thread(closed.wait, 3)

    asyncio.run(exercise())


def test_advice_stream_renders_both_cards_in_frontend(frontend_requests, application):
    context = add_resume(application)
    install_analysis(application, lambda _: completion({"content": dump({"overview": "分析",
        "resume_suggestions": [edit("项目经历")], "learning_suggestions": [learning("Python 练习")]})}))
    page = authenticated_page()
    page.session_state["resume"] = application.state.store.get(context["resume_id"], "resume").response.model_dump()
    page.button(key="nav_agent").click().run()
    page.chat_input[0].set_value(question(context)["message"]).run()
    assert not page.exception
    assert {result["kind"] for result in page.session_state["agent_messages"][-1]["advice_results"]} == {"resume", "learning"}
    assert any("项目经历" in item.value for item in page.markdown)
    assert any("Python 练习" in item.value for item in page.markdown)


def test_reconnected_boss_plan_streams_advice(persistent_app):
    from fastapi.testclient import TestClient

    with TestClient(persistent_app) as client:
        account(client)
        session, query, _ = pause_search(persistent_app, client)
        persistent_app.state.boss_jobs = BossResults(1)
        install_analysis(persistent_app, lambda _: completion({"content": dump({"overview": "分析",
            "resume_suggestions": [edit("项目经历")]})}))
        response = client.post(f"/api/agent/sessions/{session}/boss/resume", json=query, headers=STREAM_HEADERS)
        messages = events(response.text)
        assert preview_results(messages)[0][0]["resume_suggestions"][0]["target"] == "项目经历"
        assert messages[-1][0] == "done"
        assert messages[-1][1]["result"]["plan"][1]["status"] == "completed"
