"""Interview workflows through the API and durable LangGraph checkpoints."""

import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, HumanMessage
import pymupdf
import pytest
from sqlalchemy import func, select

from app.core.errors import AppError
from app.agents.interview_entry import prepare_interview_offer, resolve_interview_offer
from app.main import create_app
from app.models.interview import InterviewAnswer, InterviewEvaluation, InterviewQuestion, InterviewSession
from app.models.knowledge import KnowledgeBase, KnowledgeChunk, KnowledgeDocument
from app.models.persistence import User
from app.schemas.agent import AgentInput
from app.schemas.jobs import JobSearchResult
from app.services.interview.retrieval import balance_evidence, bm25, reciprocal_rank_fusion, retrieve_questions
from test_boss_jobs import sample_jobs
from test_persistence import account


class InterviewModel:
    def __init__(self, fail_evaluation=False):
        self.fail_evaluation = fail_evaluation
        self.evaluated = []
        self.followups = 0

    def extract(self, schema, instructions, payload, *, validate=None, **kwargs):
        data = json.loads(payload)
        if schema.__name__ == "InterviewProfile":
            assert "personal_info" not in data["resume"]
            names = ["混合检索", "数据库", "LangGraph", "并发", "MCP", "记忆机制", "缓存", "评估"]
            body = {"technical_focus": ["RAG", "Python"], "role_requirements": ["向量检索"],
                    "projects": [{"title": "题库助手", "technologies": ["Python"], "contribution": "实现检索", "challenge": "去重"}],
                    "retrieval_topics": [{"name": name, "keywords": ["Python", "向量检索", name]}
                                         for name in names[:data["technical_topic_count"]]]}
        elif schema.__name__ == "QuestionDraft":
            if "topics" in data:
                body = {"questions": [
                    {"prompt": f"请解释{topic['name']}的原理与适用场景。",
                     "kind": "technical", "difficulty": "medium", "topic_number": topic["topic_number"],
                     "reference_answer": "融合改善召回，精排更细致地比较问题与候选段落。",
                     "key_points": ["相关度"], "rubric": ["阐明精排目标"],
                     "source_id": topic["sources"][0]["id"] if topic["sources"] else None}
                    for topic in data["topics"]
                ]}
            else:
                assert "topics" not in data and "sources" not in data and "resume" in data
                prompts = ["请说明你的题库助手如何实现向量检索和去重。", "接口层和数据访问层如何划分职责？",
                           "缓存失效时怎样保证结果一致？", "高并发请求下哪个环节容易产生瓶颈？",
                           "发生故障时如何恢复已保存的任务？", "你使用了哪些指标验证性能优化？",
                           "如何构造覆盖边界条件的测试数据？", "对于项目交付你承担了哪些责任？"]
                body = {"questions": [
                    {"prompt": prompt, "kind": "project", "difficulty": "basic",
                     "reference_answer": "说明索引结构、个人实现和去重规则。", "key_points": ["向量索引"],
                     "rubric": ["说明本人贡献"]}
                    for prompt in prompts[:data["count"]]
                ]}
        elif schema.__name__ == "Evaluation":
            self.evaluated.append(data["original_answer"])
            if self.fail_evaluation:
                self.fail_evaluation = False
                raise AppError(502, "LLM_UPSTREAM_ERROR", "synthetic")
            project = data["kind"] == "project"
            body = {"dimensions": {"correctness": 80, "completeness": 60, "logic": 70, "clarity": 90,
                                   "technical_depth": 60 if project else None, "personal_contribution": 60 if project else None},
                    "covered": ["索引"], "missing": ["去重边界"], "errors": [], "improvements": ["提供测试案例"],
                    "summary": "描述清楚，建议补充去重边界。", "followup_kind": "technical_depth" if project else None}
        elif schema.__name__ == "Followup":
            self.followups += 1
            prompt = ["你会如何处理同一章节的多个命中片段？", "如何设计数据验证去重规则的影响？"][len(data["turns"]) - 1]
            body = {"prompt": prompt, "reference_answer": "说明按父块聚合，设计边界样例。", "key_points": ["父块"]}
        elif schema.__name__ == "ReportNarrative":
            body = {"overview": "能描述索引结构和基本流程。", "strengths": ["表达清晰"], "weak_points": ["去重边界"],
                    "next_steps": ["用真实样例验证召回"], "review_questions": ["如何在长文档中做父子块去重？"]}
        elif schema.__name__ == "InterviewLearningPlan":
            assert data["weak_points"] == ["去重边界"]
            body = {"overview": "补充检索测试", "tasks": [{"topic": "父子块去重", "exercise": "构造重复命中",
                                                       "deliverable": "提交回归用例"}]}
        elif schema.__name__ == "KnowledgeAnswerDraft":
            body = {"answer": f"{data['sources'][0]['excerpt']}【1】"}
        else:
            raise AssertionError(schema.__name__)
        result = schema.model_validate(body)
        if validate:
            validate(result)
        return result


