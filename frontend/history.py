"""Conversation switcher for the signed-in user."""

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import streamlit as st

from frontend import api_client as api

BEIJING = ZoneInfo("Asia/Shanghai")
PAGE_SIZE = 20


def switch_chat(detail=None):
    state = st.session_state
    for key in ("agent_pending_request", "agent_error", "agent_context", "agent_session_id",
                "agent_chat_input", "agent_title", "agent_has_earlier"):
        state.pop(key, None)
    state.agent_messages = detail["messages"] if detail else []
    state.agent_jd = (detail or {}).get("jd_text") or ""
    latest = next((item for item in reversed(state.agent_messages) if item["role"] == "assistant"), {})
    topic = (latest.get("knowledge_scope") or {}).get("topic")
    state.agent_filter_knowledge = topic is not None
    state.agent_knowledge_topic = topic
    if detail:
        state.agent_session_id = detail["id"]
        state.agent_title = detail["title"]
        state.agent_has_earlier = detail.get("has_earlier", False)


def local_time(value):
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(BEIJING)


def date_group(stamp, today):
    days = (today - stamp.date()).days
    if days <= 0:
        return "今天"
    if days == 1:
        return "昨天"
    if days < 7:
        return "过去 7 天"
    return stamp.strftime("%Y 年 %m 月")


def session_list(base, params):
    return api.request(base, "GET", "/api/history/sessions", params=params)


def conversation_sidebar(base):
    state = st.session_state
    st.caption("历史对话")
    search, filters = st.columns([4, 1], vertical_alignment="center", gap="xxsmall")
    query = search.text_input("搜索对话", placeholder="搜索对话", key="chat_search", max_chars=100,
                              label_visibility="collapsed", icon=":material/search:")
    with filters.popover("", icon=":material/date_range:", help="按北京时间筛选"):
        dates = st.date_input("日期范围（北京时间）", value=(), key="chat_dates")
    if state.get("chat_filters") != (query, dates):
        state.chat_filters = (query, dates)
        state.chat_page = 0
    page = state.chat_page
    params = {"q": query.strip(), "offset": page * PAGE_SIZE, "limit": PAGE_SIZE + 1}
    if len(dates) == 2:
        params.update(since=dates[0].isoformat(), until=dates[1].isoformat())
    try:
        rows = session_list(base, params)
        if not rows and page:
            state.chat_page -= 1
            st.rerun()
        today = datetime.now(BEIJING).date()
        group = None
        with st.container(key="chat_threads", gap="xxsmall"):
            if len(dates) == 2:
                st.caption(f"{dates[0]} — {dates[1]}")
            if not rows:
                st.caption("没有匹配的对话，请调整筛选条件。" if query or dates else "暂无历史对话，发送消息后会自动保存。")
            for row in rows[:PAGE_SIZE]:
                stamp = local_time(row["updated_at"])
                label = date_group(stamp, today)
                if label != group:
                    st.caption(label)
                    group = label
                selected = row["id"] == state.get("agent_session_id")
                if selected:
                    state.agent_title = row["title"]
                if st.button(row["title"], key="thread_" + row["id"], width="stretch",
                             type="secondary" if selected else "tertiary",
                             help=f"{row['title']} · {stamp:%Y-%m-%d %H:%M}") and not selected:
                    with st.spinner("正在打开对话…"):
                        detail = api.request(base, "GET", "/api/history/sessions/" + row["id"])
                    switch_chat(detail)
                    st.rerun()
        if page or len(rows) > PAGE_SIZE:
            prev, more = st.columns(2)
            if prev.button("上一页", disabled=page == 0, width="stretch"):
                state.chat_page -= 1
                st.rerun()
            if more.button("下一页", disabled=len(rows) <= PAGE_SIZE, width="stretch"):
                state.chat_page += 1
                st.rerun()
    except api.APIError as exc:
        with st.container(key="history_error"):
            st.warning(f"对话加载失败 · {exc}")
            if st.button("重新加载", key="retry_history"):
                st.rerun()
