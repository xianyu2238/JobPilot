"""Synthetic HTML and collectors exercise scraping without contacting BOSS."""

import asyncio
from datetime import datetime, timezone

import pytest

from app.core.errors import AppError
from app.schemas.jobs import BossSearchInput, JobCard
from app.services.boss_parser import blocked_page, parse_detail_requirements, parse_job_cards
from app.services.boss_service import BossJobService, search_url


def card_html(index=1, city="上海", internship=False):
    role = "Python 后端实习生" if internship else "Python 后端工程师"
    salary = "200-300元/天" if internship else "15-25K·14薪"
    return f'''<li class="job-card-wrapper">
      <a class="job-card-left" href="/job_detail/test_{index}.html?securityId=secret">
        <span class="job-name">{role}</span><span class="salary">{salary}</span>
        <span class="job-area">{city}·浦东新区</span>
        <div class="job-info"><ul class="tag-list"><li>{'在校/应届' if internship else '1-3年'}</li><li>本科</li></ul></div>
        <div class="job-card-footer"><ul class="tag-list"><li>Python</li><li>SQL</li></ul></div>
      </a><div class="company-info"><a class="company-name">测试公司{index}</a>
      <ul class="company-tag-list"><li>计算机软件</li><li>100-499人</li></ul></div>
    </li>'''


def sample_jobs(count=4, city="上海", internship=False):
    jobs = parse_job_cards("<ul>" + "".join(card_html(i, city, internship) for i in range(count)) + "</ul>")
    for index, job in enumerate(jobs):
        job.job_description = f"岗位职责：负责第{index + 1}个项目的 Python 后端接口开发和 SQL 数据处理。\n任职要求：掌握 Redis 与接口测试。"
    return jobs


def test_parser_extracts_source_fields_and_deduplicates():
    cards = parse_job_cards(card_html() * 2)
    assert len(cards) == 1
    job = cards[0]
    assert job.company == "测试公司1"
    assert job.salary == "15-25K·14薪"
    assert job.location == "上海·浦东新区"
    assert job.experience == "1-3年" and job.education == "本科"
    assert "SQL" in job.requirements
    assert "securityId" not in job.source_url
    assert job.fetched_at.tzinfo is not None
    assert parse_detail_requirements('<div class="job-sec-text">负责 Python 接口开发。</div>') == "负责 Python 接口开发。"


def test_parser_never_accepts_external_links_or_missing_company():
    assert not parse_job_cards(card_html().replace('/job_detail/test_1.html', 'https://example.com/job_detail/test_1.html'))
    assert not parse_job_cards(card_html().replace('class="company-name"', 'class="other"'))
    with pytest.raises(ValueError):
        JobCard(job_id="evil", title="x", company="y", source_url="javascript:alert(1)", fetched_at=datetime.now(timezone.utc))


def test_login_links_are_not_misclassified_as_blocked_jobs():
    assert not blocked_page("https://www.zhipin.com/web/geek/job", '<a>登录/注册</a>' + card_html())
    assert blocked_page("https://www.zhipin.com/web/passport/zp/security.html", "")
    assert blocked_page("https://www.zhipin.com/web/geek/job", "请完成验证")
    assert not blocked_page("https://www.zhipin.com/web/geek/job", "加载中，请稍候")


def test_job_count_excludes_selection_and_ordinal():
    from app.agents.job_search_agent import job_arguments

    assert "limit" not in job_arguments("搜索上海开发实习岗位，然后我选一个")[0]
    assert "limit" not in job_arguments("搜索上海开发实习岗位，再按第十二个岗位修改简历")[0]
    assert job_arguments("先搜一下上海前十二条开发实习岗位")[0]["limit"] == 12