def save_resume(client):
    result = client.post("/api/resumes/manual", json={"projects": [
        {"title": "题库助手", "description": "我实现 Python 检索流程并处理同一小节重复命中。"},
    ]})
    assert result.status_code == 201, result.text
    return result.json()["resume_id"], result.json()["revision"]


def action(client, view, kind, answer=None, status=200):
    payload = {"kind": kind, "token": view["token"]}
    if answer is not None:
        payload["answer"] = answer
    response = client.post(f'/api/interviews/{view["id"]}/actions', json=payload)
    assert response.status_code == status, response.text
    return response.json()


@pytest.mark.parametrize("mode", ["simulation", "practice"])
def test_interview_resume_scoring_report_isolation_and_chat(persistent_app, mode):
    model = InterviewModel(fail_evaluation=True)
    persistent_app.state.model = model
    with TestClient(persistent_app) as client:
        account(client)
        resume_id, revision = save_resume(client)
        offer = client.post("/api/agent/chat", json={
            "message": "根据我的简历，模拟一场 AI Agent 开发工程师面试。",
            "resume_id": resume_id, "resume_revision": revision, "jd_text": "熟悉 RAG 检索",
        })
        assert offer.status_code == 200, offer.text
        chat = offer.json()
        assert chat["interview_offer"]["role"] == "AI Agent 开发工程师"
        assert chat["interview_offer"]["jd_text"] == "熟悉 RAG 检索"
        request = {**chat["interview_offer"], "mode": mode, "question_count": 2, "request_id": uuid4().hex,
                   "resume_id": resume_id, "resume_revision": revision, "chat_session_id": chat["session_id"]}
        created = client.post("/api/interviews", json=request)
        assert created.status_code == 201, created.text
        draft = created.json()
        assert draft["status"] == "paused"
        assert draft["prepared"] and draft["prompt"] is None
        assert client.post("/api/interviews", json=request).json()["id"] == draft["id"]
        started = action(client, draft, "start")
        assert started["status"] == "in_progress"
        assert started["current_number"] == 1
        assert "reference_answer" not in json.dumps(started, ensure_ascii=False)
        action(client, draft, "start", status=409)

        original = "  我亲自实现向量索引。\n请保留原始文本 <tag> & 两个空格  "
        failed = action(client, started, "answer", original)
        assert failed["needs_retry"]
        with persistent_app.state.database.transaction() as session:
            assert session.scalar(select(InterviewAnswer.original_answer)) == original
            assert session.scalar(select(func.count()).select_from(InterviewEvaluation)) == 0

        followup = action(client, failed, "retry")
        assert followup["followup_index"] == 1
        assert (followup["feedback"] is not None) == (mode == "practice")
        if mode == "practice":
            assert followup["feedback"]["dimensions"]["personal_contribution"] == 60
        paused = action(client, followup, "pause")
        assert paused["status"] == "paused"
        action(client, paused, "answer", "不能跳过恢复步骤", status=409)

        saved_id = paused["id"]
        authorization = client.headers["Authorization"]
        settings = persistent_app.state.settings

    restarted_app = create_app(settings)
    restarted_app.state.model = model
    with TestClient(restarted_app, headers={"Authorization": authorization}) as restarted:
        fetched = restarted.get(f"/api/interviews/{saved_id}").json()
        assert fetched["status"] == "paused"
        assert fetched["token"] == paused["token"]
        again = action(restarted, fetched, "resume")
        assert again["followup_index"] == 1 and again["prompt"] == followup["prompt"]
        next_followup = action(restarted, again, "answer", "按父块 ID 合并同一小节。")
        assert next_followup["followup_index"] == 2
        review = action(restarted, next_followup, "answer", "构造三个子块命中同一个父块。")
        assert review["prompt"] is None and review["question_review"] == {
            "question_number": 1, "summary": "你讲到了索引。", "improvement": "提供测试案例",
        }
        assert (review["feedback"] is not None) == (mode == "practice")
        action(restarted, review, "answer", "不能跳过本题简评", status=409)
        paused_review = action(restarted, review, "pause")
        restored_review = action(restarted, paused_review, "resume")
        assert restored_review["question_review"] == review["question_review"]
        second = action(restarted, restored_review, "next")
        assert second["current_number"] == 2
        assert second["question_review"] is None
        assert model.followups == 2
        skipped = action(restarted, second, "skip")
        assert skipped["status"] == "in_progress" and skipped["prompt"] is None
        completed = action(restarted, skipped, "end")
        assert completed["status"] == "completed" and completed["report"]["score"] == 70
        pdf = restarted.get(completed["report"]["pdf_url"])
        assert pdf.status_code == 200
        with pymupdf.open(stream=pdf.content, filetype="pdf") as document:
            text = "".join(page.get_text() for page in document)
            assert "我亲自实现向量索引" in text
            assert "<tag>" in text and "父块 ID" in text and "未评分" not in text.split("逐题评价")[0]
            assert "已跳过" in text and "第 1 页" in text
        learning = restarted.post(f"/api/interviews/{saved_id}/learning-plan")
        assert learning.status_code == 200, learning.text
        assert learning.json()["tasks"][0]["topic"] == "父子块去重"
        history = restarted.get(f'/api/history/sessions/{chat["session_id"]}').json()
        assert [item["interview_result"] for item in history["messages"] if item.get("interview_result")] == [saved_id]

        with restarted_app.state.database.transaction() as session:
            row = session.get(InterviewSession, saved_id)
            assert row.thread_id != row.id and row.resume_revision == revision
            assert session.scalar(select(func.count()).select_from(InterviewQuestion)) == 2
            answers = list(session.scalars(select(InterviewAnswer).order_by(InterviewAnswer.created_at)))
            assert [item.original_answer for item in answers] == [
                original, "按父块 ID 合并同一小节。", "构造三个子块命中同一个父块。", None,
            ]

        account(restarted, 2)
        assert restarted.get("/api/interviews").json() == []
        assert restarted.get(f"/api/interviews/{saved_id}").status_code == 404
        assert restarted.get(completed["report"]["pdf_url"]).status_code == 404
        assert restarted.post(f"/api/interviews/{saved_id}/learning-plan").status_code == 404
        action(restarted, completed, "retry", status=404)
        denied = restarted.post("/api/interviews", json={**request, "request_id": uuid4().hex})
        assert denied.status_code == 404


