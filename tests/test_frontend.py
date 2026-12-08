"""Streamlit interaction checks without a browser or model service."""

from pathlib import Path

from streamlit.testing.v1 import AppTest


def authenticated_page():
    """Existing editor/chat regressions start inside a synthetic logged-in session."""
    import time
    page = AppTest.from_file(Path(__file__).resolve().parents[1] / "frontend" / "streamlit_app.py", default_timeout=10)
    page.session_state["auth_user"] = {"id": "synthetic-user", "email": "test@example.com", "display_name": "Test"}
    page.session_state["auth_token"] = "synthetic-token"
    page.session_state["auth_checked_at"] = time.monotonic()
    page.session_state["profile_loaded"] = True
    return page.run()


def test_agent_chat_navigation_messages_and_reset(monkeypatch):
    import frontend.api_client as api

    calls = []
    def agent_request(base, method, path, **kwargs):
        calls.append((method, path, kwargs))
        if method == "DELETE":
            return None
        return {"session_id": "chat_test", "answer": "可以先看岗位的必须条件。", "tool_steps": []}

    monkeypatch.setattr(api, "request", agent_request)
    import frontend.agent_chat as chat
    monkeypatch.setattr(chat, "request", agent_request)
    page = authenticated_page()
    page.button(key="nav_agent").click().run()
    assert not page.exception
    assert any(title.value == "Agent 助手" for title in page.title)
    page.chat_input[0].set_value("帮我分析岗位要求").run()
    assert not page.exception
    assert len(page.chat_message) == 2
    assert calls[0][2]["json"] == {
        "message": "帮我分析岗位要求", "jd_text": "", "knowledge_topic": None,
    }
    page.button(key="nav_workspace").click().run()
    assert any(title.value == "个人信息" for title in page.title)
    page.button(key="nav_agent").click().run()
    assert len(page.chat_message) == 2
    page.button(key="agent_new_chat").click().run()
    assert not page.exception
    assert not page.chat_message
    assert "agent_pending_request" not in page.session_state
    assert not any(method == "DELETE" for method, _, _ in calls)


def test_agent_navigation_preserves_resume_and_unsaved_editor(monkeypatch, client):
    import frontend.api_client as api
    from conftest import pdf_bytes

    def through_backend(base, method, path, **kwargs):
        response = client.request(method, path, **kwargs)
        if response.is_error:
            body = response.json()
            raise api.APIError(body["message"], body["code"], body["request_id"])
        return None if response.status_code == 204 else response.json()

    monkeypatch.setattr(api, "request", through_backend)
    page = authenticated_page()
    page.file_uploader[0].upload("resume.pdf", pdf_bytes(), "application/pdf").run()
    next(button for button in page.button if button.label == "识别简历").click().run()
    resume_id = page.session_state["resume"]["resume_id"]
    page.text_input[0].input("Unsaved candidate").run()
    page.button(key="nav_agent").click().run()
    page.button(key="nav_workspace").click().run()
    assert not page.exception
    assert page.session_state["resume"]["resume_id"] == resume_id
    assert page.text_input[0].value == "Unsaved candidate"
    assert page.session_state["editor_dirty"]
    assert client.get(f"/api/resumes/{resume_id}").status_code == 200


def test_agent_chat_reads_confirmed_resume_through_backend(monkeypatch, client, application):
    import frontend.agent_chat as chat
    from test_agent import add_resume, provider, tool_call

    context = add_resume(application, confirmed=False)
    def complete(body):
        return {"content": "项目使用 Python 和 FastAPI。"} if body["messages"][-1]["role"] == "tool" else tool_call()
    provider(application, complete)

    def through_backend(base, method, path, **kwargs):
        response = client.request(method, path, **kwargs)
        if response.is_error:
            body = response.json()
            raise chat.APIError(body["message"], body["code"], body["request_id"])
        return response.json()

    monkeypatch.setattr(chat, "request", through_backend)
    page = authenticated_page()
    page.session_state["resume"] = application.state.store.get(context["resume_id"], "resume").response.model_dump()
    page.button(key="nav_agent").click().run()
    page.chat_input[0].set_value("总结我的项目").run()
    assert not page.exception
    assert len(page.chat_message) == 2
    assert any("FastAPI" in item.value for item in page.markdown)
    assert any(item.label == "工具执行记录" for item in page.expander)
    assert page.session_state["agent_session_id"].startswith("chat_")