def test_service_defaults_to_three_filters_city_and_caches_by_limit(settings):
    calls = []
    def collect(query, deadline):
        calls.append(query)
        return sample_jobs(4, "杭州") + sample_jobs(5), []
    service = BossJobService(settings, collector=collect)
    query = BossSearchInput(keyword="Python", city="上海市", job_type="fulltime")
    first = asyncio.run(service.search(query))
    second = asyncio.run(service.search(query))
    assert len(first.jobs) == 3
    assert all(job.location.startswith("上海") for job in first.jobs)
    assert len(calls) == 1 and second.cached and not first.cached
    assert second.jobs[0].fetched_at == first.jobs[0].fetched_at
    for limit in (1, 5, 8):
        result = asyncio.run(service.search(query.model_copy(update={"limit": limit})))
        assert len(result.jobs) == min(limit, 5)
        assert not result.cached
        if limit == 8:
            assert "取得 5 条" in result.warnings[-1]


def test_service_keeps_salary_units_and_separates_internships(settings):
    service = BossJobService(settings, collector=lambda *_: (sample_jobs(2) + sample_jobs(2, internship=True), []))
    result = asyncio.run(service.search(BossSearchInput(keyword="后端", city="上海", job_type="internship")))
    assert len(result.jobs) == 2
    assert all(job.salary == "200-300元/天" for job in result.jobs)
    assert result.warnings and not result.cached


def test_empty_results_are_not_filled_or_cached(settings):
    calls = []
    service = BossJobService(settings, collector=lambda *args: (calls.append(args) or [], []))
    query = BossSearchInput(keyword="不存在", city="全国", job_type="fulltime")
    for _ in range(2):
        result = asyncio.run(service.search(query))
        assert not result.jobs
        assert "0 条" in result.warnings[-1]
    assert len(calls) == 2


def test_service_failure_releases_gate_and_unsupported_city_never_fetches(settings):
    def blocked(*_):
        raise AppError(503, "BOSS_LOGIN_REQUIRED", "请先完成验证")
    service = BossJobService(settings, collector=blocked)
    for _ in range(2):
        with pytest.raises(AppError, match="BOSS_LOGIN_REQUIRED"):
            asyncio.run(service.search(BossSearchInput(keyword="Python", city="上海", job_type="fulltime")))
    with pytest.raises(AppError, match="BOSS_CITY_UNSUPPORTED"):
        search_url(BossSearchInput(keyword="Python", city="不存在市", job_type="fulltime"))


def test_service_rejects_irrelevant_and_duplicate_vacancies(settings):
    jobs = sample_jobs(3)
    duplicate = jobs[0].model_copy(update={"source_url": "https://www.zhipin.com/job_detail/duplicate.html", "job_id": "duplicate"})
    unrelated = jobs[1].model_copy(update={"title": "销售经理", "requirements": "客户沟通"})
    service = BossJobService(settings, collector=lambda *_: ([jobs[0], duplicate, unrelated], []))
    result = asyncio.run(service.search(BossSearchInput(keyword="Python 后端", city="上海", job_type="fulltime")))
    assert len(result.jobs) == 1


@pytest.mark.parametrize("blocked", [False, True])
def test_browser_lifecycle_and_navigation_bound(monkeypatch, settings, blocked):
    settings.boss_collector = "playwright"
    import playwright.sync_api as browser_api
    from types import SimpleNamespace
    navigations, closed = [], []
    class Page:
        url = ""
        def goto(self, url, **kwargs):
            navigations.append(url)
            self.url = "https://www.zhipin.com/web/passport/zp/verify.html" if blocked else url
            return SimpleNamespace(status=200)
        def content(self):
            if blocked:
                return "安全验证"
            return "".join(card_html(i) for i in range(5)) if "/web/geek/jobs" in self.url else '<div class="job-sec-text">负责 Python 后端接口。</div>'
        def wait_for_function(self, *args, **kwargs):
            pass
    page = Page()
    class Browser:
        def new_context(self, **kwargs):
            return SimpleNamespace(new_page=lambda: page)
        def close(self):
            closed.append(True)
    class Playwright:
        def __enter__(self):
            return SimpleNamespace(chromium=SimpleNamespace(launch=lambda **kwargs: Browser()))
        def __exit__(self, *args):
            pass
    monkeypatch.setattr(browser_api, "sync_playwright", Playwright)
    service = BossJobService(settings)
    query = BossSearchInput(keyword="Python", city="上海", job_type="fulltime")
    if blocked:
        with pytest.raises(AppError, match="BOSS_LOGIN_REQUIRED"):
            asyncio.run(service.search(query))
        assert len(navigations) == 1
    else:
        result = asyncio.run(service.search(query))
        assert len(result.jobs) == 3
        assert len(navigations) == 4  # one list, at most three details
        assert all(job.requirements == "负责 Python 后端接口。" for job in result.jobs)
    assert closed == [True]


