"""Authenticated personal profile, Agent assistant and history."""

import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dotenv import dotenv_values
import streamlit as st

from frontend.api_client import APIError, request
from frontend.agent_chat import render_agent_chat
from frontend.resume_editor import render_editor
from frontend.resume_generation import render_generation
from frontend.auth import require_login, account_page, logout_state
from frontend.history import conversation_sidebar
from frontend.knowledge import knowledge_page
from frontend.interview import interview_popup, interview_records, sync_completed_interview
from frontend.interview_window import listen_for_completion

interview_window_id = st.query_params.get("interview_window")
st.set_page_config(page_title="JobPilot · 模拟面试" if interview_window_id is not None else "JobPilot · 求职助手",
                   page_icon="🧭", layout="centered" if interview_window_id is not None else "wide",
                   initial_sidebar_state="collapsed" if interview_window_id is not None else "auto")
ASSETS = Path(__file__).resolve().parent
st.html(ASSETS / "theme.css")
local_config = dotenv_values(Path(__file__).resolve().parents[1] / ".env")
BASE = os.environ.get("JOBPILOT_API_BASE_URL", local_config.get("JOBPILOT_API_BASE_URL") or "http://127.0.0.1:8000")
require_login(BASE)
if interview_window_id is not None:
    interview_popup(BASE, interview_window_id)
    st.stop()
state = st.session_state
for key, value in {"resume": None, "epoch": 0, "editor_dirty": False,
                   "pending_structure": False, "active_page": "workspace"}.items():
    if key not in state:
        state[key] = value


def invalidate_resume():
    state.resume = None
    state.editor_dirty, state.pending_structure = False, False
    for key in ("editor_signature", "editor_draft", "generated_resume"):
        state.pop(key, None)


def show_error(exc):
    st.error(str(exc))
    if exc.request_id:
        st.caption("请求编号：" + exc.request_id)
    if exc.code in {"RESUME_NOT_FOUND", "RESUME_VERSION_CONFLICT"}:
        st.warning("个人信息已变化，请重新加载已保存内容。")
        if st.button("重新加载个人信息"):
            state.profile_loaded = False
            invalidate_resume()
            st.rerun()


if not state.get("profile_loaded"):
    try:
        current = request(BASE, "GET", "/api/resumes/current")
        state.resume, state.saved_at = current["resume"], current["updated_at"]
        if current.get("generation"):
            state.generated_resume = current["generation"]
            state.generation_signature = (state.resume["resume_id"], state.resume["revision"], "")
        state.profile_loaded = True
    except APIError as exc:
        st.error(str(exc))
        if st.button("重试加载"):
            st.rerun()
        st.stop()

sync_completed_interview(BASE, listen_for_completion())

navigation = [
    ("workspace", "个人信息", "person"), ("agent", "Agent 助手", "forum"),
    ("interview_records", "面试记录", "mic"), ("knowledge", "知识库", "book"),
    ("account", "账户设置", "settings"),
]
if state.active_page not in {page for page, _, _ in navigation}:
    state.active_page = "agent"

st.logo(str(ASSETS / "brand.svg"), size="large")
with st.sidebar:
    with st.container(key="primary_nav", gap="xxsmall"):
        for page_key, label, icon in navigation:
            if st.button(label, key="nav_" + page_key, icon=f":material/{icon}:", width="stretch",
                         type="secondary" if state.active_page == page_key else "tertiary"):
                if state.active_page != page_key:
                    state.active_page = page_key
                    st.rerun()
    if state.active_page == "agent":
        conversation_sidebar(BASE)
    with st.container(key="sidebar_account"):
        name, action = st.columns([1, 1], gap="xxsmall", vertical_alignment="center")
        name.text(state.auth_user["display_name"])
        logout = action.button("退出登录", icon=":material/logout:", key="logout", type="tertiary")
    if logout:
        try:
            request(BASE, "POST", "/api/auth/logout")
            logout_state("已退出登录，保存的数据仍然保留。")
        except APIError as exc:
            show_error(exc)

if state.active_page != "agent":
    for key in ("agent_jd", "agent_filter_knowledge", "agent_knowledge_topic"):
        if key in state:
            state[key] = state[key]
