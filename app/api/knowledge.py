"""Authenticated browsing of indexed knowledge documents."""

from pathlib import Path, PureWindowsPath
from typing import Annotated, Literal

from fastapi import APIRouter, Body, File, Form, Path as PathParam, Query, Request, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy import func, select
from pymupdf import FileDataError
from pydantic import BaseModel, Field

from app.core.embeddings import EmbeddingClient, is_local_endpoint
from app.core.errors import AppError
from app.models.knowledge import KnowledgeDocument, KnowledgeIndexJob, KnowledgePage
from app.services.knowledge_import import MEDIA_TYPES, import_document
from app.services.knowledge_markdown import decode_markdown


PDF_UPLOAD_MAX_PAGES = 150
EXTENSIONS = {media_type: suffix for suffix, media_type in MEDIA_TYPES.items()}
router = APIRouter(prefix="/api/knowledge", tags=["knowledge"])
DocumentStatus = Literal["pending", "processing", "ready", "failed"]

JOB_TOPICS = ("前端开发", "后端开发", "Agent 开发", "AI 算法", "数据开发", "测试开发", "产品经理", "其他岗位")


class DocumentEdit(BaseModel):
    id: str = Field(min_length=1, max_length=64)
    filename: str | None = Field(default=None, max_length=255)
    topic: str | None = Field(default=None, max_length=100)


def validate_topic(topic):
    if topic is not None and topic not in JOB_TOPICS:
        raise AppError(422, "KNOWLEDGE_TOPIC_INVALID", "请选择下拉框中的岗位主题。")


def display_filename(value, media_type):
    filename = (value or "").strip()
    if not filename or filename in {".", ".."} or any(
        char in "/\\" or ord(char) < 32 or ord(char) == 127 for char in filename
    ):
        raise AppError(422, "KNOWLEDGE_FILENAME_INVALID", "文件名不能为空，也不能包含路径分隔符或控制字符。")
    suffix = EXTENSIONS.get(media_type)
    if suffix and not filename.lower().endswith(suffix):
        filename += suffix
    if len(filename) > 255:
        raise AppError(422, "KNOWLEDGE_FILENAME_INVALID", "文件名不能超过 255 个字符。")
    return filename


def owner_id(request):
    user = getattr(request.state, "user", None)
    if user is None:
        raise AppError(401, "AUTH_REQUIRED", "请先登录。")
    return user.id


def document_for_owner(session, owner, document_id):
    row = session.scalar(select(KnowledgeDocument).where(
        KnowledgeDocument.user_id == owner, KnowledgeDocument.id == document_id,
    ))
    if row is None:
        raise AppError(404, "KNOWLEDGE_DOCUMENT_NOT_FOUND", "找不到这份知识库资料。")
    return row


def document_summary(row):
    return {
        "id": row.id, "filename": row.filename, "topic": row.topic, "status": row.status,
        "media_type": row.media_type, "line_count": row.parse_info.get("line_count"),
        "page_count": row.page_count, "chunk_count": row.chunk_count, "indexed_at": row.indexed_at,
    }


@router.get("/documents")
def documents(
    request: Request, q: str = Query("", max_length=120), status: DocumentStatus | None = None,
    topic: str | None = Query(None, max_length=100), offset: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=50),
):
    owner = owner_id(request)
    owned = KnowledgeDocument.user_id == owner
    filters = [owned]
    if q.strip():
        filters.append(KnowledgeDocument.filename.icontains(q.strip(), autoescape=True))
    if status:
        filters.append(KnowledgeDocument.status == status)
    if topic is not None:
        filters.append(func.coalesce(KnowledgeDocument.topic, "") == topic)
    with request.app.state.database.transaction() as session:
        counts = dict(session.execute(
            select(KnowledgeDocument.status, func.count()).where(owned).group_by(KnowledgeDocument.status)
        ).all())
        topics = session.scalars(select(KnowledgeDocument.topic).where(
            owned, KnowledgeDocument.topic.is_not(None), KnowledgeDocument.topic != "",
        ).distinct().order_by(KnowledgeDocument.topic)).all()
        total = session.scalar(select(func.count()).select_from(KnowledgeDocument).where(*filters))
        rows = session.scalars(select(KnowledgeDocument).where(*filters).order_by(
            KnowledgeDocument.created_at.desc(), KnowledgeDocument.id.desc(),
        ).offset(offset).limit(limit)).all()
        return {
            "counts": {"total": sum(counts.values()), **counts},
            "upload_max_mb": request.app.state.settings.max_file_mb,
            "upload_max_pages": PDF_UPLOAD_MAX_PAGES,
            "topics": topics, "job_topics": JOB_TOPICS, "total": total, "documents": [document_summary(row) for row in rows],
        }


