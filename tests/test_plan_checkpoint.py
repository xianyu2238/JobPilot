"""Durable clarification and job-result reuse across new app instances."""

import pytest
from fastapi.testclient import TestClient

from app.core.errors import AppError
from app.main import create_app
from app.schemas.jobs import JobSearchResult
from test_advice_tools import advice_model
from test_agent import provider
from test_boss_jobs import sample_jobs
from test_auth_frontend import login, new_page
from test_persistence import account


class BossResults:
    def __init__(self, count):
        self.count = count
        self.calls = []

    async def search(self, query):
        self.calls.append(query.model_dump())
        return JobSearchResult(**query.model_dump(), jobs=sample_jobs(self.count))


def create_resume(client):
    response = client.post("/api/resumes/manual", json={"skills": [{"name": "Python", "level": "applied"}]})
    assert response.status_code == 201, response.text
    return response.json()


class Disconnected:
    async def search(self, query):
        raise AppError(409, "BOSS_CONNECT_REQUIRED", "请先连接 BOSS 直聘。")


def pause_search(app, client):
    app.state.boss_jobs = Disconnected()
    resume = create_resume(client)
    initial = client.post("/api/agent/chat", json={
        "message": "帮我找上海 Python 后端实习，再根据我选的岗位帮我优化简历。",
        "resume_id": resume["resume_id"], "resume_revision": resume["revision"],
    }).json()
    assert [item["status"] for item in initial["plan"]] == ["needs_input", "skipped"]
    return initial["session_id"], initial["tool_steps"][0]["boss_query"], resume


@pytest.mark.parametrize("count", [0, 1, 3])
def test_boss_reconnect_continues_plan_once_after_restart(persistent_app, count):
    with TestClient(persistent_app) as client:
        token = account(client)["access_token"]
        session, query, _ = pause_search(persistent_app, client)
    app = create_app(persistent_app.state.settings)
    boss = BossResults(count)
    app.state.boss_jobs = boss
    analysis = advice_model(app)
    path = f"/api/agent/sessions/{session}/boss/resume"
    with TestClient(app, headers={"Authorization": "Bearer " + token}) as client:
        assert client.post(path, json={**query, "city": "杭州"}).status_code == 409
        response = client.post(path, json=query)
        assert response.status_code == 200, response.text
        result = response.json()
        assert client.post(path, json=query).json() == result
        history = client.get(f"/api/history/sessions/{session}").json()["messages"]
        assert len(history) == 3 and history[-1]["plan"] == result["plan"]
        assert "pending_plan" not in history[-1]
        assert result["plan"][0]["status"] == "completed"
        assert all(not step["boss_query"] for step in result["tool_steps"])
        assert len(result["job_cards"]) == count
        if not count:
            assert "调整搜索条件" in result["answer"]
            assert not result["pending_clarification"] and not analysis
        else:
            if count == 3:
                assert result["plan"][1]["status"] == "needs_input" and not analysis
                assert "选择" in result["pending_clarification"]
                result = client.post("/api/agent/chat", json={"session_id": session, "message": "我选第二个"}).json()
            assert result["plan"][1]["status"] == "completed"
            assert not result["pending_clarification"] and len(analysis) == 1
            assert result["advice_results"][0]["source_url"] == history[-1]["job_cards"][1 if count == 3 else 0]["source_url"]
        assert boss.calls == [query]


def test_boss_reconnect_checks_saved_resume_and_cancellation(persistent_app):
    with TestClient(persistent_app) as client:
        account(client)
        session, query, resume = pause_search(persistent_app, client)
        path = f"/api/agent/sessions/{session}/boss/resume"
        assert client.post(path, json=query).json()["code"] == "BOSS_CONNECT_REQUIRED"
        boss = BossResults(1)
        persistent_app.state.boss_jobs = boss
        changed = client.put(f"/api/resumes/{resume['resume_id']}", json={
            "expected_revision": resume["revision"], "parsed_data": {"skills": [{"name": "Go", "level": "applied"}]},
        })
        assert changed.status_code == 200, changed.text
        assert client.post(path, json=query).json()["code"] == "RESUME_VERSION_CONFLICT"
        client.post("/api/agent/chat", json={"session_id": session, "message": "取消计划"})
        assert client.post(path, json=query).json()["code"] == "BOSS_QUERY_CHANGED"
        assert not boss.calls


