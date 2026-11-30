"""Full Streamlit login, real API client authentication and durable backend flows."""

from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import select
from streamlit.testing.v1 import AppTest

from app.models.persistence import User
from test_persistence import persistent_app, account


@pytest.fixture
def page_backend(monkeypatch, persistent_app):
    import frontend.api_client as api
    with TestClient(persistent_app) as backend:
        def relay(request):
            response = backend.request(request.method, request.url.path + ("?" + request.url.query.decode() if request.url.query else ""),
                headers=dict(request.headers), content=request.read())
            return httpx.Response(response.status_code, headers=response.headers, content=response.content)
        def client(**kwargs):
            return httpx.Client(transport=httpx.MockTransport(relay), **kwargs)
        monkeypatch.setattr(api, "httpx", SimpleNamespace(Client=client, Timeout=httpx.Timeout, RequestError=httpx.RequestError))
        yield backend


def new_page():
    return AppTest.from_file(Path(__file__).resolve().parents[1] / "frontend" / "streamlit_app.py", default_timeout=15).run()


def login(page, email="person1@example.com", password="test password 123"):
    page.text_input(key="login_email").input(email)
    page.text_input(key="login_password").input(password)
    next(button for button in page.button if button.label == "登录").click().run()
    assert not page.exception


def test_login_registration_manual_profile_and_logout(page_backend, persistent_app):
    page = new_page()
    assert not page.exception
    assert not page.file_uploader
    page.text_input(key="register_name").input("UI Candidate")
    page.text_input(key="register_email").input("ui@example.com")
    page.text_input(key="register_password").input("test password 123")
    page.text_input(key="register_confirm").input("test password 123")
    next(button for button in page.button if button.label == "注册").click().run()
    assert not page.exception
    assert page.success
    login(page, "ui@example.com")
    assert any(item.value == "个人信息" for item in page.title)
    assert len(page.file_uploader) == 1
    assert "login_password" not in page.session_state
    page.button(key="manual_profile").click().run()
    next(item for item in page.text_input if item.label == "姓名").input("Saved UI Candidate").run()
    next(item for item in page.button if item.label == "保存修改").click().run()
    assert not page.exception
    resume_id = page.session_state["resume"]["resume_id"]
    assert resume_id.startswith("resume_")
    page.button(key="logout").click().run()
    assert not page.file_uploader and not page.exception
    assert "resume" not in page.session_state and "auth_token" not in page.session_state
    login(page, "ui@example.com")
    assert page.session_state["resume"]["resume_id"] == resume_id
    assert page.session_state["resume"]["parsed_data"]["personal_info"]["name"] == "Saved UI Candidate"


def test_history_continue_and_new_chat_keeps_saved_messages(page_backend, persistent_app):
    from test_agent import provider
    account(page_backend)
    page_backend.headers.pop("Authorization")
    provider(persistent_app, lambda body: {"content": "你好，这是合成测试回答。"})
    page = new_page()
    login(page)
    page.button(key="nav_agent").click().run()
    page.chat_input[0].set_value("你好").run()
    assert not page.exception
    key = page.session_state["agent_session_id"]
    page.button(key="agent_new_chat").click().run()
    assert not page.chat_message
    page.button(key="nav_history").click().run()
    assert not page.exception
    assert page.selectbox[0].value == key
    next(button for button in page.button if button.label == "继续这段对话").click().run()
    assert not page.exception
    assert len(page.chat_message) == 2
    assert page.session_state["agent_session_id"] == key
    page.chat_input[0].set_value("继续聊聊").run()
    assert len(page.chat_message) == 4
    page.button(key="nav_history").click().run()
    page.checkbox(key="delete_confirm_" + key).check().run()
    next(button for button in page.button if button.label == "删除对话").click().run()
    assert not page.exception
    assert any("暂无记录" in item.value for item in page.info)


