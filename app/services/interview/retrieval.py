"""Retrieve and balance private question-bank evidence across interview topics."""

from app.core.errors import AppError
from app.core.telemetry import observe, set_fields, trace_content
from app.models.knowledge import KnowledgeChunk
from app.schemas.agent import KnowledgeScope
from app.services.knowledge_retrieval import bm25, keyword_corpus, reciprocal_rank_fusion
from app.services.knowledge_search import (
    chunk_rows, document_filters, local_embedding_client, ranked_chunks, rerank_candidates, source_from_row,
)


TOPIC_CANDIDATES = 8
TOPIC_RERANK_INPUT = 6
MAX_EVIDENCE = 8


def retrieve_topic(database, settings, client, filters, topic, deadline):
    query = topic["query"]
    with observe("interview.retrieval.topic", topic_number=topic["topic_number"], theme=topic["name"]) as span:
        trace_content(span, input_data=topic)
        with database.transaction() as session:
            lexical = bm25(session.execute(keyword_corpus(filters).execution_options(yield_per=200)),
                           query, limit=TOPIC_CANDIDATES)
        embedding = client.embed_query(query[:settings.embedding_max_text_chars], deadline=deadline)
        with database.transaction() as session:
            vector = [item.id for item, _, _ in session.execute(
                ranked_chunks(filters, embedding, limit=TOPIC_CANDIDATES),
            )]
            fused = reciprocal_rank_fusion(vector, lexical)[:TOPIC_RERANK_INPUT]
            candidates = {}
            for item, filename, context in session.execute(chunk_rows(filters).where(KnowledgeChunk.id.in_(fused))):
                source = source_from_row(item, filename, context)
                candidates[item.id] = {
                    "id": item.id, "section_id": item.parent_id or item.id,
                    "filename": filename, "section_path": source.section_path,
                    "page_start": source.page_start, "page_end": source.page_end,
                    "line_start": source.line_start, "excerpt": source.excerpt,
                    "topic_number": topic["topic_number"], "topic_name": topic["name"],
                }
        ordered = [candidates[key] for key in fused if key in candidates]
        ranked = []
        if ordered:
            try:
                ranked = rerank_candidates(settings, query, ordered, deadline, span_name="interview.rerank")
            except AppError as exc:
                set_fields(span, rerank_fallback=exc.code)
                ranked = [{"id": item["id"], "score": None} for item in ordered]
        selected, seen = [], set()
        for result in ranked:
            item = candidates[result["id"]]
            if item["section_id"] not in seen:
                selected.append({**item, "relevance_score": result["score"]})
                seen.add(item["section_id"])
        set_fields(span, vector_count=len(vector), keyword_count=len(lexical), selected_count=len(selected))
        trace_content(span, output_data={
            "vector_ids": vector, "keyword_ids": lexical, "candidates": ordered,
            "reranked": ranked, "selected": selected,
        })
        return selected


def balance_evidence(groups, limit=MAX_EVIDENCE):
    """Give each topic a turn before using its next candidate."""
    # Give topics with fewer relevant alternatives first choice of shared evidence.
    queues = [iter(group) for group in sorted(groups, key=len)]
    selected, seen = [], set()
    while len(selected) < limit:
        before = len(selected)
        for queue in queues:
            item = next((candidate for candidate in queue if candidate["section_id"] not in seen), None)
            if item is not None:
                selected.append(item)
                seen.add(item["section_id"])
            if len(selected) == limit:
                break
        if len(selected) == before:
            break
    return selected


def retrieve_questions(database, settings, user_id, topic, queries, deadline):
    with observe("interview.retrieval", "retriever", topic_count=len(queries)) as span:
        trace_content(span, input_data={"queries": queries, "topic": topic})
        if not queries:
            trace_content(span, output_data={"selected": []})
            return []
        filters = document_filters(settings, user_id, KnowledgeScope(topic=topic))
        with database.transaction() as session:
            if session.scalar(keyword_corpus(filters).with_only_columns(KnowledgeChunk.id).limit(1)) is None:
                set_fields(span, selected_count=0)
                trace_content(span, output_data={"selected": []})
                return []
        client = local_embedding_client(settings)
        groups = [retrieve_topic(database, settings, client, filters, query, deadline) for query in queries]
        selected = balance_evidence(groups)
        set_fields(span, selected_count=len(selected))
        trace_content(span, output_data={"selected": selected})
        return selected
