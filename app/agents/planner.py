"""Build and execute bounded plans over the existing Agent tools."""

from dataclasses import dataclass, field
import json
import logging
import re
import time
from typing import TypedDict

from langgraph.graph import END, START, StateGraph
from pydantic import ValidationError

from app.agents.advice_tools import make_advice_tools
from app.agents.intent import LABELS
from app.agents.knowledge import knowledge_turn
from app.agents.tools import make_read_resume, make_search_boss_jobs
from app.core.errors import AppError
from app.schemas.agent import KnowledgeSource
from app.schemas.jobs import BossSearchInput
from app.services.boss_service import CITIES


logger = logging.getLogger("jobpilot.planner")
TOOLS = {
    "job_search": "search_boss_jobs", "resume_read": "read_resume",
    "resume_advice": "suggest_resume_changes", "learning_plan": "create_learning_plan",
    "knowledge": "search_knowledge_base",
}
REFERENCE = re.compile(r"第\s*([一二三四五六七八九十]|[0-9０-９]{1,2})\s*(?:个|条|项)")
CARD_NUMBER = {value: index for index, value in enumerate("一二三四五六七八九十", 1)}
PROFILE_SECTIONS = {"项目": "projects", "技能": "skills", "教育": "education", "实习": "experiences"}


@dataclass
class Task:
    id: str
    intent: str
    args: dict = field(default_factory=dict)
    depends_on: tuple[str, ...] = ()
    missing: str = ""
    waiting: str = ""


class Execution(TypedDict):
    progress: list[dict]
    tool_steps: list[dict]
    outputs: dict[str, dict]
    job_cards: list
    advice_results: list
    knowledge_sources: list
    new_job_search: bool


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


def supplied_jd(question):
    found = re.search(r"(?:JD|岗位描述|修改建议和学习计划|修改建议与学习计划)\s*[:：]\s*(.+)", question, re.I | re.S)
    return found[1].strip() if found else ""


def advice_arguments(phrase, question, provided_jd):
    if card := REFERENCE.search(phrase):
        return {"job_index": CARD_NUMBER[card[1]] if card[1] in CARD_NUMBER else int(card[1])}
    if provided_jd:
        return {}
    source = supplied_jd(question)
    if source:
        return {"jd_text": source}
    role = re.search(r"(?:针对|面向|以)\s*(.{2,70}?)(?:为目标|制定|做|生成|安排|给我|提供|的学习计划|的简历建议)", phrase)
    return {"target_role": role[1].strip()} if role else {}


def make_plan(matches, body, question):
    tasks, seen = [], {}
    for match in matches:
        kind = match.intent
        if kind in seen or kind not in TOOLS:
            continue
        task = Task(str(len(tasks) + 1), kind)
        phrase = match.phrase
        if kind == "job_search":
            task.args, task.missing = job_arguments(phrase)
            task.waiting = "job_fields" if task.missing else ""
        elif kind in {"learning_plan", "resume_advice"}:
            task.args = advice_arguments(phrase, question, body.jd_text)
        elif kind == "resume_read":
            sections = [section for word, section in PROFILE_SECTIONS.items() if word in phrase]
            task.args = {"section": sections[0] if len(sections) == 1 else "all"}
        else:
            task.args = {"query": phrase}
        tasks.append(task)
        seen[kind] = task.id
    if len(tasks) < 2:
        return []

    for task in tasks:
        if task.intent in {"learning_plan", "resume_advice"}:
            if "job_search" in seen and ("job_index" in task.args or not (task.args or body.jd_text)):
                task.depends_on = (seen["job_search"],)
            elif not (task.args or body.jd_text):
                task.missing = "请提供目标岗位名称、粘贴 JD，或指定一张岗位卡片。"
                task.waiting = "target"
        elif task.intent == "knowledge" and "resume_read" in seen and any(
            word in task.args["query"] for word in ("补充", "根据", "结合", "适合", "相关")
        ):
            task.depends_on = (seen["resume_read"],)

    ordered, mapped = [], {}
    while tasks:
        ready = next((task for task in tasks if all(key in mapped for key in task.depends_on)), None)
        if ready is None:
            raise AppError(422, "PLAN_INVALID", "任务计划的依赖关系形成循环。")
        tasks.remove(ready)
        mapped[ready.id] = str(len(ordered) + 1)
        ready.id = mapped[ready.id]
        ready.depends_on = tuple(mapped[key] for key in ready.depends_on)
        ordered.append(ready)
    return ordered