def test_agent_chat_failure_can_retry_without_duplicate_user_message(monkeypatch):
    import frontend.agent_chat as chat

    calls = []
    def respond(base, method, path, **kwargs):
        calls.append(kwargs["json"])
        if len(calls) == 1:
            raise chat.APIError("模型暂不可用", "LLM_UPSTREAM_ERROR", "request-test")
        return {"session_id": "chat_retry", "answer": "你好", "tool_steps": []}

    monkeypatch.setattr(chat, "request", respond)
    page = authenticated_page()
    page.button(key="nav_agent").click().run()
    page.chat_input[0].set_value("你好").run()
    assert not page.exception
    assert len(page.chat_message) == 1
    assert any("模型暂不可用" in item.value for item in page.error)
    page.run()
    assert len(calls) == 1  # rerenders never automatically repeat requests
    page.button(key="agent_retry").click().run()
    assert not page.exception
    assert len(page.chat_message) == 2
    assert not page.error
    assert len(calls) == 2


def test_agent_job_cards_render_source_data_and_persist_without_refetch(monkeypatch):
    import frontend.agent_chat as chat
    from test_boss_jobs import sample_jobs

    calls = []
    cards = [job.model_dump(mode="json") for job in sample_jobs(3)]
    def respond(base, method, path, **kwargs):
        calls.append(path)
        return {"session_id": "chat_jobs", "answer": "请查看三个岗位样本。", "tool_steps": [], "job_cards": cards}
    monkeypatch.setattr(chat, "request", respond)
    page = authenticated_page()
    page.button(key="nav_agent").click().run()
    page.chat_input[0].set_value("上海 Python 后端全职薪资").run()
    assert not page.exception
    assert len(page.metric) == 3
    assert all(metric.value == "15-25K·14薪" for metric in page.metric)
    links = page.get("link_button")
    assert len(links) == 3
    assert all(link.proto.url.startswith("https://www.zhipin.com/job_detail/") for link in links)
    page.button(key="nav_workspace").click().run()
    page.button(key="nav_agent").click().run()
    assert not page.exception and len(page.metric) == 3
    assert len(calls) == 1


def test_agent_connection_continues_original_query_without_duplicate_message(monkeypatch):
    import frontend.agent_chat as chat
    import frontend.boss_connection as boss

    query = {"keyword": "后端", "city": "上海", "job_type": "fulltime"}
    status = {"state": "disconnected", "connected": False, "operation_id": None, "code": None, "message": None}
    resumed = []

    def respond(*args, **kwargs):
        return {"session_id": "chat_blocked", "answer": "请先完成安全验证。", "job_cards": [],
                "tool_steps": [{"tool": "search_boss_jobs", "status": "error", "summary": "需要验证", "duration_ms": 10,
                                "code": "BOSS_LOGIN_REQUIRED", "boss_query": query}]}

    def connection_request(_base, method, path, **kwargs):
        if method == "GET":
            assert path == boss.PATH
        elif path == boss.PATH:
            assert kwargs["json"] == query
            status.update(state="waiting", operation_id="test-operation")
        elif path.endswith("/confirm"):
            status.update(state="connected", connected=True)
        else:
            assert path == "/api/agent/sessions/chat_blocked/boss/resume"
            resumed.append(kwargs["json"])
            return {"answer": "已继续岗位查询。", "tool_steps": [], "job_cards": []}
        return dict(status)

    monkeypatch.setattr(chat, "request", respond)
    monkeypatch.setattr(boss, "request", connection_request)
    page = authenticated_page()
    page.button(key="nav_agent").click().run()
    page.chat_input[0].set_value("上海后端全职").run()
    assert not page.exception
    assert not page.metric
    page.button(key="boss_connect").click().run()
    assert page.button(key="boss_cancel")
    assert page.chat_input[0].proto.disabled
    page.button(key="boss_confirm").click().run()
    assert not page.exception
    assert resumed == [query]
    assert [message["role"] for message in page.session_state.agent_messages] == ["user", "assistant", "assistant"]
    assert not page.chat_input[0].proto.disabled
    assert not any("请先完成安全验证" in item.value for item in page.markdown)
    assert not any("需要验证" in item.value for item in page.text)
    assert any("原查询已继续" in item.value for item in page.caption)


