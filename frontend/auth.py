"""Login gate and account settings for the Streamlit server session."""

import re
import time
from uuid import uuid4

import streamlit as st

from app.schemas.auth import SESSION_COOKIE
from frontend import api_client as api
from frontend.browser_session import browser_cookie


def logout_state(message):
    api.clear_auth_session(message)
    st.rerun()


def login_page(base):
    with st.container(key="login_panel"):
        st.title("JobPilot", anchor=False)
        st.caption("保存你的经历，规划求职下一步。")
        if st.session_state.get("auth_flash"):
            st.info(st.session_state.pop("auth_flash"))
        login, register = st.tabs(["登录", "注册"])
        with login:
            with st.form("login_form"):
                email = st.text_input("邮箱", key="login_email", max_chars=254)
                password = st.text_input("密码", type="password", key="login_password", max_chars=128)
                submitted = st.form_submit_button("登录", type="primary", width="stretch")
            if submitted:
                try:
                    with st.spinner("正在登录…"):
                        result = api.request(base, "POST", "/api/auth/login", json={"email": email, "password": password})
                    st.session_state.clear()
                    st.session_state.auth_user = result["user"]
                    st.session_state.auth_token = result["access_token"]
                    st.session_state.auth_checked_at = time.monotonic()
                    st.session_state.auth_cookie_checked = True
                    st.session_state.auth_browser_action = ("POST", uuid4().hex)
                    st.rerun()
                except api.APIError as exc:
                    st.error(str(exc))
        with register:
            with st.form("register_form"):
                name = st.text_input("昵称", key="register_name", max_chars=100)
                email = st.text_input("邮箱", key="register_email", max_chars=254)
                password = st.text_input("密码（8–128个字符）", type="password", key="register_password", max_chars=128)
                confirmation = st.text_input("确认密码", type="password", key="register_confirm", max_chars=128)
                submitted = st.form_submit_button("注册", type="primary", width="stretch")
            if submitted:
                if password != confirmation:
                    st.error("两次输入的密码不一致。")
                else:
                    try:
                        with st.spinner("正在创建账户…"):
                            api.request(base, "POST", "/api/auth/register", json={"email": email, "password": password, "display_name": name})
                        st.success("注册成功，请在登录页签登录。")
                    except api.APIError as exc:
                        st.error(str(exc))


def restore_browser_session(base):
    state = st.session_state
    if state.get("auth_token") or state.get("auth_cookie_checked"):
        return
    state.auth_cookie_checked = True
    token = st.context.cookies.get(SESSION_COOKIE)
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{64}", token):
        return
    try:
        user = api.request(
            base, "GET", "/api/auth/me", headers={"Authorization": "Bearer " + token},
            recover_session=True,
        )
    except api.APIError as exc:
        if exc.code in {"AUTH_REQUIRED", "AUTH_EXPIRED"}:
            api.clear_auth_session("登录已失效，请重新登录。")
        else:
            state.auth_cookie_checked = False
            st.error(str(exc))
            if st.button("重试恢复登录"):
                st.rerun()
            st.stop()
    else:
        state.auth_user = user
        state.auth_token = token
        state.auth_checked_at = time.monotonic()


def sync_browser_session(base):
    state = st.session_state
    action = state.get("auth_browser_action")
    if not action:
        return
    method, action_id = action
    data = {"id": action_id, "method": method, "url": base.rstrip("/") + "/api/auth/browser-session"}
    if method == "POST":
        data["token"] = state.auth_token
    result = browser_cookie(data=data, key="auth_browser_bridge", on_complete_change=lambda: None)
    if result.complete and result.complete.get("id") == action_id:
        state.pop("auth_browser_action", None)
        if method == "POST" and not result.complete["ok"]:
            st.warning("浏览器未能保存登录状态，刷新后可能需要重新登录。")
    elif method == "POST" and isinstance(st.context.headers.get("Sec-WebSocket-Key"), str):
        st.info("正在保存登录状态…")
        st.stop()


def require_login(base):
    restore_browser_session(base)
    sync_browser_session(base)
    state = st.session_state
    if not state.get("auth_user") or not state.get("auth_token"):
        login_page(base)
        st.stop()
    # Periodic validation handles an idle tab whose login was revoked elsewhere.
    if time.monotonic() - state.get("auth_checked_at", 0) > 60:
        try:
            state.auth_user = api.request(base, "GET", "/api/auth/me")
            state.auth_checked_at = time.monotonic()
        except api.APIError as exc:
            st.error(str(exc))
            st.stop()


def account_page(base):
    from frontend.boss_connection import render_boss_connection

    st.title("账户设置")
    st.caption("登录账户与简历中的姓名、联系方式分别保存。")
    with st.form("profile_form"):
        st.subheader("账户信息", anchor=False)
        st.caption("登录邮箱 · " + st.session_state.auth_user["email"])
        name = st.text_input("昵称", value=st.session_state.auth_user["display_name"], max_chars=100)
        submitted = st.form_submit_button("保存昵称", type="primary")
    if submitted:
        try:
            st.session_state.auth_user = api.request(base, "PATCH", "/api/auth/me", json={"display_name": name})
            st.success("昵称已更新。")
        except api.APIError as exc:
            st.error(str(exc))
    with st.form("password_form"):
        st.subheader("修改密码", anchor=False)
        old = st.text_input("原密码", type="password", max_chars=128)
        new = st.text_input("新密码（8–128个字符）", type="password", max_chars=128)
        confirmation = st.text_input("确认新密码", type="password", max_chars=128)
        submitted = st.form_submit_button("修改密码并重新登录")
    if submitted:
        if new != confirmation:
            st.error("两次输入的新密码不一致。")
        else:
            try:
                api.request(base, "POST", "/api/auth/password", json={"current_password": old, "new_password": new})
                logout_state("密码已修改，请使用新密码登录。")
            except api.APIError as exc:
                st.error(str(exc))

    render_memory_preferences(base)
    with st.container(key="card_boss", border=True):
        st.subheader("BOSS 直聘", anchor=False)
        render_boss_connection(base)


def render_memory_preferences(base):
    try:
        saved = api.request(base, "GET", "/api/memory/preferences")
    except api.APIError as exc:
        st.error(str(exc))
        return
    job_types = {"": "无偏好", "internship": "实习", "fulltime": "全职"}
    with st.form("memory_preferences"):
        st.subheader("跨会话求职偏好", anchor=False)
        city = st.text_input("城市", value=saved["city"], max_chars=30)
        role = st.text_input("岗位方向", value=saved["keyword"], max_chars=80)
        kind = st.selectbox("求职类型", list(job_types), index=list(job_types).index(saved["job_type"]),
                            format_func=job_types.get)
        skills = st.text_input("技术方向", value=saved["skills"], max_chars=160)
        submitted = st.form_submit_button("保存求职偏好")
    if submitted:
        try:
            api.request(base, "PUT", "/api/memory/preferences", json={
                "city": city, "job_type": kind, "keyword": role, "skills": skills,
            })
            st.success("已保存。清空字段并保存可删除对应偏好。")
        except api.APIError as exc:
            st.error(str(exc))
