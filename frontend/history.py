"""Owner-only history, continuation, explicit deletion and fresh analysis."""

import streamlit as st

from frontend import api_client as api
from frontend.agent_trace import render_agent_trace
from frontend.boss_connection import boss_prompt_resolved
from frontend.advice_results import render_advice_results
from frontend.knowledge_sources import render_knowledge_sources


def history_page(base):
    st.title("历史记录")
    state = st.session_state
    category = st.radio("记录类型", ["历史对话", "分析结果"], horizontal=True)
    query = st.text_input("按标题筛选", max_chars=100)
    dates = st.date_input("日期范围（可选，按北京时间）", value=(), key="history_dates")
    page = st.number_input("页码", min_value=1, value=1, step=1)
    try:
        endpoint = "sessions" if category == "历史对话" else "analyses"
        params = {"q": query, "offset": (page - 1) * 20, "limit": 20}
        if len(dates) == 2:
            params.update(since=dates[0].isoformat(), until=dates[1].isoformat())
        rows = api.request(base, "GET", "/api/history/" + endpoint, params=params)
        if not rows:
            st.info("暂无记录。")
            return
        labels = {row["id"]: row["title"] + " · " + (row.get("updated_at") or row.get("created_at", ""))[:16] for row in rows}
        selected = st.selectbox("选择记录", list(labels), format_func=labels.get)
        detail = api.request(base, "GET", f"/api/history/{endpoint}/{selected}")
        if endpoint == "sessions":
            st.caption("显示最近100条消息；继续对话时模型只读取当前资料及最近的有效上下文。")
            if st.button("继续这段对话", type="primary"):
                state.agent_session_id = selected
                state.agent_messages = detail["messages"]
                last_answer = next((item for item in reversed(detail["messages"]) if item["role"] == "assistant"), {})
                scope = last_answer.get("knowledge_scope")
                if scope is not None:
                    state.agent_filter_knowledge = scope.get("topic") is not None
                    state.agent_knowledge_topic = scope.get("topic")
                for key in ("agent_pending_request", "agent_error", "agent_context"):
                    state.pop(key, None)
                state.active_page = "agent"
                st.rerun()
            messages = detail["messages"]
            for index, message in enumerate(messages):
                following = messages[index + 1] if index + 1 < len(messages) else {}
                resolved = boss_prompt_resolved(message, following)
                with st.chat_message(message["role"]):
                    if resolved:
                        st.caption("已连接 BOSS 直聘，原查询已继续。")
                    else:
                        st.markdown(message["content"])
                    if message.get("knowledge_sources"):
                        render_knowledge_sources(base, message["knowledge_sources"], f"history_{selected}_{index}")
                    render_agent_trace(message, resolved_boss=resolved)
            confirmed = st.checkbox("确认删除这段对话及其消息", key="delete_confirm_" + selected)
            if st.button("删除对话", disabled=not confirmed):
                api.request(base, "DELETE", "/api/agent/sessions/" + selected)
                if state.get("agent_session_id") == selected:
                    state.pop("agent_session_id", None)
                    state.agent_messages = []
                st.rerun()
        else:
            if detail["stale"]:
                st.warning("个人信息已更新，以下是历史建议，建议重新分析。")
            if st.button("使用当前个人信息重新分析", type="primary"):
                with st.spinner("正在重新分析…"):
                    api.request(base, "POST", f"/api/history/analyses/{selected}/rerun")
                st.success("新分析已保存，请在记录列表中选择最新结果。")
            result = detail["result"]
            for kind in ("resume", "learning"):
                render_advice_results([{"kind": kind, "resume_id": detail["resume_id"],
                    "resume_revision": result.get("resume_revision") or 1, "target": detail["title"], "basis": detail["basis"],
                    "overview": result["overview"], "resume_suggestions": result["resume_suggestions"],
                    "learning_suggestions": result["learning_suggestions"], "warnings": result["warnings"], "source_url": detail["source_url"]}])
    except api.APIError as exc:
        st.error(str(exc))