def test_boss_resume_page_asks_for_choice_then_renders_advice(page_backend, persistent_app, monkeypatch):
    import frontend.boss_connection as connection

    account(page_backend)
    create_resume(page_backend)
    page_backend.headers.pop("Authorization")
    persistent_app.state.boss_jobs = Disconnected()
    analysis = advice_model(persistent_app)
    request = connection.request

    def connected(base, method, path, **kwargs):
        if path == connection.PATH:
            return {"connected": True, "state": "connected", "operation_id": None}
        return request(base, method, path, **kwargs)

    monkeypatch.setattr(connection, "request", connected)
    page = new_page()
    login(page)
    page.button(key="nav_agent").click().run()
    page.chat_input[0].set_value("帮我找上海 Python 后端实习，再根据我选的岗位帮我优化简历。").run()
    boss = BossResults(3)
    persistent_app.state.boss_jobs = boss
    page.button(key="boss_resume").click().run()
    assert not page.exception and len(page.metric) == 3
    assert page.session_state.agent_messages[-1]["plan"][1]["status"] == "needs_input"
    assert any("选择" in item.value for item in page.info)
    page.chat_input[0].set_value("我选第二个").run()
    assert not page.exception and len(analysis) == len(boss.calls) == 1
    assert any(item.value == "简历修改建议" for item in page.subheader)
    assert not any(item.key == "boss_resume" for item in page.button)


def test_missing_city_resumes_from_a_fresh_app(persistent_app):
    with TestClient(persistent_app) as client:
        token = account(client)["access_token"]
        resume = create_resume(client)
        boss = BossResults(3)
        persistent_app.state.boss_jobs = boss
        response = client.post("/api/agent/chat", json={
            "message": "先找 Python 后端实习，再根据第二个岗位给我一份学习计划",
            "resume_id": resume["resume_id"], "resume_revision": resume["revision"],
        })
        assert response.status_code == 200, response.text
        initial = response.json()
        assert [step["status"] for step in initial["plan"]] == ["needs_input", "skipped"]
        assert initial["pending_clarification"] == "请补充城市（或全国）。"
        assert not boss.calls

    restarted = create_app(persistent_app.state.settings)
    restarted.state.boss_jobs = boss
    analysis = advice_model(restarted)
    with TestClient(restarted, headers={"Authorization": "Bearer " + token}) as client:
        session = initial["session_id"]
        history = client.get(f"/api/history/sessions/{session}").json()
        last = history["messages"][-1]
        assert last["pending_clarification"] == initial["pending_clarification"]
        assert "pending_plan" not in last

        ambiguous = client.post("/api/agent/chat", json={"message": "上海，也可以杭州", "session_id": session}).json()
        assert ambiguous["pending_clarification"] == initial["pending_clarification"]
        assert not boss.calls

        # A reconnect may omit the previous resume and JD inputs.
        response = client.post("/api/agent/chat", json={"message": "上海", "session_id": session})
        assert response.status_code == 200, response.text
        result = response.json()
        assert [step["status"] for step in result["plan"]] == ["completed", "completed"]
        assert result["pending_clarification"] is None
        assert boss.calls == [{"keyword": "Python 后端", "city": "上海", "job_type": "internship"}]
        assert result["advice_results"][0]["source_url"] == result["job_cards"][1]["source_url"]
        assert len(analysis) == 1


