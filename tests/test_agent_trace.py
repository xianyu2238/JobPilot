import asyncio
import json
import time

from fastapi.testclient import TestClient
import httpx
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode
from pydantic import SecretStr
import pytest

from app.core.agent_model import AgentModel
from app.core.llm import ModelClient
from app.core.telemetry import BOSS_SEARCH_SKIPPED, llm_content_json, observe, trace_request
from app.main import create_app
from app.schemas.agent import KnowledgeSource
from app.schemas.jobs import JobSearchResult
from app.services.boss_drission import parse_job_response
from app.services.boss_service import BossJobService
from test_agent import add_resume
from test_boss_jobs import sample_jobs
from test_interview import InterviewModel, save_resume
from test_persistence import account


PREFIX = "langfuse.observation.metadata."


def test_llm_content_hides_credentials_without_changing_message_structure(settings):
    messages = [{"role": "user", "content": "中文 Bearer sample-token fake-test-key sk-example1234"}]
    result = json.loads(llm_content_json(messages, settings))
    assert result == [{"role": "user", "content": "中文 [redacted] [redacted] [redacted]"}]


@pytest.mark.parametrize("enabled", [False, True])
def test_chat_root_records_request_and_response_only_when_enabled(request, monkeypatch, enabled):
    exporter = InMemorySpanExporter()
    provider = TracerProvider(shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr("app.main.trace_provider", lambda _: provider)
    app = request.getfixturevalue("persistent_app")
    app.state.settings.environment = "development"
    app.state.settings.langfuse_base_url = "http://localhost:3000"
    app.state.settings.langfuse_capture_llm_content = enabled

    class Model:
        async def chat(self, *_):
            return AIMessage(content="你好")

    app.state.agent_model = Model()
    with TestClient(app) as client:
        account(client)
        response = client.post("/api/agent/chat", json={"message": "你好"})
        assert response.status_code == 200, response.text
    span = next(item for item in exporter.get_finished_spans() if item.name == "agent.chat")
    if enabled:
        assert json.loads(span.attributes["langfuse.observation.input"])["message"] == "你好"
        assert json.loads(span.attributes["langfuse.observation.output"])["answer"] == response.json()["answer"]
    else:
        assert "langfuse.observation.input" not in span.attributes
        assert "langfuse.observation.output" not in span.attributes


@pytest.mark.parametrize("environment", ["development", "production"])
def test_chat_generation_records_final_payload_and_native_fields(settings, environment):
    settings = settings.model_copy(update={
        "environment": environment, "langfuse_base_url": "http://localhost:3000",
        "langfuse_capture_llm_content": True,
    })
    exporter = InMemorySpanExporter()
    provider = TracerProvider(shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    requests = []
    choice = {"finish_reason": "tool_calls", "message": {
        "role": "assistant", "content": None, "tool_calls": [
            {"id": "call-1", "type": "function", "function": {"name": "read_resume", "arguments": "{}"}},
        ],
    }}

    def complete(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={
            "choices": [choice], "usage": {"prompt_tokens": 32, "completion_tokens": False, "total_tokens": -1},
        })

    model = AgentModel(settings, transport=httpx.MockTransport(complete))
    messages = [SystemMessage(content="系统"), HumanMessage(content="测试")]
    tools = [{"type": "function", "function": {"name": "read_resume"}}]
    with trace_request(provider.get_tracer("test"), settings, "agent.chat", "test"):
        with observe("agent.model"):
            asyncio.run(model.chat(messages, tools, time.monotonic() + 5, require_tool=True))
    spans = exporter.get_finished_spans()
    generations = [span for span in spans if span.attributes.get("langfuse.observation.type") == "generation"]
    assert len(generations) == len(requests) == 1
    span = generations[0]
    assert span.parent.span_id == next(item.context.span_id for item in spans if item.name == "agent.model")
    assert span.end_time > span.start_time
    assert span.attributes["langfuse.observation.model.name"] == requests[0]["model"]
    assert json.loads(span.attributes["langfuse.observation.usage_details"]) == {"input": 32}
    assert json.loads(span.attributes["langfuse.observation.model.parameters"])["tool_choice"] == "required"
    assert PREFIX + "http_status" not in span.attributes
    if environment == "development":
        assert json.loads(span.attributes["langfuse.observation.input"]) == requests[0]["messages"]
        assert json.loads(span.attributes["langfuse.observation.output"]) == choice["message"]
    else:
        assert "langfuse.observation.input" not in span.attributes
        assert "langfuse.observation.output" not in span.attributes


@pytest.mark.parametrize("body,reason,details", [
    ("Private upstream body", "invalid_json", {}),
    ({"code": 0, "zpData": {}}, "invalid_job_list", {"field_path": "zpData.jobList"}),
    ({"code": 0, "zpData": {"jobList": [{"encryptJobId": "../invalid"}]}}, "no_valid_job_cards",
     {"field_path": "zpData.jobList", "job_items_checked": 1, "invalid_ids": 1, "missing_titles": 1}),
])
def test_boss_parse_failure_has_private_diagnostics(settings, monkeypatch, caplog, body, reason, details):
    exporter = InMemorySpanExporter()
    provider = TracerProvider(shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr("app.main.trace_provider", lambda _: provider)
    application = create_app(settings)
    application.state.boss_jobs = BossJobService(settings, collector=lambda *_: (parse_job_response(body), []))

    with TestClient(application) as client:
        response = client.post("/api/agent/chat", json={
            "message": "先查上海 Python 后端实习，再按第二个岗位给我简历修改建议",
        })

    assert response.status_code == 200, response.text
    step = response.json()["tool_steps"][0]
    assert step["code"] == "BOSS_RESPONSE_INVALID"
    assert step["summary"] == "暂时无法获取 BOSS 直聘的岗位结果，请稍后重试。"
    assert reason not in response.text
    assert "Private upstream body" not in response.text + caplog.text
    assert f"reason={reason}" in caplog.text
    assert f"trace_id={response.headers['X-Trace-ID']}" in caplog.text
    spans = exporter.get_finished_spans()
    event = next(span for span in spans if span.name == "error_trace"
                 and span.attributes.get(PREFIX + "stage") == "boss_response_parse")
    assert event.attributes[PREFIX + "error_code"] == "BOSS_RESPONSE_INVALID"
    assert event.attributes[PREFIX + "reason"] == reason
    for name, value in details.items():
        assert event.attributes[PREFIX + name] == value
    specialist = next(span for span in spans if span.context.span_id == event.parent.span_id)
    assert specialist.name == "agent.job_search_agent"
    assert any(span.name == "agent.plan.step" and span.context.span_id == specialist.parent.span_id for span in spans)
    assert all("Private upstream body" not in span.to_json() for span in spans)


def test_main_agent_routes_an_explicit_question_bank_request_to_interview_coach(settings, monkeypatch):
    exporter = InMemorySpanExporter()
    provider = TracerProvider(shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr("app.main.trace_provider", lambda _: provider)
    monkeypatch.setattr("app.agents.interview_coach_agent.search_knowledge", lambda *_, **__: (
        "matched", [KnowledgeSource(document_id="doc1", chunk_id="chunk1", filename="题库.pdf",
                                    section_path=["RAG"], page_start=1, page_end=1, excerpt="题库摘录")],
    ))
    application = create_app(settings)
    application.state.model = InterviewModel()

    with TestClient(application) as client:
        response = client.post("/api/agent/chat", json={"message": "从我的题库查一下 RAG"})

    assert response.status_code == 200, response.text
    assert response.json()["knowledge_sources"][0]["excerpt"] == "题库摘录"
    spans = exporter.get_finished_spans()
    coach = next(span for span in spans if span.name == "agent.interview_coach_agent")
    retrieval = next(span for span in spans if span.name == "agent.knowledge")
    assert retrieval.parent.span_id == coach.context.span_id
    assert not any(span.name == "agent.model" for span in spans)


def test_trace_records_boss_recovery_and_http_failure_without_payloads(settings, monkeypatch):
    exporter = InMemorySpanExporter()
    provider = TracerProvider(shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr("app.main.trace_provider", lambda _: provider)
    settings.langfuse_base_url = "http://localhost:3000"
    settings.langfuse_project_id = "agent-test"
    application = create_app(settings)

    class Boss:
        def is_connected(self):
            return True

        async def search(self, query):
            assert query.keyword == "DoNotExport 后端"
            return JobSearchResult(**query.model_dump())

    class Model:
        async def chat(self, messages, *_):
            if isinstance(messages[-1], ToolMessage):
                return AIMessage(content="DoNotExport final answer")
            return AIMessage(content="请先连接 BOSS 直聘，再查询岗位。")

    application.state.boss_jobs = Boss()
    application.state.agent_model = Model()
    with TestClient(application) as client:
        response = client.post("/api/agent/chat", json={"message": "查上海 DoNotExport 后端全职岗位"})
        assert response.status_code == 200, response.text
        trace_id = response.json()["trace_id"]
        assert trace_id == response.headers["X-Trace-ID"]
        assert response.json()["trace_url"].endswith(f"/project/agent-test/traces/{trace_id}")
        session_id = response.json()["session_id"]
        _, history, _ = application.state.agent_sessions.begin(session_id, context=None)
        assert history[-1].additional_kwargs["trace_id"] == trace_id
        application.state.agent_sessions.finish(session_id, None, None)

        invalid = client.post("/api/agent/chat", json={})
        assert invalid.status_code == 422
        assert invalid.headers["X-Trace-ID"] != trace_id
        spans = exporter.get_finished_spans()
        trace = [span for span in spans if format(span.context.trace_id, "032x") == trace_id]
        root = next(span for span in trace if span.parent is None)
        assert root.attributes[PREFIX + "request_id"] == response.headers["X-Request-ID"]
        assert root.attributes[PREFIX + "first_deviation_code"] == BOSS_SEARCH_SKIPPED
        assert root.attributes[PREFIX + "first_deviation_corrected"] is True
        assert root.attributes[PREFIX + "outcome"] == "recovered"
        decision = next(span for span in trace if span.name == "agent.model"
                        and span.attributes.get(PREFIX + "expected_tool") == "search_boss_jobs")
        assert decision.attributes[PREFIX + "action"] == "direct_answer"
        assert any(span.name == "agent.intent" for span in trace)
        assert any(span.name == "agent.tool.search_boss_jobs" and span.attributes[PREFIX + "tool_status"] == "success"
                   for span in trace)
        assert all("DoNotExport" not in span.to_json() and "请先连接" not in span.to_json() for span in trace)
        failure = next(span for span in spans if span.parent is None
                       and format(span.context.trace_id, "032x") == invalid.headers["X-Trace-ID"])
        assert failure.status.status_code == StatusCode.ERROR
        assert failure.attributes[PREFIX + "error_code"] == "INPUT_INVALID"


def test_trace_records_model_retry_and_skipped_reference(settings, monkeypatch):
    exporter = InMemorySpanExporter()
    provider = TracerProvider(shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr("app.main.trace_provider", lambda _: provider)
    application = create_app(settings)
    context = add_resume(application)
    calls = []
    draft = {
        "overview": "Sensitive model output",
        "resume_suggestions": [{
            "priority": "高", "target": "项目经历", "reason": "说明实际职责", "action": "补充接口说明",
            "source_ids": [], "jd_source_id": "j1",
        }, {
            "priority": "高", "target": "项目经历", "reason": "说明实际职责", "action": "补充接口说明",
            "source_ids": [], "jd_source_id": "j999",
        }],
    }

    def complete(request):
        payload = json.loads(request.content)
        calls.append(payload)
        content = "{before retry" if len(calls) == 1 else json.dumps(draft)
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": content}}],
                                         "usage": {"prompt_tokens": 32, "completion_tokens": 12, "total_tokens": 44}})

    class Boss:
        async def search(self, query):
            return JobSearchResult(**query.model_dump(), jobs=sample_jobs(3, internship=True))

    application.state.model = ModelClient(settings, transport=httpx.MockTransport(complete))
    application.state.boss_jobs = Boss()
    with TestClient(application) as client:
        result = client.post("/api/agent/chat", json={
            **context, "message": "先查上海 Python 后端实习，再按第二个岗位给我简历修改建议",
        })
        assert result.status_code == 200
        assert result.json()["tool_steps"][1]["status"] == "success"
        assert "Python" in result.json()["advice_results"][0]["resume_suggestions"][0]["jd_quote"]
    spans = exporter.get_finished_spans()
    assert {span.name for span in spans if span.attributes.get(PREFIX + "specialist")} == {
        "agent.job_search_agent", "agent.career_agent",
    }
    attempts = sorted((span for span in spans if span.name == "llm_calls"),
                      key=lambda span: span.attributes[PREFIX + "attempt"])
    assert len(attempts) == 2
    assert attempts[0].attributes[PREFIX + "will_retry"] is True
    assert attempts[1].attributes[PREFIX + "result_status"] == "success"
    for span, phase in zip(attempts, ("json_parse", "validated"), strict=True):
        assert span.attributes[PREFIX + "validation_stage"] == phase
        assert json.loads(span.attributes["langfuse.observation.usage_details"]) == {"input": 32, "output": 12, "total": 44}
        assert span.attributes["langfuse.observation.model.name"] == settings.llm_model
        assert span.attributes[PREFIX + "prompt_version"]
        assert "langfuse.observation.input" not in span.attributes
        assert "langfuse.observation.output" not in span.attributes
    assert attempts[0].status.status_code == StatusCode.ERROR
    assert attempts[0].attributes["langfuse.observation.level"] == "ERROR"
    assert "json_parse" in attempts[0].attributes["langfuse.observation.status_message"]
    detailed_error = next(span for span in spans if span.name == "error_trace"
                          and span.attributes.get(PREFIX + "error_code") == "UNKNOWN_JD_SOURCE_ID")
    assert detailed_error.parent.span_id == attempts[1].parent.span_id
    assert detailed_error.attributes[PREFIX + "field_path"] == "resume_suggestions[1].jd_source_id"
    assert detailed_error.attributes[PREFIX + "resolution"] == "suggestion_skipped"
    evidence = next(span for span in spans if span.name == "state_changes"
                    and span.attributes[PREFIX + "stage"] == "advice_evidence")
    assert evidence.attributes[PREFIX + "kept_resume_suggestions"] == 1
    assert evidence.attributes[PREFIX + "skipped_resume_suggestions"] == 1
    assert evidence.attributes[PREFIX + "skipped_learning_suggestions"] == 0
    reference = next(span for span in spans if span.name == "state_changes"
                     and span.attributes[PREFIX + "stage"] == "job_reference")
    assert reference.attributes[PREFIX + "job_index"] == 2
    assert reference.attributes[PREFIX + "available_jobs"] == 3
    final = next(span for span in spans if span.name == "final_result")
    assert final.attributes[PREFIX + "completed_steps"] == "1,2"
    assert final.attributes[PREFIX + "outcome"] == "recovered"
    assert all("Sensitive model output" not in span.to_json()
               and "before retry" not in span.to_json() for span in spans)


def test_plan_and_specialist_content_records_actual_dependencies(request, monkeypatch):
    exporter = InMemorySpanExporter()
    provider = TracerProvider(shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr("app.main.trace_provider", lambda _: provider)
    app = request.getfixturevalue("persistent_app")
    app.state.settings.environment = "development"
    app.state.settings.langfuse_base_url = "http://localhost:3000"
    app.state.settings.langfuse_capture_llm_content = True

    class Boss:
        async def search(self, query):
            return JobSearchResult(**query.model_dump(), jobs=sample_jobs(3, internship=True))

    app.state.boss_jobs = Boss()
    with TestClient(app) as client:
        account(client)
        resume_id, revision = save_resume(client)
        response = client.post("/api/agent/chat", json={
            "message": "先查上海 Python 后端实习，再按第二个岗位给我简历修改建议",
            "resume_id": resume_id, "resume_revision": revision,
        })
        assert response.status_code == 200, response.text
        assert len(response.json()["advice_results"]) == 1

    spans = exporter.get_finished_spans()
    intent = next(span for span in spans if span.name == "agent.intent")
    assert [item["intent"] for item in json.loads(intent.attributes["langfuse.observation.output"])["matches"]] == [
        "job_search", "resume_advice",
    ]
    steps = {span.attributes[PREFIX + "step_id"]: span for span in spans if span.name == "agent.plan.step"}
    assert len(json.loads(steps["2"].attributes["langfuse.observation.input"])["dependencies"][0]["cards"]) == 3
    assert json.loads(steps["2"].attributes["langfuse.observation.output"])["progress"]["status"] == "completed"
    jobs = next(span for span in spans if span.name == "agent.job_search_agent")
    assert json.loads(jobs.attributes["langfuse.observation.input"])["arguments"]["city"] == "上海"
    job_output = json.loads(jobs.attributes["langfuse.observation.output"])
    assert job_output["status"] == "success" and job_output["action"] == "search_boss_jobs"
    assert len(job_output["data"]["jobs"]) == 3
    career = next(span for span in spans if span.name == "agent.career_agent")
    career_input = json.loads(career.attributes["langfuse.observation.input"])
    assert career_input["resume_id"] == resume_id
    assert career_input["jd_text"] == response.json()["job_cards"][1]["job_description"]
    assert career_input["resume"]["projects"][0]["title"] == "题库助手"
    career_output = json.loads(career.attributes["langfuse.observation.output"])
    assert career_output["status"] == "success" and career_output["action"] == "suggest_resume_changes"
    assert career_output["data"]["target"] == response.json()["advice_results"][0]["target"]


def test_interview_preparation_and_knowledge_content(request, monkeypatch):
    exporter = InMemorySpanExporter()
    provider = TracerProvider(shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr("app.main.trace_provider", lambda _: provider)
    app = request.getfixturevalue("persistent_app")
    app.state.settings.environment = "development"
    app.state.settings.langfuse_base_url = "http://localhost:3000"
    app.state.settings.langfuse_capture_llm_content = True
    app.state.model = InterviewModel()
    source = KnowledgeSource(document_id="doc1", chunk_id="chunk1", filename="题库.pdf",
                             section_path=["RAG"], page_start=1, page_end=1, excerpt="题库摘录")
    monkeypatch.setattr("app.agents.interview_coach_agent.search_knowledge", lambda *_, **__: ("matched", [source]))
    with TestClient(app) as client:
        account(client)
        resume_id, revision = save_resume(client)
        result = client.post("/api/agent/chat", json={"message": "从我的题库查一下 RAG"})
        assert result.status_code == 200, result.text
        result = client.post("/api/interviews", json={
            "role": "AI Agent 开发", "jd_text": "向量检索", "question_count": 2,
            "request_id": "d" * 32, "resume_id": resume_id, "resume_revision": revision,
        })
        assert result.status_code == 201, result.text

    spans = {span.name: span for span in exporter.get_finished_spans()}
    for name in ("agent.interview_coach_agent", "agent.knowledge", "knowledge.answer", "interview.analyze_resume",
                 "interview.retrieve_questions", "interview.retrieval", "interview.prepare_questions"):
        assert "langfuse.observation.input" in spans[name].attributes, name
        assert "langfuse.observation.output" in spans[name].attributes, name
    knowledge = json.loads(spans["agent.knowledge"].attributes["langfuse.observation.output"])
    assert knowledge["data"]["sources"][0]["excerpt"] == "题库摘录"
    retrieval = json.loads(spans["interview.retrieve_questions"].attributes["langfuse.observation.input"])
    assert len(retrieval["queries"]) == 1
    assert "Python" in retrieval["queries"][0]["query"] and "向量检索" in retrieval["queries"][0]["query"]
    assert json.loads(spans["interview.retrieval"].attributes["langfuse.observation.output"])["selected"] == []
    questions = json.loads(spans["interview.prepare_questions"].attributes["langfuse.observation.output"])["questions"]
    assert len(questions) == 2 and all(question["reference_answer"] for question in questions)


def test_frontend_receipt_attaches_to_original_trace_and_is_owner_bound(request, monkeypatch):
    exporter = InMemorySpanExporter()
    provider = TracerProvider(shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr("app.main.trace_provider", lambda _: provider)
    app = request.getfixturevalue("persistent_app")
    app.state.settings.langfuse_secret_key = SecretStr("trace-receipt-test-secret")

    class Model:
        async def chat(self, *_):
            return AIMessage(content="你好")

    app.state.agent_model = Model()
    with TestClient(app) as client:
        account(client)
        response = client.post("/api/agent/chat", json={"message": "你好"})
        assert response.status_code == 200
        token = response.headers["X-Trace-Receipt"]
        trace_id = response.headers["X-Trace-ID"]
        accepted = client.post("/api/agent/trace-receipt", json={"token": token})
        assert accepted.status_code == 204
        account(client, 2)
        rejected = client.post("/api/agent/trace-receipt", json={"token": token})
        assert rejected.status_code == 400
    spans = exporter.get_finished_spans()
    root = next(span for span in spans if format(span.context.trace_id, "032x") == trace_id and span.parent is None)
    receipt = next(span for span in spans if span.name == "final_result.receipt")
    assert receipt.parent.span_id == root.context.span_id
    assert receipt.context.trace_id == root.context.trace_id
    assert receipt.attributes[PREFIX + "delivery"] == "frontend_response_received"