def test_hybrid_ranking_uses_lexical_and_vector_signals():
    rows = [
        ("k1", ["检索"], "向量召回和文档重排序"),
        ("k2", ["工具"], "Python FastAPI LangGraph"),
        ("k3", ["搜索"], "向量召回和混合检索"),
    ]
    assert bm25(rows, "混合检索 LangGraph") == ["k3", "k2", "k1"]
    assert reciprocal_rank_fusion(["k1", "k3"], ["k3", "k2", "k1"])[0] == "k3"


def test_interview_keeps_rag_citation_and_unanswered_followup_on_early_finish(persistent_app, monkeypatch):
    citation = {"id": "source_1", "section_id": "source_1", "filename": "混合检索题库.md",
                "section_path": ["混合检索"], "excerpt": "为什么需要重排序？精排计算匹配度。",
                "page_start": None, "line_start": 6, "topic_number": 1, "topic_name": "混合检索",
                "relevance_score": 0.95}
    monkeypatch.setattr("app.agents.interview_graph.retrieve_questions", lambda *_: [citation])
    persistent_app.state.model = InterviewModel()
    with TestClient(persistent_app) as client:
        account(client)
        save_resume(client)
        created = client.post("/api/interviews", json={"role": "AI Agent 开发", "question_count": 2,
                                                       "request_id": uuid4().hex})
        assert created.status_code == 201, created.text
        started = action(client, created.json(), "start")
        followup = action(client, started, "answer", "我实现了题库检索。")
        completed = action(client, followup, "end")
        assert completed["report"]
        with persistent_app.state.database.transaction() as sql:
            questions = list(sql.scalars(select(InterviewQuestion).order_by(InterviewQuestion.position)))
            assert [item.source for item in questions] == ["LLM", "RAG"]
            assert questions[1].details["citation"] == citation
            unanswered = sql.scalar(select(InterviewAnswer).where(InterviewAnswer.outcome == "unanswered"))
            assert unanswered.prompt == followup["prompt"] and unanswered.original_answer is None
        with pymupdf.open(stream=client.get(completed["report"]["pdf_url"]).content, filetype="pdf") as document:
            text = "".join(page.get_text() for page in document)
            assert "混合检索题库.md" in text and followup["prompt"] in text


