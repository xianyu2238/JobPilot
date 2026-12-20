"""Read-only resume tool bound to the request's server-side context."""

import json
import logging
import time

from langchain_core.tools import tool
from pydantic import Field

from app.agents.results import failure_result, job_search_result, success_result, tool_response
from app.core.errors import AppError
from app.schemas.agent_result import ResumeReadResult, ResumeSection
from app.schemas.business import Schema
from app.schemas.jobs import BossSearchInput
from app.services.resume_service import hide_contacts

logger = logging.getLogger("jobpilot.agent_tools")


class ReadResumeInput(Schema):
    section: ResumeSection = Field(
        default="all", description="读取全部简历经历，或指定教育、实习、项目、技能类别。",
    )


def require_resume(store, resume_id, revision):
    if not resume_id:
        raise AppError(409, "RESUME_REQUIRED", "请先在「个人信息」上传并识别简历，或填写信息后保存。")
    resume = store.get(resume_id, "resume").response
    if revision is not None and resume.revision != revision:
        raise AppError(409, "RESUME_VERSION_CONFLICT", "个人信息版本已变化，请返回个人信息页面加载最新保存版本。")
    if resume.parse_status == "text_ready":
        raise AppError(409, "RESUME_NOT_STRUCTURED", "目前仅保存了识别原文，请先整理为个人信息或手动填写并保存。")
    return resume


def make_read_resume(store, resume_id, revision):
    @tool(args_schema=ReadResumeInput, response_format="content_and_artifact")
    def read_resume(section: str = "all"):
        """读取用户当前已保存的个人信息，用于回答个人经历和技能相关问题。"""
        started = time.monotonic()
        try:
            resume = require_resume(store, resume_id, revision)
            fields = ("education", "experiences", "projects", "skills") if section == "all" else (section,)
            data = {
                name: [item.model_dump(exclude={"evidence"}) for item in getattr(resume.parsed_data, name)]
                for name in fields
            }
            profile = ResumeReadResult(revision=resume.revision, section=section,
                                       **json.loads(hide_contacts(json.dumps(data, ensure_ascii=False))))
            result = success_result("read_resume", profile, f"已读取已保存个人信息 · 版本 {resume.revision} · {section}",
                                    warnings=[hide_contacts(item) for item in resume.warnings], started=started)
            response = tool_response(result)
            if len(response[0]) > 50000:
                raise AppError(422, "RESUME_CONTEXT_TOO_LARGE", "简历内容较长，请分别询问项目、技能、教育或实习经历。")
            return response
        except AppError as exc:
            return tool_response(failure_result("read_resume", exc.code, exc.message, started=started, http_status=exc.status))
        except Exception:
            logger.error("read_resume_failed")
            return tool_response(failure_result("read_resume", "TOOL_FAILED", "读取简历失败，请稍后重试。", started=started))

    return read_resume


def make_search_boss_jobs(service):
    @tool(args_schema=BossSearchInput, response_format="content_and_artifact")
    async def search_boss_jobs(keyword: str, city: str, job_type: str, limit: int = 3):
        """搜索 BOSS直聘的真实职位，按用户指定数量（默认3条）返回公司、薪资、地点、学历经验及要求。城市和全职/实习必须由用户指定；不需要用户简历。"""
        started = time.monotonic()
        try:
            result = await service.search(BossSearchInput(keyword=keyword, city=city, job_type=job_type, limit=limit))
            return tool_response(job_search_result(result, started=started))
        except AppError as exc:
            return tool_response(failure_result("search_boss_jobs", exc.code, exc.message, started=started, http_status=exc.status))
        except Exception:
            logger.error("search_boss_jobs_failed")
            return tool_response(failure_result("search_boss_jobs", "BOSS_FETCH_FAILED", "招聘查询失败，请稍后重试。", started=started))

    return search_boss_jobs
