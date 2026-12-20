"""Server-side snapshots for plans waiting for a user's reply."""

from dataclasses import asdict
import re
from uuid import uuid4

from app.agents.job_search_agent import NUMBER_TEXT, job_filters, missing_job_fields, number_value
from app.agents.planner import REFERENCE, Task, execute_plan, public_step, supplied_jd
from app.core.errors import AppError
from app.schemas.agent import AgentInput, KnowledgeScope
from app.services.boss_service import CITIES


CANCEL = re.compile(r"^(?:取消(?:当前)?计划|停止(?:当前)?计划|不用继续了)[。！!\s]*$")
CONTINUE = re.compile(r"^(?:继续(?:执行)?|好了|可以了|(?:简历)?已(?:上传|保存|更新)(?:了)?)[。！!\s]*$")
SHORT_FILTER = re.compile(
    r"^(?:城市|地点|去|选|看|想看|只看|是|在|改成|改为|实习|全职|市|即可|就|的|吧|也可以|都可以|优先|[\s、，,。]|"
    + "|".join(CITIES) + r")+$"
)
ROLE = re.compile(r"^(?:(?:目标|岗位方向)(?:岗位)?\s*(?:是|为|[:：])\s*)?([^。！？!?\n]{2,70})$")
ROLE_WORDS = re.compile(r"工程师|开发|后端|前端|测试|运营|算法|产品|数据|安全|设计|Agent|Java|Python", re.I)
NUMBER = re.compile(rf"^[\s#]*(?:选|用|按)?\s*({NUMBER_TEXT})\s*[。！!]?\s*$")

ORDINAL = re.compile(
    r"^(?:我选|(?:那就|就)?(?:选|按|用|改成)?)\s*"
    rf"第\s*{NUMBER_TEXT}\s*(?:个|条|项)(?:岗位|职位)?\s*"
    r"(?:吧|继续|就行)?[。！!\s]*$"
)


def selected_number(text):
    found = REFERENCE.search(text) if ORDINAL.fullmatch(text) else None
    found = found or NUMBER.fullmatch(text)
    if not found:
        return None
    return number_value(found[1])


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


def pending_search(checkpoint, query):
    if not checkpoint:
        return None
    for item in checkpoint["tasks"]:
        if item["waiting"] == "boss_connection" and item["intent"] == "job_search":
            if item["args"] != query:
                raise AppError(409, "BOSS_QUERY_CHANGED", "待恢复的计划与查询条件不一致。")
            return Task(**item)
    return None


async def continue_after_search(checkpoint, search, cards, step, *, store, model, settings, database, user_id, deadline, boss_service=None):
    # The connection endpoint already fetched this batch. Replay only its dependents.
    search.waiting = ""
    tasks = [search if item["id"] == search.id else Task(**item) for item in checkpoint["tasks"]]
    completed = public_step(search, "completed", step["summary"])
    saved = {
        **checkpoint,
        "plan": [completed if item["id"] == search.id else item for item in checkpoint["plan"]],
        "tool_steps": [step if item.get("boss_query") == search.args else item for item in checkpoint["tool_steps"]],
        "outputs": {**checkpoint["outputs"], search.id: {"cards": cards, "job_search_condition": search.args}},
        "job_cards": cards,
    }
    scope = KnowledgeScope.model_validate(saved["scope"])
    body = AgentInput(message=saved["question"], resume_id=saved["resume_id"],
                      resume_revision=saved["resume_revision"], jd_text=saved["jd_text"])
    result = await execute_plan(
        tasks, body, store, body.resume_revision, boss_service, model, saved["previous_jobs"],
        database=database, settings=settings, user_id=user_id, scope=scope,
        question=saved["question"], deadline=deadline, checkpoint=saved,
    )
    pending = save_checkpoint(
        tasks, result, question=saved["question"], jd_text=body.jd_text, scope=scope,
        resume_id=body.resume_id, revision=body.resume_revision, intent_trace=saved["intent_trace"],
        previous_jobs=saved["previous_jobs"], task_id=saved["task_id"],
    )
    return result, pending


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
