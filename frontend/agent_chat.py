"""Chat UI for the LangGraph assistant, with explicit retry and tool traces."""

import streamlit as st

from frontend.api_client import APIError, request
from frontend.agent_trace import render_agent_trace, render_trace_link
from frontend.job_cards import render_job_cards
from frontend.advice_results import render_advice_results
from frontend.knowledge_sources import render_knowledge_sources
from frontend.boss_connection import boss_prompt_resolved, render_boss_connection
from frontend.interview import render_interview_offer, render_report_actions


def render_agent_chat(base):
    state = st.session_state
    if "agent_messages" not in state:
        state.agent_messages = []

    title, actions = st.columns([4, 1])
    with title:
        st.title("Agent 助手")
        st.caption("直接提问，助手会识别岗位查询、简历建议、知识库检索和模拟面试。")
    with actions:
        if st.button("新建对话", key="agent_new_chat", width="stretch"):
            state.agent_messages = []
            state.pop("agent_pending_request", None)
            state.pop("agent_session_id", None)
            state.pop("agent_error", None)
            state.pop("agent_context", None)
            st.rerun()

    if state.get("agent_cleanup_warning"):
        st.warning(state.pop("agent_cleanup_warning"))
    resume = state.get("resume")
    if resume and not resume["resume_id"]:
        resume = None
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
    context = (resume["resume_id"], resume["revision"], resume["parse_status"], jd) if resume else (None, jd)
    if state.get("agent_context") is not None and state.agent_context != context:
        st.warning("简历或岗位上下文已变化；下次提问将使用当前资料，旧回答仅供历史参考。")
    if state.get("editor_dirty"):
        st.warning("个人信息有未保存修改。岗位查询可继续；读取个人信息或生成建议前，请先回到个人信息页面保存。")
    with st.expander("当前上下文", expanded=False):
        if resume:
            st.write("个人信息：已加载当前保存内容")
            if state.get("editor_dirty"):
                st.warning("有未保存修改，请先保存后再生成个人建议。")
            elif resume["parse_status"] == "text_ready":
                st.warning("目前仅有识别原文，请先整理或手动填写并保存个人信息。")
            else:
                st.caption("已保存，可以直接使用")
        else:
            st.caption("尚未加载个人信息，可先在「个人信息」上传简历。")
        st.caption("可在消息中粘贴JD、指定已搜索岗位的序号，或提供岗位名称。助手不会自动修改已保存信息。")

    if not state.agent_messages:
        with st.container(border=True):
            st.subheader("从一个具体问题开始")
            st.markdown(
                "- 查一下上海 Python 后端全职岗位的薪资\n"
                "- 针对 Python 后端工程师，给我简历修改建议\n"
                "- 根据我的简历，模拟一场 AI Agent 开发工程师面试"
            )

    for index, message in enumerate(state.agent_messages):
        following = state.agent_messages[index + 1] if index + 1 < len(state.agent_messages) else {}
        resolved = boss_prompt_resolved(message, following)
        with st.chat_message(message["role"]):
            if resolved:
                st.caption("已连接 BOSS 直聘，原查询已继续。")
            else:
                st.markdown(message["content"])
            if message.get("job_cards"):
                render_job_cards(message["job_cards"])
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
            render_agent_trace(message, resolved_boss=resolved)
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
            st.warning("请点击「新建对话」，再重新发送问题。")

    latest = next((item for item in reversed(state.agent_messages) if item["role"] == "assistant"), {})
    if latest.get("pending_clarification"):
        st.info(f"计划待补充 · {latest['pending_clarification']} 直接回复即可继续，也可以发送「取消计划」。")

    retry = bool(state.get("agent_pending_request")) and st.button(
        "重试上一条消息", key="agent_retry",
    )
    operation = state.get("boss_operation") or {}
    session_id = state.get("agent_session_id")
    connecting = bool(session_id and state.get("boss_polling") and operation.get("session_id") == session_id)
    message = st.chat_input("等待 BOSS 连接…" if connecting else "输入问题…", key="agent_chat_input",
                            max_chars=4000, disabled=connecting)
    if message and message.strip():
        text = message.strip()
        state.agent_messages.append({"role": "user", "content": text})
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
            with st.spinner("助手正在查看问题并选择工具…"):
                response = request(base, "POST", "/api/agent/chat", json=payload)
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
