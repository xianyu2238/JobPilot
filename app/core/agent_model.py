"""Async Chat Completions tool calling, separate from JSON extraction."""

import json
import logging
import time

import httpx
from langchain_core.messages import AIMessage, convert_to_openai_messages

from app.agents.prompts import SYSTEM_PROMPT
from app.core.agent_stream import EventParser, emit, preview, streaming
from app.core.config import Settings
from app.core.errors import AppError
from app.core.llm import first_completion_choice
from app.core.telemetry import (
    failed_output_preview, llm_content_enabled, llm_request_fields, llm_response_fields, model_failure,
    observe, prompt_version, set_fields,
)
from app.services.context_memory import fit_chat_messages

logger = logging.getLogger("jobpilot.agent_model")
PROMPT_VERSION = prompt_version(SYSTEM_PROMPT)


async def read_completion_stream(response, deadline, require_tool):
    parser = EventParser()
    content, calls = "", {}
    finish_reason, usage, done = None, None, False
    async for line in response.aiter_lines():
        if time.monotonic() >= deadline:
            raise AppError(504, "AGENT_TIMEOUT", "助手处理超时，请稍后重试。")
        frame = parser.feed(line)
        if frame is None:
            continue
        _, data = frame
        if data == "[DONE]":
            done = True
            break
        chunk = json.loads(data)
        if not isinstance(chunk, dict):
            raise ValueError("invalid completion chunk")
        if chunk.get("error"):
            raise AppError(502, "LLM_UPSTREAM_ERROR", "助手模型流式请求失败，请稍后重试。")
        usage = chunk.get("usage") or usage
        if not chunk.get("choices"):
            continue
        choice = chunk["choices"][0]
        if not isinstance(choice, dict):
            raise ValueError("invalid completion choice")
        finish_reason = choice.get("finish_reason") or finish_reason
        delta = choice.get("delta") or {}
        if not isinstance(delta, dict):
            raise ValueError("invalid completion delta")
        tool_chunks = delta.get("tool_calls") or []
        if tool_chunks and not calls and content:
            # A model can begin with prose and then decide to invoke a tool.
            await emit("reset")
        for fragment in tool_chunks:
            if not isinstance(fragment, dict):
                raise ValueError("invalid tool chunk")
            index = fragment["index"]
            if type(index) is not int or index < 0:
                raise ValueError("invalid tool index")
            call = calls.setdefault(index, {"id": "", "function": {"name": "", "arguments": ""}})
            call["id"] += fragment.get("id") or ""
            function = fragment.get("function") or {}
            if not isinstance(function, dict):
                raise ValueError("invalid tool function")
            for field in ("name", "arguments"):
                call["function"][field] += function.get(field) or ""
        text = delta.get("content") or ""
        if not isinstance(text, str) or len(content) + len(text) > 30000:
            raise ValueError("invalid streamed content")
        content += text
        if text and not calls and not require_tool:
            await preview(text)
    if not done and finish_reason is None:
        raise ValueError("incomplete model stream")
    return {"usage": usage}, {
        "finish_reason": finish_reason,
        "message": {"content": content, "tool_calls": [calls[index] for index in sorted(calls)]},
    }


