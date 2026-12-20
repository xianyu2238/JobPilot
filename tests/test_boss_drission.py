"""JobOS-style browser response collection using explicit synthetic packets."""

from contextlib import contextmanager
import asyncio
import json
import os
import time
from types import SimpleNamespace

import pytest

from app.core.errors import AppError
from app.schemas.jobs import BossSearchInput
from app.services.boss_connection import BossConnections, Login
from app.services.boss_drission import CONNECTION_MARKER, collect_jobs, parse_job_response, profile_path, wait_job_packet
from app.services.boss_service import BossJobService


def response_body(count=5, internship=False):
    return {"code": 0, "zpData": {"jobList": [{
        "encryptJobId": f"synthetic_{index}", "jobName": "Python 后端开发",
        "brandName": f"测试公司{index}", "salaryDesc": "200-300元/天" if internship else "15-25K·14薪",
        "cityName": "上海", "areaDistrict": "浦东新区", "businessDistrict": "张江",
        "jobDegree": "本科", "jobExperience": "在校/应届" if internship else "1-3年",
        "jobLabels": ["实习"] if internship else ["全职"], "skills": ["Python", "SQL"],
        "brandIndustry": "计算机软件", "brandScaleName": "100-499人",
        "bossName": "不应进入卡片的招聘者", "securityId": "不应输出的跟踪令牌",
    } for index in range(count)]}}


def test_response_maps_source_fields_without_recruiter_or_token_data():
    jobs = parse_job_response(json.dumps(response_body()))
    assert len(jobs) == 5
    assert jobs[0].company == "测试公司0"
    assert jobs[0].location == "上海 · 浦东新区 · 张江"
    assert jobs[0].salary == "15-25K·14薪"
    assert jobs[0].requirements == "Python / SQL / 全职"
    assert jobs[0].employment_type == "fulltime"
    output = jobs[0].model_dump_json()
    assert "招聘者" not in output and "跟踪令牌" not in output


@pytest.mark.parametrize("body,code", [
    ("not-json", "BOSS_RESPONSE_INVALID"), ({"code": 0}, "BOSS_RESPONSE_INVALID"),
    ({"code": 7, "message": "sensitive"}, "BOSS_LOGIN_REQUIRED"),
    ({"code": 0, "zpData": {"jobList": [{"encryptJobId": "../evil"}]}}, "BOSS_RESPONSE_INVALID"),
])
def test_invalid_or_denied_responses_are_explicit_errors(body, code):
    with pytest.raises(AppError) as error:
        parse_job_response(body)
    assert error.value.code == code
    assert "sensitive" not in error.value.message


def test_empty_response_is_empty_not_a_fallback_sample():
    assert parse_job_response(response_body(0)) == []


def test_listener_ignores_other_hosts_and_stops_for_verification():
    packets = [SimpleNamespace(url="https://example.com/wapi/zpgeek/search/joblist.json"),
               SimpleNamespace(url="https://www.zhipin.com/wapi/zpgeek/search/joblist.json")]
    page = SimpleNamespace(listen=SimpleNamespace(wait=lambda **_: packets.pop(0)), url="https://www.zhipin.com/web/geek/jobs", html="")
    packet = wait_job_packet(page, time.monotonic() + 2)
    assert "www.zhipin.com" in packet.url
    page.url = "https://www.zhipin.com/web/passport/zp/verify.html"
    page.listen.wait = lambda **_: False
    with pytest.raises(AppError, match="BOSS_LOGIN_REQUIRED"):
        wait_job_packet(page, time.monotonic() + 2)


