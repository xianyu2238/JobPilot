"""Server-side snapshots for plans waiting for a user's reply."""

from dataclasses import asdict
import re
from uuid import uuid4

from app.agents.job_search_agent import job_filters, missing_job_fields
from app.agents.planner import CARD_NUMBER, REFERENCE, Task, supplied_jd
from app.services.boss_service import CITIES


CANCEL = re.compile(r"^(?:取消(?:当前)?计划|停止(?:当前)?计划|不用继续了)[。！!\s]*$")
CONTINUE = re.compile(r"^(?:继续(?:执行)?|好了|可以了|(?:简历)?已(?:上传|保存|更新)(?:了)?)[。！!\s]*$")
SHORT_FILTER = re.compile(
    r"^(?:城市|地点|去|选|看|想看|只看|是|在|改成|改为|实习|全职|市|即可|就|的|吧|也可以|都可以|优先|[\s、，,。]|"
    + "|".join(CITIES) + r")+$"
)
ROLE = re.compile(r"^(?:(?:目标|岗位方向)(?:岗位)?\s*(?:是|为|[:：])\s*)?([^。！？!?\n]{2,70})$")
ROLE_WORDS = re.compile(r"工程师|开发|后端|前端|测试|运营|算法|产品|数据|安全|设计|Agent|Java|Python", re.I)
NUMBER = re.compile(r"^[\s#]*(?:选|用|按)?\s*([一二三四五六七八九十]|[0-9０-９]{1,2})\s*[。！!]?\s*$")

ORDINAL = re.compile(
    r"^(?:我选|(?:那就|就)?(?:选|按|用|改成)?)\s*"
    r"第\s*(?:[一二三四五六七八九十]|[0-9０-９]{1,2})\s*(?:个|条|项)(?:岗位|职位)?\s*"
    r"(?:吧|继续|就行)?[。！!\s]*$"
)


def selected_number(text):
    found = REFERENCE.search(text) if ORDINAL.fullmatch(text) else None
    found = found or NUMBER.fullmatch(text)
    if not found:
        return None
    value = found[1]
    return CARD_NUMBER[value] if value in CARD_NUMBER else int(value)


def resume_request(checkpoint, body, message):
    tasks = [Task(**item) for item in checkpoint["tasks"]]
    pending = {item["id"] for item in checkpoint["plan"] if item["status"] == "needs_input"}
    number = selected_number(message)
    matches_filters = SHORT_FILTER.fullmatch(message)
    supplied_filters = job_filters(message) if matches_filters else {}
    keyword = re.fullmatch(r"(?:岗位方向|职位关键词)\s*(?:是|为|[:：])\s*(.{1,80})", message)
    jd = supplied_jd(message) or (body.jd_text if body.jd_text != checkpoint["jd_text"] else "")
    for task in tasks:
        if task.id not in pending:
            continue
        if task.waiting == "job_fields" and (matches_filters or keyword):
            task.args.update(supplied_filters)
            if keyword:
                task.args["keyword"] = keyword[1].strip()
            task.missing = missing_job_fields(task.args)
            return tasks, task.id, checkpoint["jd_text"]
        if task.waiting in {"job_index", "previous_job", "target"} and number is not None:
            task.args = {"job_index": number}
            task.missing = ""
            return tasks, task.id, checkpoint["jd_text"]
        if task.waiting == "target":
            role = ROLE.fullmatch(message)
            if jd or (role and ROLE_WORDS.search(role[1]) and not re.search(r"怎么|如何|帮我|^(?:查|搜|找|解释|比较)", message)):
                task.args = {} if jd else {"target_role": role[1].strip()}
                task.missing = ""
                return tasks, task.id, jd
        if task.waiting == "resume" and CONTINUE.fullmatch(message):
            return tasks, task.id, checkpoint["jd_text"]
    if CONTINUE.fullmatch(message):
        return tasks, next(task.id for task in tasks if task.id in pending), checkpoint["jd_text"]
    return None


def save_checkpoint(tasks, result, *, question, jd_text, scope, resume_id, revision, intent_trace, previous_jobs, task_id=None):
    if not any(step["status"] == "needs_input" for step in result["plan"]):
        return None
    return {
        "task_id": task_id or uuid4().hex,
        "tasks": [asdict(task) for task in tasks],
        "question": question,
        "jd_text": jd_text,
        "scope": scope.model_dump(),
        "resume_id": resume_id,
        "resume_revision": revision,
        "intent_trace": intent_trace,
        "previous_jobs": previous_jobs,
        "plan": result["plan"],
        "tool_steps": result["tool_steps"],
        "outputs": result["outputs"],
        "job_cards": result["job_cards"],
        "advice_results": result["advice_results"],
        "knowledge_sources": [source.model_dump(mode="json") for source in result["knowledge_sources"]],
    }


def clarification(checkpoint):
    if checkpoint:
        return next((step["summary"] for step in checkpoint["plan"] if step["status"] == "needs_input"), None)
    return None