def test_direct_search_api_returns_real_collector_data(client, application):
    application.state.boss_jobs = BossJobService(application.state.settings, collector=lambda *_: (sample_jobs(), []))
    response = client.post("/api/jobs/boss/search", json={"keyword": "Python", "city": "上海", "job_type": "fulltime"})
    assert response.status_code == 200, response.text
    assert len(response.json()["jobs"]) == 3
    assert client.post("/api/jobs/boss/search", json={"keyword": "Python", "city": "上海"}).status_code == 422


@pytest.mark.parametrize("quantity,expected", [("2条", 2), ("十二个", 12), ("", 3)])
def test_agent_search_uses_user_count_over_model(client, application, quantity, expected):
    from test_agent import provider, tool_call

    application.state.boss_jobs = BossJobService(application.state.settings, collector=lambda *_: (sample_jobs(15), []))

    def complete(body):
        if body["messages"][-1]["role"] == "tool":
            return {"content": "请查看卡片。"}
        return tool_call("search_boss_jobs", {"keyword": "Python", "city": "上海", "job_type": "fulltime", "limit": 9})

    provider(application, complete)
    response = client.post("/api/agent/chat", json={"message": f"搜{quantity}上海 Python 后端全职岗位"})
    assert response.status_code == 200, response.text
    assert len(response.json()["job_cards"]) == expected


def test_agent_search_cards_are_tool_artifacts_and_followup_does_not_recrawl(client, application):
    from test_agent import provider, tool_call
    collected = []
    def collect(*_):
        collected.append(True)
        return sample_jobs(), []
    application.state.boss_jobs = BossJobService(application.state.settings, collector=collect)
    def complete(body):
        if body["messages"][-1]["role"] == "tool":
            return {"content": "已找到3条岗位，请查看卡片。"}
        if body["messages"][-1]["content"] == "第二个岗位要求什么？":
            assert "测试公司1" in body["messages"][0]["content"]
            return {"content": "第二个岗位要求 Python 和 SQL。"}
        return tool_call("search_boss_jobs", {"keyword": "Python", "city": "上海", "job_type": "fulltime"})
    provider(application, complete)
    first = client.post("/api/agent/chat", json={"message": "查一下上海 Python 后端全职薪资"})
    assert first.status_code == 200, first.text
    body = first.json()
    assert len(body["job_cards"]) == 3
    assert body["job_cards"][1]["company"] == "测试公司1"
    assert body["tool_steps"][0]["tool"] == "search_boss_jobs"
    followup = client.post("/api/agent/chat", json={"message": "第二个岗位要求什么？", "session_id": body["session_id"]})
    assert followup.status_code == 200, followup.text
    assert followup.json()["job_cards"] == []
    assert len(collected) == 1


