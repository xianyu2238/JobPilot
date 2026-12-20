"""Bounded browser collection, short cache, and explicit access failures."""

import asyncio
from copy import deepcopy
from pathlib import Path
import re
from threading import Lock
import time
from urllib.parse import urlencode, urlsplit

from app.core.errors import AppError
from app.schemas.jobs import BossSearchInput, JobSearchResult
from app.services.boss_parser import blocked_page, parse_job_cards, parse_job_description
from app.services.boss_session import restore_session_storage

PROJECT_ROOT = Path(__file__).resolve().parents[2]
CITIES = {
    "全国": "100010000", "北京": "101010100", "上海": "101020100", "天津": "101030100",
    "重庆": "101040100", "广州": "101280100", "深圳": "101280600", "杭州": "101210100",
    "成都": "101270100", "武汉": "101200100", "南京": "101190100", "苏州": "101190400",
    "西安": "101110100", "长沙": "101250100", "郑州": "101180100", "合肥": "101220100",
    "厦门": "101230200", "福州": "101230100", "宁波": "101210400", "青岛": "101120200",
    "济南": "101120100", "东莞": "101281600", "佛山": "101280800",
}


def search_url(query: BossSearchInput) -> str:
    city = query.city.removesuffix("市")
    if city not in CITIES:
        raise AppError(422, "BOSS_CITY_UNSUPPORTED", "暂不支持该城市，请选择：" + "、".join(CITIES))
    keyword = query.keyword
    if query.job_type == "internship" and "实习" not in keyword:
        keyword += " 实习"
    return "https://www.zhipin.com/web/geek/jobs?" + urlencode({"query": keyword, "city": CITIES[city]})


def state_path(settings) -> Path:
    configured = Path(settings.boss_storage_state_path)
    return configured if configured.is_absolute() else PROJECT_ROOT / configured


def launch_options(settings, headless=True):
    options = {"headless": headless}
    if settings.boss_browser_channel:
        options["channel"] = settings.boss_browser_channel
    return options


def access_error():
    return AppError(503, "BOSS_LOGIN_REQUIRED", "BOSS直聘要求登录或安全验证，本次未取得岗位。请先运行本机登录助手完成登录/验证，再重试；也可打开 BOSS直聘查看。")


