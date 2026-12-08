"""Exact pgvector search over the signed-in user's ready knowledge documents."""

from sqlalchemy import Float, and_, func, literal, select
from sqlalchemy.orm import aliased

from app.core.embeddings import EmbeddingClient, is_local_endpoint
from app.core.errors import AppError
from app.models.knowledge import KnowledgeChunk, KnowledgeDocument
from app.models.vector import Vector
from app.schemas.agent import KnowledgeSource


MAX_DISTANCE = 0.55
AUTO_MAX_DISTANCE = 0.48
MAX_SOURCES = 3
MAX_EXCERPT = 900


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


def ranked_chunks(filters, vector, max_distance=MAX_DISTANCE):
    document = KnowledgeDocument
    chunk = KnowledgeChunk
    parent = aliased(chunk)
    distance = chunk.embedding.op("OPERATOR(public.<=>)", return_type=Float)(
        literal(vector, type_=Vector(1024)),
    )
    return (
        select(chunk, document.filename, parent).join(document, document.id == chunk.document_id)
        .outerjoin(parent, and_(parent.id == chunk.parent_id, parent.document_id == chunk.document_id))
        .where(*filters, chunk.embedding.is_not(None), distance <= max_distance)
        .order_by(distance, chunk.id).limit(24)
    )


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

    vector = client.embed_query(query.strip(), deadline=deadline)
    max_distance = AUTO_MAX_DISTANCE if probe else MAX_DISTANCE
    with database.transaction() as session:
        rows = session.execute(ranked_chunks(filters, vector, max_distance))
        sources, seen = [], set()
        for item, filename, context in rows:
            section_id = item.parent_id or item.id
            if section_id in seen:
                continue
            seen.add(section_id)
            line_start, line_end = line_range(item)
            parent_line_start, parent_line_end = line_range(context)
            sources.append(KnowledgeSource(
                document_id=item.document_id, chunk_id=item.id, filename=filename, section_path=item.section_path,
                page_start=item.page_start, page_end=item.page_end, excerpt=excerpt(item.content),
                line_start=line_start, line_end=line_end,
                parent_excerpt=excerpt(context.content, 1800) if context else None,
                parent_page_start=context.page_start if context else None,
                parent_page_end=context.page_end if context else None,
                parent_line_start=parent_line_start, parent_line_end=parent_line_end,
            ))
            if len(sources) == MAX_SOURCES:
                break
    return "matched" if sources else "no_match", sources