@pytest.mark.parametrize("interview_type,count,technical", [
    ("technical", 8, 8), ("project", 5, 0), ("mixed", 5, 3),
])
def test_interview_type_controls_topics_question_ratio_and_labels(persistent_app, monkeypatch,
                                                           interview_type, count, technical):
    requests = []

    def retrieve(database, settings, user_id, topic, queries, deadline):
        requests.append(queries)
        return [
            {"id": f"source_{entry['topic_number']}", "section_id": f"section_{entry['topic_number']}",
             "filename": "题库.md", "section_path": [entry["name"]], "excerpt": "对应主题的题库依据。",
             "topic_number": entry["topic_number"], "topic_name": entry["name"], "relevance_score": 0.9}
            for entry in queries
        ]

    monkeypatch.setattr("app.agents.interview_graph.retrieve_questions", retrieve)
    persistent_app.state.model = InterviewModel()
    with TestClient(persistent_app) as client:
        account(client)
        save_resume(client)
        response = client.post("/api/interviews", json={
            "role": "AI Agent 开发", "interview_type": interview_type, "question_count": count,
            "request_id": uuid4().hex,
        })
        assert response.status_code == 201, response.text
        assert response.json()["prepared"]
        with persistent_app.state.database.transaction() as session:
            questions = list(session.scalars(select(InterviewQuestion).order_by(InterviewQuestion.position)))
            assert len(questions) == count
            basics = [row for row in questions if row.details["kind"] == "technical"]
            projects = [row for row in questions if row.details["kind"] == "project"]
            assert len(basics) == technical and len(projects) == count - technical
            assert {row.details["topic_number"] for row in basics} == set(range(1, technical + 1))
            assert all(row.source == "RAG" for row in basics)
            assert all(row.source == "LLM" and row.details["source_id"] is None for row in projects)
        assert len(requests) == bool(technical)
        if technical:
            assert len(requests[0]) == technical
            assert len({item["query"] for item in requests[0]}) == technical
        started = action(client, response.json(), "start")
        assert started["question_kind"] == questions[0].details["kind"]


