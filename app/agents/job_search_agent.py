"""Job Search Agent for search criteria, BOSS results, and existing JD matching."""

import re
import time

from app.agents.results import failure_result, job_search_result
from app.agents.specialist import ToolAgent
from app.agents.tools import make_search_boss_jobs
from app.core.errors import AppError
from app.core.telemetry import observe, set_fields, span_error, trace_content
from app.services.boss_service import CITIES
from app.services.match_service import MatchService


DIGITS = {"零": 0, "两": 2, **{c: i for i, c in enumerate("一二三四五六七八九", 1)}}
NUMBER_TEXT = r"(?:\d{1,9}|[一二两三四五六七八九十百零]{1,7})"
COUNT = re.compile(rf"(?<![\d一二两三四五六七八九十百零])(?:前\s*)?({NUMBER_TEXT})\s*(?:条|个|份|家|则)(?!月|星期|工作日|小时|建议|计划|简历|学习|项目)")


def number_value(value):
    if value.isdecimal():
        return int(value)
    total = digit = 0
    for char in value:
        if char in "十百":
            total += (digit or 1) * (10 if char == "十" else 100)
            digit = 0
        else:
            digit = DIGITS[char]
    return total + digit


def search_count(phrase):
    for match in COUNT.finditer(phrase):
        if not re.search(r"(?:第|选择?|挑选?|挑出|给我写|制定|生成|做)\s*$", phrase[:match.start()]):
            return match
    return None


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
    if count := search_count(phrase):
        args["limit"] = number_value(count[1])
        keyword = phrase[:count.start()] + phrase[count.end():]
    for city in CITIES:
        keyword = keyword.replace(city + "市", "").replace(city, "")
    keyword = re.sub(r"^(?:请|先|帮我|给我|在|通过|BOSS直聘|BOSS|[\s，,])*(?:搜索|搜|找|查找|查一下|查|检索)?(?:一下)?\s*", "", keyword, flags=re.I)
    keyword = re.sub(r"(?:全职|日常实习|暑期实习|实习生|实习|的?岗位|的?职位|招聘|的薪资|薪资|的待遇|待遇)", "", keyword).strip(" ，,。！？!?")
    keyword = keyword.strip(" 的")
    if keyword and len(keyword) <= 80:
        args["keyword"] = keyword
    return args, missing_job_fields(args)


class JobSearchAgent(ToolAgent):
    def __init__(self, service, **execution):
        super().__init__("job_search_agent", [make_search_boss_jobs(service)], **execution)

    @staticmethod
    async def search(service, query):
        started = time.monotonic()
        with observe("agent.job_search_agent", specialist="job_search_agent") as specialist:
            trace_content(specialist, input_data=query)
            with observe("agent.tool.search_boss_jobs", "tool", tool_name="search_boss_jobs") as observation:
                trace_content(observation, input_data=query)
                try:
                    data = await service.search(query)
                    result = job_search_result(data, started=started)
                    set_fields(observation, tool_status="success", result_count=len(data.jobs), cached=data.cached)
                except AppError as exc:
                    result = failure_result("search_boss_jobs", exc.code, exc.message, started=started, http_status=exc.status)
                    span_error(observation, exc.code)
                    span_error(specialist, exc.code)
                    set_fields(observation, tool_status="error")
                trace_content(observation, output_data=result)
            trace_content(specialist, output_data=result)
        return result

    @staticmethod
    def match(store, model, body):
        return MatchService(store, model).analyze(body.resume_id, body.jd_text, body.resume_revision)