@router.post("/documents")
def upload_document(
    request: Request, file: UploadFile = File(...), topic: str | None = Form(None, max_length=100),
    reindex: bool = Form(False),
):
    owner = owner_id(request)
    settings = request.app.state.settings
    validate_topic(topic)
    filename = PureWindowsPath(file.filename or "").name
    suffix = PureWindowsPath(filename).suffix.lower()
    if len(filename) > 255 or suffix not in MEDIA_TYPES:
        raise AppError(422, "KNOWLEDGE_FILE_INVALID", "请选择文件名不超过 255 个字符的 PDF 或 Markdown（.md）。")
    limit = settings.max_file_mb * 1024 * 1024
    payload = file.file.read(limit + 1)
    if len(payload) > limit:
        raise AppError(413, "FILE_TOO_LARGE", f"单份资料不能超过 {settings.max_file_mb} MiB。")
    if suffix == ".pdf" and b"%PDF-" not in payload[:1024]:
        raise AppError(422, "KNOWLEDGE_FILE_INVALID", "这份文件不是有效的 PDF。")

    client = EmbeddingClient(settings)
    if settings.embedding_dimensions != 1024 or not client.configured() or not is_local_endpoint(settings.embedding_base_url):
        raise AppError(503, "KNOWLEDGE_EMBEDDING_UNAVAILABLE", "请先配置并启动本地向量服务。")
    try:
        return import_document(
            request.app.state.database, client, owner, filename, payload, suffix,
            max_pages=PDF_UPLOAD_MAX_PAGES, topic=topic, model=request.app.state.model, reindex=reindex,
        )
    except FileDataError:
        raise AppError(422, "KNOWLEDGE_FILE_INVALID", "PDF 文件损坏或无法读取。") from None
    except ValueError as exc:
        raise AppError(422, "KNOWLEDGE_IMPORT_FAILED", str(exc)) from None
    except OSError:
        raise AppError(503, "FILE_STORE_UNAVAILABLE", "无法保存这份资料，请稍后重试。") from None


@router.patch("/documents")
def edit_documents(request: Request, edits: Annotated[list[DocumentEdit], Body(min_length=1, max_length=50)]):
    owner = owner_id(request)
    ids = {edit.id for edit in edits}
    if len(ids) != len(edits):
        raise AppError(422, "KNOWLEDGE_EDIT_DUPLICATE", "同一份资料只能提交一次修改。")
    with request.app.state.database.transaction() as session:
        rows = {row.id: row for row in session.scalars(
            select(KnowledgeDocument).where(
                KnowledgeDocument.user_id == owner, KnowledgeDocument.id.in_(ids),
            ).order_by(KnowledgeDocument.id).with_for_update()
        )}
        if len(rows) != len(ids):
            raise AppError(404, "KNOWLEDGE_DOCUMENT_NOT_FOUND", "找不到要修改的知识库资料。")
        for edit in edits:
            row = rows[edit.id]
            if "filename" in edit.model_fields_set:
                row.filename = display_filename(edit.filename, row.media_type)
            if "topic" in edit.model_fields_set and edit.topic != row.topic:
                validate_topic(edit.topic)
                row.topic = edit.topic
        return {"updated": len(edits)}


@router.get("/documents/{document_id}")
def document_detail(request: Request, document_id: str):
    owner = owner_id(request)
    with request.app.state.database.transaction() as session:
        row = document_for_owner(session, owner, document_id)
        pages = session.execute(
            select(KnowledgePage.page_number, KnowledgePage.status).where(
                KnowledgePage.document_id == row.id,
            ).order_by(KnowledgePage.page_number),
        ).all()
        job = session.scalar(select(KnowledgeIndexJob).where(KnowledgeIndexJob.document_id == row.id).order_by(
            KnowledgeIndexJob.created_at.desc(), KnowledgeIndexJob.id.desc(),
        ).limit(1))
        return {
            **document_summary(row), "embedding_model": row.embedding_model,
            "indexed_chunks": row.parse_info.get("indexed_chunks"), "error": row.error_summary,
            "image_described_count": row.parse_info.get("image_described_count"),
            "table_count": row.parse_info.get("table_count"),
            "pages": [{"number": number, "status": status} for number, status in pages],
            "job": {"status": job.status, "progress": job.progress, "error": job.error_summary} if job else None,
        }


@router.get("/documents/{document_id}/pages/{number}")
def document_page(request: Request, document_id: str, number: int = PathParam(ge=1)):
    owner = owner_id(request)
    with request.app.state.database.transaction() as session:
        row = document_for_owner(session, owner, document_id)
        page = session.scalar(select(KnowledgePage).where(
            KnowledgePage.document_id == row.id, KnowledgePage.page_number == number,
        ))
        if page is None:
            raise AppError(404, "KNOWLEDGE_PAGE_NOT_FOUND", "找不到这一页。")
        return {"number": page.page_number, "status": page.status, "text": page.extracted_text,
                "visual_blocks": page.layout.get("visual_blocks", [])}


@router.get("/documents/{document_id}/original")
def document_file(request: Request, document_id: str):
    owner = owner_id(request)
    with request.app.state.database.transaction() as session:
        row = document_for_owner(session, owner, document_id)
        path = original_path(request, owner, row)
        return FileResponse(path, media_type=row.media_type, filename=row.filename)


def original_path(request, owner, row):
    root = Path(request.app.state.settings.data_directory).resolve()
    owner_root = root / "knowledge" / owner
    path = (root / row.storage_key).resolve()
    if not path.is_relative_to(owner_root) or not path.is_file():
        raise AppError(404, "KNOWLEDGE_FILE_NOT_FOUND", "原文件不可用。")
    return path


@router.get("/documents/{document_id}/text")
def document_text(
    request: Request, document_id: str, start: int = Query(1, ge=1), limit: int = Query(120, ge=1, le=200),
):
    owner = owner_id(request)
    with request.app.state.database.transaction() as session:
        row = document_for_owner(session, owner, document_id)
        if row.media_type != MEDIA_TYPES[".md"]:
            raise AppError(404, "KNOWLEDGE_TEXT_NOT_FOUND", "这份资料没有 Markdown 原文。")
        path = original_path(request, owner, row)
    try:
        lines = decode_markdown(path.read_bytes()).splitlines()
    except (OSError, ValueError):
        raise AppError(404, "KNOWLEDGE_FILE_NOT_FOUND", "Markdown 原文件不可用。") from None
    if start > len(lines):
        raise AppError(404, "KNOWLEDGE_LINE_NOT_FOUND", "找不到这一行。")
    end = min(start + limit - 1, len(lines))
    return {"text": "\n".join(lines[start - 1:end]), "line_start": start, "line_end": end}