def test_balance_evidence_preserves_less_populated_topics_and_deduplicates():
    def candidate(identifier, section):
        return {"id": identifier, "section_id": section}

    shared = candidate("shared", "same_section")
    result = balance_evidence([
        [shared, candidate("first", "a"), candidate("extra", "b")],
        [candidate("other_child", "same_section")],
        [candidate("third", "c")],
    ], limit=3)
    assert [item["id"] for item in result] == ["other_child", "third", "first"]


def test_interview_fuses_duplicate_and_complementary_answers_with_sources(persistent_app, monkeypatch):
    citations = [
        {"id": "a", "filename": "资料甲.pdf", "section_path": ["缓存穿透"], "page_start": 2,
         "excerpt": "缓存空值并设置短 TTL。该场景新增数据时主动删除空值缓存。", "topic_number": 1},
        {"id": "b", "filename": "资料乙.pdf", "section_path": ["缓存穿透"], "page_start": 5,
         "excerpt": "缓存空值；也可以用布隆过滤器。该场景新增数据时保留空值至过期。", "topic_number": 1},
    ]
    monkeypatch.setattr("app.agents.interview_graph.retrieve_questions", lambda *_: citations)

    class FusionModel(InterviewModel):
        def extract(self, schema, instructions, payload, *, validate=None, **kwargs):
            data = json.loads(payload)
            if schema.__name__ == "InterviewProfile":
                body = {"technical_focus": ["缓存穿透", "缓存击穿"], "role_requirements": [], "projects": [],
                        "retrieval_topics": [{"name": name, "keywords": [name]} for name in ("缓存穿透", "缓存击穿")]}
            elif schema.__name__ == "QuestionDraft":
                questions = [
                    ("如何处理高并发场景下的缓存穿透？", "缓存空值，设置短 TTL，新增时主动删除。", "a"),
                    ("如何处理高并发场景下的缓存穿透？", "对不存在的键设置短时间的空值缓存。", "a"),
                    ("不存在的键反复打到数据库，有哪些保护措施？", "缓存空值或用布隆过滤器，新增时等空值过期。", "b"),
                    ("热点键刚失效时，如何处理缓存击穿？", "通过互斥锁限制同一热点数据的回源并发。", None),
                ]
                body = {"related_answers": [[1, 3]], "questions": [
                    {"prompt": prompt, "kind": "technical", "difficulty": "basic", "reference_answer": answer,
                     "key_points": ["缓存"], "rubric": ["说明方案"], "source_id": source,
                     "topic_number": 1 if index < 3 else 2}
                    for index, (prompt, answer, source) in enumerate(questions)
                ]}
            elif schema.__name__ == "AnswerFusion":
                group, = data["groups"]
                assert [item["question_number"] for item in group["questions"]] == [1, 2, 3]
                assert group["questions"][0]["citation"] == citations[0]
                assert group["questions"][2]["citation"] == citations[1]
                body = {"answers": [{
                    "question_number": 1,
                    "reference_answer": "缓存空值并设置短 TTL，或用布隆过滤器拦截不存在的键。",
                    "key_points": ["短 TTL", "布隆过滤器"],
                    "rubric": ["说明任一方案及适用条件", "合理解释新增数据时的处理取舍"],
                    "conflicts": [{"point": "新增数据时如何处理空值", "positions": [
                        {"question_number": 1, "statement": "主动删除空值缓存"},
                        {"question_number": 3, "statement": "等待空值缓存过期"},
                    ]}],
                }]}
                invalid = schema.model_validate(body)
                invalid.answers[0].conflicts[0].positions[1].question_number = 4
                with pytest.raises(ValueError, match="their own group"):
                    validate(invalid)
            else:
                if schema.__name__ == "Evaluation":
                    assert "布隆过滤器" in data["current"]["reference_answer"]
                    assert data["answer_conflicts"][0]["positions"][1]["source"].startswith("资料乙.pdf")
                    assert "说明任一方案及适用条件" in data["rubric"]
                return super().extract(schema, instructions, payload, validate=validate, **kwargs)
            result = schema.model_validate(body)
            validate(result)
            return result

    persistent_app.state.model = FusionModel()
    with TestClient(persistent_app) as client:
        account(client)
        save_resume(client)
        created = client.post("/api/interviews", json={"role": "后端开发", "question_count": 2, "interview_type": "technical",
                                                       "request_id": uuid4().hex})
        assert created.status_code == 201, created.text
        with persistent_app.state.database.transaction() as sql:
            fused, distinct = sql.scalars(select(InterviewQuestion).order_by(InterviewQuestion.position)).all()
            assert fused.details["citations"] == citations
            assert fused.details["reference_answer"].count("布隆过滤器") == 1
            assert "缓存击穿" in distinct.prompt
        started = action(client, created.json(), "start")
        reviewed = action(client, started, "answer", "用布隆过滤器减少数据库回源。")
        completed = action(client, reviewed, "end")
        pdf = client.get(completed["report"]["pdf_url"])
        with pymupdf.open(stream=pdf.content, filetype="pdf") as document:
            text = "".join(page.get_text() for page in document)
        assert all(value in text for value in ("资料甲.pdf", "资料乙.pdf", "主动删除空值缓存", "等待空值缓存过期"))


