"""Persistent local browser and passive job-list response collection.

Architecture reference: JobOS/crawlers/boss_drission.py. Independently
implemented for JobPilot's bounded tool and source-backed card contracts.
"""

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import re
import socket
import time
from urllib.parse import urlsplit

from bs4 import BeautifulSoup
from filelock import FileLock, Timeout as LockTimeout

from app.core.errors import AppError
from app.core.telemetry import record_error, trace_reference
from app.schemas.jobs import JobCard, MAX_JOB_DESCRIPTION, canonical_job_url
from app.services.boss_parser import DETAIL_SELECTOR, blocked_page, parse_job_description

ROOT = Path(__file__).resolve().parents[2]
LIST_RESPONSE = "wapi/zpgeek/search/joblist"
CONNECTION_MARKER = ".jobpilot_connection"
LOGIN_EXPIRED = "BOSS 直聘登录已过期，请重新连接后继续查询。"
LOGIN_UNCONFIRMED = "未能读取 BOSS 直聘岗位信息，登录可能已过期，请重新连接后继续查询。"
LIST_WARNING = "部分岗位仅获得搜索列表摘要，尚未取得职位描述。"
logger = logging.getLogger("jobpilot.boss_drission")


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
def lock_profile(profile):
    profile.parent.mkdir(parents=True, exist_ok=True)
    lock = FileLock(str(profile) + ".lock")
    try:
        lock.acquire(timeout=0)
    except LockTimeout:
        raise AppError(429, "BOSS_BUSY", "本机招聘浏览器正在使用，请先完成或关闭登录助手。") from None
    try:
        yield
    finally:
        lock.release()


@contextmanager
def open_page(settings, connection_id=None):
    profile = profile_path(settings)
    with lock_profile(profile):
        if connection_id is not None and require_connection(settings) != connection_id:
            raise AppError(409, "BOSS_CONNECT_REQUIRED", "连接已变化，请重新查询。")
        with launch_page(settings, profile) as page:
            yield page


def read_connection(profile):
    try:
        return (profile / CONNECTION_MARKER).read_text(encoding="utf-8").strip() or None
    except FileNotFoundError:
        return None


def connection_state(settings):
    """The marker is replaced only on successful connection, never on search."""
    profile = profile_path(settings)
    try:
        with (profile / CONNECTION_MARKER).open(encoding="utf-8") as marker:
            connection = marker.read().strip()
            expires_at = os.fstat(marker.fileno()).st_mtime + settings.boss_connection_ttl_seconds
    except FileNotFoundError:
        return None, None
    if not connection or time.time() >= expires_at:
        return None, expires_at
    return connection, expires_at


def require_connection(settings):
    connection, expires_at = connection_state(settings)
    if connection:
        return connection
    if expires_at is not None:
        raise AppError(409, "BOSS_LOGIN_REQUIRED", LOGIN_EXPIRED)
    raise AppError(409, "BOSS_CONNECT_REQUIRED", "请先连接 BOSS 直聘，再查询岗位。")


@contextmanager
def launch_page(settings, profile):
    from DrissionPage import ChromiumOptions, ChromiumPage
    from app.services.boss_service import state_path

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
        if page is not None:
            page.quit(timeout=3)


def invalid_job_response(reason, *, field_path=None, **counts):
    code = "BOSS_RESPONSE_INVALID"
    record_error(code, stage="boss_response_parse", tool_name="search_boss_jobs",
                 reason=reason, field_path=field_path, **counts)
    logger.warning("%s reason=%s field_path=%s counts=%s trace_id=%s",
                   code, reason, field_path, counts, trace_reference().get("trace_id", "-"))
    return AppError(502, code, "暂时无法获取 BOSS 直聘的岗位结果，请稍后重试。")


def parse_job_response(body) -> list[JobCard]:
    if isinstance(body, (str, bytes)):
        try:
            body = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            raise invalid_job_response("invalid_json") from None
    if not isinstance(body, dict):
        raise invalid_job_response("invalid_response_object")
    if "code" not in body:
        raise invalid_job_response("missing_status_code", field_path="code")
    if body["code"] != 0:
        raise AppError(503, "BOSS_LOGIN_REQUIRED", LOGIN_UNCONFIRMED)
    data = body.get("zpData")
    if not isinstance(data, dict):
        raise invalid_job_response("invalid_job_data", field_path="zpData")
    job_list = data.get("jobList")
    if not isinstance(job_list, list):
        raise invalid_job_response("invalid_job_list", field_path="zpData.jobList")
    result, seen = [], set()
    fetched_at = datetime.now(timezone.utc)

    def field(item, name, limit=200):
        value = item.get(name)
        return value.strip()[:limit] if isinstance(value, str) else ""

    invalid_items = invalid_ids = missing_titles = missing_companies = 0
    for item in job_list:
        if not isinstance(item, dict):
            invalid_items += 1
            continue
        job_id = field(item, "encryptJobId", 150)
        title, company = field(item, "jobName"), field(item, "brandName")
        valid_id = bool(re.fullmatch(r"[A-Za-z0-9_~\-]{1,150}", job_id))
        invalid_ids += not valid_id
        missing_titles += not title
        missing_companies += not company
        if not valid_id or job_id in seen or not title or not company:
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
    if job_list and not result:
        raise invalid_job_response(
            "no_valid_job_cards", field_path="zpData.jobList", job_items_received=len(job_list),
            job_items_checked=len(job_list), invalid_items=invalid_items, invalid_ids=invalid_ids,
            missing_titles=missing_titles, missing_companies=missing_companies,
        )
    return result