def test_profile_autosave_then_both_advice_tools_render_in_chat(monkeypatch, client, application):
    import frontend.api_client as api
    import frontend.agent_chat as chat
    from conftest import JD, pdf_bytes
    from test_advice_tools import advice_model, advice_agent

    analysis_calls = advice_model(application)
    advice_agent(application, ["suggest_resume_changes", "create_learning_plan"], {"jd_text": JD})
    requests = []
    def through_backend(base, method, path, **kwargs):
        requests.append(path)
        response = client.request(method, path, **kwargs)
        if response.is_error:
            body = response.json()
            raise api.APIError(body["message"], body["code"], body["request_id"])
        return None if response.status_code == 204 else response.json()

    monkeypatch.setattr(api, "request", through_backend)
    monkeypatch.setattr(chat, "request", through_backend)
    page = authenticated_page()
    page.file_uploader[0].upload("resume.pdf", pdf_bytes(), "application/pdf").run()
    next(button for button in page.button if button.label == "识别简历").click().run()
    assert not page.exception
    assert not any(item.key == "consent" for item in page.checkbox)
    assert not any(path.endswith("/confirm") for path in requests)
    page.button(key="nav_agent").click().run()
    page.chat_input[0].set_value("针对以下JD给我简历修改建议和学习计划：" + JD).run()
    assert not page.exception
    assert len(analysis_calls) == 1
    assert {heading.value for heading in page.subheader} >= {"简历修改建议", "学习计划"}
    assert len(page.session_state["agent_messages"][-1]["advice_results"]) == 2
    page.button(key="nav_workspace").click().run()
    assert not page.exception
    assert not any(heading.value in {"目标岗位", "简历修改建议", "学习计划"} for heading in page.subheader)
    page.button(key="nav_agent").click().run()
    assert not page.exception
    assert len(analysis_calls) == 1


def test_generate_html_link_uses_saved_form_and_invalidates(monkeypatch, client, application):
    import json
    import html
    import httpx
    import frontend.api_client as api
    from conftest import pdf_bytes

    application.state.settings.resume_generation_api_key = "fake-generation-key"
    calls = []
    def completion(request):
        body = json.loads(request.content)
        payload = json.loads(body["messages"][1]["content"])
        calls.append(payload)
        name = html.escape(payload["resume"]["personal_info"]["name"])
        content = '<!doctype html><html><head><style>body{color:#123}</style></head><body><h1>'+name+'</h1><p>项目经历：Python FastAPI</p></body></html>'
        return httpx.Response(200,json={"choices":[{"message":{"content":content}}]})
    application.state.resume_generator.transport = httpx.MockTransport(completion)
    def through_backend(base, method, path, **kwargs):
        response=client.request(method,path,**kwargs)
        if response.is_error:
            body=response.json()
            raise api.APIError(body["message"],body["code"],body["request_id"])
        return None if response.status_code==204 else (response.json() if response.headers.get("content-type", "").startswith("application/json") else response.content)
    monkeypatch.setattr(api,"request",through_backend)
    # The generation module imports request directly; use the same backend adapter.
    import frontend.resume_generation as generation
    monkeypatch.setattr(generation,"request",through_backend)
    page=authenticated_page()
    assert next(b for b in page.button if b.label=="使用 DeepSeek 制作简历").disabled
    page.file_uploader[0].upload("resume.pdf",pdf_bytes(),"application/pdf").run()
    next(b for b in page.button if b.label=="识别简历").click().run()
    page.text_input[0].input("HTML Edited Candidate").run()
    assert next(b for b in page.button if b.label=="使用 DeepSeek 制作简历").disabled
    next(b for b in page.button if b.label=="保存修改").click().run()
    next(b for b in page.button if b.label=="使用 DeepSeek 制作简历").click().run()
    assert not page.exception
    assert calls[0]["resume"]["personal_info"]["name"]=="HTML Edited Candidate"
    result=page.session_state["generated_resume"]
    assert any(button.label == "下载简历 HTML" for button in page.get("download_button"))
    assert client.get(result["preview_path"]).status_code==200
    page.text_input[0].input("Another edit").run()
    assert "generated_resume" not in page.session_state
    assert not page.get("link_button")