def test_collector_reads_details_only_for_filtered_requested_jobs(monkeypatch, settings):
    import app.services.boss_drission as module
    actions = []
    packet = SimpleNamespace(url="https://www.zhipin.com/wapi/zpgeek/search/joblist.json", response=SimpleNamespace(body=response_body()))
    listener = SimpleNamespace(start=lambda _: actions.append("listen"), wait=lambda **_: packet,
                               stop=lambda: actions.append("stop"))
    page = SimpleNamespace(listen=listener, url="https://www.zhipin.com/web/geek/jobs", html="")

    def navigate(url, **_):
        actions.append(url)
        page.url = url
        page.html = '<div class="job-sec-text">职责：Python 接口开发。<br>要求：熟悉 SQL。</div>' if "/job_detail/" in url else ""
        return True

    page.get = navigate
    @contextmanager
    def opened(_):
        yield page
        actions.append("closed")
    monkeypatch.setattr(module, "open_page", opened)
    jobs, warnings = collect_jobs(settings, BossSearchInput(keyword="Python", city="上海", job_type="fulltime"), time.monotonic() + 15)
    assert len(jobs) == 5 and not warnings
    assert actions[0] == "listen" and actions[2] == "stop" and actions[-1] == "closed"
    assert len([action for action in actions if action.startswith("https://")]) == 4
    assert all(job.job_description == "职责：Python 接口开发。\n要求：熟悉 SQL。" for job in jobs[:3])
    assert all(job.job_description is None for job in jobs[3:])


def test_more_results_stop_at_requested_count_after_deduplication():
    from app.services.boss_drission import collect_more

    first, second = response_body(2), response_body(5)
    first["zpData"]["hasMore"] = second["zpData"]["hasMore"] = True
    packet = SimpleNamespace(url="https://www.zhipin.com/wapi/zpgeek/search/joblist.json",
                             response=SimpleNamespace(body=second))
    scrolls = []
    page = SimpleNamespace(scroll=SimpleNamespace(to_bottom=lambda: scrolls.append(True)),
                           listen=SimpleNamespace(wait=lambda **_: packet))
    query = BossSearchInput(keyword="Python", city="上海", job_type="fulltime", limit=5)
    jobs = collect_more(page, query, parse_job_response(first), first, time.monotonic() + 10)
    assert len(scrolls) == 1 and len(jobs) == 5


def test_detail_reader_stops_when_site_requires_verification():
    from app.services.boss_drission import read_job_description

    job = parse_job_response(response_body(1))[0]
    page = SimpleNamespace(url="https://www.zhipin.com/web/passport/zp/verify.html", html="请完成验证",
                           get=lambda *_, **__: True)
    with pytest.raises(AppError, match="BOSS_VERIFICATION_REQUIRED"):
        read_job_description(page, job, time.monotonic() + 2)


def test_detail_collection_uses_connected_owners_profile(settings, monkeypatch):
    from app.services import boss_drission

    manager = BossConnections(settings)
    marker = profile_path(manager.browser_settings("owner")) / CONNECTION_MARKER
    marker.parent.mkdir(parents=True)
    marker.write_text("connection", encoding="utf8")
    card = parse_job_response(response_body(1))[0]
    def collect(browser_settings, selected, _deadline, connection_id):
        assert profile_path(browser_settings) == profile_path(manager.browser_settings("owner"))
        assert selected.source_url == card.source_url and connection_id == "connection"
        return "岗位职责：开发 Python 接口。"
    monkeypatch.setattr(boss_drission, "collect_job_detail", collect)
    service = BossJobService(settings)
    assert asyncio.run(manager.detail(service, "owner", card)) == "岗位职责：开发 Python 接口。"
    with pytest.raises(AppError, match="BOSS_CONNECT_REQUIRED"):
        asyncio.run(manager.detail(service, "different_owner", card))


def test_api_response_collector_defaults_to_three_jobs(client, application):
    application.state.boss_jobs = BossJobService(application.state.settings,
        collector=lambda *_: (parse_job_response(response_body(6, internship=True)), []))
    response = client.post("/api/jobs/boss/search", json={"keyword": "Python 后端", "city": "上海", "job_type": "internship"})
    assert response.status_code == 200
    assert len(response.json()["jobs"]) == 3
    assert all(job["salary"] == "200-300元/天" for job in response.json()["jobs"])