def test_postgres_hybrid_retrieval_respects_owner_topic_and_rerank(persistent_app, monkeypatch):
    database, settings = persistent_app.state.database, persistent_app.state.settings
    if database.engine.dialect.name != "postgresql":
        pytest.skip("pgvector is exercised using the isolated PostgreSQL fixture")
    settings.embedding_dimensions = 1024
    settings.embedding_model = "synthetic"

    def vec(x, y):
        return [x, y] + [0.0] * 1022

    with database.transaction() as sql:
        for user in ("alice", "bob"):
            sql.add(User(id=user, email=f"{user}@example.com", display_name=user, password_hash="synthetic"))
        sql.flush()
        for user in ("alice", "bob"):
            sql.add(KnowledgeBase(id=f"kb_{user}", user_id=user, name="synthetic"))
        sql.flush()
        for index, (user, topic) in enumerate((("alice", "后端"), ("alice", "前端"), ("bob", "后端"))):
            sql.add(KnowledgeDocument(id=f"doc_{index}", knowledge_base_id=f"kb_{user}", user_id=user,
                                      filename=f"{user}-{topic}.md", topic=topic, media_type="text/markdown",
                                      storage_key=f"{user}/{index}", sha256=str(index) * 64, status="ready",
                                      embedding_model="synthetic", embedding_dimensions=1024))
        sql.flush()
        for name, document, body, embedding in (
            ("semantic_only", "doc_0", "异步任务队列", vec(1, 0)),
            ("keyword_only", "doc_0", "RAG 向量检索的关键词匹配", vec(0, 1)),
            ("wrong_topic", "doc_1", "RAG 向量检索", vec(1, 0)),
            ("wrong_owner", "doc_2", "RAG 向量检索", vec(1, 0)),
        ):
            sql.add(KnowledgeChunk(id=name, document_id=document, chunk_index=1 if name == "keyword_only" else 0,
                                   chunk_type="section", content=body, section_path=["面试题"],
                                   source_regions=[], chunking_version="synthetic", embedding=embedding))

    class Embedding:
        def embed_query(self, query, *, deadline):
            return vec(1, 0)

    monkeypatch.setattr("app.services.interview.retrieval.local_embedding_client", lambda _: Embedding())
    def score(config, query, passages, **kwargs):
        assert len(passages) == 2 and query == "RAG 向量检索"
        return [0.95 if "关键词匹配" in item else 0.8 for item in passages]

    monkeypatch.setattr("app.services.knowledge_search.score_passages", score)
    selected = retrieve_questions(database, settings, "alice", "后端", [
        {"topic_number": 1, "name": "RAG", "query": "RAG 向量检索"},
    ], deadline=None)
    assert [item["id"] for item in selected] == ["keyword_only", "semantic_only"]


