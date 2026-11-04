"""JobOS-style browser response collection using explicit synthetic packets."""

from contextlib import contextmanager
import json
import time
from types import SimpleNamespace

import pytest

from app.core.errors import AppError
from app.schemas.jobs import BossSearchInput
from app.services.boss_drission import collect_jobs, parse_job_response, wait_job_packet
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


def test_collector_listens_before_one_navigation_and_stops(monkeypatch, settings):
    import app.services.boss_drission as module
    actions = []
    packet = SimpleNamespace(url="https://www.zhipin.com/wapi/zpgeek/search/joblist.json", response=SimpleNamespace(body=response_body()))
    listener = SimpleNamespace(start=lambda _: actions.append("listen"), wait=lambda **_: packet,
                               stop=lambda: actions.append("stop"))
    page = SimpleNamespace(listen=listener, get=lambda url, **_: actions.append(url),
                           url="https://www.zhipin.com/web/geek/jobs", html="")
    @contextmanager
    def opened(_):
        yield page
        actions.append("closed")
    monkeypatch.setattr(module, "open_page", opened)
    jobs, warnings = collect_jobs(settings, BossSearchInput(keyword="Python", city="上海", job_type="fulltime"), time.monotonic() + 5)
    assert len(jobs) == 5 and warnings
    assert actions[0] == "listen" and actions[-2:] == ["stop", "closed"]
    assert len([action for action in actions if action.startswith("https://")]) == 1


def test_api_response_collector_still_obeys_three_job_limit(client, application):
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
