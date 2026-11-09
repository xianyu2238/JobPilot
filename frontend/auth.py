"""Login gate and account settings for the Streamlit server session."""

import time

import streamlit as st

from frontend import api_client as api


def logout_state(message):
    st.session_state.clear()
    st.session_state.auth_flash = message
    st.rerun()


def login_page(base):
    _, center, _ = st.columns([1, 2, 1])
    with center:
        st.title("🧭 JobPilot")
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
                    st.rerun()
                except api.APIError as exc:
                    st.error(str(exc))
        with register:
            with st.form("register_form"):
                name = st.text_input("昵称", key="register_name", max_chars=100)
                email = st.text_input("邮箱", key="register_email", max_chars=254)
                password = st.text_input("密码（8–128个字符）", type="password", key="register_password", max_chars=128)
                confirmation = st.text_input("确认密码", type="password", key="register_confirm", max_chars=128)
                submitted = st.form_submit_button("注册", width="stretch")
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


def require_login(base):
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
    st.title("账户设置")
    st.caption("登录账户与简历中的姓名、联系方式分别保存。")
    st.text("登录邮箱：" + st.session_state.auth_user["email"])
    with st.form("profile_form"):
        name = st.text_input("昵称", value=st.session_state.auth_user["display_name"], max_chars=100)
        submitted = st.form_submit_button("保存昵称")
    if submitted:
        try:
            st.session_state.auth_user = api.request(base, "PATCH", "/api/auth/me", json={"display_name": name})
            st.success("昵称已更新。")
        except api.APIError as exc:
            st.error(str(exc))
    st.divider()
    with st.form("password_form"):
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