class AgentModel:
    def __init__(self, settings: Settings, transport: httpx.AsyncBaseTransport | None = None):
        self.settings, self.transport = settings, transport

    async def chat(self, messages, tools: list[dict], deadline: float, require_tool: bool = False) -> AIMessage:
        settings = self.settings
        if not settings.llm_base_url or not settings.llm_api_key.get_secret_value() or not settings.llm_model:
            raise AppError(503, "LLM_NOT_CONFIGURED", "请先配置模型地址、API Key 和支持工具调用的文本模型，再重启后端。")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AppError(504, "AGENT_TIMEOUT", "助手处理超时，请稍后重试。")
        bounded, input_estimate, dropped = fit_chat_messages(
            convert_to_openai_messages(messages), tools, settings.agent_context_window_tokens - settings.agent_output_tokens,
        )
        body = {
            "model": settings.llm_model,
            "messages": bounded,
            "tools": tools, "tool_choice": "required" if require_tool else "auto", "stream": streaming(),
            "max_tokens": settings.agent_output_tokens,
            "temperature": 0,
        }
        if settings.llm_model.rsplit("/", 1)[-1].casefold().startswith("qwen"):
            body["enable_thinking"] = settings.llm_enable_thinking
        content_settings = settings if llm_content_enabled(settings) else None
        offered_tools = [
            name for tool in tools
            if isinstance(function := tool.get("function"), dict) and isinstance(name := function.get("name"), str)
        ]
        with observe("llm_calls", "generation", prompt_version=PROMPT_VERSION,
                     input_token_estimate=input_estimate, dropped_turns=dropped,
                     offered_tools=offered_tools or None, tool_required=require_tool) as span:
            llm_request_fields(span, body, content_settings=content_settings)
            started = time.monotonic()
            phase, content = "transport", None
            try:
                async with httpx.AsyncClient(
                    transport=self.transport, proxy=settings.llm_proxy or None,
                    timeout=httpx.Timeout(min(remaining, settings.llm_timeout_seconds), connect=min(10, remaining)),
                ) as client:
                    async with client.stream(
                        "POST", settings.llm_base_url + "/chat/completions", json=body,
                        headers={"Authorization": "Bearer " + settings.llm_api_key.get_secret_value()},
                    ) as response:
                        if response.is_error:
                            model_failure(span, "LLM_UPSTREAM_ERROR", stage="upstream_http", attempt=1,
                                          http_status=response.status_code)
                            raise AppError(502, "LLM_UPSTREAM_ERROR", "助手模型请求失败，请检查模型配置、网络及工具调用兼容性。")
                        phase = "response_envelope"
                        if body["stream"] and response.headers.get("content-type", "").startswith("text/event-stream"):
                            document, choice = await read_completion_stream(response, deadline, require_tool)
                            llm_response_fields(span, document, choice, content_settings=content_settings)
                        else:
                            await response.aread()
                            choice = first_completion_choice(response, span, content_settings=content_settings)
                logger.info("agent_model status=%s duration_ms=%.0f", response.status_code, (time.monotonic() - started) * 1000)
                if time.monotonic() >= deadline:
                    model_failure(span, "AGENT_TIMEOUT", stage="deadline", attempt=1)
                    raise AppError(504, "AGENT_TIMEOUT", "助手处理超时，请稍后重试。")
                if choice.get("finish_reason") == "length":
                    model_failure(span, "LLM_OUTPUT_TRUNCATED", stage="response_content", attempt=1)
                    raise AppError(502, "LLM_OUTPUT_TRUNCATED", "助手输出被截断，请缩短问题后重试。")
                message = choice["message"]
                if not isinstance(message, dict):
                    raise TypeError("Invalid model message")
                phase = "response_content"
                content = message.get("content") or ""
                if not isinstance(content, str) or len(content) > 30000:
                    raise ValueError("invalid content")
                calls = []
                phase = "tool_call_validation"
                for call in message.get("tool_calls") or []:
                    function = call["function"]
                    args = json.loads(function["arguments"])
                    if not isinstance(args, dict) or not isinstance(call["id"], str) or not call["id"]:
                        raise ValueError("invalid tool call")
                    calls.append({"id": call["id"], "name": function["name"], "args": args, "type": "tool_call"})
                if not calls and not content.strip():
                    phase = "response_content"
                    raise ValueError("empty answer")
                if require_tool and not calls:
                    logger.warning("agent_tool_policy_rejected code=LLM_TOOL_CALL_REQUIRED expected=read_resume reason=no_tool_call")
                    model_failure(span, "LLM_TOOL_CALL_REQUIRED", stage="tool_selection", attempt=1)
                    raise AppError(502, "LLM_TOOL_CALL_REQUIRED", "模型未按要求重新读取简历，已停止生成未经核对的回答。请重试，或更换支持工具调用的模型。")
                if len({call["id"] for call in calls}) != len(calls):
                    raise ValueError("duplicate tool IDs")
                set_fields(span, result_status="success", validation_stage="validated")
                return AIMessage(content=content, tool_calls=calls)
            except httpx.TimeoutException as exc:
                model_failure(span, "AGENT_TIMEOUT", stage="transport", attempt=1, exception=exc)
                raise AppError(504, "AGENT_TIMEOUT", "助手模型响应超时，请稍后重试。") from None
            except httpx.RequestError as exc:
                model_failure(span, "LLM_UPSTREAM_ERROR", stage="transport", attempt=1, exception=exc)
                raise AppError(502, "LLM_UPSTREAM_ERROR", "无法连接助手模型服务，请检查网络或代理。") from None
            except (ValueError, KeyError, IndexError, TypeError) as exc:
                if content_settings is None:
                    failed_output_preview(span, settings, content)
                model_failure(span, "LLM_OUTPUT_INVALID", stage=phase, attempt=1, exception=exc)
                raise AppError(502, "LLM_OUTPUT_INVALID", "模型未返回有效回答或工具调用，请检查模型是否支持工具调用。") from None
