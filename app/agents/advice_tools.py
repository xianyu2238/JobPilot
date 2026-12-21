"""Two read-only advice tools reusing validated matching and current profile data."""

import asyncio
from functools import partial
import json
import logging
import time
from uuid import uuid4

from langchain_core.tools import tool

from app.agents.results import failure_result, success_result, tool_response
from app.agents.tools import require_resume
from app.core.agent_stream import emit, emit_from_thread, run_stream_worker, streaming
from app.core.errors import AppError
from app.core.telemetry import record_error, state_change, trace_content
from app.schemas.advice import AdviceInput, AdviceResult
from app.schemas.jobs import JobCard, MAX_JOB_DESCRIPTION
from app.services.document_service import compact
from app.services.match_service import MatchService
from app.services.resume_service import hide_contacts

logger = logging.getLogger("jobpilot.advice_tools")


def make_advice_tools(store, model, resume_id, revision, *, get_jobs, jd_context, user_materials, deadline, combine_advice, get_job_detail=None):
    tasks = {}
    detail_tasks = {}

    async def run_analysis(analyze, preview_key, resume, label, basis, source_url):
        if preview_key is None:
            return await asyncio.to_thread(analyze)

        def publish(edits, learning):
            results = []
            for kind, items in (("resume", edits), ("learning", learning)):
                if items:
                    result = AdviceResult(
                        kind=kind, resume_id=resume.resume_id, resume_revision=resume.revision,
                        target=label, basis=basis, overview="正在生成并核对建议…", source_url=source_url,
                        resume_suggestions=edits if kind == "resume" else [],
                        learning_suggestions=learning if kind == "learning" else [],
                    )
                    results.append(result.model_dump(mode="json"))
            emit_from_thread("advice", key=preview_key, results=results)

        return await run_stream_worker(analyze, on_advice=publish)

    async def target(body):
        choices = bool(body.jd_text) + (body.job_index is not None) + bool(body.target_role)
        if choices > 1:
            raise AppError(422, "ADVICE_TARGET_AMBIGUOUS", "请指定一个目标：粘贴的JD、岗位卡片序号或岗位名称。")
        if body.job_index is not None:
            cards = get_jobs()
            if body.job_index > len(cards):
                raise AppError(422, "ADVICE_JOB_NOT_FOUND", "该序号的岗位不存在，请先搜索岗位或提供岗位描述。")
            card = JobCard.model_validate(cards[body.job_index - 1])
            if not card.job_description and get_job_detail is not None:
                if card.source_url not in detail_tasks:
                    detail_tasks[card.source_url] = asyncio.create_task(get_job_detail(card, deadline=deadline))
                try:
                    detail = await detail_tasks[card.source_url]
                except AppError as exc:
                    raise AppError(409, "ADVICE_JD_REQUIRED", exc.message + " 也可以打开原职位复制职位描述，粘贴到对话中继续分析。") from None
                if isinstance(detail, str) and detail.strip():
                    card.job_description = detail.strip()[:MAX_JOB_DESCRIPTION]
                    cards[body.job_index - 1] = card.model_dump(mode="json")
            if not card.job_description:
                raise AppError(409, "ADVICE_JD_REQUIRED", "尚未取得该岗位的职位描述。请打开原职位复制完整 JD，粘贴到对话中继续分析。")
            description = card.job_description
            return description, card.title + " · " + card.company, "job_card", card.source_url
        if body.target_role:
            return "目标岗位方向：" + body.target_role, body.target_role, "role", None
        description = body.jd_text or jd_context
        if not description:
            raise AppError(422, "ADVICE_TARGET_REQUIRED", "请提供岗位名称、粘贴JD，或指明搜索结果中的岗位序号。")
        if body.jd_text and not any(compact(body.jd_text) in compact(hide_contacts(material)) for material in user_materials + [jd_context] if material):
            raise AppError(422, "ADVICE_JD_NOT_PROVIDED", "未找到这份JD的用户原文，请粘贴真实岗位描述，或选择岗位卡片；仅有岗位名称时请按通用方向生成建议。")
        return description, "用户提供的岗位描述", "jd", None

    async def generate(kind, jd_text="", job_index=None, target_role=""):
        started = time.monotonic()
        action = "suggest_resume_changes" if kind == "resume" else "create_learning_plan"
        preview_key = None
        try:
            body = AdviceInput(jd_text=jd_text, job_index=job_index, target_role=target_role)
            resume = require_resume(store, resume_id, revision)
            description, label, basis, source_url = await target(body)
            trace_content(input_data={
                "tool": action,
                "arguments": body, "resume_id": resume_id, "resume_revision": resume.revision,
                "target": label, "basis": basis, "jd_text": hide_contacts(description),
                "resume": json.loads(hide_contacts(json.dumps(resume.parsed_data.model_dump(mode="json"), ensure_ascii=False))),
            })
            analysis_kind = "both" if combine_advice() else kind
            state_change("advice_input", advice_kind=kind, analysis_kind=analysis_kind, job_index=body.job_index,
                         resume_revision=resume.revision, target_basis=basis)
            key = (resume.revision, description, basis, analysis_kind)
            if key not in tasks:
                preview_key = uuid4().hex if streaming() else None
                analyze = partial(
                    MatchService(store, model).analyze, resume_id, description, resume.revision,
                    deadline=deadline, general_role=basis == "role",
                    target_basis=basis, target_label=label, source_url=source_url, advice_kind=analysis_kind,
                )
                tasks[key] = (asyncio.create_task(run_analysis(analyze, preview_key, resume, label, basis, source_url)),
                              preview_key)
            task, preview_key = tasks[key]
            analysis = await task
            require_resume(store, resume_id, resume.revision)
            notes = list(analysis.warnings)
            if basis == "role":
                notes.append("仅按岗位名称生成通用方向建议，不代表某家企业的明确要求。")
            elif basis == "job_card":
                notes.append("分析依据为 BOSS 直聘职位详情页的原文描述。")
            advice = AdviceResult(
                kind=kind, resume_id=resume_id, resume_revision=resume.revision, target=label, basis=basis,
                overview=analysis.overview,
                resume_suggestions=analysis.resume_suggestions if kind == "resume" else [],
                learning_suggestions=analysis.learning_suggestions if kind == "learning" else [],
                warnings=notes, source_url=source_url,
                analysis_id=analysis.analysis_id,
            )
            advice_label = "简历修改建议" if kind == "resume" else "学习计划"
            summary = (f"已生成{advice_label} · 已保存版本 r{advice.resume_revision}"
                       if advice.resume_suggestions or advice.learning_suggestions else f"本次没有足够依据生成{advice_label}。")
            return tool_response(success_result(action, advice, summary, warnings=notes, started=started))
        except AppError as exc:
            if preview_key is not None:
                await emit("advice", key=preview_key, results=[])
            return tool_response(failure_result(action, exc.code, exc.message, started=started, http_status=exc.status))
        except Exception as exc:
            if preview_key is not None:
                await emit("advice", key=preview_key, results=[])
            record_error("ADVICE_FAILED", stage="advice_tool", exception=exc, unexpected=True)
            logger.error("advice_tool_failed kind=%s", kind)
            return tool_response(failure_result(action, "ADVICE_FAILED", "建议生成失败，请核对已保存的个人信息和目标岗位后重试。", started=started))

    @tool(args_schema=AdviceInput, response_format="content_and_artifact")
    async def suggest_resume_changes(jd_text: str = "", job_index: int | None = None, target_role: str = ""):
        """根据目标岗位和当前已保存的个人信息，生成具体段落的简历修改建议。可用用户粘贴JD、最近岗位序号或通用岗位名称三选一。自动读取个人信息，无需先调用 read_resume；不会修改简历。"""
        return await generate("resume", jd_text, job_index, target_role)

    @tool(args_schema=AdviceInput, response_format="content_and_artifact")
    async def create_learning_plan(jd_text: str = "", job_index: int | None = None, target_role: str = ""):
        """根据目标岗位与已保存的个人信息，生成按优先级排序的学习主题、练习任务及预期成果。可用用户粘贴JD、最近岗位序号或通用岗位名称三选一。自动读取个人信息，无需先调用 read_resume。"""
        return await generate("learning", jd_text, job_index, target_role)

    return [suggest_resume_changes, create_learning_plan]
