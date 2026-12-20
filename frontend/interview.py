"""Dedicated Streamlit interview workspace and report controls."""

from datetime import timedelta
import re
import time
from uuid import uuid4

import streamlit as st

from frontend.api_client import APIError, request
from frontend.interview_window import close_window, open_window

MODES = {"simulation": "真实模拟面试", "practice": "辅导练习模式"}
TYPES = {"mixed": "综合面试", "technical": "基础知识", "project": "项目问题"}
QUESTION_LABELS = {"technical": "基础知识", "project": "项目问题"}
STATUSES = {"paused": "待开始或已暂停", "in_progress": "进行中", "completed": "已结束"}
DIMENSIONS = {"correctness": "正确性", "completeness": "完整性", "logic": "逻辑性",
              "clarity": "表达清晰度", "technical_depth": "技术深度", "personal_contribution": "个人贡献"}


def render_interview_offer(base, offer, chat_session_id, index):
    state = st.session_state
    key = f"interview_offer_{chat_session_id}_{index}"
    prepared = state.get(key + "_id")
    if prepared:
        open_window(prepared, key=key + "_window")
        return
    if st.button("准备模拟面试", key=key, type="primary"):
        state[key + "_draft"] = {**offer, "chat_session_id": chat_session_id, "request_id": uuid4().hex}
    if draft := state.get(key + "_draft"):
        if result := render_setup(base, draft):
            state[key + "_id"] = result["id"]
            state.pop(key + "_draft", None)
            st.rerun()


def render_report_actions(base, interview_id, key):
    state = st.session_state
    pdf_key = "interview_pdf_" + key
    plan_key = "interview_learning_" + key
    left, right = st.columns(2)
    try:
        with left:
            if pdf_key not in state and st.button("获取 PDF 报告", key=pdf_key + "_load", width="stretch"):
                state[pdf_key] = request(base, "GET", f"/api/interviews/{interview_id}/report.pdf")
            if pdf_key in state:
                st.download_button("下载 PDF 报告", data=state[pdf_key], file_name="JobPilot-Interview.pdf",
                                   mime="application/pdf", key=pdf_key + "_download", width="stretch")
        with right:
            if st.button("根据面试生成学习计划", key=plan_key + "_load", width="stretch"):
                with st.spinner("Career Agent 正在整理学习计划…"):
                    state[plan_key] = request(base, "POST", f"/api/interviews/{interview_id}/learning-plan")
    except APIError as exc:
        show_error(exc)
    if plan := state.get(plan_key):
        st.write(plan["overview"])
        for item in plan["tasks"]:
            st.markdown("**" + item["topic"] + "**")
            st.write(item["exercise"])
            st.caption("预期成果 · " + item["deliverable"])


def show_error(exc):
    st.error(str(exc))
    if exc.request_id:
        st.caption("请求编号 · " + exc.request_id)


def sync_completed_interview(base, event):
    state = st.session_state
    if not event or event.get("chat") != state.get("agent_session_id"):
        return
    interview_id, chat_id = event["id"], event["chat"]
    if state.get("interview_last_event") == interview_id:
        return
    try:
        view = request(base, "GET", f"/api/interviews/{interview_id}")
        if view.get("chat_session_id") != chat_id or not view.get("report"):
            return
        messages = request(base, "GET", f"/api/history/sessions/{chat_id}")["messages"]
    except APIError:
        return
    if not any(item.get("interview_result") == interview_id for item in messages):
        report = view["report"]
        score = f'总分 {report["score"]}/100。' if report["score"] is not None else "本场未评分。"
        messages.append({"role": "assistant", "content": f'{view["role"]}模拟面试已结束。{score}{report["overview"]}',
                         "interview_result": interview_id})
    state.agent_messages = messages
    state.interview_last_event = interview_id