def test_interview_offer_selects_previous_job_without_guessing_ambiguous_cards():
    cards = [job.model_dump(mode="json") for job in sample_jobs(3)]
    history = [AIMessage(content="已找到岗位。", additional_kwargs={"intent_trace": [{"intent": "job_search"}]}),
               HumanMessage(content="我选第二个岗位，给我学习建议。"),
               AIMessage(content="已生成学习计划。", additional_kwargs={"intent_trace": [{"intent": "learning_plan"}]})]
    advice = [{"basis": "job_card", "source_url": cards[1]["source_url"]}]
    offer, card = resolve_interview_offer(AgentInput(message="根据刚才选择的岗位模拟面试"), cards, history, advice)
    assert card == cards[1]
    assert offer.role == cards[1]["title"] and offer.jd_text == cards[1]["job_description"]
    override, _ = resolve_interview_offer(AgentInput(message="模拟第三个岗位面试"), cards, history, advice)
    assert override.jd_text == cards[2]["job_description"]
    remembered, _ = resolve_interview_offer(AgentInput(message="针对这个岗位来一场模拟面试"), cards, history)
    assert remembered.jd_text == cards[1]["job_description"]
    multiple, _ = resolve_interview_offer(AgentInput(message="模拟第一个和第二个岗位面试"), cards, history, advice)
    assert not multiple.role and not multiple.jd_text
    ambiguous, _ = resolve_interview_offer(AgentInput(message="模拟面试"), cards)
    assert not ambiguous.role and not ambiguous.jd_text
    single, _ = resolve_interview_offer(AgentInput(message="模拟面试"), cards[:1])
    assert single.role == cards[0]["title"] and single.jd_text == cards[0]["job_description"]
    explicit, _ = resolve_interview_offer(AgentInput(message="模拟 Java 开发工程师面试"), cards[:1])
    assert explicit.role == "Java 开发工程师" and not explicit.jd_text
    new_batch, _ = resolve_interview_offer(AgentInput(message="模拟面试"), cards,
                                           history + [AIMessage(content="新搜索结果", additional_kwargs={"intent_trace": [{"intent": "job_search"}]})], advice)
    assert not new_batch.role and not new_batch.jd_text


def test_interview_offer_reuses_saved_description_or_fetches_old_card():
    card = sample_jobs(1)[0].model_copy(update={"job_description": None}).model_dump(mode="json")
    advice = [{"basis": "job_card", "source_url": card["source_url"], "analysis_id": "analysis_1"}]
    jd = "负责真实 Agent 工作流开发。"
    store = SimpleNamespace(history=SimpleNamespace(analysis=lambda _: {"source_url": card["source_url"], "description": jd}))
    offer = asyncio.run(prepare_interview_offer(AgentInput(message="模拟面试"), [card], [], advice, store, None, None))
    assert offer.jd_text == jd

    async def detail(job, *, deadline):
        assert job.source_url == card["source_url"]
        return jd

    offer = asyncio.run(prepare_interview_offer(AgentInput(message="模拟面试"), [card], [], [], None,
                                               SimpleNamespace(detail=detail), None))
    assert offer.jd_text == jd
    summary_only = asyncio.run(prepare_interview_offer(AgentInput(message="模拟面试"), [card], [], [], None, None, None))
    assert summary_only.role == card["title"] and not summary_only.jd_text


