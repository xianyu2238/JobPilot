"""Recognize explicit chat requests for an independent mock interview."""

import re

from starlette.concurrency import run_in_threadpool

from app.agents.job_search_agent import number_value
from app.agents.planner import REFERENCE, supplied_jd
from app.agents.plan_checkpoint import selected_number
from app.core.errors import AppError
from app.schemas.interview import InterviewOffer
from app.schemas.jobs import JobCard

REQUEST = re.compile(
    r"(?:^|[，,。；;\s]|请|帮我|想|开始|来|安排|进行|做|准备|岗位|职位|上文|上面|JD|一场|一次|真实)"
    r"模拟(?:一场|一次|一下|个)?[ \t]*(?P<role>[^。\n，,！!？?：:]{0,150}?)面试(?:练习)?",
    re.IGNORECASE,
)
PRACTICE = re.compile(r"^(?:请|帮我|我想)?(?:开始|进行|来一次|做一次)面试(?:练习)?[。！!]?$")
CONTEXT_ROLE = re.compile(
    r"^(?:(?:这个|那个|该|当前|上文的?|上面的?|前面的?|刚才的?|刚刚的?|之前的?|选中的?|已选的?|刚选的?|"
    r"(?:我|上文|上面|刚才|刚刚)(?:选中|选择|选定)的?)(?:岗位|职位|工作|JD|岗位JD|职位JD)?|岗位|职位|真实|辅导)$", re.IGNORECASE
)
OTHER_REFERENCE = re.compile(r"^\s*(?:项目|问题|题目|面试题|知识点|技能|建议|学习任务|学习计划)")


def job_references(text):
    return {number_value(reference[1]) for reference in REFERENCE.finditer(text)
            if not OTHER_REFERENCE.match(text[reference.end():])}


def single_reference(cards, indexes):
    return job_at(cards, next(iter(indexes))) if len(indexes) == 1 else None


def job_at(cards, index):
    return cards[index - 1] if index is not None and 1 <= index <= len(cards) else None


def advice_job(cards, advice):
    urls = {item["source_url"] for item in advice or [] if item.get("basis") == "job_card" and item.get("source_url")}
    matches = [card for card in cards if card.get("source_url") in urls]
    return matches[0] if len(matches) == 1 else None


def previous_selection(cards, history, previous_advice):
    from_advice = advice_job(cards, previous_advice)
    for message in reversed(history):
        if message.type == "human":
            text = message.content
            if re.search(r"岗位|职位|招聘|选择|(?:^|[，,\s])(?:选|按|第)", text):
                if indexes := job_references(text):
                    return single_reference(cards, indexes)
                if re.match(r"^(?:我选|选|按|用|改成)", text):
                    selection = re.sub(r"^(?:我选择|我选|选择)", "选", text)
                    if (index := selected_number(selection)) is not None:
                        return job_at(cards, index)
                if re.search(r"选择|选|按|根据|针对", text):
                    named = [card for card in cards if card["title"] in text]
                    if len(named) == 1:
                        return named[0]
            continue
        details = message.additional_kwargs
        if selected := advice_job(cards, details.get("advice_results")):
            return selected
        intents = {item["intent"] for item in details.get("intent_trace", [])}
        if intents & {"resume_advice", "learning_plan"} and from_advice and not any(
            step.get("code") for step in details.get("tool_steps", [])
        ):
            return from_advice
        if "job_search" in intents or "job_cards" in details:
            return None
    return from_advice


def resolve_interview_offer(body, previous_jobs, history=(), previous_advice=None):
    match = REQUEST.search(body.message)
    if not match and not PRACTICE.fullmatch(body.message.strip()):
        return None, None
    role = match["role"].strip(" ，,的") if match else ""
    explicit_jd = supplied_jd(body.message)
    jd = explicit_jd or body.jd_text
    card = None
    if indexes := job_references(body.message):
        card = single_reference(previous_jobs, indexes)
        role = ""
    elif not role or CONTEXT_ROLE.fullmatch(role):
        role = ""
        card = previous_selection(previous_jobs, history, previous_advice)
        if card is None and len(previous_jobs) == 1:
            card = previous_jobs[0]
    else:
        normalized = re.sub(r"\s+", "", role).casefold()
        named = [job for job in previous_jobs if re.sub(r"\s+", "", job["title"]).casefold() == normalized]
        if len(named) == 1:
            card = named[0]
        elif named:
            selected = previous_selection(previous_jobs, history, previous_advice)
            if selected in named:
                card = selected
    if card:
        role = card["title"]
        jd = explicit_jd or card.get("job_description") or body.jd_text
    topic = body.knowledge_scope.topic if body.knowledge_scope is not None else body.knowledge_topic
    return InterviewOffer(role=role[:160], jd_text=jd[:15000], topic=topic), card


def interview_offer(body, previous_jobs):
    return resolve_interview_offer(body, previous_jobs)[0]


async def prepare_interview_offer(body, previous_jobs, history, previous_advice, store, boss_service, deadline):
    offer, card = resolve_interview_offer(body, previous_jobs, history, previous_advice)
    if offer is None or card is None or offer.jd_text:
        return offer
    # Advice may have fetched the description after an older, summary-only search.
    repository = getattr(store, "history", None)
    if repository is not None:
        for item in previous_advice or []:
            if item.get("basis") != "job_card" or item.get("source_url") != card["source_url"] or not item.get("analysis_id"):
                continue
            try:
                analysis = await run_in_threadpool(repository.analysis, item["analysis_id"])
            except AppError:
                continue
            description = analysis.get("description", "")
            if (analysis.get("source_url") == card["source_url"] and description
                    and not (description.startswith("岗位：") and "\n要求摘要：" in description)):
                return offer.model_copy(update={"jd_text": description[:15000]})
    detail = getattr(boss_service, "detail", None)
    if detail is not None:
        try:
            description = await detail(JobCard.model_validate(card), deadline=deadline)
        except AppError:
            return offer
        if isinstance(description, str) and description.strip():
            return offer.model_copy(update={"jd_text": description.strip()[:15000]})
    return offer