def test_agent_search_after_resume_does_not_require_resume_read(client, application):
    from test_agent import add_resume, provider, tool_call
    context = add_resume(application)
    application.state.boss_jobs = BossJobService(application.state.settings, collector=lambda *_: (sample_jobs(), []))
    def complete(body):
        last = body["messages"][-1]
        if last["role"] == "tool":
            return {"content": "已完成。"}
        if "薪资" in last["content"]:
            assert body["tool_choice"] == "auto"
            return tool_call("search_boss_jobs", {"keyword": "Python", "city": "上海", "job_type": "fulltime"})
        return tool_call()
    provider(application, complete)
    first = client.post("/api/agent/chat", json={"message": "总结项目", **context}).json()
    response = client.post("/api/agent/chat", json={"message": "查一下上海后端全职薪资", "session_id": first["session_id"], **context})
    assert response.status_code == 200, response.text
    assert [step["tool"] for step in response.json()["tool_steps"]] == ["search_boss_jobs"]


def test_city_and_internship_reply_after_resume_clarification_can_search(client, application):
    from test_agent import add_resume, provider, tool_call
    context = add_resume(application)
    application.state.boss_jobs = BossJobService(application.state.settings,
        collector=lambda *_: (sample_jobs(3, internship=True), []))

    def complete(body):
        last = body["messages"][-1]
        if last["role"] == "tool":
            if last.get("name") == "read_resume":
                return {"content": "你的方向是 Agent 开发。目标城市是哪里？全职还是实习？"}
            return {"content": "已取得3条岗位，请查看卡片。"}
        if last["content"] == "上海 实习":
            return tool_call("search_boss_jobs", {"keyword": "后端", "city": "上海", "job_type": "internship"})
        return tool_call()

    calls = provider(application, complete)
    first = client.post("/api/agent/chat", json={"message": "根据简历帮我找岗位", **context})
    assert first.status_code == 200, first.text
    second = client.post("/api/agent/chat", json={"message": "上海 实习", "session_id": first.json()["session_id"], **context})
    assert second.status_code == 200, second.text
    assert len(second.json()["job_cards"]) == 3
    assert [step["tool"] for step in second.json()["tool_steps"]] == ["search_boss_jobs"]
    assert calls[2]["tool_choice"] == "auto"
    assert {"read_resume", "search_boss_jobs"} <= {tool["function"]["name"] for tool in calls[2]["tools"]}


def test_access_failure_produces_no_cards_or_fake_model_summary(client, application):
    from test_agent import provider, tool_call
    def blocked(*_):
        raise AppError(503, "BOSS_LOGIN_REQUIRED", "请在本机完成登录验证")
    application.state.boss_jobs = BossJobService(application.state.settings, collector=blocked)
    calls = provider(application, lambda _: tool_call("search_boss_jobs", {"keyword": "后端", "city": "上海", "job_type": "fulltime"}))
    response = client.post("/api/agent/chat", json={"message": "查上海后端全职"})
    assert response.status_code == 200
    assert response.json()["job_cards"] == []
    assert response.json()["tool_steps"][0]["code"] == "BOSS_LOGIN_REQUIRED"
    assert len(calls) == 1


def test_agent_missing_search_filters_can_ask_without_crawling(client, application):
    from test_agent import provider
    def unexpected(*_):
        raise AssertionError("Must clarify filters first")
    application.state.boss_jobs = BossJobService(application.state.settings, collector=unexpected)
    provider(application, lambda _: {"content": "你想看哪个城市？实习还是全职？"})
    response = client.post("/api/agent/chat", json={"message": "我想了解后端工程师岗位薪资"})
    assert response.status_code == 200
    assert not response.json()["tool_steps"] and not response.json()["job_cards"]


def test_agent_keeps_source_cards_when_model_summary_fails(client, application):
    import httpx
    import json
    from app.core.agent_model import AgentModel
    from test_agent import tool_call
    application.state.boss_jobs = BossJobService(application.state.settings, collector=lambda *_: (sample_jobs(), []))
    def respond(request):
        body = json.loads(request.content)
        if body["messages"][-1]["role"] == "tool":
            return httpx.Response(502)
        return httpx.Response(200, json={"choices": [{"message": tool_call("search_boss_jobs", {"keyword": "Python", "city": "上海", "job_type": "fulltime"})}]})
    application.state.agent_model = AgentModel(application.state.settings, transport=httpx.MockTransport(respond))
    response = client.post("/api/agent/chat", json={"message": "上海 Python 全职岗位"})
    assert response.status_code == 200
    assert len(response.json()["job_cards"]) == 3
    assert "汇总暂不可用" in response.json()["answer"]


