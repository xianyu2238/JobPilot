"""Intent recognition from explicit expressions, local patterns, and two independent model signals."""

import asyncio
from dataclasses import dataclass
import json
import math
import re
from threading import Lock
import time
from typing import Literal

from pydantic import Field

from app.agents.interview_coach_agent import FOLLOW_UP, GREETING, REQUEST
from app.core.embeddings import EmbeddingClient, is_local_endpoint
from app.core.errors import AppError
from app.schemas.business import Schema


Intent = Literal["job_search", "resume_read", "resume_advice", "learning_plan", "knowledge", "general"]
LABELS = {
    "job_search": "岗位搜索", "resume_read": "读取简历", "resume_advice": "简历修改建议",
    "learning_plan": "学习计划", "knowledge": "知识库检索", "general": "普通对话",
}
EXAMPLES = {
    "job_search": ["搜索上海 Python 后端实习岗位", "杭州最近有哪些前端公司在招", "帮我查招聘薪资待遇"],
    "resume_read": ["总结我的项目经历和个人技能", "看看我做过哪些事情", "我目前有什么工作经验"],
    "resume_advice": ["帮我优化简历项目描述", "简历上的实习经历怎么改", "按岗位要求给我简历修改建议"],
    "learning_plan": ["制定后端开发的学习计划", "给我安排一份面试准备路线", "接下来应该怎么补技能和项目"],
    "knowledge": ["根据题库解释什么是 Graph RAG", "LangChain 滑动窗口记忆的原理是什么", "为什么需要重排序，举一个代码例子"],
    "general": ["你好谢谢你的帮助", "巴黎铁塔是谁设计的", "讲一个故事聊聊日常"],
}
VERBS = {
    "job_search": ("查", "找", "搜", "推荐", "有哪些", "在招"),
    "resume_read": ("读", "总结", "梳理", "分析", "提取", "看看"),
    "resume_advice": ("改", "优", "润色", "建议", "包装"),
    "learning_plan": ("制定", "安排", "规划", "准备", "学习", "路线"),
    "knowledge": ("什么是", "是什么", "解释", "原理", "区别", "比较", "如何"),
}
OBJECTS = {
    "job_search": ("岗位", "职位", "工作", "实习", "薪资", "招聘"),
    "resume_read": ("简历", "经历", "项目", "技能", "个人信息"),
    "resume_advice": ("简历", "项目描述", "实习经历", "修改建议"),
    "learning_plan": ("学习计划", "路线", "学习规划", "学习顺序", "面试准备"),
    "knowledge": ("知识库", "题库", "面试题", "RAG", "LangChain", "向量", "检索", "记忆", "算法", "模型"),
}
EXACT = (
    ("job_search", re.compile(r"^(?:请|先|帮我|给我|按|在|通过|用|BOSS直聘|[\s，,])*(?:搜索|搜|找|查找|查一下|查|检索)[^\n；;]{0,65}(?:岗位|职位|实习|招聘|全职|薪资)(?:[^\n；;]{0,18})$", re.I)),
    ("resume_read", re.compile(r"^(?:请|先|帮我|给我|根据|[\s，,])*(?:读取|总结|梳理|分析|看看)(?:一下)?(?:我的|我保存的|已保存的)?(?:个人信息|简历|项目经历|项目|实习经历|技能|经历)[\s。！？!?]*$")),
    ("resume_advice", re.compile(r"^(?:请|先|帮我|给我|按|针对|[\s，,])*[^\n；;]{0,45}(?:改|优化|润色|修改)(?:一下)?(?:我的|我当前的)?(?:简历|个人简历)(?:建议)?[\s。！？!?]*$|^(?:帮我|给我|再给我|按第[一二三123１２３]个(?:岗位|职位)?给我?)(?:简历)?(?:修改建议|简历建议)[\s。！？!?]*$")),
    ("learning_plan", re.compile(r"^(?:(?:请|先|帮我|给我|按|针对|根据|[\s，,])[^；;\n]{0,55})?(?:(?:制定|做|生成|安排)(?:一份|一个|一套)?(?:个)?(?:学习计划|学习路线)|学习计划|学习路线)[\s。！？!?]*$")),
)
SPLIT = re.compile(r"[；;]|[，,]\s*(?=先)|[，,]?\s*(?:然后|之后|接着|并且|同时|并(?=按|帮|给|查|从|用|根据|结合|制定|安排)|再(?=查|找|按|根据|从|用|结合|帮|给|解释|制定|安排))")
PAIR = re.compile(r"修改建议\s*(?:和|与|以及)\s*学习计划|学习计划\s*(?:和|与|以及)\s*(?:简历)?修改建议")
LLM_INSTRUCTIONS = (
    "判断用户要执行的任务，可返回多个意图，按原文顺序排列。"
    "job_search 搜索真实招聘；resume_read 读取或分析本人已保存经历；"
    "resume_advice 修改简历；learning_plan 制定学习计划；knowledge 检索本地题库或解释技术题；"
    "general 其它。每项 phrase 必须是输入中的原文片段，保留原文中的城市、实习/全职、职位和岗位序号。"
    "只输出当前明确请求的任务，历史类型仅用于理解短追问。"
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


def exact_intents(text, *, job_filter=False, last_knowledge=False):
    parts = [part.strip(" ，,") for part in SPLIT.split(text) if part.strip(" ，,")]
    matches = []
    for part in parts:
        if REQUEST.search(part):
            matches.append(IntentMatch("knowledge", part, ("正则",)))
            continue
        if pair := PAIR.search(part):
            kinds = ("resume_advice", "learning_plan")
            if pair[0].startswith("学习计划"):
                kinds = kinds[::-1]
            matches.extend(IntentMatch(kind, part, ("正则",)) for kind in kinds)
            continue
        found = next((kind for kind, expression in EXACT if expression.fullmatch(part)), None)
        if found:
            matches.append(IntentMatch(found, part, ("正则",)))
    if matches and (len(parts) == 1 or len(matches) >= len(parts)):
        return matches
    if REQUEST.search(text):
        return matches if len(matches) > 1 else [IntentMatch("knowledge", text, ("正则",))]
    if job_filter:
        return [IntentMatch("job_search", text, ("正则",))]
    if GREETING.fullmatch(text):
        return [IntentMatch("general", text, ("正则",))]
    if last_knowledge and FOLLOW_UP.match(text) and not any(
        trigger in text for trigger in ("简历", "岗位", "找实习", "找工作", "学习计划")
    ):
        return [IntentMatch("knowledge", text, ("对话上下文",))]
    return []


def pattern_candidates(text):
    result = {}
    for part in (piece.strip(" ，,") for piece in SPLIT.split(text)):
        folded = part.casefold()
        for kind in VERBS:
            if any(word.casefold() in folded for word in VERBS[kind]) and any(
                word.casefold() in folded for word in OBJECTS[kind]
            ):
                result.setdefault(kind, part)
    return result

class IntentRouter:
    def __init__(self, settings, llm=None, embedding=None):
        self.settings = settings
        self.llm = llm
        self.embedding = embedding if embedding is not None else EmbeddingClient(settings)
        self.examples = None
        self.example_lock = Lock()

    def embedding_candidates(self, text, deadline):
        settings = self.settings
        if (not self.embedding.configured() or not is_local_endpoint(settings.embedding_base_url)
                or len(text) > settings.embedding_max_text_chars):
            return {}
        try:
            with self.example_lock:
                if self.examples is None:
                    lines = [(kind, example) for kind, examples in EXAMPLES.items() for example in examples]
                    vectors = self.embedding.embed_documents([example for _, example in lines], deadline=deadline)
                    self.examples = list(zip((kind for kind, _ in lines), vectors, strict=True))
            query = self.embedding.embed_documents([text], deadline=deadline)[0]
        except AppError:
            return {}
        scores = {kind: -1.0 for kind in EXAMPLES}
        for kind, vector in self.examples:
            scores[kind] = max(scores[kind], math.fsum(a * b for a, b in zip(query, vector, strict=True)))
        best, runner_up = sorted(scores, key=scores.get, reverse=True)[:2]
        if scores[best] >= 0.53 and scores[best] - scores[runner_up] >= 0.035:
            return {best: text}
        return {}

    def llm_candidates(self, text, deadline, last_kind):
        if self.llm is None:
            return {}
        request = text[:1000]
        try:
            result = self.llm.extract(
                IntentDraft, LLM_INSTRUCTIONS,
                json.dumps({"question": request, "last_intent": last_kind}, ensure_ascii=False),
                deadline=deadline, max_tokens=450,
            )
        except AppError:
            return {}
        return {item.intent: item.phrase for item in result.candidates if item.phrase in request}

    async def recognize(self, text, deadline, *, job_filter=False, last_knowledge=False, last_kind=None):
        known = exact_intents(text, job_filter=job_filter, last_knowledge=last_knowledge)
        if known:
            return known
        decision_deadline = min(deadline, time.monotonic() + 5)
        pattern = pattern_candidates(text)
        embedding, llm = await asyncio.gather(
            asyncio.to_thread(self.embedding_candidates, text, decision_deadline),
            asyncio.to_thread(self.llm_candidates, text, decision_deadline, last_kind),
        )
        # Pattern and a validated model proposal can each carry a clear signal.
        # Embedding alone sends knowledge candidates to evidence retrieval, with no fabricated result.
        lanes = (("Pattern", pattern), ("Embedding", embedding), ("LLM", llm))
        combined = []
        for kind in LABELS:
            signals = tuple(name for name, candidates in lanes if kind in candidates)
            if not signals or (signals == ("Embedding",) and kind != "knowledge"):
                continue
            phrase = llm.get(kind) or pattern.get(kind) or embedding[kind]
            combined.append(IntentMatch(kind, phrase, signals))
        if not combined:
            return []
        agreed = [item for item in combined if len(item.signals) >= 2]
        if agreed:
            combined = agreed + [item for item in combined if item not in agreed and item.intent != "general"
                                 and item.phrase != text and all(item.phrase != found.phrase for found in agreed)]
        if len(combined) > 1:
            combined = [item for item in combined if item.intent != "general"]
        ranked = sorted(combined, key=lambda item: (text.find(item.phrase), -len(item.signals)))
        choices = []
        for item in ranked:
            shared = next((known for known in choices if (
                known.phrase in item.phrase or item.phrase in known.phrase
            )), None)
            if shared is None:
                choices.append(item)
            elif len(shared.signals) < len(item.signals):
                choices[choices.index(shared)] = item
            elif len(shared.signals) == len(item.signals):
                return [IntentMatch(match.intent, match.phrase, (*match.signals, "待澄清")) for match in (shared, item)]
        return choices