def public_step(task, status, summary):
    return {
        "id": task.id, "intent": task.intent, "title": LABELS[task.intent],
        "depends_on": list(task.depends_on), "status": status, "summary": summary,
    }


async def execute_plan(tasks, body, store, revision, boss_service, analysis_model, previous_jobs,
                       *, database, settings, user_id, scope, question, deadline, checkpoint=None, resume_step=None):
    if len(tasks) > settings.agent_max_tool_calls:
        return {
            "plan": [public_step(task, "skipped", "本轮计划超过工具调用上限。") for task in tasks],
            "answer": "本轮任务超过工具调用上限，请分成两条消息。",
            "tool_steps": [], "job_cards": [], "job_search_performed": False,
            "advice_results": [], "knowledge_sources": [],
        }
    identifiers = set()
    for task in tasks:
        if task.id in identifiers or task.intent not in TOOLS or not set(task.depends_on) <= identifiers:
            raise AppError(422, "PLAN_INVALID", "任务计划中的步骤或依赖关系无效。")
        identifiers.add(task.id)

    saved = checkpoint or {}
    saved_steps = {step["id"]: step for step in saved.get("plan", [])}
    jobs_context = {"cards": saved.get("job_cards") or previous_jobs}
    tools = {"resume_read": make_read_resume(store, body.resume_id, revision)}
    if boss_service is not None:
        tools["job_search"] = make_search_boss_jobs(boss_service)
    advice = make_advice_tools(
        store, analysis_model, body.resume_id, revision, get_jobs=lambda: jobs_context["cards"],
        jd_context=body.jd_text, user_materials=[question], deadline=deadline,
    )
    tools.update(zip(("resume_advice", "learning_plan"), advice, strict=True))

    async def dispatch(state):
        task = tasks[len(state["progress"])]
        outputs = dict(state["outputs"])
        progress, steps = list(state["progress"]), list(state["tool_steps"])
        job_cards, advice_results = list(state["job_cards"]), list(state["advice_results"])
        sources = list(state["knowledge_sources"])
        new_job_search = state["new_job_search"]
        previous = saved_steps.get(task.id)
        if previous and (previous["status"] in {"completed", "failed"} or
                         previous["status"] == "needs_input" and task.id != resume_step):
            return {"progress": [*progress, previous]}
        status, summary = "completed", ""
        dependencies = [outputs.get(key) for key in task.depends_on]
        if any(output is None for output in dependencies):
            status, summary = "skipped", "前置任务未完成，需要先解决前一步。"
        elif task.missing:
            status, summary = "needs_input", task.missing
        else:
            task.waiting = ""
            started = time.monotonic()
            code = None
            try:
                if started >= deadline:
                    raise AppError(504, "AGENT_TIMEOUT", "本轮执行时间已用完，请重试剩余任务。")
                args = dict(task.args)
                if task.intent in {"resume_advice", "learning_plan"} and (dependencies or "job_index" in args):
                    cards = dependencies[0]["cards"] if dependencies else jobs_context["cards"]
                    index = args.get("job_index")
                    if index is None and len(cards) == 1:
                        index = 1
                    if index is None or not 1 <= index <= len(cards):
                        if not cards and dependencies:
                            raise AppError(409, "PLAN_JOB_NO_CARDS", "本轮没有取得岗位，请调整搜索条件。")
                        hint = f"可用岗位共 {len(cards)} 条，请选择有效序号或直接提供目标岗位。"
                        code = "PLAN_JOB_REFERENCE_MISSING" if dependencies else "ADVICE_JOB_NOT_FOUND"
                        raise AppError(409, code, hint)
                    args = {"job_index": index}
                if task.intent == "knowledge":
                    query = args["query"]
                    if dependencies:
                        terms = dependencies[0]["resume_terms"]
                        if terms:
                            query += "\n" + "、".join(terms[:6])
                    answer, trace, found = await knowledge_turn(database, settings, user_id, query, scope, deadline)
                    if trace[0]["status"] != "success":
                        raise AppError(422, trace[0]["code"], answer)
                    sources = found
                    summary = answer
                    outputs[task.id] = {}
                else:
                    if task.intent not in tools:
                        raise AppError(503, "PLAN_TOOL_UNAVAILABLE", "相关工具目前不可用。")
                    if task.intent == "job_search":
                        args = BossSearchInput.model_validate(args).model_dump()
                        new_job_search = True
                    response = await tools[task.intent].ainvoke({
                        "type": "tool_call", "id": f"planned-{task.id}", "name": TOOLS[task.intent], "args": args,
                    })
                    data = json.loads(response.content)
                    if response.status != "success" or not data.get("ok"):
                        raise AppError(422, data.get("code", "TOOL_FAILED"), data.get("message", "工具执行失败。"))
                    if task.intent == "job_search":
                        job_cards = response.artifact["jobs"]
                        jobs_context["cards"] = job_cards
                        outputs[task.id] = {"cards": job_cards}
                        summary = f"取得 {len(job_cards)} 条岗位。"
                        if response.artifact.get("warnings"):
                            summary += " " + " ".join(response.artifact["warnings"])
                    elif task.intent == "resume_read":
                        profile = data["data"]
                        labels = {"education": "教育", "experiences": "经历", "projects": "项目", "skills": "技能"}
                        counts = "、".join(f"{labels[key]} {len(value)} 项" for key, value in profile.items())
                        names = [item["name"] for item in profile.get("skills", [])
                                 if item.get("level") in {"mentioned", "applied"}]
                        terms = names or [item["title"] for item in profile.get("projects", [])]
                        outputs[task.id] = {"resume_terms": terms[:6]}
                        summary = f"已读取当前简历（{counts}）。"
                        if names:
                            summary += " 已记录的技能包括 " + "、".join(names[:6]) + "。"
                    else:
                        advice_results.append(response.artifact)
                        outputs[task.id] = {}
                        summary = f"已生成{LABELS[task.intent]}。"
            except AppError as exc:
                task.waiting = {
                    "PLAN_JOB_REFERENCE_MISSING": "job_index", "RESUME_REQUIRED": "resume",
                    "RESUME_NOT_STRUCTURED": "resume", "ADVICE_TARGET_REQUIRED": "target",
                    "ADVICE_JOB_NOT_FOUND": "previous_job",
                }.get(exc.code, "")
                status = "needs_input" if task.waiting else "failed"
                summary, code = exc.message, exc.code
            except (ValidationError, ValueError, TypeError, KeyError):
                status, summary, code = "failed", "任务参数或工具结果格式不正确，请核对后重试。", "PLAN_TOOL_INVALID"
                logger.warning("planned_tool_invalid intent=%s", task.intent)
            steps.append({
                "tool": TOOLS[task.intent], "status": "success" if status == "completed" else "error",
                "summary": summary, "code": code,
                "duration_ms": max(0, round((time.monotonic() - started) * 1000)),
            })
        progress.append(public_step(task, status, summary))
        return {
            "progress": progress, "tool_steps": steps, "outputs": outputs,
            "job_cards": job_cards, "advice_results": advice_results, "knowledge_sources": sources,
            "new_job_search": new_job_search,
        }

    graph = StateGraph(Execution)
    graph.add_node("dispatch", dispatch)
    graph.add_edge(START, "dispatch")
    graph.add_conditional_edges("dispatch", lambda state: END if len(state["progress"]) == len(tasks) else "dispatch",
                                {END: END, "dispatch": "dispatch"})
    result = await graph.compile().ainvoke({
        "progress": [], "tool_steps": saved.get("tool_steps", []),
        "outputs": saved.get("outputs", {}), "job_cards": saved.get("job_cards", []),
        "advice_results": saved.get("advice_results", []),
        "knowledge_sources": [KnowledgeSource.model_validate(source) for source in saved.get("knowledge_sources", [])],
        "new_job_search": False,
    }, config={"recursion_limit": len(tasks) + 4})
    result["plan"] = result.pop("progress")
    result["answer"] = "\n".join(f"{step['id']}. {step['title']} · {step['summary']}" for step in result["plan"])
    result["job_search_performed"] = result.pop("new_job_search")
    return result