def test_agent_does_not_search_twice_in_one_turn(client, application):
    from test_agent import provider, tool_call
    calls = []
    def collect(*_):
        calls.append(True)
        return sample_jobs(), []
    application.state.boss_jobs = BossJobService(application.state.settings, collector=collect)
    provider(application, lambda _: tool_call("search_boss_jobs", {"keyword": "Python", "city": "上海", "job_type": "fulltime"}))
    response = client.post("/api/agent/chat", json={"message": "上海 Python 全职岗位"})
    assert response.status_code == 200
    assert len(calls) == 1 and len(response.json()["job_cards"]) == 3
    assert response.json()["tool_steps"][-1]["code"] == "BOSS_SEARCH_LIMIT"


def test_auth_storage_save_and_restore_are_scoped_to_boss(tmp_path):
    import json
    from app.services.boss_session import save_session, restore_session_storage, session_storage_path
    from types import SimpleNamespace

    saved = tmp_path / "auth" / "storage.json"
    calls, scripts = [], []
    def storage_state(**kwargs):
        calls.append(kwargs)
        saved.write_text('{"cookies":[],"origins":[]}', encoding="utf-8")
    context = SimpleNamespace(storage_state=storage_state, add_init_script=scripts.append)
    data = {"origin": "https://www.zhipin.com", "storage": {"test_auth": "synthetic-token"}}
    page = SimpleNamespace(evaluate=lambda _: data)
    save_session(context, page, saved)
    assert calls == [{"path": str(saved), "indexed_db": True}]
    assert json.loads(session_storage_path(saved).read_text(encoding="utf-8")) == data
    restore_session_storage(context, saved)
    assert len(scripts) == 1
    assert "window.location.origin !== data.origin" in scripts[0]
    assert "window.sessionStorage.setItem" in scripts[0]
    session_storage_path(saved).write_text(json.dumps({"origin": "https://example.com", "storage": {}}), encoding="utf-8")
    with pytest.raises(ValueError):
        restore_session_storage(context, saved)


def test_login_helper_does_not_overwrite_auth_before_search_is_readable(monkeypatch, settings, tmp_path):
    settings.boss_collector = "playwright"
    import playwright.sync_api as browser_api
    import scripts.boss_browser as helper
    from types import SimpleNamespace
    from app.services.boss_service import state_path

    saved = state_path(settings)
    saved.write_text('{"cookies":[],"origins":[]}', encoding="utf-8")
    original = saved.read_text(encoding="utf-8")
    closed, saves = [], []
    page = SimpleNamespace(url="https://www.zhipin.com/web/passport/zp/verify.html", goto=lambda *args, **kwargs: None,
                           content=lambda: "安全验证")
    context = SimpleNamespace(new_page=lambda: page, storage_state=lambda **kwargs: saves.append(kwargs))
    browser = SimpleNamespace(new_context=lambda **kwargs: context, close=lambda: closed.append(True))
    class Playwright:
        def __enter__(self):
            return SimpleNamespace(chromium=SimpleNamespace(launch=lambda **kwargs: browser))
        def __exit__(self, *args):
            pass
    monkeypatch.setattr(browser_api, "sync_playwright", Playwright)
    monkeypatch.setattr("builtins.input", lambda _: "")
    with pytest.raises(AppError, match="BOSS_LOGIN_NOT_READY"):
        helper.login(settings, BossSearchInput(keyword="Python", city="上海", job_type="fulltime"))
    assert saved.read_text(encoding="utf-8") == original
    assert not saves and closed == [True]
