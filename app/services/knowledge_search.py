"""Hybrid search over the signed-in user's ready knowledge documents."""

import json
import re
import time

from pydantic import Field
from pydantic_core import from_json

from sqlalchemy import Float, and_, func, literal, select
from sqlalchemy.orm import aliased

from app.core.embeddings import EmbeddingClient, is_local_endpoint
from app.core.errors import AppError
from app.core.reranker import MODEL_NAME, score_passages
from app.core.telemetry import observe, set_fields, span_error, trace_content
from app.models.knowledge import KnowledgeChunk, KnowledgeDocument
from app.models.vector import Vector
from app.schemas.agent import KnowledgeSource
from app.schemas.business import Schema
from app.services.knowledge_retrieval import (
    CANDIDATES, RERANK_INPUT, bm25, keyword_corpus, reciprocal_rank_fusion,
)


MAX_DISTANCE = 0.55
AUTO_MAX_DISTANCE = 0.48
MAX_SOURCES = 3
MAX_EXCERPT = 900
MAX_VISUAL_EXCERPT = 1800


def excerpt(text, limit=MAX_EXCERPT):
    text = text.strip()
    if len(text) <= limit:
        return text
    prefix = text[:limit]
    newline = prefix.rfind("\n")
    return (prefix[:newline] if newline >= limit * 0.65 else prefix).rstrip() + "…"


def line_range(chunk):
    region = chunk.source_regions[0] if chunk and chunk.source_regions else {}
    return region.get("line_start"), region.get("line_end")


def local_embedding_client(settings):
    client = EmbeddingClient(settings)
    if settings.embedding_dimensions != 1024 or not client.configured() or not is_local_endpoint(settings.embedding_base_url):
        raise AppError(503, "KNOWLEDGE_EMBEDDING_UNAVAILABLE", "请先配置并启动本机 BGE-M3 向量服务。")
    return client


def document_filters(settings, owner, scope):
    document = KnowledgeDocument
    filters = [
        document.user_id == owner, document.status == "ready",
        document.embedding_model == settings.embedding_model,
        document.embedding_dimensions == settings.embedding_dimensions,
    ]
    if scope.topic is not None:
        filters.append(func.coalesce(document.topic, "") == scope.topic)
    return filters


def chunk_rows(filters):
    document = KnowledgeDocument
    chunk = KnowledgeChunk
    parent = aliased(chunk)
    return (
        select(chunk, document.filename, parent).join(document, document.id == chunk.document_id)
        .outerjoin(parent, and_(parent.id == chunk.parent_id, parent.document_id == chunk.document_id))
        .where(*filters)
    )


def ranked_chunks(filters, vector, max_distance=MAX_DISTANCE, *, limit=CANDIDATES):
    chunk = KnowledgeChunk
    distance = chunk.embedding.op("OPERATOR(public.<=>)", return_type=Float)(
        literal(vector, type_=Vector(1024)),
    )
    return (
        chunk_rows(filters).where(chunk.embedding.is_not(None), distance <= max_distance)
        .order_by(distance, chunk.id).limit(limit)
    )


def source_from_row(item, filename, context):
    line_start, line_end = line_range(item)
    parent_line_start, parent_line_end = line_range(context)
    visual = any(region.get("content_kind") in {"figure", "table", "image_text"} for region in (item.source_regions or []))
    # Earlier versions of the visual index used only the generated section title.
    if item.section_path:
        visual = visual or item.section_path[-1].startswith(
            ("图片描述 · 第 ", "图片表格描述 · 第 ", "图片文字 · 第 ", "表格 · 第 "),
        )
    return KnowledgeSource(
        document_id=item.document_id, chunk_id=item.id, filename=filename, section_path=item.section_path,
        page_start=item.page_start, page_end=item.page_end,
        excerpt=excerpt(item.content, MAX_VISUAL_EXCERPT if visual else MAX_EXCERPT),
        line_start=line_start, line_end=line_end,
        parent_excerpt=excerpt(context.content, 1800) if context else None,
        parent_page_start=context.page_start if context else None,
        parent_page_end=context.page_end if context else None,
        parent_line_start=parent_line_start, parent_line_end=parent_line_end,
    )