if state.active_page != "workspace":
    for key in list(state):
        if key.startswith("editor_"):
            state[key] = state[key]
if state.active_page == "agent":
    render_agent_chat(BASE)
    st.stop()
if state.active_page == "interview_records":
    interview_records(BASE)
    st.stop()
if state.active_page == "knowledge":
    knowledge_page(BASE)
    st.stop()
if state.active_page == "account":
    account_page(BASE)
    st.stop()

st.title("个人信息")
st.caption("维护求职资料，供简历优化和模拟面试使用。")
if state.get("saved_at"):
    st.caption("最近保存时间：" + state.saved_at)
if state.get("flash_message"):
    st.success(state.pop("flash_message"))

with st.container(border=True, key="profile_upload"):
    st.subheader("上传与识别", anchor=False)
    uploaded = st.file_uploader("上传 PDF、PNG 或 JPG/JPEG 简历", type=["pdf", "png", "jpg", "jpeg"],
                                max_upload_size=5, key=f"upload_{state.epoch}")
    st.caption("最大 5 MiB，PDF 最多 5 页。识别成功后自动保存。")
    replacing = bool(state.resume and state.resume["resume_id"])
    consent = st.checkbox("我确认用上传内容替换当前个人信息，不保留历史简历", key="replace_consent") if replacing else True
    text_only = st.checkbox("仅保存识别原文，稍后手动填写", key="save_text_only")
    if st.button("识别简历", disabled=not uploaded or not consent, type="primary", width="stretch"):
        previous = state.resume
        data = uploaded.getvalue()
        if len(data) > 5 * 1024 * 1024:
            st.error("文件最多 5 MiB，请精简后重试。")
        else:
            try:
                with st.spinner("正在识别并整理个人信息…"):
                    params = {"recognition_mode": "local", "save_text_only": text_only}
                    if previous and previous["resume_id"]:
                        params["expected_revision"] = previous["revision"]
                    saved = request(BASE, "POST", "/api/resumes", params=params, files={"file": (uploaded.name, data, uploaded.type)})
                invalidate_resume()
                state.resume = saved
                state.saved_at = saved.get("updated_at")
                state.pending_structure = True
                state.flash_message = "识别结果已保存。"
                st.rerun()
            except APIError as exc:
                show_error(exc)

if state.resume:
    if state.resume["parse_status"] == "text_ready" and state.pending_structure and not text_only:
        state.pending_structure = False
        try:
            with st.spinner("正在整理个人信息…"):
                state.resume = request(BASE, "POST", f"/api/resumes/{state.resume['resume_id']}/structure", json={"expected_revision": state.resume["revision"]})
            state.flash_message = "识别结果已自动保存。"
            st.rerun()
        except APIError as exc:
            show_error(exc)
    if state.resume["pages"]:
        with st.expander("原文件与识别原文"):
            st.text_area("识别原文", value="\n\n".join(page["text"] for page in state.resume["pages"]), disabled=True, height=200,
                         key=f"source_text_{state.resume['resume_id']}_{state.resume['revision']}")
            if st.button("加载原文件下载", key="load_original"):
                try:
                    data = request(BASE, "GET", f"/api/resumes/{state.resume['resume_id']}/original")
                    st.download_button("下载上传原文件", data=data, file_name=state.resume["filename"], on_click="ignore")
                except APIError as exc:
                    show_error(exc)
    render_editor(BASE, state.resume, show_error)
else:
    with st.container(key="card_manual", border=True, horizontal=True, vertical_alignment="center"):
        with st.container(width="stretch", gap="xxsmall"):
            st.subheader("从空白表单开始", anchor=False)
            st.caption("还没有简历？直接填写教育、项目和实习经历。")
        manual = st.button("手动填写个人信息", icon=":material/edit_note:", key="manual_profile")
    if manual:
        state.resume = {"resume_id": "", "filename": "手动填写", "revision": 0, "parse_status": "edited", "pages": [], "warnings": [],
                        "parsed_data": {"personal_info": {}, "education": [], "experiences": [], "projects": [], "skills": []}}
        st.rerun()

with st.expander("制作简历", icon=":material/description:", expanded=False):
    render_generation(BASE, state.resume, state.editor_dirty, show_error)