def test_initial_page_has_no_extraction_button_and_upload_failure(monkeypatch):
    from frontend.api_client import APIError
    from conftest import pdf_bytes
    import frontend.api_client as api

    calls = []
    def unavailable(base, method, path, **kwargs):
        calls.append(path)
        raise APIError("后端未启动", "LLM_NOT_CONFIGURED", "test-request")
    monkeypatch.setattr(api, "request", unavailable)
    page = authenticated_page()
    assert not page.exception
    assert {button.label for button in page.sidebar.button} >= {"个人信息", "Agent 助手", "历史记录", "账户设置", "退出登录"}
    assert not any(widget.key == "consent" for widget in page.checkbox)
    assert any(title.value == "个人信息" for title in page.title)
    assert not any(item.key == "consent" for item in page.checkbox)
    assert not any(button.label in {"开始分析", "放弃未保存修改"} for button in page.button)
    assert not any(area.label == "粘贴招聘 JD" for area in page.text_area)
    assert not calls
    assert not any(button.label == "提取岗位要求" for button in page.button)
    page.file_uploader[0].upload("resume.pdf", pdf_bytes(), "application/pdf").run()
    next(button for button in page.button if button.label == "识别简历").click().run()
    assert not page.exception
    assert any("后端未启动" in item.value for item in page.error)
    assert calls == ["/api/resumes"]


def test_recognition_autosaves_profile_and_replacement_invalidates(monkeypatch, client):
    import frontend.api_client as api
    from conftest import JD, pdf_bytes

    def through_backend(base, method, path, **kwargs):
        response = client.request(method, path, **kwargs)
        if response.is_error:
            body = response.json()
            raise api.APIError(body["message"], body["code"], body["request_id"])
        if response.status_code == 204:
            return None
        return response.content if response.headers.get("content-type", "").startswith("image/") else response.json()
    monkeypatch.setattr(api, "request", through_backend)
    page = authenticated_page()
    page.file_uploader[0].upload("resume.pdf", pdf_bytes(), "application/pdf").run()
    next(button for button in page.button if button.label == "识别简历").click().run()
    assert not page.exception
    assert page.session_state["resume"] is not None
    saved = page.session_state["resume"]
    assert saved["parse_status"] == "structured"
    assert client.get(f"/api/resumes/{saved['resume_id']}").json() == saved
    assert not any(item.key == "consent" for item in page.checkbox)
    assert client.post("/api/jobs/match", json={"resume_id": saved["resume_id"], "jd_text": JD}).status_code == 200
    page.file_uploader[0].clear().upload("updated.pdf", pdf_bytes(), "application/pdf").run()
    assert not page.exception
    assert page.session_state["resume"]["resume_id"] == saved["resume_id"]