def rerank_candidates(settings, query, candidates, deadline, *, span_name="knowledge.rerank"):
    with observe(span_name, model=MODEL_NAME, min_score=settings.reranker_min_score) as span:
        trace_content(span, input_data={"query": query, "candidates": candidates})
        passages = ["\n".join([" / ".join(item["section_path"]), item["excerpt"]]) for item in candidates]
        try:
            scores = score_passages(settings, query, passages, deadline=deadline)
        except AppError as exc:
            span_error(span, exc.code)
            trace_content(span, output_data={"error_code": exc.code})
            raise
        ranked = sorted(zip(candidates, scores, strict=True), key=lambda item: -item[1])
        results = [{"id": item["id"], "score": score} for item, score in ranked]
        selected = [item for item in results if item["score"] >= settings.reranker_min_score]
        trace_content(span, output_data={"scores": results, "selected_ids": [item["id"] for item in selected]})
        set_fields(span, candidate_count=len(candidates), selected_count=len(selected))
        return selected


def search_knowledge(database, settings, owner, query, scope, deadline, *, probe=False):
    if database is None or owner is None:
        raise AppError(503, "KNOWLEDGE_UNAVAILABLE", "请登录并配置知识库数据库后再检索。")
    client = local_embedding_client(settings)
    if not query.strip():
        raise AppError(422, "KNOWLEDGE_QUERY_REQUIRED", "请写下想从知识库查找的具体问题。")
    filters = document_filters(settings, owner, scope)
    with database.transaction() as session:
        if session.scalar(select(KnowledgeDocument.id).where(*filters).limit(1)) is None:
            return "empty_scope", []

    # A speculative search keeps a short deadline for the embedding lookup, but
    # an accepted query can use the remaining turn budget for ranking and answering.
    embedding_deadline = deadline
    if probe:
        probe_deadline = time.monotonic() + 6
        embedding_deadline = min(deadline, probe_deadline) if deadline is not None else probe_deadline
    embedding = client.embed_query(query.strip()[:settings.embedding_max_text_chars], deadline=embedding_deadline)
    max_distance = AUTO_MAX_DISTANCE if probe else MAX_DISTANCE
    with observe("knowledge.retrieval", "retriever") as span:
        trace_content(span, input_data={"query": query, "scope": scope, "probe": probe})
        with database.transaction() as session:
            vector = [item.id for item, _, _ in session.execute(ranked_chunks(filters, embedding, max_distance))]
            # Require a strong semantic hit before routing an ordinary chat
            # question to the private library.
            lexical = []
            if vector or not probe:
                lexical = bm25(session.execute(keyword_corpus(filters).execution_options(yield_per=200)), query)
            fused = reciprocal_rank_fusion(vector, lexical)[:RERANK_INPUT]
            rows = session.execute(chunk_rows(filters).where(KnowledgeChunk.id.in_(fused)))
            candidates = {
                item.id: (item.parent_id or item.id, source_from_row(item, filename, context))
                for item, filename, context in rows
            }
        ranked_ids = [key for key in fused if key in candidates]
        ranked_candidates = [
            {"id": key, "section_id": candidates[key][0], "filename": candidates[key][1].filename,
             "section_path": candidates[key][1].section_path, "excerpt": candidates[key][1].excerpt}
            for key in ranked_ids
        ]
        if ranked_candidates:
            try:
                ranked_ids = [item["id"] for item in rerank_candidates(settings, query, ranked_candidates, deadline)]
            except AppError as exc:
                set_fields(span, rerank_fallback=exc.code)
                if probe:
                    ranked_ids = [key for key in vector if key in candidates]
        sources, seen = [], set()
        for key in ranked_ids:
            section_id, source = candidates[key]
            if section_id in seen:
                continue
            seen.add(section_id)
            sources.append(source)
            if len(sources) == MAX_SOURCES:
                break
        set_fields(span, vector_count=len(vector), keyword_count=len(lexical), fused_count=len(fused),
                   selected_count=len(sources))
        trace_content(span, output_data={"vector_ids": vector, "keyword_ids": lexical,
                                        "candidates": ranked_candidates, "reranked_ids": ranked_ids,
                                        "selected": sources})
    return "matched" if sources else "no_match", sources


