"""Chat UI for the LangGraph assistant, with explicit retry and tool traces."""

import streamlit as st

from frontend.api_client import APIError, request
from frontend.job_cards import render_job_cards
from frontend.advice_results import render_advice_results


def render_agent_chat(base):
    state = st.session_state
    if "agent_messages" not in state:
        state.agent_messages = []

    title, actions = st.columns([4, 1])
    with title:
        st.title("Agent 助手")
        st.caption("围绕你的经历和目标岗位，逐步想清楚下一步。")
    with actions:
        if st.button("新建对话", key="agent_new_chat", width="stretch"):
            if state.get("agent_session_id"):
                try:
                    request(base, "DELETE", f"/api/agent/sessions/{state.agent_session_id}")
                except APIError as exc:
                    state.agent_cleanup_warning = "旧对话未能从后端清理，将按过期时间自动释放。" + str(exc)
            state.agent_messages = []
            state.pop("agent_pending_request", None)
            state.pop("agent_session_id", None)
            state.pop("agent_error", None)
            state.pop("agent_context", None)
            st.rerun()

    st.caption("个人信息读取 · 岗位查询 · 简历修改建议 · 学习计划")
    if state.get("agent_cleanup_warning"):
        st.warning(state.pop("agent_cleanup_warning"))
    resume = state.get("resume")
    jd = ""
    context = (resume["resume_id"], resume["revision"], resume["parse_status"]) if resume else (None,)
    if state.get("agent_context") is not None and state.agent_context != context:
        st.warning("简历或岗位上下文已变化；下次提问将使用当前资料，旧回答仅供历史参考。")
    if state.get("editor_dirty"):
        st.warning("个人信息有未保存修改。岗位查询可继续；读取个人信息或生成建议前，请先回到个人信息页面保存。")
    with st.expander("当前上下文", expanded=False):
        if resume:
            st.write("简历：已加载 · 版本 " + str(resume["revision"]))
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
            st.write("查询真实岗位，或根据已保存的个人信息获取针对性的修改建议与学习计划。")
            st.markdown("- 查一下上海 Python 后端全职岗位的薪资\n- 针对 Python 后端工程师，给我简历修改建议\n- 根据第二个岗位制定学习计划")

    for message in state.agent_messages:
        with st.chat_message(message["role"]):
            st.markdown(message["content"])
            if message.get("job_cards"):
                render_job_cards(message["job_cards"])
            if message.get("advice_results"):
                render_advice_results(message["advice_results"])
            if message.get("context_reset"):
                st.caption("本轮上下文已更新，未沿用旧资料的对话历史。")
            if message.get("tool_steps"):
                with st.expander("工具执行记录"):
                    for step in message["tool_steps"]:
                        icon = "✓" if step["status"] == "success" else "!"
                        st.write(f"{icon} {step['tool']} · {step['summary']}")
                        st.caption(f"耗时 {step['duration_ms']} ms")
                if any(step.get("code") in {"BOSS_LOGIN_REQUIRED", "BOSS_TIMEOUT", "BOSS_BROWSER_UNAVAILABLE"} for step in message["tool_steps"]):
                    with st.expander("连接 BOSS直聘"):
                        st.write("在本机项目目录运行以下命令，在打开的浏览器中登录或完成验证，然后回到终端按 Enter 保存会话，再重新提问。")
                        st.code(".\\.venv\\Scripts\\python.exe scripts/boss_browser.py login", language="powershell")
                        st.link_button("打开 BOSS直聘", "https://www.zhipin.com/")

    if state.get("agent_error"):
        error = state.agent_error
        st.error(error["message"])
        if error["request_id"]:
            st.caption("请求编号：" + error["request_id"])
        if error["code"] == "AGENT_SESSION_NOT_FOUND":
            st.warning("请点击「新建对话」，再重新发送问题。")

    retry = bool(state.get("agent_pending_request")) and st.button(
        "重试上一条消息", key="agent_retry",
    )
    message = st.chat_input("输入你的求职问题…", key="agent_chat_input", max_chars=4000)
    if message and message.strip():
        text = message.strip()
        state.agent_messages.append({"role": "user", "content": text})
        payload = {"message": text}
        if resume and not state.get("editor_dirty"):
            payload["resume_id"] = resume["resume_id"]
            payload["resume_revision"] = resume["revision"]
        if jd.strip():
            payload["jd_text"] = jd
        if state.get("agent_session_id"):
            payload["session_id"] = state.agent_session_id
        state.agent_pending_request = payload
    if (message and message.strip()) or retry:
        # Refresh context on retry: never resubmit a stale resume revision.
        payload = {"message": state.agent_pending_request["message"], "jd_text": jd}
        if resume and not state.get("editor_dirty"):
            payload.update(resume_id=resume["resume_id"], resume_revision=resume["revision"])
        if state.get("agent_session_id"):
            payload["session_id"] = state.agent_session_id
        try:
            with st.spinner("助手正在查看问题并选择工具…"):
                response = request(base, "POST", "/api/agent/chat", json=payload)
            state.agent_session_id = response["session_id"]
            state.agent_messages.append({"role": "assistant", "content": response["answer"],
                                         "tool_steps": response["tool_steps"],
                                         "job_cards": response.get("job_cards", []),
                                         "advice_results": response.get("advice_results", []),
                                         "context_reset": response.get("context_reset", False)})
            state.agent_context = context
            state.pop("agent_pending_request", None)
            state.pop("agent_error", None)
        except APIError as exc:
            state.agent_error = {"message": str(exc), "code": exc.code, "request_id": exc.request_id}
        st.rerun()
