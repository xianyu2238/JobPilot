"""Persistent local browser and passive job-list response collection.

Architecture reference: JobOS/crawlers/boss_drission.py. Independently
implemented for JobPilot's bounded tool and source-backed card contracts.
"""

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import socket
import time
from urllib.parse import urlsplit

from filelock import FileLock, Timeout as LockTimeout

from app.core.errors import AppError
from app.schemas.jobs import JobCard
from app.services.boss_parser import blocked_page

ROOT = Path(__file__).resolve().parents[2]
LIST_RESPONSE = "wapi/zpgeek/search/joblist"


def profile_path(settings):
    path = Path(settings.boss_profile_path)
    return path if path.is_absolute() else ROOT / path


def browser_path(settings):
    if settings.boss_browser_executable:
        return settings.boss_browser_executable
    if os.name == "nt":
        names = [Path(os.environ.get("PROGRAMFILES", "C:/Program Files")) / "Google/Chrome/Application/chrome.exe",
                 Path(os.environ.get("PROGRAMFILES(X86)", "C:/Program Files (x86)")) / "Microsoft/Edge/Application/msedge.exe"]
        return next((str(path) for path in names if path.exists()), "chrome")
    return "chrome"


@contextmanager
def open_page(settings):
    from DrissionPage import ChromiumOptions, ChromiumPage
    from app.services.boss_service import state_path

    profile = profile_path(settings)
    profile.parent.mkdir(parents=True, exist_ok=True)
    lock = FileLock(str(profile) + ".lock")
    try:
        lock.acquire(timeout=0)
    except LockTimeout:
        raise AppError(429, "BOSS_BUSY", "本机招聘浏览器正在使用，请先完成或关闭登录助手。") from None
    page = None
    try:
        options = ChromiumOptions(read_file=False)
        options.set_user_data_path(str(profile))
        options.set_browser_path(browser_path(settings))
        # Fresh local debugging port; always use our dedicated profile, never a personal one.
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            options.set_local_port(listener.getsockname()[1])
        options.set_timeouts(base=5, page_load=min(15, settings.boss_timeout_seconds), script=5)
        options.set_load_mode("eager")
        options.headless(False)
        try:
            page = ChromiumPage(options)
        except Exception:
            raise AppError(503, "BOSS_BROWSER_UNAVAILABLE", "无法启动持久化招聘浏览器，请检查 Chrome/Edge 路径或是否存在占用该专用配置的窗口。") from None
        # Migrate the user's existing BOSS cookies once, without overwriting newer profile state.
        marker = profile / ".jobpilot_cookie_imported"
        saved = state_path(settings)
        if not marker.exists() and saved.exists():
            data = json.loads(saved.read_text(encoding="utf-8"))
            cookies = []
            for cookie in data.get("cookies", []):
                domain = cookie.get("domain", "").lstrip(".")
                if domain == "zhipin.com" or domain.endswith(".zhipin.com"):
                    cookies.append({key: value for key, value in cookie.items()
                                    if key in {"name", "value", "domain", "path", "secure", "httpOnly", "sameSite"}
                                    or key == "expires" and isinstance(value, (int, float)) and value > 0})
            if cookies:
                page.set.cookies(cookies)
            profile.mkdir(parents=True, exist_ok=True)
            marker.write_text("Imported existing site cookies once.\n", encoding="utf-8")
        yield page
    finally:
        try:
            if page is not None:
                page.quit(timeout=3)
        finally:
            lock.release()


