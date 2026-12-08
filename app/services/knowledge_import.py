"""Owner-scoped knowledge document import and embedding index creation."""

from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile

from filelock import FileLock, Timeout
from sqlalchemy import select

from app.core.errors import AppError
from app.models.base import utc_now
from app.models.knowledge import (
    KnowledgeBase, KnowledgeChunk, KnowledgeDocument, KnowledgeIndexJob, KnowledgePage,
)
from app.services.knowledge_markdown import parse_knowledge_markdown
from app.services.knowledge_pdf import parse_knowledge_pdf, fragment, split_for_embedding


CHUNKING_VERSION = "pdf_headings_v1"
MARKDOWN_CHUNKING_VERSION = "markdown_headings_v1"
MEDIA_TYPES = {".pdf": "application/pdf", ".md": "text/markdown"}


def chunk_fields(section, source, kind, version):
    return {
        "chunk_type": kind, "content": source.content, "question_number": section.number,
        "section_path": section.path, "page_start": source.page_start, "page_end": source.page_end,
        "source_regions": source.regions, "chunking_version": version,
    }


def prepare_chunks(sections, max_chars, *, version=CHUNKING_VERSION):
    records, inputs = [], []
    for section in sections:
        heading = [section.heading] if section.heading else []
        source = fragment([*heading, *section.lines])
        title = " / ".join(section.path)
        if version == MARKDOWN_CHUNKING_VERSION:
            title = title[:max_chars // 3]
        short_input = title + "\n" + fragment(section.lines).content
        if len(short_input) <= max_chars:
            records.append((chunk_fields(section, source, "section", version), None, len(inputs)))
            inputs.append(short_input)
            continue
        parent = len(records)
        records.append((chunk_fields(section, source, "parent", version), None, None))
        for child in split_for_embedding(section, max_chars - len(title) - 1):
            records.append((chunk_fields(section, child, "child", version), parent, len(inputs)))
            inputs.append(title + "\n" + child.content)
    if not inputs:
        if version == MARKDOWN_CHUNKING_VERSION:
            raise ValueError("Markdown 文件没有可检索的文字。")
        raise ValueError("这份 PDF 没有可提取的文字。如果是扫描件，请先使用 OCR 生成文字层。")
    return records, inputs


def store_original(target, payload, digest):
    if target.exists():
        if sha256(target.read_bytes()).hexdigest() != digest:
            raise ValueError("存储中的文件内容与文件指纹不一致。")
        return
    with NamedTemporaryFile(dir=target.parent, suffix=".tmp", delete=False) as temporary:
        staging = Path(temporary.name)
        try:
            temporary.write(payload)
            temporary.close()
            staging.replace(target)
        finally:
            staging.unlink(missing_ok=True)


def import_pdf(database, client, owner_id, filename, payload, *, max_pages=None, topic=None):
    return import_document(database, client, owner_id, filename, payload, ".pdf", max_pages=max_pages, topic=topic)


def import_document(database, client, owner_id, filename, payload, suffix, *, max_pages=None, topic=None):
    owner_directory = Path(client.settings.data_directory) / "knowledge" / owner_id
    owner_directory.mkdir(parents=True, exist_ok=True)
    try:
        with FileLock(str(owner_directory / ".import.lock"), timeout=0):
            return _import_document(database, client, owner_id, filename, payload, suffix, max_pages, topic)
    except Timeout:
        raise AppError(409, "KNOWLEDGE_IMPORT_BUSY", "正有知识库资料在导入，请完成后重试。") from None


def _import_document(database, client, owner_id, filename, payload, suffix, max_pages, topic):
    settings = client.settings
    media_type = MEDIA_TYPES[suffix]
    digest = sha256(payload).hexdigest()
    storage_key = f"knowledge/{owner_id}/{digest}{suffix}"
    root = Path(settings.data_directory)
    with database.transaction() as session:
        existing = session.scalar(select(KnowledgeDocument).where(
            KnowledgeDocument.user_id == owner_id, KnowledgeDocument.sha256 == digest,
        ))
        if existing:
            if existing.media_type != media_type:
                raise ValueError("同一文件已按其他格式入库，请使用与原文件一致的扩展名。")
            if (existing.status != "ready" or existing.embedding_model != settings.embedding_model
                    or existing.embedding_dimensions != settings.embedding_dimensions):
                raise ValueError("这份资料已存在，如需更换向量模型，需先重建索引。")
            store_original(root / existing.storage_key, payload, digest)
            return {
                "status": "duplicate", "id": existing.id, "page_count": existing.page_count,
                "chunk_count": existing.chunk_count, "vector_count": existing.parse_info.get("indexed_chunks"),
            }

    started = utc_now()
    if suffix == ".md":
        line_count, sections = parse_knowledge_markdown(payload)
        version, pages = MARKDOWN_CHUNKING_VERSION, []
        source_info = {"line_count": line_count}
    else:
        pages, sections = parse_knowledge_pdf(payload, max_pages=max_pages)
        version = CHUNKING_VERSION
        source_info = {"image_review_pages": [page["page_number"] for page in pages if page["status"] == "needs_review"]}
    records, inputs = prepare_chunks(sections, settings.embedding_max_text_chars, version=version)
    vectors = []
    for offset in range(0, len(inputs), 256):
        vectors.extend(client.embed_documents(inputs[offset:offset + 256]))
    store_original(root / storage_key, payload, digest)
    with database.transaction() as session:
        base = session.scalar(select(KnowledgeBase).where(KnowledgeBase.user_id == owner_id))
        if base is None:
            base = KnowledgeBase(user_id=owner_id, name="个人知识库")
            session.add(base)
            session.flush()
        document = KnowledgeDocument(
            knowledge_base_id=base.id, user_id=owner_id, filename=filename, topic=topic,
            media_type=media_type, storage_key=storage_key, sha256=digest, status="ready",
            page_count=len(pages), chunk_count=len(records),
            embedding_model=settings.embedding_model, embedding_dimensions=settings.embedding_dimensions,
            parse_info={
                "chunking_version": version,
                "indexed_chunks": len(vectors),
                **source_info,
            },
            indexed_at=utc_now(),
        )
        session.add(document)
        session.flush()
        session.add_all(KnowledgePage(document_id=document.id, **page) for page in pages)
        parents = {}
        for index, (fields, parent, vector_index) in enumerate(records):
            chunk = KnowledgeChunk(
                document_id=document.id, chunk_index=index, parent_id=parents[parent] if parent is not None else None,
                embedding=vectors[vector_index] if vector_index is not None else None, **fields,
            )
            session.add(chunk)
            if fields["chunk_type"] == "parent":
                session.flush()
                parents[index] = chunk.id
        session.add(KnowledgeIndexJob(
            document_id=document.id, status="succeeded", progress=100,
            started_at=started, finished_at=utc_now(),
        ))
    return {
        "status": "indexed", "id": document.id, "page_count": len(pages),
        "chunk_count": len(records), "vector_count": len(vectors),
    }
