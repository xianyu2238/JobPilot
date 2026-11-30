"""Durable clarification and job-result reuse across new app instances."""

from fastapi.testclient import TestClient

from app.main import create_app
from app.schemas.jobs import JobSearchResult
from test_advice_tools import advice_model
from test_agent import provider
from test_boss_jobs import sample_jobs
from test_auth_frontend import login, new_page, page_backend
from test_persistence import account, persistent_app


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
        assert retry["job_cards"] == initial["job_cards"]
        assert not analysis
        ordinary = send("第二个岗位的要求是什么？")
        assert ordinary["answer"] == "普通回答" and ordinary["pending_clarification"]
        result = send("就选第一个岗位")
        assert result["pending_clarification"] is None
        assert result["plan"][1]["status"] == "completed"
        assert len(boss.calls) == len(analysis) == 1
        assert result["advice_results"][0]["source_url"] == initial["job_cards"][0]["source_url"]
        assert sum(step["tool"] == "search_boss_jobs" for step in result["tool_steps"]) == 1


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

    page.button(key="nav_history").click().run()
    next(button for button in page.button if button.label == "继续这段对话").click().run()
    assert not page.exception
    assert any("计划待补充" in item.value for item in page.info)
    page.chat_input[0].set_value("上海").run()
    assert not page.exception
    assert len(boss.calls) == 1
    assert not any("计划待补充" in item.value for item in page.info)
    assert [step["status"] for step in page.session_state["agent_messages"][-1]["plan"]] == ["completed", "completed"]
