"""Deterministic parsing of rendered BOSS list/detail HTML; no LLM facts."""

from datetime import datetime, timezone
import re
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from app.schemas.jobs import JobCard, MAX_JOB_DESCRIPTION, canonical_job_url

CARD_SELECTOR = ".job-card-wrapper, .job-card-box"
DETAIL_SELECTOR = ".job-sec-text, .job-detail-section .text, .job-detail .text"


def text(node, selectors, default="", limit=800):
    for selector in selectors:
        match = node.select_one(selector)
        if match:
            value = " ".join(match.stripped_strings).strip()
            if value:
                return value[:limit]
    return default


def parse_job_cards(html: str) -> list[JobCard]:
    soup = BeautifulSoup(html, "html.parser")
    nodes = soup.select(CARD_SELECTOR) or soup.select(".job-list li, .job-list-box > li")
    cards, seen = [], set()
    fetched_at = datetime.now(timezone.utc)
    for node in nodes[:60]:
        link = node.select_one("a[href*='/job_detail/']")
        if not link:
            continue
        try:
            url = canonical_job_url(urljoin("https://www.zhipin.com", link.get("href", "")))
        except ValueError:
            continue
        if url in seen:
            continue
        title = text(node, [".job-name", ".job-title .name", ".job-title a"], limit=200)
        company = text(node, [".company-name", ".company-info .name", ".company-name-box"], limit=200)
        if not title or not company:
            continue
        tags = [" ".join(item.stripped_strings) for item in node.select(".tag-list li, .tag-list span, .job-limit span")]
        experience = next((item for item in tags if re.search(r"经验|应届|在校|实习|\d.*年", item)), "未提供")
        education = next((item for item in tags if re.search(r"本科|硕士|博士|大专|学历|高中|中专|初中", item)), "未提供")
        requirements = text(node, [".job-desc", ".job-text", ".info-desc"], limit=700)
        if not requirements:
            requirements = " / ".join(dict.fromkeys(tags))[:700] or "未提供"
        cards.append(JobCard(
            job_id=urlsplit(url).path.rsplit("/", 1)[-1].removesuffix(".html"),
            title=title, company=company, salary=text(node, [".salary", ".salary-text", ".job-salary"], "未提供", 100),
            location=text(node, [".job-area", ".job-area-wrapper", ".area-wrapper"], "未提供", 200),
            experience=experience[:100], education=education[:100], requirements=requirements,
            company_info=text(node, [".company-tag-list", ".company-info .tag-list"], limit=300),
            source_url=url, fetched_at=fetched_at,
        ))
        seen.add(url)
    return cards


def parse_detail_requirements(html: str) -> str:
    return parse_job_description(html)[:750]


def parse_job_description(html: str) -> str:
    node = BeautifulSoup(html, "html.parser").select_one(DETAIL_SELECTOR)
    if node is None:
        return ""
    for hidden in node.select("script, style, [hidden], [aria-hidden='true']"):
        hidden.decompose()
    return node.get_text("\n", strip=True)[:MAX_JOB_DESCRIPTION].strip()


def blocked_page(url: str, html: str) -> bool:
    path = urlsplit(url).path.casefold()
    if any(part in path for part in ("/security", "/verify", "/login", "/user/login")):
        return True
    # Login links in a normal job page do not imply that its content is blocked.
    soup = BeautifulSoup(html, "html.parser")
    if soup.select(CARD_SELECTOR) or soup.select_one(".job-sec-text"):
        return False
    visible = soup.get_text(" ", strip=True)
    return any(phrase in visible for phrase in ("请完成验证", "安全验证", "访问过于频繁", "异常访问", "滑动验证", "登录后查看", "请先登录"))
