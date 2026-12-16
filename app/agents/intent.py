"""Rule-first intent recognition with a validated structured model fallback."""

import asyncio
from dataclasses import dataclass
import json
import re
import time
from typing import Literal

from pydantic import Field

from app.agents.interview_coach_agent import FOLLOW_UP, GREETING, REQUEST
from app.core.errors import AppError
from app.schemas.business import Schema


Intent = Literal["job_search", "resume_read", "resume_advice", "learning_plan", "knowledge", "general"]
LABELS = {
    "job_search": "岗位搜索", "resume_read": "读取简历", "resume_advice": "简历修改建议",
    "learning_plan": "学习计划", "knowledge": "知识库检索", "general": "普通对话",
}
EXACT = (
    ("job_search", re.compile(r"^(?:请|先|帮我|给我|按|在|通过|用|BOSS直聘|[\s，,])*(?:搜索|搜|找|查找|查一下|查|检索)[^\n；;]{0,65}(?:岗位|职位|实习|招聘|全职|薪资)(?:[^\n；;]{0,18})$", re.I)),
    ("resume_read", re.compile(r"^(?:请|先|帮我|给我|根据|[\s，,])*(?:读取|总结|梳理|分析|看看)(?:一下)?(?:我的|我保存的|已保存的)?(?:个人信息|简历|项目经历|项目|实习经历|技能|经历)[\s。！？!?]*$")),
    ("resume_advice", re.compile(r"^[^\n；;]{0,50}(?:给|提供)(?:我)?(?:一些|点|些)?简历修改建议[\s。！？!?]*$|^(?:请|先|帮我|给我|按|针对|[\s，,])*[^\n；;]{0,45}(?:改|优化|润色|修改)(?:一下)?(?:我的|我当前的)?(?:简历|个人简历)(?:建议)?[\s。！？!?]*$|^(?:帮我|给我|再给我|按第[一二三123１２３]个(?:岗位|职位)?给我?)(?:简历)?(?:修改建议|简历建议)[\s。！？!?]*$")),
    ("learning_plan", re.compile(r"^(?:(?:请|先|帮我|给我|按|针对|根据|[\s，,])[^；;\n]{0,55})?(?:(?:制定|做|生成|安排)(?:一份|一个|一套)?(?:个)?(?:学习计划|学习路线)|学习计划|学习路线)[\s。！？!?]*$")),
)
SPLIT = re.compile(r"[；;]|[，,]\s*(?=先)|[，,]?\s*(?:然后|之后|接着|并且|同时|并(?=按|帮|给|查|从|用|根据|结合|制定|安排)|再(?=查|找|按|根据|从|用|结合|帮|给|解释|制定|安排))")
PAIR = re.compile(r"修改建议\s*(?:和|与|以及)\s*学习计划|学习计划\s*(?:和|与|以及)\s*(?:简历)?修改建议")
LLM_INSTRUCTIONS = (
    "结合 question 理解用户请求，只为 unresolved 中尚未识别的子句分类。"
    "可返回多个意图，按原文顺序排列。"
    "job_search 搜索真实招聘；resume_read 读取或分析本人已保存经历；"
    "resume_advice 修改简历；learning_plan 制定学习计划；knowledge 检索本地题库或解释技术题；"
    "general 其它。每项 phrase 必须原样摘自同一个 unresolved 子句，"
    "包含该任务的完整请求及城市、实习/全职、职位和岗位序号等原有条件。"
    "每种意图最多返回一次。只输出当前明确请求的任务，历史类型仅用于理解短追问。"
)


class Candidate(Schema):
    intent: Intent
    phrase: str = Field(min_length=1, max_length=1000)


class IntentDraft(Schema):
    candidates: list[Candidate] = Field(default_factory=list, max_length=5)


@dataclass(frozen=True)
class IntentMatch:
    intent: Intent
    phrase: str
    signals: tuple[str, ...]


def rule_matches(part):
    if REQUEST.search(part):
        return [IntentMatch("knowledge", part, ("正则",))]
    if pair := PAIR.search(part):
        kinds = ("resume_advice", "learning_plan")
        if pair[0].startswith("学习计划"):
            kinds = kinds[::-1]
        return [IntentMatch(kind, part, ("正则",)) for kind in kinds]
    for kind, expression in EXACT:
        if expression.fullmatch(part):
            return [IntentMatch(kind, part, ("正则",))]
    if GREETING.fullmatch(part):
        return [IntentMatch("general", part, ("正则",))]
    return []


def validate_candidates(candidates, parts, matched):
    # Model proposals can only fill clauses left open by the rules.
    locations = []
    for candidate in candidates:
        phrase = candidate.phrase.strip()
        if not any(char.isalnum() for char in phrase):
            continue
        for index, part in enumerate(parts):
            if matched[index]:
                continue
            start = part.find(phrase)
            if start >= 0:
                locations.append((index, start, IntentMatch(candidate.intent, phrase, ("LLM",))))
                break

    seen = {match.intent for clause in matched for match in clause}
    previous = None
    for index, start, match in sorted(locations, key=lambda item: item[:2]):
        if match.intent in seen:
            continue
        if match.intent != "general":
            if previous and previous[0] == index and start < previous[1] + len(previous[2].phrase):
                return [IntentMatch(item.intent, item.phrase, (*item.signals, "待澄清"))
                        for item in (previous[2], match)]
            previous = (index, start, match)
        matched[index].append(match)
        seen.add(match.intent)

    return [match for clause in matched for match in clause]


class IntentRouter:
    def __init__(self, llm=None):
        self.llm = llm

    def llm_candidates(self, text, unresolved, deadline, last_kind):
        try:
            result = self.llm.extract(
                IntentDraft, LLM_INSTRUCTIONS,
                json.dumps({"question": text, "unresolved": unresolved, "last_intent": last_kind}, ensure_ascii=False),
                deadline=deadline, max_tokens=450, sensitive=True,
            )
        except AppError:
            return []
        return result.candidates

    async def recognize(self, text, deadline, *, job_filter=False, last_knowledge=False, last_kind=None):
        parts = [part for piece in SPLIT.split(text) if (part := piece.strip(" ，,\t\n"))]
        matched = [rule_matches(part) for part in parts]
        if len(parts) == 1 and not matched[0]:
            if job_filter:
                return [IntentMatch("job_search", text, ("正则",))]
            if last_knowledge and FOLLOW_UP.match(parts[0]) and not any(
                trigger in parts[0] for trigger in ("简历", "岗位", "找实习", "找工作", "学习计划")
            ):
                return [IntentMatch("knowledge", text, ("对话上下文",))]

        unresolved = [part for part, matches in zip(parts, matched, strict=True) if not matches]
        decision_deadline = min(deadline, time.monotonic() + 5)
        candidates = []
        if unresolved and self.llm is not None and decision_deadline > time.monotonic():
            candidates = await asyncio.to_thread(self.llm_candidates, text, unresolved, decision_deadline, last_kind)
        matches = validate_candidates(candidates, parts, matched)
        actionable = [match for match in matches if match.intent != "general"]
        return actionable or matches[:1]