def test_account_password_change_and_expired_login_clears_user_state(page_backend, persistent_app):
    account(page_backend)
    page_backend.headers.pop("Authorization")
    page = new_page()
    login(page)
    page.button(key="nav_account").click().run()
    next(item for item in page.text_input if item.label == "昵称").input("New Nick")
    next(item for item in page.button if item.label == "保存昵称").click().run()
    assert not page.exception
    assert page.session_state["auth_user"]["display_name"] == "New Nick"
    next(item for item in page.text_input if item.label == "原密码").input("test password 123")
    next(item for item in page.text_input if item.label.startswith("新密码")).input("a new password 456")
    next(item for item in page.text_input if item.label == "确认新密码").input("a new password 456")
    next(item for item in page.button if item.label == "修改密码并重新登录").click().run()
    assert not page.exception
    assert "auth_token" not in page.session_state
    login(page, password="a new password 456")
    assert page.session_state["auth_user"]["display_name"] == "New Nick"
    # Revoke on the backend while the page still has a token.
    token = page.session_state["auth_token"]
    page_backend.post("/api/auth/logout", headers={"Authorization": "Bearer " + token})
    page.button(key="nav_history").click().run()
    assert not page.exception
    assert "auth_user" not in page.session_state
    assert not page.file_uploader


def test_browser_session_cookie_is_scoped_and_requires_a_valid_bearer(page_backend, persistent_app):
    from http.cookies import SimpleCookie

    from app.schemas.auth import SESSION_COOKIE

    route = "https://127.0.0.1:8000/api/auth/browser-session"
    origin = "https://127.0.0.1:8501"
    persistent_app.state.settings.browser_origins = origin
    headers = {"Origin": origin}

    preflight = page_backend.options(route, headers={
        **headers, "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "authorization",
    })
    assert preflight.status_code == 204
    assert preflight.headers["access-control-allow-origin"] == origin
    assert preflight.headers["access-control-allow-credentials"] == "true"
    assert page_backend.post(route, headers=headers).status_code == 401

    signed_in = account(page_backend)
    denied = page_backend.post(route, headers={"Origin": "https://127.0.0.1:9999"})
    assert denied.status_code == 403
    assert "set-cookie" not in denied.headers and "access-control-allow-origin" not in denied.headers

    saved = page_backend.post(route, headers=headers)
    assert saved.status_code == 204
    cookie = SimpleCookie(saved.headers["set-cookie"])[SESSION_COOKIE]
    assert cookie.value == signed_in["access_token"]
    assert cookie["httponly"] and cookie["secure"]
    assert cookie["samesite"] == "lax" and cookie["path"] == "/_stcore/stream"
    assert 0 < int(cookie["max-age"]) <= persistent_app.state.settings.auth_session_hours * 3600
    browser_only = {"Cookie": f"{SESSION_COOKIE}={cookie.value}", "Authorization": ""}
    assert page_backend.get("/api/auth/me", headers=browser_only).status_code == 401

    cleared = page_backend.delete(route, headers=headers)
    assert cleared.status_code == 204
    assert SimpleCookie(cleared.headers["set-cookie"])[SESSION_COOKIE]["max-age"] == "0"
    assert page_backend.post("/api/auth/logout").status_code == 204
    assert page_backend.post(route, headers=headers).status_code == 401


def test_new_streamlit_session_recovers_from_cookie_and_rejects_revoked_token(page_backend, monkeypatch):
    import streamlit as st

    from app.schemas.auth import SESSION_COOKIE

    signed_in = account(page_backend)
    token = signed_in["access_token"]
    page_backend.headers.pop("Authorization")
    monkeypatch.setattr(type(st.context), "cookies", property(lambda _: {SESSION_COOKIE: token}))

    refreshed = new_page()
    assert not refreshed.exception
    assert refreshed.session_state["auth_user"]["id"] == signed_in["user"]["id"]
    assert refreshed.session_state["auth_token"] == token
    assert any(item.value == "个人信息" for item in refreshed.title)

    assert page_backend.post("/api/auth/logout", headers={"Authorization": "Bearer " + token}).status_code == 204
    after_logout = new_page()
    assert not after_logout.exception
    assert "auth_token" not in after_logout.session_state
    assert after_logout.text_input(key="login_email").value == ""
    assert any("已失效" in item.value for item in after_logout.info)