def test_chat_launches_interview_window_and_labels_followups(persistent_app, monkeypatch):
    import frontend.agent_chat as chat
    import frontend.interview as interview
    from test_frontend import authenticated_page

    jobs = sample_jobs(3, internship=True)

    class Boss:
        async def search(self, query):
            return JobSearchResult(**query.model_dump(), jobs=jobs)

    persistent_app.state.boss_jobs = Boss()
    with TestClient(persistent_app) as client:
        account(client)
        resume_id, _ = save_resume(client)

        def backend(base, method, path, *, on_event=None, **kwargs):
            if on_event is not None:
                kwargs["headers"] = {**kwargs.get("headers", {}), "Accept": "text/event-stream"}
            response = client.request(method, path, **kwargs)
            assert response.is_success, response.text
            if on_event is not None:
                from frontend.api_client import read_agent_events
                event, data = read_agent_events(response, on_event)
                assert event == "done", data
                return data["result"]
            return response.json()

        monkeypatch.setattr(chat, "request", backend)
        monkeypatch.setattr(interview, "request", backend)
        monkeypatch.setattr("frontend.history.session_list", lambda base, params: backend(base, "GET", "/api/history/sessions", params=params))
        page = authenticated_page()
        page.session_state["resume"] = {"resume_id": resume_id, "revision": 1, "parse_status": "structured"}
        page.button(key="nav_agent").click().run()
        page.chat_input[0].set_value("先查上海 Python 后端实习，再按第二个岗位制定学习计划").run()
        assert not page.exception
        persistent_app.state.model = InterviewModel()
        page.chat_input[0].set_value("根据刚才选择的岗位模拟面试").run()
        assert any(item.label == "面试记录" for item in page.sidebar.button)
        assert all(item.label != "模拟面试" for item in page.sidebar.button)
        next(item for item in page.button if item.label == "准备模拟面试").click().run()
        assert not page.exception and page.chat_input
        assert set(next(item for item in page.selectbox if item.label == "面试类型").options) == {
            "基础知识", "项目问题", "综合面试",
        }
        role = next(item for item in page.text_input if item.label == "目标岗位")
        jd = next(item for item in page.text_area if item.label == "岗位 JD（可选）")
        assert role.value == jobs[1].title and jd.value == jobs[1].job_description
        role.set_value("AI Agent 后端开发实习生")
        jd.set_value("用户修改后的职位描述：负责 Agent 工作流开发与测试。")
        next(item for item in page.number_input if item.label == "主问题数量").set_value(2)
        opened = []
        monkeypatch.setattr(interview, "open_window", lambda interview_id, **__: opened.append(interview_id))
        next(item for item in page.button if item.label == "准备题目").click().run()
        assert not page.exception and page.chat_input and len(set(opened)) == 1
        with persistent_app.state.database.transaction() as sql:
            session = sql.get(InterviewSession, opened[-1])
            assert session.role == "AI Agent 后端开发实习生"
            assert session.input_data["jd"] == "用户修改后的职位描述：负责 Agent 工作流开发与测试。"

        popup = authenticated_page()
        popup.query_params["interview_window"] = opened[-1]
        popup.run()
        assert not popup.exception and not popup.chat_input and not popup.sidebar.button
        next(item for item in popup.button if item.label == "开始面试").click().run()
        assert not popup.exception
        for text in ("我实现向量索引。", "使用父块 ID 去重。", "用多片段命中做测试。"):
            next(item for item in popup.text_area if item.label == "你的回答").set_value(text)
            next(item for item in popup.button if item.label == "提交回答").click().run()
            assert not popup.exception
            if text.startswith("我实现"):
                assert any("【追问】" in item.value for item in popup.markdown)
        assert any("第 1 题简评" in item.value for item in popup.subheader)
        assert not any(item.label == "你的回答" for item in popup.text_area)
        next(item for item in popup.button if item.label == "下一题").click().run()
        assert any("第 2 / 2 题" in item.value for item in popup.markdown)
