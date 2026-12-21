"""Browser-session backend client, without any model credentials."""

import json
import os
from pathlib import Path
from uuid import uuid4

from dotenv import dotenv_values
import httpx

from app.core.agent_stream import EventParser


def response_timeout(generation: bool = False, agent: bool = False) -> float:
    values = dotenv_values(Path(__file__).resolve().parents[1] / ".env")
    try:
        setting = "JOBPILOT_AGENT_TIMEOUT_SECONDS" if agent else ("JOBPILOT_RESUME_GENERATION_TIMEOUT_SECONDS" if generation else "JOBPILOT_PARSE_BUDGET_SECONDS")
        budget = float(os.environ.get(setting) or values.get(setting) or (120 if agent else (180 if generation else 300)))
        return min(600, max(1, budget)) + 30
    except (TypeError, ValueError):
        return 330


class APIError(Exception):
    def __init__(self, message: str, code: str = "", request_id: str = "", *, trace_id="", trace_url=""):
        self.code, self.request_id = code, request_id
        self.trace_id, self.trace_url = trace_id, trace_url
        super().__init__(message)


def clear_auth_session(message):
    import streamlit as st

    state = st.session_state
    state.clear()
    state.auth_cookie_checked = True
    state.auth_browser_action = ("DELETE", uuid4().hex)
    state.auth_flash = message


def read_agent_events(response, on_event):
    parser = EventParser()
    for line in response.iter_lines():
        frame = parser.feed(line)
        if frame is None:
            continue
        event, raw = frame
        try:
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError("invalid event")
            if event == "done":
                result = data["result"]
                if not isinstance(result["answer"], str) or not result["session_id"] or not isinstance(result["tool_steps"], list):
                    raise ValueError("invalid result")
            elif event == "delta" and not isinstance(data["text"], str):
                raise ValueError("invalid delta")
            elif event == "progress" and not all(isinstance(data[key], str) for key in ("key", "message", "status")):
                raise ValueError("invalid progress")
            elif event == "advice" and (not isinstance(data["key"], str) or not isinstance(data["results"], list)):
                raise ValueError("invalid advice preview")
        except (ValueError, TypeError, KeyError):
            raise APIError("后端返回的流式数据格式有误，请重试。", request_id=response.headers.get("X-Request-ID", "")) from None
        if event in {"done", "error"}:
            return event, data
        if event in {"progress", "delta", "reset", "advice"}:
            on_event(event, data)
    raise APIError("流式回答意外中断，请重试。", request_id=response.headers.get("X-Request-ID", ""))


def request(base: str, method: str, path: str, *, recover_session=False, on_event=None, **kwargs):
    import streamlit as st
    from streamlit.runtime.scriptrunner import get_script_run_ctx
    in_page = get_script_run_ctx(suppress_warning=True) is not None
    if in_page and st.session_state.get("auth_token"):
        kwargs["headers"] = {**kwargs.get("headers", {}), "Authorization": "Bearer " + st.session_state.auth_token}
    if on_event is not None:
        kwargs["headers"] = {**kwargs.get("headers", {}), "Accept": "text/event-stream"}
    terminal = None
    try:
        # Do not send localhost requests through an operating-system proxy.
        with httpx.Client(timeout=httpx.Timeout(response_timeout(path.endswith("/generate"), path == "/api/agent/chat"), connect=5), trust_env=False) as client:
            if on_event is None:
                response = client.request(method, base.rstrip("/") + path, **kwargs)
            else:
                with client.stream(method, base.rstrip("/") + path, **kwargs) as response:
                    if not response.is_error and response.headers.get("content-type", "").startswith("text/event-stream"):
                        terminal = read_agent_events(response, on_event)
                    else:
                        response.read()
            receipt = terminal[1].get("receipt") if terminal else response.headers.get("X-Trace-Receipt")
            if receipt and in_page and st.session_state.get("auth_token"):
                try:
                    client.post(base.rstrip("/") + "/api/agent/trace-receipt", json={"token": receipt},
                                headers={"Authorization": "Bearer " + st.session_state.auth_token}, timeout=0.8)
                except httpx.RequestError:
                    pass
    except httpx.RequestError:
        raise APIError("无法连接后端或请求超时。请确认后端已启动；解析可能仍在处理，请勿连续重复提交。") from None
    if terminal and terminal[0] == "done":
        return terminal[1]["result"]
    if response.is_error or terminal:
        try:
            body = terminal[1] if terminal else response.json()
            if not isinstance(body, dict):
                raise ValueError("invalid error")
            message = body.get("message", "后端请求失败。")
            code = body.get("code", "")
        except ValueError:
            body = {}
            message, code = "后端返回异常，请检查服务状态。", ""
        if in_page and not recover_session and code in {"AUTH_REQUIRED", "AUTH_EXPIRED"}:
            clear_auth_session("登录已失效，请重新登录。")
            st.rerun()
        raise APIError(message, code, body.get("request_id", response.headers.get("X-Request-ID", "")),
                       trace_id=body.get("trace_id", response.headers.get("X-Trace-ID", "")),
                       trace_url=body.get("trace_url", response.headers.get("X-Trace-URL", "")))
    if response.status_code == 204:
        return None
    is_json = response.headers.get("content-type", "").startswith("application/json")
    return response.json() if is_json else response.content
