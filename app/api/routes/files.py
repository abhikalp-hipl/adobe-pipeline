import json
import logging
import re
from pathlib import Path
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile, status
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.database import get_db
from app.db.models import DepartmentConfig
from app.services.auth.app_auth import CurrentUser, require_dept_user
from app.services.auth.microsoft_auth import MicrosoftAuthError
from app.services.scheduler import ALLOWED_INPUT_EXTENSIONS
from app.services.storage import get_storage
from app.services.storage.onedrive import OneDriveError, OneDriveNotFoundError

# Streamed in fixed-size chunks so an upload is never read fully into memory.
_UPLOAD_CHUNK_BYTES = 1024 * 1024

# Only these render inline; anything else downloads as an attachment, so a file that
# slipped into intake/processed with an executable-in-browser type (.html, .svg, ...)
# never runs as a script on this origin, where the JWT lives in localStorage.
_INLINE_SAFE_MIME_TYPES = {
    "application/pdf",
    "application/json",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.ms-excel",
}

router = APIRouter(tags=["files"])
logger = logging.getLogger(__name__)


def _content_disposition(filename: str, *, inline: bool) -> str:
    """Build a Content-Disposition header value safe against header injection
    (stripped CR/LF/quotes) and non-ASCII filenames (RFC 5987 fallback)."""
    disposition = "inline" if inline else "attachment"
    safe_name = re.sub(r'[\r\n"]', "", filename).strip() or "download"
    return f'{disposition}; filename="{safe_name}"; filename*=UTF-8\'\'{quote(safe_name)}'


async def _folder_map(db: AsyncSession, department_id: str) -> dict[str, str]:
    cfg = (await db.execute(select(DepartmentConfig).where(DepartmentConfig.department_id == department_id))).scalars().first()
    if not cfg:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Department configuration not found.")
    return {
        "intake": cfg.intake_folder,
        "processed": cfg.processed_folder,
        "output/success": cfg.output_success_folder,
        "output/failure": cfg.output_failure_folder,
    }


def _resolve_folder(folder_map: dict[str, str], folder: str) -> str:
    resolved = folder_map.get(folder.lower())
    if not resolved:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid folder. Use one of: intake, processed, output/success, output/failure.",
        )
    return resolved