def test_edit_save_immediately_uses_new_saved_version(monkeypatch, client):
    import frontend.api_client as api
    from conftest import JD, pdf_bytes

    def through_backend(base, method, path, **kwargs):
        response = client.request(method, path, **kwargs)
        if response.is_error:
            body = response.json()
            raise api.APIError(body["message"], body["code"], body["request_id"])
        if response.status_code == 204:
            return None
        return response.content if response.headers.get("content-type", "").startswith("image/") else response.json()
    monkeypatch.setattr(api, "request", through_backend)
    page = authenticated_page()
    page.file_uploader[0].upload("resume.pdf", pdf_bytes(), "application/pdf").run()
    next(button for button in page.button if button.label == "识别简历").click().run()
    assert not page.exception
    assert {heading.value for heading in page.subheader} >= {"个人信息", "教育背景", "实习经历", "项目经历", "个人技能"}
    assert not any(tab.label in {"原文件与文本对照", "全部提取文本"} for tab in page.tabs)
    assert not any(widget.label == "查看页码" for widget in page.selectbox)
    before = page.session_state["resume"]["revision"]
    page.text_input[0].input("Edited candidate").run()
    assert page.session_state["editor_dirty"]
    assert not any(item.key == "consent" for item in page.checkbox)
    assert not any(button.label == "放弃未保存修改" for button in page.button)
    old = client.get(f"/api/resumes/{page.session_state['resume']['resume_id']}").json()
    assert old["parsed_data"]["personal_info"]["name"] != "Edited candidate"
    next(button for button in page.button if button.label == "保存修改").click().run()
    assert not page.exception
    saved = page.session_state["resume"]
    assert saved["revision"] == before + 1
    assert saved["parsed_data"]["personal_info"]["name"] == "Edited candidate"
    assert not saved["confirmed"]
    assert not any(item.key == "consent" for item in page.checkbox)
    assert client.post("/api/jobs/match", json={"resume_id": saved["resume_id"], "jd_text": JD, "resume_revision": saved["revision"]}).status_code == 200


def test_multiline_entries_survive_add_delete_and_save(monkeypatch, client):
    import frontend.api_client as api
    from conftest import JD, pdf_bytes

    def through_backend(base, method, path, **kwargs):
        response = client.request(method, path, **kwargs)
        if response.is_error:
            body = response.json()
            raise api.APIError(body["message"], body["code"], body["request_id"])
        if response.status_code == 204:
            return None
        return response.content if response.headers.get("content-type", "").startswith("image/") else response.json()
    monkeypatch.setattr(api, "request", through_backend)
    page = authenticated_page()
    page.file_uploader[0].upload("resume.pdf", pdf_bytes(), "application/pdf").run()
    next(button for button in page.button if button.label == "识别简历").click().run()
    assert not page.exception
    first = page.session_state["editor_draft"]["projects"][0]["_uid"]
    first_field = next(widget for widget in page.text_area if widget.key.startswith("editor_projects_description_") and widget.key.endswith(first))
    first_field.input("First line\nSecond line").run()
    page.button(key="add_projects").click().run()
    assert not page.exception
    assert next(widget for widget in page.text_area if widget.key.endswith(first)).value == "First line\nSecond line"
    second = page.session_state["editor_draft"]["projects"][1]["_uid"]
    next(widget for widget in page.text_input if widget.key.startswith("editor_projects_title_") and widget.key.endswith(second)).input("New project").run()
    next(widget for widget in page.text_area if widget.key.endswith(second)).input("Architecture\nImplementation\nResults").run()
    page.button(key=f"delete_projects_{first}").click().run()
    assert not page.exception
    assert next(widget for widget in page.text_area if widget.key.endswith(second)).value == "Architecture\nImplementation\nResults"
    next(button for button in page.button if button.label == "保存修改").click().run()
    assert not page.exception
    saved = page.session_state["resume"]["parsed_data"]["projects"]
    assert len(saved) == 1 and saved[0]["title"] == "New project"
    assert saved[0]["description"] == "Architecture\nImplementation\nResults"