CITATION = re.compile(r"【([0-9]+)】")


class KnowledgeAnswerDraft(Schema):
    answer: str = Field(min_length=1, max_length=12000)


def validate_citations(draft, source_count):
    indices = {int(match) for match in CITATION.findall(draft.answer)}
    if not indices or not all(1 <= index <= source_count for index in indices):
        raise ValueError("Answer citations must refer to the supplied sources.")


def answer_knowledge(model, query, sources, deadline, *, on_event=None, check_active=None):
    evidence = [
        {"number": index, "filename": source.filename, "section_path": source.section_path,
         "excerpt": source.excerpt, "section_context": source.parent_excerpt}
        for index, source in enumerate(sources, 1)
    ]
    published = ""

    def publish(text):
        nonlocal published
        if not text.startswith(published):
            if published:
                on_event("reset")
            published = ""
        if delta := text[len(published):]:
            on_event("delta", text=delta)
        published = text

    def on_partial(raw):
        if check_active is not None:
            check_active()
        if not raw:
            publish("")  # A new model attempt invalidates the preceding preview.
            return
        try:
            document = from_json(re.sub(r"^```(?:json)?\s*", "", raw.lstrip()), allow_partial="trailing-strings")
        except ValueError:
            return
        text = document.get("answer") if isinstance(document, dict) else None
        if not isinstance(text, str):
            return
        # Never emit half of a citation or an out-of-range reference number.
        text = re.sub(r"【[0-9]*$", "", text)
        if len(text) > 12000 or any(not 1 <= int(index) <= len(sources) for index in CITATION.findall(text)):
            publish("")
            return
        publish(text)

    with observe("knowledge.answer", "chain") as span:
        payload = {"query": query, "sources": evidence}
        trace_content(span, input_data=payload)
        try:
            options = {"on_partial": on_partial} if on_event is not None else {}
            draft = model.extract(
                KnowledgeAnswerDraft,
                "你是知识库问答助手。请直接回答用户问题，只依据提供的资料，"
                "将不同来源的互补信息融合成一篇连贯的中文回答，去除重复内容，"
                "可以使用自然段落、Markdown 小标题、列表或必要的代码示例来组织逻辑，"
                "不要逐一复述各个摘录，不要另外列出参考来源。"
                "在每组有资料依据的论述后标注对应来源，格式严格为【1】【2】（编号以实际来源为准）。"
                "如果资料不足以回答某些部分，明确说明局限，禁止补充资料没有支持的结论。",
                json.dumps(payload, ensure_ascii=False),
                deadline=deadline, sensitive=True, max_tokens=2500,
                validate=lambda value: validate_citations(value, len(sources)), **options,
            )
            cited = sorted({int(match) for match in CITATION.findall(draft.answer)})
            renumbered = {old: new for new, old in enumerate(cited, 1)}
            answer = CITATION.sub(lambda match: f"【{renumbered[int(match[1])]}】", draft.answer)
            sources = [sources[index - 1] for index in cited]
        except AppError as exc:
            set_fields(span, generation_fallback=exc.code)
            answer = "已检索到相关资料，本次暂未能生成完整回答。可以展开参考来源查看原文和上下文。"
        if check_active is not None:
            check_active()
        if on_event is not None:
            # Citation numbers can change once the final set of cited sources is known.
            # Reconcile the preview with the validated, renumbered answer.
            publish(answer)
        trace_content(span, output_data={"answer": answer, "sources": sources})
        return answer, sources