def test_invalid_job_choice_and_reconnect_never_repeat_completed_search(persistent_app):
    with TestClient(persistent_app) as client:
        token = account(client)["access_token"]
        resume = create_resume(client)
        boss = BossResults(1)
        persistent_app.state.boss_jobs = boss
        initial = client.post("/api/agent/chat", json={
            "message": "先找上海 Python 后端实习，再按第二个岗位给我学习计划",
            "resume_id": resume["resume_id"], "resume_revision": resume["revision"],
        }).json()
        assert initial["plan"][1]["status"] == "needs_input"
        assert len(boss.calls) == 1

    restarted = create_app(persistent_app.state.settings)
    restarted.state.boss_jobs = boss
    analysis = advice_model(restarted)
    provider(restarted, lambda _: {"content": "普通回答"})
    with TestClient(restarted, headers={"Authorization": "Bearer " + token}) as client:
        def send(text):
            resp = client.post("/api/agent/chat", json={"message": text, "session_id": initial["session_id"]})
            assert resp.status_code == 200, resp.text
            return resp.json()

        retry = send("第二个")
        assert retry["pending_clarification"] and len(boss.calls) == 1
        assert retry["job_cards"] == []
        assert not analysis
        ordinary = send("第二个岗位的要求是什么？")
        assert ordinary["answer"] == "普通回答" and ordinary["pending_clarification"]
        result = send("就选第一个岗位")
        assert result["pending_clarification"] is None
        assert result["plan"][1]["status"] == "completed"
        assert len(boss.calls) == len(analysis) == 1
        assert result["advice_results"][0]["source_url"] == initial["job_cards"][0]["source_url"]
        assert sum(step["tool"] == "search_boss_jobs" for step in result["tool_steps"]) == 1


@pytest.mark.parametrize("count_text,count,choice", [("", 3, "我选第二个"), ("五条", 5, "我选第五个")])
def test_selected_job_keeps_cards_only_on_search_message(persistent_app, count_text, count, choice):
    with TestClient(persistent_app) as client:
        account(client)
        resume = create_resume(client)
        boss = BossResults(count)
        persistent_app.state.boss_jobs = boss
        advice_model(persistent_app)
        initial = client.post("/api/agent/chat", json={
            "message": f"先搜索一下{count_text}上海agent开发实习的岗位，然后我选一个你针对这个岗位给一些简历修改建议",
            "resume_id": resume["resume_id"], "resume_revision": resume["revision"],
        }).json()
        assert initial["pending_clarification"] and len(initial["job_cards"]) == count
        assert boss.calls[0].get("limit", 3) == count
        assert boss.calls[0]["keyword"] == "agent开发"
        result = client.post("/api/agent/chat", json={"session_id": initial["session_id"], "message": choice}).json()
        assert not result["job_cards"] and len(boss.calls) == 1
        index = 1 if count == 3 else 4
        assert result["advice_results"][0]["source_url"] == initial["job_cards"][index]["source_url"]


def test_explicit_cancel_clears_pending_plan(persistent_app):
    with TestClient(persistent_app) as client:
        account(client)
        boss = BossResults(3)
        persistent_app.state.boss_jobs = boss
        provider(persistent_app, lambda _: {"content": "普通回答"})
        initial = client.post("/api/agent/chat", json={
            "message": "先找 Python 后端实习，再根据第二个岗位给我一份学习计划",
        }).json()
        assert initial["pending_clarification"]
        session = initial["session_id"]
        cancelled = client.post("/api/agent/chat", json={"message": "取消计划", "session_id": session}).json()
        assert "取消" in cancelled["answer"] and cancelled["pending_clarification"] is None
        after = client.post("/api/agent/chat", json={"message": "上海", "session_id": session}).json()
        assert after["answer"] == "普通回答" and not after["pending_clarification"]
        assert not boss.calls


def test_history_can_continue_a_pending_plan_from_the_page(page_backend, persistent_app):
    account(page_backend)
    create_resume(page_backend)
    page_backend.headers.pop("Authorization")
    boss = BossResults(3)
    persistent_app.state.boss_jobs = boss
    advice_model(persistent_app)
    page = new_page()
    login(page)
    page.button(key="nav_agent").click().run()
    page.chat_input[0].set_value("先找 Python 后端实习，再根据第二个岗位制定学习计划").run()
    assert not page.exception
    assert any("计划待补充" in item.value and "城市" in item.value for item in page.info)

    session = page.session_state.agent_session_id
    page.button(key="agent_new_chat").click().run()
    page.button(key="thread_" + session).click().run()
    assert not page.exception
    assert any("计划待补充" in item.value for item in page.info)
    page.chat_input[0].set_value("上海").run()
    assert not page.exception
    assert len(boss.calls) == 1
    assert not any("计划待补充" in item.value for item in page.info)
    assert [step["status"] for step in page.session_state["agent_messages"][-1]["plan"]] == ["completed", "completed"]