def render_setup(base, draft):
    state = st.session_state
    key = draft["request_id"]
    resume = state.get("resume") or {}
    dirty = state.get("editor_dirty")
    st.subheader("准备新面试")
    with st.form("interview_setup_" + key):
        role = st.text_input("目标岗位", value=draft.get("role", ""), max_chars=160, key="interview_role_" + key)
        jd = st.text_area("岗位 JD（可选）", value=draft.get("jd_text", ""), max_chars=15000,
                          key="interview_jd_" + key, help="可核对并修改自动填写的岗位描述。留空时按目标岗位和简历出题。")
        one, two, three = st.columns(3)
        with one:
            mode = st.selectbox("面试模式", list(MODES), format_func=MODES.get)
        with two:
            interview_type = st.selectbox(
                "面试类型", list(TYPES), format_func=TYPES.get,
                help="基础知识按题目数量分主题检索；项目问题根据简历出题；综合面试约各占一半。",
            )
        with three:
            count = st.number_input("主问题数量", min_value=2, max_value=8, value=4)
        if not resume.get("resume_id") or dirty:
            st.info("先在「个人信息」保存简历，再准备面试。")
        ready = st.form_submit_button("准备题目", type="primary", disabled=not resume.get("resume_id") or dirty)
    if not ready:
        return
    if not role.strip():
        st.warning("请填写目标岗位。")
        return
    try:
        with st.spinner("正在分析简历并准备项目问题…" if interview_type == "project"
                        else "正在规划技术主题、分主题检索并准备问题…"):
            return request(base, "POST", "/api/interviews", json={
                "role": role, "jd_text": jd, "mode": mode, "interview_type": interview_type,
                "question_count": int(count), "request_id": key, "topic": draft.get("topic"),
                "resume_id": resume["resume_id"], "resume_revision": resume["revision"],
                "chat_session_id": draft.get("chat_session_id"),
            })
    except APIError as exc:
        show_error(exc)


def feedback_panel(feedback, *, expanded):
    if not feedback:
        return
    with st.expander(f'上一条回答评价 · {feedback["score"]}/100', expanded=expanded):
        st.write(feedback["summary"])
        st.caption(" · ".join(f"{DIMENSIONS[key]} {value}" for key, value in feedback["dimensions"].items()
                             if value is not None))
        for key, title in (("covered", "已覆盖"), ("missing", "遗漏知识点"), ("errors", "错误与不足"),
                           ("improvements", "改进建议")):
            if feedback.get(key):
                st.write(title + " · " + "、".join(feedback[key]))
        st.write("参考答案")
        st.write(feedback["reference_answer"])


@st.fragment(run_every=1)
def timer(seconds, started_at, running):
    used = seconds + (max(0, int(time.monotonic() - started_at)) if running else 0)
    st.metric("面试用时", str(timedelta(seconds=used)))


