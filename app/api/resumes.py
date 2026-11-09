"""Resume upload, preview, confirmation, and deletion endpoints."""

from pathlib import Path
from typing import Literal

from fastapi import APIRouter, File, Request, UploadFile
from fastapi.responses import Response

from app.core.errors import AppError
from app.schemas.business import ConfirmInput, ResumeResponse, ResumeUpdateInput, StructureInput
from app.services.resume_service import ResumeService
from app.schemas.resume_generation import ResumeGenerationInput, ResumeGenerationResponse
from app.services.resume_html import PREVIEW_CSP
from app.api.context import store, generator
from app.repositories.memory import MemoryRepository, ResumeRecord
from app.schemas.business import EditableResume, ParsedResume

router = APIRouter(prefix="/api/resumes", tags=["resumes"])


@router.post("", response_model=ResumeResponse, status_code=201)
def upload_resume(request: Request, file: UploadFile = File(...), recognition_mode: Literal["local", "vision"] = "local", expected_revision: int | None = None, save_text_only: bool = False) -> ResumeResponse:
    settings = request.app.state.settings
    limit = settings.max_file_mb * 1024 * 1024
    chunks, size = [], 0
    try:
        while chunk := file.file.read(65536):
            size += len(chunk)
            if size > limit:
                raise AppError(413, "FILE_TOO_LARGE", f"文件不能超过 {settings.max_file_mb} MiB。")
            chunks.append(chunk)
    finally:
        file.file.close()
    filename = Path((file.filename or "resume").replace("\\", "/")).name[:200]
    repository = store(request)
    if hasattr(repository, "save_upload"):
        temporary = MemoryRepository()
        service = ResumeService(settings, request.app.state.model, temporary, request.app.state.ocr)
        parsed = service.upload(b"".join(chunks), filename, recognition_mode)
        if not save_text_only:
            try:
                parsed = service.structure(parsed.resume_id, parsed.revision)
            except AppError as exc:
                raise AppError(exc.status, "RESUME_STRUCTURE_FAILED", exc.message + " 原有资料已保留；也可选择仅保存识别原文后手动填写。") from None
        return repository.save_upload(temporary.get(parsed.resume_id, "resume"), expected_revision)
    return ResumeService(settings, request.app.state.model, repository, request.app.state.ocr).upload(b"".join(chunks), filename, recognition_mode)


@router.get("/current")
def current(request: Request):
    return store(request).current()


@router.post("/manual", response_model=ResumeResponse, status_code=201)
def manual(body: EditableResume, request: Request):
    repository = store(request)
    temporary = MemoryRepository()
    empty = ResumeResponse(resume_id="", filename="手动填写", parsed_data=ParsedResume(), pages=[], warnings=[])
    resume_id = temporary.add("resume", ResumeRecord(empty, []))
    ResumeService(request.app.state.settings, request.app.state.model, temporary).update(
        resume_id, ResumeUpdateInput(expected_revision=1, parsed_data=body))
    return repository.save_upload(temporary.get(resume_id, "resume"))


@router.post("/{resume_id}/structure", response_model=ResumeResponse)
def structure(resume_id: str, body: StructureInput, request: Request) -> ResumeResponse:
    return ResumeService(request.app.state.settings, request.app.state.model, store(request)).structure(resume_id, body.expected_revision)


@router.put("/{resume_id}", response_model=ResumeResponse)
def update(resume_id: str, body: ResumeUpdateInput, request: Request) -> ResumeResponse:
    return ResumeService(request.app.state.settings, request.app.state.model, store(request)).update(resume_id, body)


@router.get("/{resume_id}", response_model=ResumeResponse)
def get_resume(resume_id: str, request: Request) -> ResumeResponse:
    return store(request).get(resume_id, "resume").response


@router.get("/{resume_id}/pages/{page}/preview")
def preview(resume_id: str, page: int, request: Request) -> Response:
    record = store(request).get(resume_id, "resume")
    if page < 1 or page > len(record.previews):
        raise AppError(404, "PAGE_NOT_FOUND", "简历页面不存在。")
    return Response(record.previews[page - 1], media_type="image/png", headers={"Cache-Control": "no-store"})


@router.post("/{resume_id}/confirm", response_model=ResumeResponse)
def confirm(resume_id: str, body: ConfirmInput, request: Request) -> ResumeResponse:
    return store(request).confirm(resume_id, body.confirmed, body.expected_revision)


@router.delete("/{resume_id}", status_code=204)
def delete(resume_id: str, request: Request) -> Response:
    store(request).delete(resume_id, "resume")
    return Response(status_code=204)


@router.post("/{resume_id}/generate", response_model=ResumeGenerationResponse)
def generate(resume_id: str, body: ResumeGenerationInput, request: Request) -> ResumeGenerationResponse:
    return generator(request).generate(resume_id, body)


@router.get("/{resume_id}/generations/{generation_id}/preview")
def generated_preview(resume_id: str, generation_id: str, request: Request) -> Response:
    document = generator(request).preview(resume_id, generation_id)
    return Response(document, media_type="text/html", headers={
        "Content-Security-Policy": PREVIEW_CSP, "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY",
    })


@router.get("/{resume_id}/original")
def original(resume_id: str, request: Request):
    content, media_type = store(request).original_file(resume_id)
    return Response(content, media_type=media_type, headers={"Content-Disposition": 'attachment; filename="resume"', "X-Content-Type-Options": "nosniff"})
