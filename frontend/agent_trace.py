"""Show the classifier's evidence and the completed task plan beside chat output."""

import streamlit as st


STATUS = {"completed": "已完成", "needs_input": "待补充信息", "failed": "失败", "skipped": "已跳过"}


def render_trace_link(trace_id, trace_url):
    if trace_url:
        st.link_button("在 Langfuse 查看 Trace", trace_url)
    if trace_id:
        st.caption("Trace ID " + trace_id)


def render_agent_trace(message, *, resolved_boss=False):
    intents = message.get("intent_trace") or []
    plan = message.get("plan") or []
    tool_steps = message.get("tool_steps") or []
    if resolved_boss:
        plan = [item for item in plan if item["intent"] != "job_search"]
        tool_steps = [step for step in tool_steps if not step.get("boss_query")]
    if not (intents or plan or tool_steps or message.get("trace_id")):
        return
    with st.expander("工具执行记录"):
        render_trace_link(message.get("trace_id"), message.get("trace_url"))
        if intents:
            st.markdown("**意图识别**")
            for item in intents:
                st.text(f"{item['label']} · {' / '.join(item['signals'])}")
        if plan:
            st.markdown("**任务计划**")
            for item in plan:
                waiting = " · 依赖步骤 " + "、".join(item["depends_on"]) if item["depends_on"] else ""
                st.text(f"{item['id']}. {item['title']} · {STATUS.get(item['status'], item['status'])}{waiting}")
                st.caption(item["summary"])
        if tool_steps:
            st.markdown("**实际执行**")
            for step in tool_steps:
                icon = "✓" if step["status"] == "success" else "!"
                st.text(f"{icon} {step['tool']} · {step['summary']}")
                st.caption(f"耗时 {step['duration_ms']} ms")