def render_session(base, interview_id):
    state = st.session_state
    path = f"/api/interviews/{interview_id}"
    view = request(base, "GET", path)
    running = view["status"] == "in_progress"
    st.subheader(view["role"])
    st.caption(f'{TYPES[view["interview_type"]]} · {MODES[view["mode"]]} · {STATUSES[view["status"]]}')
    if running:
        timer(view["elapsed_seconds"], time.monotonic(), running)
    else:
        st.metric("已用面试时间", str(timedelta(seconds=view["elapsed_seconds"])))

    review = view.get("question_review")
    if review:
        st.subheader(f'第 {review["question_number"]} 题简评')
        st.write(review["summary"])
        if review["improvement"]:
            st.write("改进建议 · " + review["improvement"])
    feedback_panel(view.get("feedback"), expanded=not bool(review))

    if view.get("report"):
        st.write(view["report"]["overview"])
        close_window(interview_id, completed_here=state.pop("interview_completed_here", False),
                     chat_id=view.get("chat_session_id"))
        render_report_actions(base, interview_id, interview_id + "_window")
        return

    def act(kind, answer=None):
        payload = {"kind": kind, "token": view["token"]}
        if answer is not None:
            payload["answer"] = answer
        try:
            with st.spinner("正在处理面试进度…"):
                result = request(base, "POST", path + "/actions", json=payload)
            if result.get("report") and kind in {"end", "retry"}:
                state.interview_completed_here = True
            st.rerun()
        except APIError as exc:
            show_error(exc)

    if view["needs_retry"]:
        st.warning(view["message"])
        if st.button("重试上一步", type="primary"):
            act("retry")
    elif running:
        if review:
            label = "下一题" if review["question_number"] < view["question_count"] else "完成答题"
            if st.button(label, type="primary"):
                act("next")
        elif view["prompt"]:
            st.markdown(f'**第 {view["current_number"]} / {view["question_count"]} 题**')
            if view.get("question_kind") in QUESTION_LABELS:
                st.markdown(f'**【{QUESTION_LABELS[view["question_kind"]]}】**')
            if view["followup_index"]:
                st.markdown(f'**【追问】** 第 {view["followup_index"]} 次')
            st.write(view["prompt"])
            with st.form("interview_answer_" + view["token"], clear_on_submit=False):
                answer = st.text_area("你的回答", height=180, max_chars=6000)
                submitted = st.form_submit_button("提交回答", type="primary", width="stretch")
            if submitted:
                if answer.strip():
                    act("answer", answer)
                else:
                    st.warning("请填写回答，或选择跳过。")
            if st.button("跳过当前题"):
                act("skip")
        else:
            st.success("题目已答完。点击结束面试即可生成报告。")
        if st.button("暂停面试"):
            act("pause")
    elif view["prepared"]:
        st.info("面试已暂停，可以继续。" if view["started"] else f'已准备 {view["question_count"]} 道主问题。')
        if st.button("继续面试" if view["started"] else "开始面试", type="primary"):
            act("resume" if view["started"] else "start")

    if view["status"] != "completed" and view["started"] and not view["needs_retry"]:
        with st.expander("结束面试"):
            st.caption("结束后将生成报告，当前记录会完整保留。")
            if st.button("确认结束并生成 PDF", type="primary"):
                act("end")


def interview_popup(base, interview_id):
    st.title("模拟面试")
    if not re.fullmatch(r"interview_[0-9a-f]{32}", interview_id):
        st.error("面试链接无效，请从 Agent 助手或面试记录打开。")
        return
    try:
        render_session(base, interview_id)
    except APIError as exc:
        show_error(exc)


def interview_records(base):
    st.title("面试记录")
    st.caption("继续未完成的面试，或查看已结束的面试报告。")
    state = st.session_state
    page = state.get("interview_records_page", 1)
    size = 20
    try:
        with st.spinner("正在加载面试记录…"):
            rows = request(base, "GET", "/api/interviews", params={"limit": size + 1, "offset": size * (page - 1)})
    except APIError as exc:
        show_error(exc)
        if st.button("重新加载面试记录"):
            st.rerun()
        return
    if not rows and page == 1:
        with st.container(key="card_interview_empty", border=True):
            st.subheader("还没有面试记录", anchor=False)
            st.caption("在 Agent 助手中描述目标岗位，开始一次模拟面试。")
            if st.button("前往 Agent 助手", type="primary", icon=":material/forum:", key="interview_to_chat"):
                state.active_page = "agent"
                st.rerun()
        return
    if not rows:
        state.interview_records_page = page - 1
        st.rerun()
    for row in rows[:size]:
        with st.container(key="card_interview_" + row["id"], border=True):
            left, right = st.columns([4, 1], vertical_alignment="center")
            left.text(row["role"])
            left.caption(f'{TYPES[row["interview_type"]]} · {MODES[row["mode"]]} · {STATUSES[row["status"]]}')
            with right:
                open_window(row["id"], key="interview_record_" + row["id"],
                            label="查看报告" if row["status"] == "completed" else "打开面试")
    if page > 1 or len(rows) > size:
        with st.container(horizontal=True, vertical_alignment="center", horizontal_alignment="right"):
            if st.button("上一页", disabled=page == 1):
                state.interview_records_page = page - 1
                st.rerun()
            st.caption(f"第 {page} 页")
            if st.button("下一页", disabled=len(rows) <= size):
                state.interview_records_page = page + 1
                st.rerun()
