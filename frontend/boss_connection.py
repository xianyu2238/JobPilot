"""BOSS connection controls shared by the assistant and account settings."""

from datetime import datetime
from zoneinfo import ZoneInfo

import streamlit as st

from frontend.api_client import APIError, request
from frontend.agent_stream import stream_reply
from frontend.agent_trace import render_trace_link


PATH = "/api/jobs/boss/connection"
ACTIVE = {"waiting", "checking", "cancelling"}
DEFAULT_QUERY = {"keyword": "Python 后端", "city": "上海", "job_type": "fulltime"}


def boss_prompt_resolved(message, following):
    if following.get("role") != "assistant":
        return False
    pending = next((step["boss_query"] for step in message.get("tool_steps", []) if step.get("boss_query")), None)
    if pending is None:
        return False
    if "boss_continuation" in following:
        return following["boss_continuation"] == pending
    # Older open Streamlit sessions stored the continuation without its query.
    return any(step["tool"] == "search_boss_jobs" and step["status"] == "success"
               for step in following.get("tool_steps", []))


def render_boss_connection(base, *, session_id=None, query=None, error_code=None):
    state = st.session_state

    def resume():
        result = stream_reply(request, base, f"/api/agent/sessions/{session_id}/boss/resume", query)
        state.agent_messages.append({
            "role": "assistant", "content": result["answer"], "tool_steps": result["tool_steps"],
            "job_cards": result.get("job_cards", []),
            "plan": result.get("plan", []),
            "intent_trace": result.get("intent_trace", []),
            "advice_results": result.get("advice_results", []),
            "knowledge_sources": result.get("knowledge_sources", []),
            "trace_id": result.get("trace_id"), "trace_url": result.get("trace_url"),
            "boss_continuation": query,
            "pending_clarification": result.get("pending_clarification"),
        })
        st.rerun()

    def continue_query(status):
        try:
            resume()
        except APIError as exc:
            st.warning(str(exc))
            render_trace_link(exc.trace_id, exc.trace_url)
            if exc.code in {"BOSS_CONNECT_REQUIRED", "BOSS_LOGIN_REQUIRED", "BOSS_VERIFICATION_REQUIRED"}:
                status.update(connected=False, code=exc.code)

    def controls():
        try:
            status = request(base, "GET", PATH)
            operation = state.get("boss_operation")
            operation_matches = operation and operation["id"] == status["operation_id"]
            if status["state"] in ACTIVE:
                if not state.get("boss_polling"):
                    state.boss_polling = True
                    st.rerun()
                if status["state"] == "waiting":
                    st.info("等待 BOSS 登录。请在弹出的专用窗口扫码或用手机号登录，并完成网站要求的验证。")
                    if status["message"]:
                        st.warning(status["message"])
                    if st.button("我已登录，检查连接", key="boss_confirm"):
                        request(base, "POST", f"{PATH}/{status['operation_id']}/confirm")
                        st.rerun()
                elif status["state"] == "checking":
                    st.info("正在检查 BOSS 职位列表…")
                else:
                    st.info("正在关闭专用浏览器…")
                if status["state"] != "cancelling" and st.button("取消连接", key="boss_cancel"):
                    request(base, "POST", f"{PATH}/{status['operation_id']}/cancel")
                    st.rerun()
                return

            if state.pop("boss_polling", False):
                st.rerun()
            if operation_matches and status["state"] == "connected" and session_id and (
                operation.get("session_id") == session_id and operation.get("query") == query
            ):
                state.pop("boss_operation", None)
                continue_query(status)
            elif operation_matches and (status["state"] != "connected" or not operation.get("session_id")):
                state.pop("boss_operation", None)

            if status["state"] == "failed":
                st.warning(status["message"] or "BOSS 连接失败，请重试。")
            elif status["state"] == "cancelled":
                st.caption("已取消 BOSS 连接。")

            if session_id and status["connected"] and st.button("继续查询岗位", key="boss_resume", type="primary"):
                continue_query(status)
            connected = status["connected"]
            expired = not connected and "BOSS_LOGIN_REQUIRED" in {status.get("code"), error_code}
            if session_id:
                if expired and error_code != "BOSS_LOGIN_REQUIRED" and status.get("message"):
                    st.warning(status["message"])
                elif error_code == "BOSS_VERIFICATION_REQUIRED" and not connected:
                    st.caption("请在专用浏览器中完成 BOSS 安全验证。")
            elif connected:
                st.success("已连接 BOSS 直聘")
                if status.get("expires_at"):
                    expiry = datetime.fromtimestamp(status["expires_at"], ZoneInfo("Asia/Shanghai"))
                    st.caption(f"连接有效期至 {expiry:%Y-%m-%d %H:%M}（北京时间）")
            elif expired:
                st.warning(status["message"] or "BOSS 直聘登录已过期，请重新连接。")
            else:
                st.caption("尚未连接。连接后可以查询职位和薪资。")

            label = "重新连接 BOSS 直聘" if connected or expired else "连接 BOSS 直聘"
            if st.button(label, key="boss_connect", type="secondary" if connected else "primary"):
                started = request(base, "POST", PATH, json=query or DEFAULT_QUERY)
                state.boss_operation = {"id": started["operation_id"], "session_id": session_id, "query": query}
                state.boss_polling = True
                st.rerun()
            if not session_id and status["connected"] and st.button("断开连接", key="boss_disconnect"):
                request(base, "DELETE", PATH)
                state.pop("boss_operation", None)
                st.rerun()
        except APIError as exc:
            if exc.code == "BOSS_LOCAL_BROWSER_REQUIRED":
                st.caption(str(exc))
            else:
                st.warning(str(exc))
                render_trace_link(exc.trace_id, exc.trace_url)

    st.fragment(run_every=1.5 if state.get("boss_polling") else None)(controls)()
