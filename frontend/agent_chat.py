"""Chat UI for the LangGraph assistant, with explicit retry and tool traces."""

import streamlit as st

from frontend.api_client import APIError, request
from frontend.agent_stream import stream_reply
from frontend.agent_trace import render_trace_link
from frontend.job_cards import render_job_cards
from frontend.advice_results import render_advice_results
from frontend.knowledge_sources import render_knowledge_sources
from frontend.boss_connection import boss_prompt_resolved, render_boss_connection
from frontend.interview import render_interview_offer, render_report_actions
from frontend.history import switch_chat


def chat_settings(base):
    state = st.session_state
    jd = st.text_area("粘贴招聘 JD（可选）", max_chars=15000, height=100, key="agent_jd")
    topic = None
    if st.toggle(
        "按岗位筛选知识库", key="agent_filter_knowledge",
        help="只限定知识库的搜索范围，岗位查询和简历建议仍会按问题自动处理。",
    ):
        try:
            catalog = request(base, "GET", "/api/knowledge/documents", params={"limit": 1})
            topics = catalog["topics"]
        except APIError as exc:
            st.error(str(exc))
            topics = []
        options = [None, "", *topics]
        chosen_topic = state.get("agent_knowledge_topic")
        if chosen_topic not in options:
            options.append(chosen_topic)
        topic = st.selectbox(
            "岗位主题", options, key="agent_knowledge_topic",
            format_func=lambda value: "全部资料" if value is None else value or "未分类",
        )
    return jd, topic