def parse_job_response(body) -> list[JobCard]:
    if isinstance(body, (str, bytes)):
        try:
            body = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            raise AppError(502, "BOSS_RESPONSE_INVALID", "招聘列表响应不是有效 JSON。") from None
    if not isinstance(body, dict) or "code" not in body:
        raise AppError(502, "BOSS_RESPONSE_INVALID", "招聘列表响应格式发生变化。")
    if body["code"] != 0:
        raise AppError(503, "BOSS_LOGIN_REQUIRED", "BOSS直聘未允许本次职位查询，请在专用招聘浏览器中完成登录或验证后重试。")
    data = body.get("zpData")
    if not isinstance(data, dict) or not isinstance(data.get("jobList"), list):
        raise AppError(502, "BOSS_RESPONSE_INVALID", "招聘响应缺少职位列表。")
    result, seen = [], set()
    fetched_at = datetime.now(timezone.utc)

    def field(item, name, limit=200):
        value = item.get(name)
        return value.strip()[:limit] if isinstance(value, str) else ""

    for item in data["jobList"][:60]:
        if not isinstance(item, dict):
            continue
        job_id = field(item, "encryptJobId", 150)
        title, company = field(item, "jobName"), field(item, "brandName")
        if not re.fullmatch(r"[A-Za-z0-9_~\-]{1,150}", job_id) or job_id in seen or not title or not company:
            continue
        labels = item.get("jobLabels") or []
        labels = [value for value in labels if isinstance(value, str)] if isinstance(labels, list) else []
        skills = item.get("skills") or []
        skills = [value for value in skills if isinstance(value, str)] if isinstance(skills, list) else []
        requirements = field(item, "jobDescription", 750) or field(item, "postDescription", 750)
        if not requirements:
            requirements = " / ".join(dict.fromkeys(skills + labels))[:750] or "未提供"
        label_text = " ".join(labels)
        employment = "internship" if "实习" in label_text else ("fulltime" if "全职" in label_text else "unknown")
        result.append(JobCard(
            job_id=job_id, title=title, company=company, salary=field(item, "salaryDesc", 100) or "未提供",
            location=" · ".join(filter(None, [field(item, name, 60) for name in ("cityName", "areaDistrict", "businessDistrict")])) or "未提供",
            experience=field(item, "jobExperience", 100) or "未提供", education=field(item, "jobDegree", 100) or "未提供",
            company_info=" · ".join(filter(None, [field(item, name, 90) for name in ("brandIndustry", "brandScaleName", "brandStageName")]))[:300],
            requirements=requirements, employment_type=employment,
            source_url=f"https://www.zhipin.com/job_detail/{job_id}.html", fetched_at=fetched_at,
        ))
        seen.add(job_id)
    if data["jobList"] and not result:
        raise AppError(502, "BOSS_RESPONSE_INVALID", "已收到招聘数据，但未能提取可核对的职位字段。")
    return result


def wait_job_packet(page, deadline, allow_verification=False):
    while time.monotonic() < deadline:
        packet = page.listen.wait(timeout=min(1, max(.05, deadline - time.monotonic())), raise_err=False)
        if packet:
            url = urlsplit(packet.url)
            if url.hostname == "www.zhipin.com" and url.path.startswith("/wapi/zpgeek/search/joblist"):
                return packet
        if not allow_verification and blocked_page(page.url, page.html):
            raise AppError(503, "BOSS_LOGIN_REQUIRED", "BOSS直聘要求搜索页验证，请运行登录助手在专用浏览器中手动完成验证后重试。")
    raise AppError(504, "BOSS_TIMEOUT", "等待浏览器职位列表响应超时，未取得岗位。")


def collect_jobs(settings, query, deadline):
    from app.services.boss_service import search_url

    try:
        with open_page(settings) as page:
            page.listen.start(LIST_RESPONSE)
            try:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AppError(504, "BOSS_TIMEOUT", "启动浏览器超时。")
                page.get(search_url(query), retry=0, timeout=remaining)
                packet = wait_job_packet(page, deadline)
                jobs = parse_job_response(packet.response.body)
                return jobs, ["岗位要求来自搜索列表的技能与标签；未额外请求完整职位详情。"]
            finally:
                page.listen.stop()
    except AppError:
        raise
    except Exception:
        raise AppError(502, "BOSS_FETCH_FAILED", "持久化浏览器采集失败，请检查浏览器和本机登录状态。") from None