def wait_job_packet(page, deadline, allow_verification=False, distinguish_verification=False, cancel=None):
    while time.monotonic() < deadline:
        if cancel is not None and cancel.is_set():
            return None
        packet = page.listen.wait(timeout=min(1, max(.05, deadline - time.monotonic())), raise_err=False)
        if packet:
            url = urlsplit(packet.url)
            if url.hostname == "www.zhipin.com" and url.path.startswith("/wapi/zpgeek/search/joblist"):
                return packet
        if allow_verification:
            continue
        html = page.html
        if blocked_page(page.url, html):
            if distinguish_verification and (any(part in urlsplit(page.url).path.casefold() for part in ("/security", "/verify"))
                                             or re.search("请完成验证|安全验证|滑动验证|异常访问|访问过于频繁", BeautifulSoup(html, "html.parser").get_text())):
                raise AppError(503, "BOSS_VERIFICATION_REQUIRED", "BOSS 直聘要求安全验证，请重新连接后在浏览器中完成验证。")
            if distinguish_verification:
                raise AppError(409, "BOSS_LOGIN_REQUIRED", LOGIN_EXPIRED)
            raise AppError(503, "BOSS_LOGIN_REQUIRED", "BOSS直聘要求搜索页验证，请运行登录助手在专用浏览器中手动完成验证后重试。")
    raise AppError(504, "BOSS_TIMEOUT", "等待浏览器职位列表响应超时，未取得岗位。")


def open_search(page, target, timeout):
    if page.get(target, retry=0, timeout=timeout) is False:
        raise AppError(502, "BOSS_NAVIGATION_FAILED", "Chrome 已打开，但未能加载 BOSS 职位搜索页。请检查网络后重试。")


def account_controls(page):
    if urlsplit(page.url).hostname != "www.zhipin.com":
        return set()
    soup = BeautifulSoup(page.html, "html.parser")
    return {element.get_text(strip=True) for element in soup.select(
        "header a, header button, #header li, #header a, #header button, .user-nav li, .user-nav a, .user-nav button"
    )}


def has_account_menu(page):
    return "退出登录" in account_controls(page)


def login_prompt_visible(page):
    controls = account_controls(page)
    return "退出登录" not in controls and bool(controls & {"登录", "登录/注册", "登录 / 注册", "登录｜注册"})


def check_search_access(page, jobs):
    # Inspect the raw list before filtering. Zero local matches do not imply a lost login.
    if any(re.search(r"登录(?:后|查看)|请先登录", job.salary) for job in jobs):
        raise AppError(409, "BOSS_LOGIN_REQUIRED", LOGIN_EXPIRED)
    if all(job.salary == "未提供" for job in jobs) and login_prompt_visible(page):
        raise AppError(409, "BOSS_LOGIN_REQUIRED", LOGIN_EXPIRED)
    if not jobs and not has_account_menu(page):
        empty = BeautifulSoup(page.html, "html.parser").select_one(".search-job-result-empty, .job-empty, .search-none")
        if not empty:
            raise AppError(409, "BOSS_LOGIN_REQUIRED", LOGIN_UNCONFIRMED)


def collect_more(page, query, jobs, body, deadline, cancel=None):
    """Scroll the normal result list while the site reports more jobs."""
    from app.services.boss_service import BossJobService

    seen = {job.job_id for job in jobs}
    while time.monotonic() < deadline - 1 and not (cancel and cancel.is_set()):
        if isinstance(body, (str, bytes)):
            body = json.loads(body)  # already validated by parse_job_response
        if not body["zpData"].get("hasMore") or len(BossJobService._filter(jobs, query)) >= query.limit:
            break
        page.scroll.to_bottom()
        try:
            packet = wait_job_packet(page, min(deadline - 1, time.monotonic() + 4),
                                     distinguish_verification=True, cancel=cancel)
            if not packet:
                break
            body = packet.response.body
            more = [job for job in parse_job_response(body) if job.job_id not in seen]
        except AppError as exc:
            if exc.code == "BOSS_TIMEOUT":
                break
            raise
        if not more:
            break
        seen.update(job.job_id for job in more)
        jobs.extend(more)
    return jobs