class BossJobService:
    def __init__(self, settings, collector=None, detail_collector=None):
        self.settings = settings
        self.collector = collector or (self._drission_collect if settings.boss_collector == "drission" else self._browser_collect)
        self.detail_collector = detail_collector or (self._drission_detail if collector is None and settings.boss_collector == "drission" else None)
        self._cache = {}
        self._gate = Lock()

    async def search(self, query: BossSearchInput, *, browser_settings=None, connection_id=None) -> JobSearchResult:
        search_url(query)  # validate before launching a browser
        key = (connection_id, query.keyword.casefold(), query.city.removesuffix("市"), query.job_type, query.limit)
        now = time.monotonic()
        for old_key, (stamp, _) in list(self._cache.items()):
            if now - stamp >= self.settings.boss_cache_seconds:
                del self._cache[old_key]
        if key in self._cache:
            result = deepcopy(self._cache[key][1])
            result.cached = True
            return result
        if not self._gate.acquire(blocking=False):
            raise AppError(429, "BOSS_BUSY", "另一个招聘查询正在进行，请稍后重试。")
        deadline = now + self.settings.boss_timeout_seconds

        def collect():
            try:
                if browser_settings is not None:
                    from app.services.boss_drission import collect_jobs

                    return collect_jobs(browser_settings, query, deadline, connection_id)
                return self.collector(query, deadline)
            finally:
                self._gate.release()

        try:
            async with asyncio.timeout(self.settings.boss_timeout_seconds):
                jobs, warnings = await asyncio.to_thread(collect)
        except TimeoutError:
            raise AppError(504, "BOSS_TIMEOUT", "招聘查询超时，请稍后重试。") from None
        result = self.result(query, jobs, warnings)
        if result.jobs and self.settings.boss_cache_seconds:
            if len(self._cache) >= 20:
                self._cache.pop(next(iter(self._cache)))
            self._cache[key] = (time.monotonic(), deepcopy(result))
        return result

    async def detail(self, card, *, browser_settings=None, connection_id=None, deadline=None):
        if card.job_description:
            return card.job_description
        if browser_settings is None and self.detail_collector is None:
            raise AppError(502, "BOSS_DETAIL_UNAVAILABLE", "当前采集服务无法读取职位详情。")
        now = time.monotonic()
        stop_at = min(now + self.settings.boss_timeout_seconds, deadline if deadline is not None else float("inf"))
        if stop_at - now <= 4:
            raise AppError(504, "BOSS_DETAIL_TIMEOUT", "获取职位描述的时间不足。")
        if not self._gate.acquire(blocking=False):
            raise AppError(429, "BOSS_BUSY", "另一个招聘查询正在进行，请稍后重试。")

        def collect():
            try:
                if browser_settings is not None:
                    from app.services.boss_drission import collect_job_detail
                    return collect_job_detail(browser_settings, card, stop_at, connection_id)
                return self.detail_collector(card, stop_at)
            finally:
                self._gate.release()

        try:
            async with asyncio.timeout(stop_at - now):
                return await asyncio.to_thread(collect)
        except TimeoutError:
            raise AppError(504, "BOSS_DETAIL_TIMEOUT", "职位详情读取超时。") from None

    def result(self, query, jobs, warnings):
        cards = self._filter(jobs, query)
        if len(cards) < query.limit:
            warnings = [*warnings, f"请求 {query.limit} 条，本次取得 {len(cards)} 条符合条件的岗位。"]
        return JobSearchResult(keyword=query.keyword, city=query.city.removesuffix("市"),
                               job_type=query.job_type, limit=query.limit, jobs=cards, warnings=warnings)

    @staticmethod
    def _filter(jobs, query):
        result, seen, identities = [], set(), set()
        city = query.city.removesuffix("市")
        for job in jobs:
            identity = (job.title, job.company, job.location, job.salary)
            if job.source_url in seen or identity in identities:
                continue
            if city != "全国" and not job.location.startswith(city):
                continue
            searchable = (job.title + " " + job.requirements).casefold()
            technologies = re.findall(r"[A-Za-z][A-Za-z0-9+#.]*", query.keyword)
            if any(not re.search(r"(?<![a-z0-9])" + re.escape(token.casefold()) + r"(?![a-z0-9])", searchable) for token in technologies):
                continue
            if "后端" in query.keyword and not any(term in searchable for term in ("后端", "后台", "服务端")):
                continue
            hardware_terms = ("数字后端", "芯片", "集成电路", "物理设计", "ASIC")
            if "后端" in query.keyword and not any(term.casefold() in query.keyword.casefold() for term in hardware_terms):
                if any(term.casefold() in job.title.casefold() for term in hardware_terms):
                    continue
            internship = job.employment_type == "internship" or "实习" in (job.title + job.experience) or "在校" in job.experience and "天" in job.salary
            if (query.job_type == "internship") != internship:
                continue
            result.append(job)
            seen.add(job.source_url)
            identities.add(identity)
            if len(result) == query.limit:
                break
        return result

    def _drission_collect(self, query, deadline):
        from app.services.boss_drission import collect_jobs
        return collect_jobs(self.settings, query, deadline)

    def _drission_detail(self, card, deadline):
        from app.services.boss_drission import collect_job_detail
        return collect_job_detail(self.settings, card, deadline)

    def _browser_collect(self, query, deadline):
        from playwright.sync_api import Error, TimeoutError as BrowserTimeout, sync_playwright

        def remaining_ms():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AppError(504, "BOSS_TIMEOUT", "招聘查询超时，请稍后重试。")
            return max(1, int(remaining * 1000))

        try:
            with sync_playwright() as playwright:
                try:
                    browser = playwright.chromium.launch(**launch_options(self.settings))
                except Error:
                    raise AppError(503, "BOSS_BROWSER_UNAVAILABLE", "无法启动采集浏览器。请安装 Microsoft Edge，或配置 Chromium 并运行 playwright install chromium。") from None
                try:
                    options = {"locale": "zh-CN"}
                    saved = state_path(self.settings)
                    if saved.exists():
                        options["storage_state"] = str(saved)
                    context = browser.new_context(**options)
                    restore_session_storage(context, saved)
                    page = context.new_page()
                    response = page.goto(search_url(query), wait_until="domcontentloaded", timeout=remaining_ms())
                    if response and response.status in {401, 403, 429}:
                        raise access_error()
                    html = page.content()
                    if blocked_page(page.url, html):
                        raise access_error()
                    page.wait_for_function("""() =>
                        document.querySelector('.job-card-wrapper, .job-card-box, .job-list li, .job-list-box > li, .search-job-result-empty, .job-empty, .search-none')
                        || /\\/(verify|security|login)/.test(location.pathname)
                        || location.pathname === '/'
                        || /请完成验证|安全验证|请先登录/.test(document.body?.innerText || '')
                    """, timeout=remaining_ms())
                    html = page.content()
                    if blocked_page(page.url, html) or urlsplit(page.url).path == "/":
                        raise access_error()
                    if urlsplit(page.url).path.rstrip("/") != "/web/geek/jobs":
                        raise AppError(502, "BOSS_PAGE_CHANGED", "搜索页面跳转到了其他页面，未取得有效岗位。")
                    jobs = self._filter(parse_job_cards(html), query)
                    if not jobs:
                        from bs4 import BeautifulSoup
                        soup = BeautifulSoup(html, "html.parser")
                        if soup.select_one(".search-job-result-empty, .job-empty, .search-none"):
                            return [], ["页面未找到符合条件的岗位。"]
                        if soup.select_one(".job-card-wrapper, .job-card-box, .job-list li, .job-list-box > li"):
                            return [], ["已读取搜索列表，但没有可核对为指定城市及实习/全职条件的有效岗位。"]
                        raise AppError(502, "BOSS_PAGE_CHANGED", "招聘页面结构发生变化，未能读取有效岗位。")
                    warnings = []
                    # Enrich the selected jobs while the browser still has time.
                    for job in jobs:
                        if remaining_ms() < 3000:
                            warnings.append("详情采集时间不足，部分要求仅来自列表摘要。")
                            break
                        try:
                            detail = page.goto(job.source_url, wait_until="domcontentloaded", timeout=min(7000, remaining_ms()))
                            detail_html = page.content()
                            if (detail and detail.status in {401, 403, 429}) or blocked_page(page.url, detail_html):
                                warnings.append("职位详情需要验证，要求仅展示列表中可见的内容。")
                                break
                            description = parse_job_description(detail_html)
                            if description:
                                job.job_description = description
                                job.requirements = description[:750]
                        except BrowserTimeout:
                            warnings.append("部分职位详情加载超时，要求仅展示列表摘要。")
                            break
                    return jobs, warnings
                finally:
                    browser.close()
        except AppError:
            raise
        except BrowserTimeout:
            raise AppError(504, "BOSS_TIMEOUT", "招聘列表加载超时，可能需要本机登录或验证，请完成后重试。") from None
        except (Error, OSError, ValueError):
            raise AppError(502, "BOSS_FETCH_FAILED", "招聘页面读取失败，请检查浏览器、网络和本机登录状态。") from None
