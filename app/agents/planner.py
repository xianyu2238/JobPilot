"""Build and execute bounded plans by delegating steps to specialist agents."""

import asyncio
from dataclasses import dataclass, field
import logging
import re
import time

from pydantic import ValidationError

from app.agents.career_agent import CareerAgent
from app.agents.intent import LABELS
from app.agents.interview_coach_agent import InterviewCoachAgent
from app.agents.job_search_agent import JobSearchAgent, NUMBER_TEXT, job_arguments, number_value
from app.agents.results import result_from_message, waiting_for
from app.core.agent_stream import progress
from app.core.errors import AppError
from app.core.telemetry import observe, record_error, set_fields, span_error, state_change, trace_content
from app.schemas.agent import KnowledgeSource
from app.schemas.jobs import BossSearchInput


logger = logging.getLogger("jobpilot.planner")
TOOLS = {
    "job_search": "search_boss_jobs", "resume_read": "read_resume",
    "resume_advice": "suggest_resume_changes", "learning_plan": "create_learning_plan",
    "knowledge": "search_knowledge_base",
}
REFERENCE = re.compile(rf"第\s*({NUMBER_TEXT})\s*(?:个|条|项)")
PROFILE_SECTIONS = {"项目": "projects", "技能": "skills", "教育": "education", "实习": "experiences"}


@dataclass
class Task:
    id: str
    intent: str
    args: dict = field(default_factory=dict)
    depends_on: tuple[str, ...] = ()
    missing: str = ""
    waiting: str = ""


@dataclass
class StepResult:
    progress: dict
    tool_step: dict | None = None
    output: dict | None = None
    advice: dict | None = None
    sources: list[KnowledgeSource] | None = None
    job_search_performed: bool = False


def supplied_jd(question):
    found = re.search(r"(?:JD|岗位描述|修改建议和学习计划|修改建议与学习计划)\s*[:：]\s*(.+)", question, re.I | re.S)
    return found[1].strip() if found else ""