def test_backend_software_search_does_not_mix_in_chip_backend(settings):
    jobs = parse_job_response(response_body(3))
    jobs[0].title = "数字后端工程师（AI芯片）"
    query = BossSearchInput(keyword="后端工程师", city="上海", job_type="fulltime")
    assert len(BossJobService._filter(jobs, query)) == 2
    chip_query = BossSearchInput(keyword="数字后端工程师", city="上海", job_type="fulltime")
    assert jobs[0] in BossJobService._filter(jobs, chip_query)


def test_connection_expires_before_cached_search_and_survives_restart(settings):
    settings.boss_connection_ttl_seconds = 60
    manager = BossConnections(settings)
    owner = "one"
    query = BossSearchInput(keyword="Python", city="上海", job_type="fulltime")
    login = Login(query, state="connected", finished_at=time.monotonic(), jobs=parse_job_response(response_body()))
    manager._logins[owner] = login
    marker = profile_path(manager.browser_settings(owner)) / CONNECTION_MARKER
    marker.parent.mkdir(parents=True)
    marker.write_text(login.id, encoding="utf8")
    service = BossJobService(settings)
    expires = marker.stat().st_mtime + 60
    assert manager.status(owner)["expires_at"] == expires
    assert len(asyncio.run(manager.search(service, owner, query)).jobs) == 3
    assert manager.status(owner)["expires_at"] == expires
    past = time.time() - 61
    os.utime(marker, (past, past))
    for instance in (manager, BossConnections(settings)):
        status = instance.status(owner)
        assert not status["connected"] and status["code"] == "BOSS_LOGIN_REQUIRED"
        with pytest.raises(AppError, match="BOSS_LOGIN_REQUIRED") as error:
            asyncio.run(instance.search(service, owner, query))
        assert "已过期" in error.value.message and "重新连接" in error.value.message
    marker.write_text("fresh", encoding="utf8")
    assert manager.status(owner)["connected"] and not manager.status(owner)["code"]


@pytest.mark.parametrize("body,html,expected", [
    (response_body(0), "<header><a>登录/注册</a></header>", "BOSS_LOGIN_REQUIRED"),
    (response_body(0), "", "BOSS_LOGIN_REQUIRED"),
    ({"code": 0, "zpData": {}}, "<header><a>登录</a></header>", "BOSS_LOGIN_REQUIRED"),
    (response_body(0), "<header><a>退出登录</a></header>", None),
    (response_body(0), '<div class="job-empty">暂无职位</div>', None),
    (response_body(), "<header><a>退出登录</a></header>", None),
    ("invalid", "<header><a>退出登录</a></header>", "BOSS_RESPONSE_INVALID"),
])
def test_connected_browser_checks_login_before_filtering(settings, monkeypatch, body, html, expected):
    from app.services import boss_drission

    manager = BossConnections(settings)
    marker = profile_path(manager.browser_settings("one")) / CONNECTION_MARKER
    marker.parent.mkdir(parents=True)
    marker.write_text("known", encoding="utf8")
    query = BossSearchInput(keyword="Java", city="上海", job_type="fulltime")
    packet = SimpleNamespace(url="https://www.zhipin.com/wapi/zpgeek/search/joblist.json",
                             response=SimpleNamespace(body=body))

    @contextmanager
    def browser(_settings, _connection):
        listener = SimpleNamespace(start=lambda _: None, wait=lambda **_: packet, stop=lambda: None)
        yield SimpleNamespace(listen=listener, get=lambda *a, **k: True,
                              url="https://www.zhipin.com/web/geek/jobs", html=html)

    monkeypatch.setattr(boss_drission, "open_page", browser)
    search = manager.search(BossJobService(settings), "one", query)
    if expected:
        with pytest.raises(AppError, match=expected) as error:
            asyncio.run(search)
        if expected == "BOSS_LOGIN_REQUIRED":
            assert "过期" in error.value.message and "重新连接" in error.value.message
    else:
        assert not asyncio.run(search).jobs
    assert manager.status("one")["connected"] == (expected != "BOSS_LOGIN_REQUIRED")
