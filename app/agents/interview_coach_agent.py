"""Interview Coach Agent with the existing local question-bank retrieval."""

import re
import time

from langchain_core.tools import tool
from starlette.concurrency import run_in_threadpool

from app.agents.interview_graph import build_interview_graph
from app.agents.results import failure_result, result_from_message, success_result, tool_response
from app.agents.specialist import ToolAgent
from app.core.agent_stream import emit_from_thread, progress, run_stream_worker, streaming
from app.core.errors import AppError
from app.core.telemetry import observe, set_fields, span_error, trace_content
from app.schemas.agent_result import KnowledgeSearchResult
from app.services.knowledge_search import answer_knowledge, search_knowledge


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

    def __init__(self, database, settings, owner, scope, deadline, *, model, probe=False):
        @tool(TOOL_NAME, response_format="content_and_artifact")
        async def search(query: str):
            """在当前用户选定的私人知识库范围内检索可引用的原文。"""
            started = time.monotonic()
            with observe("agent.knowledge", "retriever", probe=probe, topic_selected=scope.topic is not None) as observation:
                trace_content(observation, input_data={"query": query, "scope": scope, "probe": probe})
                try:
                    status, sources = await run_in_threadpool(
                        search_knowledge, database, settings, owner, query, scope, deadline, probe=probe,
                    )
                except AppError as exc:
                    span_error(observation, exc.code)
                    result = failure_result(TOOL_NAME, exc.code, exc.message, started=started, http_status=exc.status)
                    trace_content(observation, output_data=result)
                    return tool_response(result)
                if sources:
                    await progress("knowledge", "正在根据检索资料生成回答")
                    if streaming():
                        answer, sources = await run_stream_worker(answer_knowledge, model, query, sources, deadline,
                                                                  on_event=emit_from_thread)
                    else:
                        answer, sources = await run_in_threadpool(answer_knowledge, model, query, sources, deadline)
                    await progress("knowledge", "知识库资料整理完成", "completed")
                    summary = f"找到 {len(sources)} 个参考来源"
                else:
                    answer = EMPTY_MESSAGES[status]
                    summary = "未找到相关资料" if status == "no_match" else "所选范围没有可检索的资料"
                set_fields(observation, retrieval_status=status, result_count=len(sources))
                data = KnowledgeSearchResult(retrieval_status=status, sources=sources, answer=answer)
                result = success_result(TOOL_NAME, data, summary, started=started)
                trace_content(observation, output_data=result)
                return tool_response(result)

        super().__init__("interview_coach_agent", [search])

    async def retrieve(self, query):
        output = await self.run({"name": TOOL_NAME, "id": "local-knowledge-search", "args": {"query": query}})
        return result_from_message(output)
