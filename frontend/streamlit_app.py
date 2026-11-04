"""Personal profile management and the Agent assistant."""

import hashlib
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

st.set_page_config(page_title="JobPilot · 求职助手", page_icon="🧭", layout="wide")
local_config = dotenv_values(Path(__file__).resolve().parents[1] / ".env")
BASE = os.environ.get("JOBPILOT_API_BASE_URL", local_config.get("JOBPILOT_API_BASE_URL") or "http://127.0.0.1:8000")
state = st.session_state
for key, value in {"resume": None, "file_signature": None, "epoch": 0, "editor_dirty": False,
                   "pending_structure": False, "active_page": "workspace", "upload_had_file": False}.items():
    if key not in state:
        state[key] = value


def show_error(exc):
    st.error(str(exc))
    if exc.request_id:
        st.caption("请求编号：" + exc.request_id)
    if exc.code in {"RESUME_NOT_FOUND", "RESUME_VERSION_CONFLICT"}:
        st.warning("临时数据过期或版本已更新，请重新上传或加载已保存版本。")


def discard(response):
    if not response:
        return True
    try:
        request(BASE, "DELETE", f"/api/resumes/{response['resume_id']}")
        return True
    except APIError as exc:
        if exc.code == "RESUME_NOT_FOUND":
            return True
        st.warning("旧临时数据未删除，可恢复后端连接后重试清空。")
        return False


def invalidate_resume():
    state.resume = None
    state.editor_dirty, state.pending_structure = False, False
    for key in ("editor_signature", "editor_draft", "generated_resume"):
        state.pop(key, None)


with st.sidebar:
    st.title("🧭 JobPilot")
    st.caption("把经历说清楚，把下一步想明白")
    if st.button("个人信息", key="nav_workspace", type="primary" if state.active_page == "workspace" else "secondary", width="stretch"):
        state.active_page = "workspace"
        st.rerun()
    if st.button("Agent 助手", key="nav_agent", type="primary" if state.active_page == "agent" else "secondary", width="stretch"):
        state.active_page = "agent"
        st.rerun()
    st.divider()
    for label in ["岗位调研", "模拟面试", "知识库", "历史记录"]:
        st.button(label + " · 待实现", key="future_" + label, disabled=True, width="stretch")
    st.divider()
    st.caption("本地演示 · 临时保存，重启后失效")
    if st.button("清空本次内容", width="stretch"):
        chat_cleared = True
        if state.get("agent_session_id"):
            try:
                request(BASE, "DELETE", f"/api/agent/sessions/{state.agent_session_id}")
            except APIError as exc:
                show_error(exc)
                chat_cleared = False
        if chat_cleared and discard(state.resume):
            epoch = state.epoch + 1
            state.clear()
            state.epoch = epoch
            st.rerun()

if state.active_page == "agent":
    state.upload_had_file = False
    for key in list(state):
        if key.startswith("editor_"):
            state[key] = state[key]
    render_agent_chat(BASE)
    st.stop()

st.title("个人信息")
st.caption("上传简历后，识别结果会自动保存。后续修改请点击保存，助手将使用最新已保存的信息。")
if state.get("flash_message"):
    st.success(state.pop("flash_message"))

with st.container(border=True):
    st.subheader("上传与识别")
    uploaded = st.file_uploader("上传 PDF、PNG 或 JPG/JPEG 简历", type=["pdf", "png", "jpg", "jpeg"], key=f"upload_{state.epoch}")
    st.caption("支持 PDF 和图片，默认最多 5 MiB、PDF 最多 5 页。")
    data = uploaded.getvalue() if uploaded else None
    signature = hashlib.sha256(uploaded.name.encode() + data + b"local").hexdigest() if uploaded else None
    if signature != state.file_signature and (uploaded is not None or state.upload_had_file):
        discard(state.resume)
        invalidate_resume()
        state.file_signature = signature
    state.upload_had_file = uploaded is not None
    if st.button("识别简历", disabled=not uploaded, type="primary", width="stretch"):
        previous = state.resume
        invalidate_resume()
        if len(data) > 5 * 1024 * 1024:
            st.error("文件最多 5 MiB，请精简后重试。")
            state.resume = previous
        else:
            try:
                with st.spinner("正在识别简历文字…"):
                    state.resume = request(BASE, "POST", "/api/resumes", params={"recognition_mode": "local"}, files={"file": (uploaded.name, data, uploaded.type)})
                discard(previous)
                state.pending_structure = True
                st.rerun()
            except APIError as exc:
                state.resume = previous
                show_error(exc)

if state.resume:
    if state.resume["parse_status"] == "text_ready" and state.pending_structure:
        state.pending_structure = False
        try:
            with st.spinner("正在整理个人信息、教育背景、实习经历、项目经历和个人技能…"):
                # structure persists the first structured version before returning it.
                state.resume = request(BASE, "POST", f"/api/resumes/{state.resume['resume_id']}/structure", json={"expected_revision": state.resume["revision"]})
            state.flash_message = "识别结果已自动保存，可到 Agent 助手中读取或获取建议。"
            st.rerun()
        except APIError as exc:
            show_error(exc)
    render_editor(BASE, state.resume, show_error)
# else:
#     st.info("上传并识别后，五类个人信息会自动保存并填入编辑表单。")

st.divider()
with st.expander("制作简历", expanded=False):
    render_generation(BASE, state.resume, state.editor_dirty, show_error)