def advice_arguments(phrase, question, provided_jd):
    if card := REFERENCE.search(phrase):
        return {"job_index": number_value(card[1])}
    if provided_jd:
        return {}
    source = supplied_jd(question)
    if source:
        return {"jd_text": source}
    role = re.search(r"(?:针对|面向|以)\s*(.{2,70}?)(?:为目标|制定|做|生成|安排|给我|提供|的学习计划|的简历建议)", phrase)
    return {"target_role": role[1].strip()} if role and role[1].strip() not in {"这个岗位", "这个职位", "该岗位", "该职位"} else {}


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
    career = CareerAgent(
        store, analysis_model, body.resume_id, revision, get_jobs=lambda: jobs_context["cards"],
        jd_context=body.jd_text, user_materials=[question], deadline=deadline,
        get_job_detail=getattr(boss_service, "detail", None),
    )
    active_advice = [
        {"name": TOOLS[task.intent], "args": task.args, "depends_on": task.depends_on}
        for task in tasks if task.intent in {"resume_advice", "learning_plan"} and not task.missing
        and (saved_steps.get(task.id, {}).get("status") not in {"completed", "failed", "needs_input"}
             or task.id == resume_step)
    ]
    career.set_advice_batch(active_advice)
    specialists = [career]
    if boss_service is not None:
        specialists.append(JobSearchAgent(boss_service))
    owners = {tool.name: specialist for specialist in specialists for tool in specialist.tools}

    scheduled = {}
    saved_outputs = saved.get("outputs", {})
    advice_count = len(saved.get("advice_results", []))

    async def dispatch(task):
        nonlocal advice_count
        dependencies = []
        for key in task.depends_on:
            upstream = await scheduled[key]
            dependencies.append(upstream.output if upstream.output is not None else saved_outputs.get(key))
        job_count_before = len(jobs_context["cards"])
        advice_count_before = advice_count
        await progress("plan:" + task.id, LABELS[task.intent])
        with observe("agent.plan.step", step_id=task.id, intent=task.intent,
                     tool_name=TOOLS[task.intent]) as observation:
            trace_content(observation, input_data={"task": task, "dependencies": dependencies})
            result = await run_step(task, dependencies)
            trace_content(observation, output_data=result)
            job_count_after = job_count_before
            if task.intent == "job_search" and result.output is not None:
                jobs_context["cards"] = result.output["cards"]
                job_count_after = len(jobs_context["cards"])
            if result.advice is not None:
                advice_count += 1
            status = result.progress["status"]
            await progress("plan:" + task.id, LABELS[task.intent], status)
            set_fields(observation, step_status=status)
            prior = saved_steps.get(task.id, {})
            state_change("plan_step", step_id=task.id, intent=task.intent,
                         state_before=prior.get("status", "pending"), state_after=status,
                         dependency_steps=",".join(task.depends_on), waiting_for=task.waiting or None,
                         job_count_before=job_count_before,
                         job_count_after=job_count_after,
                         advice_count_before=advice_count_before,
                         advice_count_after=advice_count_before + (result.advice is not None))
            if status == "failed" and result.tool_step is not None:
                code = result.tool_step.get("code")
                span_error(observation, code)
                record_error(code, stage="plan_step", step_id=task.id, tool_name=TOOLS[task.intent])
            return result

    async def run_step(task, dependencies):
        previous = saved_steps.get(task.id)
        if previous and (previous["status"] in {"completed", "failed"} or
                         previous["status"] == "needs_input" and task.id != resume_step):
            return StepResult(previous)
        status, summary = "completed", ""
        tool_step = output = advice = sources = None
        new_job_search = False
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
                if task.intent in {"resume_advice", "learning_plan"} and (
                    "job_index" in args or dependencies and not (args.get("jd_text") or args.get("target_role") or body.jd_text)
                ):
                    cards = dependencies[0]["cards"] if dependencies else jobs_context["cards"]
                    index = args.get("job_index")
                    if index is None and len(cards) == 1:
                        index = 1
                    state_change("job_reference", step_id=task.id, job_index=index, available_jobs=len(cards),
                                 valid=bool(index is not None and 1 <= index <= len(cards)))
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
                    coach = InterviewCoachAgent(database, settings, user_id, scope, deadline, model=analysis_model)
                    result = await coach.retrieve(query)
                else:
                    name = TOOLS[task.intent]
                    specialist = owners.get(name)
                    if specialist is None:
                        raise AppError(503, "PLAN_TOOL_UNAVAILABLE", "相关工具目前不可用。")
                    if task.intent == "job_search":
                        args = BossSearchInput.model_validate(args).model_dump()
                        new_job_search = True
                    response = await specialist.run({"id": f"planned-{task.id}", "name": name, "args": args})
                    result = result_from_message(response, name)
                summary, code = result.message, result.code
                if result.status != "success":
                    status = result.status
                    task.waiting = result.clarification.waiting_for if result.clarification else ""
                    if task.waiting == "boss_connection":
                        task.args = args
                else:
                    data = result.data
                    if task.intent == "knowledge":
                        sources = data.sources
                        summary = data.answer
                        output = {}
                    elif task.intent == "job_search":
                        job_cards = [job.model_dump(mode="json") for job in data.jobs]
                        output = {"cards": job_cards, "job_search_condition": args}
                    elif task.intent == "resume_read":
                        profile = data.model_dump(mode="json", exclude_none=True, exclude={"section", "revision"})
                        labels = {"education": "教育", "experiences": "经历", "projects": "项目", "skills": "技能"}
                        counts = "、".join(f"{labels[key]} {len(value)} 项" for key, value in profile.items())
                        names = [item["name"] for item in profile.get("skills", [])
                                 if item.get("level") in {"mentioned", "applied"}]
                        terms = names or [item["title"] for item in profile.get("projects", [])]
                        output = {"resume_terms": terms[:6]}
                        summary = f"已读取当前简历（{counts}）。"
                        if names:
                            summary += " 已记录的技能包括 " + "、".join(names[:6]) + "。"
                    else:
                        advice = data.model_dump(mode="json")
                        output = {}
            except AppError as exc:
                task.waiting = waiting_for(TOOLS[task.intent], exc.code)
                if task.waiting == "boss_connection":
                    task.args = args
                status = "needs_input" if task.waiting else "failed"
                summary, code = exc.message, exc.code
            except (ValidationError, ValueError, TypeError, KeyError) as exc:
                status, summary, code = "failed", "任务参数或工具结果格式不正确，请核对后重试。", "PLAN_TOOL_INVALID"
                record_error(code, stage="plan_step_validation", exception=exc)
                logger.warning("planned_tool_invalid intent=%s", task.intent)
            tool_step = {
                "tool": TOOLS[task.intent], "status": "success" if status == "completed" else "error",
                "summary": summary, "code": code,
                "duration_ms": max(0, round((time.monotonic() - started) * 1000)),
            }
            if task.waiting == "boss_connection":
                tool_step["boss_query"] = args
        return StepResult(public_step(task, status, summary), tool_step, output, advice, sources, new_job_search)

    await progress("plan", "任务计划已制定", "completed")
    async with asyncio.TaskGroup() as group:
        for task in tasks:
            scheduled[task.id] = group.create_task(dispatch(task))

    results = [scheduled[task.id].result() for task in tasks]
    plan = [result.progress for result in results]
    outputs = dict(saved_outputs)
    tool_steps = list(saved.get("tool_steps", []))
    if any(item.job_search_performed for item in results):
        tool_steps = [step for step in tool_steps if not step.get("boss_query")]
    advice_results = list(saved.get("advice_results", []))
    job_cards = saved.get("job_cards", [])
    sources = [KnowledgeSource.model_validate(source) for source in saved.get("knowledge_sources", [])]
    for task, result in zip(tasks, results, strict=True):
        if result.output is not None:
            outputs[task.id] = result.output
            if task.intent == "job_search":
                job_cards = result.output["cards"]
        if result.tool_step is not None:
            tool_steps.append(result.tool_step)
        if result.advice is not None:
            advice_results.append(result.advice)
        if result.sources is not None:
            sources = result.sources
    return {
        "plan": plan,
        "answer": "\n".join(f"{step['id']}. {step['title']} · {step['summary']}" for step in plan),
        "tool_steps": tool_steps,
        "outputs": outputs,
        "job_cards": job_cards,
        "advice_results": advice_results,
        "knowledge_sources": sources,
        "job_search_performed": any(result.job_search_performed for result in results),
    }
