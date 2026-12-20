"""Source-backed job cards, separate from model-generated answers."""

from datetime import datetime
from typing import Literal
from urllib.parse import urlsplit, urlunsplit

from pydantic import Field, field_validator

from app.schemas.business import Schema

BOSS_CONTINUABLE_ERRORS = {
    "BOSS_CONNECT_REQUIRED", "BOSS_LOGIN_REQUIRED", "BOSS_VERIFICATION_REQUIRED",
    "BOSS_TIMEOUT", "BOSS_BROWSER_UNAVAILABLE", "BOSS_NAVIGATION_FAILED",
}
MAX_JOB_DESCRIPTION = 14000


def canonical_job_url(value: str) -> str:
    url = urlsplit(value)
    if (url.scheme != "https" or url.hostname not in {"www.zhipin.com", "m.zhipin.com"}
            or url.username or url.password or url.port not in {None, 443}
            or not url.path.startswith("/job_detail/") or not url.path.endswith(".html")):
        raise ValueError("Invalid BOSS job URL")
    return urlunsplit(("https", "www.zhipin.com", url.path, "", ""))


class JobCard(Schema):
    job_id: str = Field(min_length=1, max_length=150)
    title: str = Field(min_length=1, max_length=200)
    company: str = Field(min_length=1, max_length=200)
    salary: str = Field(default="未提供", max_length=100)
    location: str = Field(default="未提供", max_length=200)
    experience: str = Field(default="未提供", max_length=100)
    education: str = Field(default="未提供", max_length=100)
    requirements: str = Field(default="未提供", max_length=800)
    job_description: str | None = Field(default=None, min_length=1, max_length=MAX_JOB_DESCRIPTION)
    company_info: str = Field(default="", max_length=300)
    employment_type: Literal["fulltime", "internship", "unknown"] = "unknown"
    source_url: str
    source: Literal["BOSS直聘"] = "BOSS直聘"
    fetched_at: datetime

    _validate_url = field_validator("source_url")(canonical_job_url)


class BossSearchInput(Schema):
    keyword: str = Field(min_length=1, max_length=80, description="职位关键词，例如 Python 后端工程师，不含城市。")
    city: str = Field(min_length=1, max_length=30, description="用户明确指定的城市，例如上海、北京、杭州，或明确指定全国；不要猜测。")
    job_type: Literal["fulltime", "internship"] = Field(description="用户明确指定全职(fulltime)还是实习(internship)，不明确时先追问。")
    limit: int = Field(default=3, ge=1, description="用户指定的岗位数量，未指定时为 3",
                       exclude_if=lambda value: value == 3)


class JobSearchResult(BossSearchInput):
    jobs: list[JobCard] = Field(default_factory=list)
    cached: bool = False
    warnings: list[str] = Field(default_factory=list)