@router.get("/files")
async def list_files(
    user: Annotated[CurrentUser, Depends(require_dept_user)],
    folder: str = Query(...),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    folder_map = await _folder_map(db, user.department_id)
    folder_path = _resolve_folder(folder_map, folder)
    logger.info("Files API listing OneDrive folder: folder=%s mapped_path=%s", folder, folder_path)
    storage = get_storage(user.department_id, db=db)
    try:
        files = await storage.list_files(folder_path=folder_path)
    except MicrosoftAuthError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc
    except OneDriveNotFoundError:
        return []
    except OneDriveError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc

    files_sorted = sorted(files, key=lambda item: item.get("last_modified", ""), reverse=True)
    response_payload = [
        {
            "id": item["id"],
            "name": item["name"],
            "type": "file",
            "mime_type": item.get("mime_type", "application/octet-stream"),
            "last_modified": item.get("last_modified", ""),
            "size_bytes": int(item.get("size_bytes") or 0),
        }
        for item in files_sorted
    ]
    logger.info("Files API response count: folder=%s count=%d", folder, len(response_payload))
    return response_payload


@router.post("/files/upload", status_code=status.HTTP_201_CREATED)
async def upload_intake_file(
    user: Annotated[CurrentUser, Depends(require_dept_user)],
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Browser upload into the caller's department intake folder (server storage mode only).

    Streams the body to a hidden ``.part`` file in chunks (never buffered fully
    in memory), enforces MAX_UPLOAD_MB and the extension allow-list, checks PDF
    magic bytes for .pdf uploads, then renames into place. The file then goes
    through the same intake processing and duplicate detection as an SFTP drop.
    """
    if settings.STORAGE_BACKEND != "server":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Browser upload is only available when STORAGE_BACKEND=server.",
        )
    if not file.filename:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Filename is missing.")

    ext = Path(file.filename).suffix.lower()
    if ext not in ALLOWED_INPUT_EXTENSIONS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported file type '{ext}'. Allowed: {', '.join(sorted(ALLOWED_INPUT_EXTENSIONS))}.",
        )

    cfg = (
        await db.execute(select(DepartmentConfig).where(DepartmentConfig.department_id == user.department_id))
    ).scalars().first()
    if not cfg:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Department configuration not found.")

    storage = get_storage(user.department_id, db=db)
    try:
        temp_path, final_path = storage.prepare_intake_upload(cfg.intake_folder, file.filename)
    except OneDriveNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    max_bytes = settings.MAX_UPLOAD_MB * 1024 * 1024
    total_written = 0
    first_chunk = b""
    try:
        with temp_path.open("wb") as buffer:
            while chunk := await file.read(_UPLOAD_CHUNK_BYTES):
                total_written += len(chunk)
                if total_written > max_bytes:
                    raise HTTPException(
                        status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                        detail=f"File exceeds the {settings.MAX_UPLOAD_MB} MB upload limit.",
                    )
                if not first_chunk:
                    first_chunk = chunk
                buffer.write(chunk)
    except HTTPException:
        temp_path.unlink(missing_ok=True)
        raise
    except OSError as exc:
        temp_path.unlink(missing_ok=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to store uploaded file."
        ) from exc
    finally:
        await file.close()

    if total_written == 0:
        temp_path.unlink(missing_ok=True)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Uploaded file is empty.")

    if ext == ".pdf" and not first_chunk.startswith(b"%PDF-"):
        temp_path.unlink(missing_ok=True)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="File does not look like a valid PDF.")

    try:
        temp_path.rename(final_path)
    except OSError as exc:
        temp_path.unlink(missing_ok=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to finalize uploaded file."
        ) from exc

    logger.info(
        "Browser upload staged into intake: department_id=%s filename=%s size_bytes=%d",
        user.department_id, final_path.name, total_written,
    )
    return {"name": final_path.name, "status": "queued"}


@router.get("/file-content")
async def get_file_content(
    user: Annotated[CurrentUser, Depends(require_dept_user)],
    file_id: str = Query(..., alias="id"),
    db: AsyncSession = Depends(get_db),
):
    storage = get_storage(user.department_id, db=db)
    try:
        metadata = await storage.get_item_metadata(file_id=file_id)
        mime_type = metadata.get("file", {}).get("mimeType", "application/octet-stream")
        filename = metadata.get("name", "download")
        content_content = await storage.get_file_content(file_id=file_id)
    except MicrosoftAuthError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc
    except OneDriveNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except OneDriveError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc

    if filename.lower().endswith(".json") or mime_type == "application/json":
        try:
            return JSONResponse(
                content=json.loads(content_content.decode("utf-8")),
                headers={"X-Content-Type-Options": "nosniff"},
            )
        except (ValueError, UnicodeDecodeError) as exc:
            raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Invalid JSON file: {exc}") from exc

    headers = {
        "Content-Disposition": _content_disposition(filename, inline=mime_type in _INLINE_SAFE_MIME_TYPES),
        "X-Content-Type-Options": "nosniff",
    }
    return StreamingResponse(iter([content_content]), media_type=mime_type, headers=headers)


@router.get("/file-preview-pdf")
async def get_file_preview_pdf(
    user: Annotated[CurrentUser, Depends(require_dept_user)],
    file_id: str = Query(..., alias="id"),
    db: AsyncSession = Depends(get_db),
):
    storage = get_storage(user.department_id, db=db)
    try:
        metadata = await storage.get_item_metadata(file_id=file_id)
        filename = metadata.get("name", "document")
        mime_type = metadata.get("file", {}).get("mimeType", "application/octet-stream")
        lower_name = filename.lower()
        is_doc_file = lower_name.endswith(".docx") or lower_name.endswith(".doc") or mime_type in {
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "application/msword",
        }
        if not is_doc_file:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Preview PDF conversion supports DOC and DOCX only.",
            )
        if settings.STORAGE_BACKEND != "onedrive":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="DOC/DOCX preview is not available when STORAGE_BACKEND=server.",
            )
        pdf_content = await storage.get_file_content_as_pdf(file_id=file_id)
    except MicrosoftAuthError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc
    except OneDriveNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except OneDriveError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc

    preview_name = f"{filename.rsplit('.', 1)[0]}.preview.pdf" if "." in filename else "document.preview.pdf"
    return StreamingResponse(
        iter([pdf_content]),
        media_type="application/pdf",
        headers={
            "Content-Disposition": _content_disposition(preview_name, inline=True),
            "X-Content-Type-Options": "nosniff",
        },
    )
