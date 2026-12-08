"""Job Search Agent for search criteria, BOSS results, and existing JD matching."""

import re

from app.agents.specialist import ToolAgent
from app.agents.tools import make_search_boss_jobs
from app.core.telemetry import observe, set_fields
from app.services.boss_service import CITIES
from app.services.match_service import MatchService


def job_filters(phrase):
    cities = [city for city in CITIES if city in phrase]
    internship, fulltime = "实习" in phrase, "全职" in phrase
    filters = {"city": cities[0]} if len(cities) == 1 else {}
    if internship != fulltime:
        filters["job_type"] = "internship" if internship else "fulltime"
    return filters


def missing_job_fields(args):
    labels = {"city": "城市（或全国）", "job_type": "全职还是实习", "keyword": "岗位方向"}
    missing = [label for field, label in labels.items() if field not in args]
    return "请补充" + "、".join(missing) + "。" if missing else ""


def job_arguments(phrase):
    args = job_filters(phrase)
    keyword = phrase
    for city in CITIES:
        keyword = keyword.replace(city + "市", "").replace(city, "")
    keyword = re.sub(r"^(?:请|先|帮我|给我|在|通过|BOSS直聘|BOSS|[\s，,])*(?:搜索|搜|找|查找|查一下|查|检索)?\s*", "", keyword, flags=re.I)
    keyword = re.sub(r"(?:全职|日常实习|暑期实习|实习生|实习|岗位|职位|招聘|的薪资|薪资|的待遇|待遇)", "", keyword).strip(" ，,。！？!?")
    if keyword and len(keyword) <= 80:
        args["keyword"] = keyword
    return args, missing_job_fields(args)


class JobSearchAgent(ToolAgent):
    def __init__(self, service, **execution):
        super().__init__("job_search_agent", [make_search_boss_jobs(service)], **execution)

    @staticmethod
    async def search(service, query):
        with observe("agent.job_search_agent", specialist="job_search_agent"):
            with observe("agent.tool.search_boss_jobs", "tool", tool_name="search_boss_jobs") as observation:
                result = await service.search(query)
                set_fields(observation, tool_status="success", result_count=len(result.jobs), cached=result.cached)
        return result

    @staticmethod
    def match(store, model, body):
        return MatchService(store, model).analyze(body.resume_id, body.jd_text, body.resume_revision)