def render_agent_chat(base):
    state = st.session_state
    state.setdefault("agent_messages", [])
    session_id = state.get("agent_session_id")
    resume = state.get("resume")
    if resume and not resume["resume_id"]:
        resume = None
    with st.container(key="chat_header", horizontal=True, vertical_alignment="center"):
        with st.container(width="stretch", gap="xxsmall"):
            st.title("Agent 助手", anchor=False)
            if state.get("agent_title"):
                st.caption(state.agent_title)
        if st.button("" if session_id else "新建对话", key="agent_new_chat",
                     icon=":material/arrow_back:" if session_id else ":material/edit_square:",
                     help="返回助手首页" if session_id else "新建对话", type="primary"):
            switch_chat()
            if not session_id:
                state.agent_chat_input = ""
                state.chat_notice = "新对话已准备好，请输入你的问题。"
            st.rerun()
        if session_id:
            with st.popover("", icon=":material/more_horiz:", help="管理当前对话"):
                confirmed = st.checkbox("确认删除当前对话及全部消息", key="delete_confirm_" + session_id)
                if st.button("删除对话", disabled=not confirmed, key="delete_chat_" + session_id):
                    try:
                        request(base, "DELETE", "/api/agent/sessions/" + session_id)
                        switch_chat()
                        st.rerun()
                    except APIError as exc:
                        st.error(str(exc))
        with st.popover("对话设置", icon=":material/tune:"):
            if resume:
                st.caption("已关联当前简历" if resume["parse_status"] != "text_ready" else "简历待整理")
            else:
                st.caption("可在个人信息页添加简历")
            jd, topic = chat_settings(base)
    if notice := state.pop("chat_notice", None):
        st.toast(notice, duration=2)
    context_labels = []
    if jd.strip():
        context_labels.append("已附岗位 JD")
    if topic is not None:
        context_labels.append(f"知识库 · {topic or '未分类'}")
    if context_labels:
        st.caption(" · ".join(context_labels))
    context = (resume["resume_id"], resume["revision"], resume["parse_status"], jd) if resume else (None, jd)
    if state.get("agent_context") is not None and state.agent_context != context:
        st.warning("简历或岗位上下文已变化；下次提问将使用当前资料，旧回答仅供历史参考。")
    if state.get("editor_dirty"):
        st.warning("个人信息有未保存修改。岗位查询可继续；读取个人信息或生成建议前，请先回到个人信息页面保存。")

    composer = st
    if not state.agent_messages:
        with st.container(key="chat_intro"):
            st.header("今天想从哪一步开始？", anchor=False)
            composer = st.container(key="intro_composer")
            starters = [
                ("找实习", "work_outline", "帮我找上海 Python 后端实习"),
                ("优化简历", "edit_note", "针对 Python 后端工程师，给我简历修改建议"),
                ("模拟面试", "forum", "根据我的简历，模拟一场 AI Agent 开发工程师面试"),
            ]
            for col, (label, icon, prompt) in zip(st.columns(3), starters, strict=True):
                if col.button(label, icon=f":material/{icon}:", width="stretch", help=prompt):
                    state.agent_chat_input = prompt
    elif state.get("agent_has_earlier") and st.button("加载更早的消息", icon=":material/expand_less:"):
        try:
            offset = len(state.agent_messages) - int(bool(state.get("agent_pending_request")))
            earlier = request(base, "GET", f"/api/history/sessions/{session_id}", params={"offset": offset})
            state.agent_messages = earlier["messages"] + state.agent_messages
            state.agent_has_earlier = earlier["has_earlier"]
            st.rerun()
        except APIError as exc:
            st.error(str(exc))

    pending_cards = None
    for index, message in enumerate(state.agent_messages):
        following = state.agent_messages[index + 1] if index + 1 < len(state.agent_messages) else {}
        resolved = boss_prompt_resolved(message, following)
        with st.chat_message(message["role"]):
            if resolved:
                st.caption("已连接 BOSS 直聘，原查询已继续。")
            else:
                st.markdown(message["content"])
            # Older saved plans copied the same search batch into the selection reply.
            if cards := message.get("job_cards"):
                if not message.get("plan") or cards != pending_cards:
                    render_job_cards(cards)
                pending_cards = cards if message.get("pending_clarification") else None
            elif message.get("role") == "assistant" and not message.get("pending_clarification"):
                pending_cards = None
            if message.get("advice_results"):
                render_advice_results(message["advice_results"])
            if message.get("knowledge_sources"):
                render_knowledge_sources(base, message["knowledge_sources"], f"agent_source_{index}")
            for source in message.get("memory_sources", []):
                if source["kind"] == "interview":
                    render_report_actions(base, source["source_id"], f"memory_{index}_{source['id']}")
            if message.get("interview_offer") is not None:
                render_interview_offer(base, message["interview_offer"], state.get("agent_session_id"), index)
            if interview_id := message.get("interview_result"):
                render_report_actions(base, interview_id, f"chat_{interview_id}_{index}")
            if message.get("context_reset"):
                st.caption("本轮上下文已更新，未沿用旧资料的对话历史。")
            if index == len(state.agent_messages) - 1 and state.get("agent_session_id"):
                pending = next((step for step in message.get("tool_steps", []) if step.get("boss_query")), None)
                if pending:
                    render_boss_connection(base, session_id=state.agent_session_id,
                                           query=pending["boss_query"], error_code=pending.get("code"))

    if state.get("agent_error"):
        error = state.agent_error
        st.error(error["message"])
        if error["request_id"]:
            st.caption("请求编号：" + error["request_id"])
        render_trace_link(error.get("trace_id"), error.get("trace_url"))
        if error["code"] == "AGENT_SESSION_NOT_FOUND":
            st.warning("请返回助手首页，重新发送问题。")

    latest = next((item for item in reversed(state.agent_messages) if item["role"] == "assistant"), {})
    if latest.get("pending_clarification"):
        st.info(f"计划待补充 · {latest['pending_clarification']} 直接回复即可继续，也可以发送「取消计划」。")

    retry = bool(state.get("agent_pending_request")) and st.button(
        "重试上一条消息", key="agent_retry",
    )
    operation = state.get("boss_operation") or {}
    session_id = state.get("agent_session_id")
    connecting = bool(session_id and state.get("boss_polling") and operation.get("session_id") == session_id)
    message = composer.chat_input("等待 BOSS 连接…" if connecting else "输入问题，或描述你的求职目标…",
                                  key="agent_chat_input", max_chars=4000, disabled=connecting)
    if message and message.strip():
        text = message.strip()
        state.agent_messages.append({"role": "user", "content": text})
        with st.chat_message("user"):
            st.markdown(text)
        payload = {"message": text, "knowledge_topic": topic}
        if resume and resume["resume_id"] and not state.get("editor_dirty"):
            payload["resume_id"] = resume["resume_id"]
            payload["resume_revision"] = resume["revision"]
        if jd.strip():
            payload["jd_text"] = jd
        if state.get("agent_session_id"):
            payload["session_id"] = state.agent_session_id
        state.agent_pending_request = payload
    if (message and message.strip()) or retry:
        # Refresh context on retry: never resubmit a stale resume revision.
        payload = {
            "message": state.agent_pending_request["message"], "jd_text": jd,
            "knowledge_topic": state.agent_pending_request.get("knowledge_topic"),
        }
        if resume and resume["resume_id"] and not state.get("editor_dirty"):
            payload.update(resume_id=resume["resume_id"], resume_revision=resume["revision"])
        if state.get("agent_session_id"):
            payload["session_id"] = state.agent_session_id
        try:
            with st.chat_message("assistant"):
                response = stream_reply(request, base, "/api/agent/chat", payload)
            state.agent_session_id = response["session_id"]
            state.agent_messages.append({"role": "assistant", "content": response["answer"],
                                         "tool_steps": response["tool_steps"],
                                         "memory_sources": response.get("memory_sources", []),
                                         "job_cards": response.get("job_cards", []),
                                         "advice_results": response.get("advice_results", []),
                                         "knowledge_sources": response.get("knowledge_sources", []),
                                         "interview_offer": response.get("interview_offer"),
                                         "intent_trace": response.get("intent_trace", []),
                                         "trace_id": response.get("trace_id"),
                                         "trace_url": response.get("trace_url"),
                                         "plan": response.get("plan", []),
                                         "pending_clarification": response.get("pending_clarification"),
                                         "context_reset": response.get("context_reset", False)})
            state.agent_context = context
            state.pop("agent_pending_request", None)
            state.pop("agent_error", None)
        except APIError as exc:
            state.agent_error = {"message": str(exc), "code": exc.code, "request_id": exc.request_id,
                                 "trace_id": exc.trace_id, "trace_url": exc.trace_url}
        st.rerun()
