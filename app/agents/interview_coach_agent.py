"""Interview Coach Agent with the existing local question-bank retrieval."""

import json
import re
import time

from langchain_core.tools import tool
from starlette.concurrency import run_in_threadpool

from app.agents.interview_graph import build_interview_graph
from app.agents.specialist import ToolAgent
from app.core.errors import AppError
from app.core.telemetry import observe, set_fields, span_error, trace_content
from app.services.knowledge_search import search_knowledge


REQUEST = re.compile(r"我的(?:个人)?(?:知识库|题库)|(?:我)?上传的(?:题库|资料|文件|PDF)|(?:根据|参考|使用|查找|查一下|查|从|在|结合|用)(?:本地|个人)?(?:知识库|题库)|(?:知识库|题库)(?:里|中|内)", re.IGNORECASE)
FOLLOW_UP = re.compile(r"^(?:请)?(?:继续|详细说说|展开|刚才|上面|这些|那个|这个|这条|第[一二三123][个条种])")
TOOL_NAME = "search_knowledge_base"
EMPTY_MESSAGES = {
    "empty_scope": "当前范围里没有可用于检索的资料。可以选择其他岗位主题，或先在「知识库」导入 PDF。",
    "no_match": "在所选知识库范围内没有找到足够相关的资料。可以换个问法，或改用「全部资料」检索。",
}


GREETING = re.compile(r"^(?:你好|您好|嗨|谢谢|再见|早上好|晚上好|你能做什么)[\s，。！？!?.]*$")


def knowledge_query(query, history, scope):
    if FOLLOW_UP.match(query.strip()):
        previous = next((
            item.content for item in reversed(history)
            if item.type == "human" and item.additional_kwargs.get("knowledge_scope") == scope.model_dump()
            and not FOLLOW_UP.match(item.content.strip())
        ), "")
        if previous:
            return previous + "\n" + query
    return query


class InterviewCoachAgent(ToolAgent):
    session_graph = staticmethod(build_interview_graph)

    def __init__(self, database, settings, owner, scope, deadline, *, probe=False):
        @tool(TOOL_NAME, response_format="content_and_artifact")
        async def search(query: str):
            """在当前用户选定的私人知识库范围内检索可引用的原文。"""
            with observe("agent.knowledge", "retriever", probe=probe, topic_selected=scope.topic is not None) as observation:
                trace_content(observation, input_data={"query": query, "scope": scope, "probe": probe})
                try:
                    status, sources = await run_in_threadpool(
                        search_knowledge, database, settings, owner, query, scope, deadline, probe=probe,
                    )
                except AppError as exc:
                    span_error(observation, exc.code)
                    trace_content(observation, output_data={"code": exc.code, "message": exc.message, "sources": []})
                    return json.dumps({"code": exc.code, "message": exc.message}, ensure_ascii=False), []
                set_fields(observation, retrieval_status=status, result_count=len(sources))
                trace_content(observation, output_data={"status": status, "sources": sources})
                return status, sources

        super().__init__("interview_coach_agent", [search])

    async def retrieve(self, query):
        started = time.monotonic()
        output = await self.run({"name": TOOL_NAME, "id": "local-knowledge-search", "args": {"query": query}})
        sources = output.artifact or []
        code, status = None, "success"
        if sources:
            answer = f"从知识库找到 {len(sources)} 个相关小节，下面按相关度展示摘录和原文位置。"
            summary = f"找到 {len(sources)} 个可引用片段"
        elif output.content in EMPTY_MESSAGES:
            answer = EMPTY_MESSAGES[output.content]
            summary = "未找到相关资料" if output.content == "no_match" else "所选范围没有可检索的资料"
        else:
            error = json.loads(output.content)
            answer = summary = error["message"]
            code, status = error["code"], "error"
        step = {"tool": TOOL_NAME, "status": status, "summary": summary, "code": code,
                "duration_ms": max(0, round((time.monotonic() - started) * 1000))}
        return answer, [step], sources