def read_job_description(page, job, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0 or page.get(job.source_url, retry=0, timeout=min(5, remaining)) is False:
        raise AppError(504, "BOSS_DETAIL_TIMEOUT", "职位详情加载超时。")
    while (remaining := deadline - time.monotonic()) > 0:
        html = page.html
        if blocked_page(page.url, html):
            if any(part in urlsplit(page.url).path.casefold() for part in ("/security", "/verify")):
                raise AppError(503, "BOSS_VERIFICATION_REQUIRED", "职位详情需要网站验证，请重新连接 BOSS 直聘。")
            raise AppError(409, "BOSS_LOGIN_REQUIRED", "职位详情需要登录，请重新连接 BOSS 直聘。")
        try:
            current = canonical_job_url(page.url)
        except ValueError:
            current = None
        if current == job.source_url:
            # Read the rendered text so invisible markup from the page does not enter the JD.
            if hasattr(page, "run_js"):
                description = page.run_js(f"return document.querySelector({json.dumps(DETAIL_SELECTOR)})?.innerText || '';",
                                          timeout=min(1, remaining))
            else:
                description = parse_job_description(html)
            if isinstance(description, str) and description.strip():
                return description.strip()[:MAX_JOB_DESCRIPTION]
        time.sleep(min(.2, remaining))
    raise AppError(502, "BOSS_DETAIL_UNAVAILABLE", "未能读取该职位的描述，请打开原职位核对。")


def enrich_job_details(page, cards, deadline, cancel=None):
    reason = None
    for card in cards:
        if card.job_description:
            continue
        if (cancel is not None and cancel.is_set()) or time.monotonic() >= deadline - 4:
            reason = "详情采集时间不足。"
            break
        try:
            card.job_description = read_job_description(page, card, min(deadline - 4, time.monotonic() + 7))
        except AppError as exc:
            reason = exc.message
            if exc.code in {"BOSS_LOGIN_REQUIRED", "BOSS_VERIFICATION_REQUIRED", "BOSS_DETAIL_TIMEOUT"}:
                break
        except Exception:
            reason = "职位详情页面读取失败。"
            break
    missing = sum(not card.job_description for card in cards)
    return [f"已获取 {len(cards) - missing}/{len(cards)} 条职位描述。{LIST_WARNING}{reason or ''}"] if missing else []


def collect_job_detail(settings, card, deadline, connection_id=None):
    try:
        with open_page(settings, connection_id) as page:
            return read_job_description(page, card, deadline - 3)
    except AppError:
        raise
    except Exception:
        raise AppError(502, "BOSS_DETAIL_UNAVAILABLE", "职位详情读取失败，请检查浏览器和登录状态。") from None


def collect_jobs(settings, query, deadline, connection_id=None):
    from app.services.boss_service import BossJobService, search_url

    try:
        with (open_page(settings, connection_id) if connection_id else open_page(settings)) as page:
            page.listen.start(LIST_RESPONSE)
            try:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AppError(504, "BOSS_TIMEOUT", "启动浏览器超时。")
                open_search(page, search_url(query), remaining)
                try:
                    # Leave time to inspect login controls and close the browser before the service timeout.
                    packet = wait_job_packet(page, deadline - 1 if connection_id else deadline,
                                             distinguish_verification=bool(connection_id))
                    jobs = parse_job_response(packet.response.body)
                    if connection_id:
                        check_search_access(page, jobs)
                    jobs = collect_more(page, query, jobs, packet.response.body, deadline)
                except AppError as exc:
                    if connection_id and exc.code in {"BOSS_RESPONSE_INVALID", "BOSS_TIMEOUT"}:
                        if login_prompt_visible(page):
                            raise AppError(409, "BOSS_LOGIN_REQUIRED", LOGIN_EXPIRED) from exc
                        if exc.code == "BOSS_RESPONSE_INVALID" and not has_account_menu(page):
                            raise AppError(409, "BOSS_LOGIN_REQUIRED", LOGIN_UNCONFIRMED) from exc
                    raise
            finally:
                page.listen.stop()
            warnings = enrich_job_details(page, BossJobService._filter(jobs, query), deadline)
            return jobs, warnings
    except AppError:
        raise
    except Exception:
        raise AppError(502, "BOSS_FETCH_FAILED", "持久化浏览器采集失败，请检查浏览器和本机登录状态。") from None
