import json
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.database import get_db
from app.db.models import DepartmentConfig, PipelineRun, PipelineRunFile, PipelineRunStatus
from app.services.auth.app_auth import CurrentUser, require_dept_user
from app.services.auth.microsoft_auth import MicrosoftAuthError, MicrosoftAuthService
from app.services.storage.onedrive import OneDriveClient, OneDriveError, OneDriveNotFoundError

router = APIRouter(tags=["runs"])

# Bounds for the recent-files dashboard endpoint and the history endpoint.
# Keep these aligned with the frontend defaults in Dashboard.js / api.js.
RECENT_RUNS_DEFAULT_LIMIT = 20
RECENT_RUNS_MAX_LIMIT = 100
HISTORY_DEFAULT_PAGE_SIZE = 20
HISTORY_MAX_PAGE_SIZE = 100


class PipelineRunListItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    run_id: str
    start_time: datetime
    duration: str
    total_files: int
    success_count: int
    failure_count: int
    status: PipelineRunStatus


class PipelineRunFileItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    name: str
    status: PipelineRunStatus
    error: str
    outputs: dict[str, str | None]
    accessibility: dict[str, int]
    created_at: datetime


class PipelineRunDetailsResponse(BaseModel):
    run_id: str
    start_time: datetime
    duration: str
    total_files: int
    success_count: int
    failure_count: int
    status: PipelineRunStatus
    files: list[PipelineRunFileItem]


class RecentRunFilesItem(BaseModel):
    """One run plus its files, returned as part of the dashboard snapshot."""

    run_id: str
    run_metadata: PipelineRunListItem
    files: list[PipelineRunFileItem]


class RunsHistoryResponse(BaseModel):
    """Paginated, files-free run history for the dedicated history view."""

    items: list[PipelineRunListItem]
    total: int
    page: int
    page_size: int
    total_pages: int


@router.get("/runs", response_model=list[PipelineRunListItem])
async def list_runs(
    user: Annotated[CurrentUser, Depends(require_dept_user)],
    db: AsyncSession = Depends(get_db),
) -> list[PipelineRun]:
    stmt = select(PipelineRun).where(PipelineRun.department_id == user.department_id).order_by(PipelineRun.start_time.desc())
    return (await db.execute(stmt)).scalars().all()


@router.get("/runs/recent-files", response_model=list[RecentRunFilesItem])
async def list_recent_run_files(
    user: Annotated[CurrentUser, Depends(require_dept_user)],
    db: AsyncSession = Depends(get_db),
    limit: int = Query(default=RECENT_RUNS_DEFAULT_LIMIT, ge=1, le=RECENT_RUNS_MAX_LIMIT),
) -> list[RecentRunFilesItem]:
    """
    Atomic snapshot of the most recent ``limit`` non-empty runs together with
    their files.

    Designed for the realtime dashboard so the frontend doesn't have to fan
    out one ``/runs/{id}/files`` request per recent run (which previously
    caused races, partial UI updates, and OneDrive throttling).

    Runs with no processed files (e.g. empty intake cycles the scheduler
    fires every minute) are filtered out server-side — the dashboard is a
    "recent file activity" surface, and empty cycles aren't activity. The
    full audit trail (including empty cycles) is still available via
    ``GET /runs/history``.

    The OneDrive output catalog is built once for the whole response.
    Accessibility counts come from the stored DB columns only — the slow
    per-file JSON read fallback (used by the legacy single-run endpoint for
    backfill) is intentionally skipped here.
    """
    runs_rows = (
        await db.execute(
            select(PipelineRun)
            .where(
                PipelineRun.department_id == user.department_id,
                PipelineRun.total_files > 0,
            )
            .order_by(PipelineRun.start_time.desc())
            .limit(limit)
        )
    ).scalars().all()
    if not runs_rows:
        return []

    run_pk_to_run: dict[str, PipelineRun] = {run.id: run for run in runs_rows}
    file_rows = (
        await db.execute(
            select(PipelineRunFile)
            .where(PipelineRunFile.run_id.in_(list(run_pk_to_run.keys())))
            .order_by(PipelineRunFile.created_at.asc())
        )
    ).scalars().all()

    output_lookup, _grouped_outputs = await _build_output_catalog(
        db=db, department_id=user.department_id
    )
    files_by_run_pk: dict[str, list[PipelineRunFileItem]] = {pk: [] for pk in run_pk_to_run}
    for row in file_rows:
        files_by_run_pk.setdefault(row.run_id, []).append(
            _to_run_file_item_stored(row, output_lookup=output_lookup)
        )

    response: list[RecentRunFilesItem] = []
    for run in runs_rows:
        response.append(
            RecentRunFilesItem(
                run_id=run.run_id,
                run_metadata=PipelineRunListItem.model_validate(run),
                files=files_by_run_pk.get(run.id, []),
            )
        )
    return response


@router.get("/runs/history", response_model=RunsHistoryResponse)
async def list_runs_history(
    user: Annotated[CurrentUser, Depends(require_dept_user)],
    db: AsyncSession = Depends(get_db),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=HISTORY_DEFAULT_PAGE_SIZE, ge=1, le=HISTORY_MAX_PAGE_SIZE),
) -> RunsHistoryResponse:
    """
    Paginated list of runs for the dedicated history page.

    Returns *metadata only* — file details are fetched lazily when the user
    expands a row (via the existing ``/runs/{id}/files`` endpoint). This
    keeps history browsing cheap and decoupled from the realtime dashboard.
    """
    total = int(
        (
            await db.execute(
                select(func.count(PipelineRun.id)).where(
                    PipelineRun.department_id == user.department_id
                )
            )
        ).scalar_one()
    )
    if total == 0:
        return RunsHistoryResponse(
            items=[], total=0, page=1, page_size=page_size, total_pages=1
        )
    total_pages = max(1, (total + page_size - 1) // page_size)
    safe_page = min(page, total_pages)
    offset = (safe_page - 1) * page_size
    rows = (
        await db.execute(
            select(PipelineRun)
            .where(PipelineRun.department_id == user.department_id)
            .order_by(PipelineRun.start_time.desc())
            .offset(offset)
            .limit(page_size)
        )
    ).scalars().all()
    return RunsHistoryResponse(
        items=[PipelineRunListItem.model_validate(row) for row in rows],
        total=total,
        page=safe_page,
        page_size=page_size,
        total_pages=total_pages,
    )


@router.get("/runs/{run_id}/files", response_model=list[PipelineRunFileItem])
async def list_run_files(
    run_id: str,
    user: Annotated[CurrentUser, Depends(require_dept_user)],
    db: AsyncSession = Depends(get_db),
) -> list[PipelineRunFile]:
    run = (
        await db.execute(
            select(PipelineRun).where(
                PipelineRun.run_id == run_id,
                PipelineRun.department_id == user.department_id,
            )
        )
    ).scalars().first()
    if not run:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found.")
    rows = (
        await db.execute(select(PipelineRunFile).where(PipelineRunFile.run_id == run.id).order_by(PipelineRunFile.created_at.asc()))
    ).scalars().all()
    output_lookup, _grouped_outputs = await _build_output_catalog(db=db, department_id=user.department_id)
    response: list[PipelineRunFileItem] = []
    for row in rows:
        response.append(await _to_run_file_item(row, output_lookup=output_lookup, department_id=user.department_id))
    return response


@router.get("/runs/{run_id}", response_model=PipelineRunDetailsResponse)
async def get_run_details(
    run_id: str,
    user: Annotated[CurrentUser, Depends(require_dept_user)],
    db: AsyncSession = Depends(get_db),
) -> PipelineRunDetailsResponse:
    run = (
        await db.execute(
            select(PipelineRun).where(
                PipelineRun.run_id == run_id,
                PipelineRun.department_id == user.department_id,
            )
        )
    ).scalars().first()
    if not run:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found.")
    rows = (
        await db.execute(select(PipelineRunFile).where(PipelineRunFile.run_id == run.id).order_by(PipelineRunFile.created_at.asc()))
    ).scalars().all()
    output_lookup, _grouped_outputs = await _build_output_catalog(db=db, department_id=user.department_id)
    files: list[PipelineRunFileItem] = []
    for row in rows:
        files.append(await _to_run_file_item(row, output_lookup=output_lookup, department_id=user.department_id))
    return PipelineRunDetailsResponse(
        run_id=run.run_id,
        start_time=run.start_time,
        duration=run.duration,
        total_files=run.total_files,
        success_count=run.success_count,
        failure_count=run.failure_count,
        status=run.status,
        files=files,
    )


def _resolve_run_file_outputs(
    row: PipelineRunFile, output_lookup: dict[str, str]
) -> tuple[dict[str, str | None], str, str, str]:
    """Shared output URL resolution for both the fast and slow run-file
    serializers. Returns ``(outputs_dict, pdf_id, json_id, xlsx_id)``."""
    persisted_stem = (getattr(row, "output_stem", None) or "").strip()
    stem = persisted_stem or _derive_output_stem(row.file_name)
    pdf_id = _resolve_output_id(
        output_lookup,
        stem=stem,
        candidates=[f"{stem}_tagged_pdf.pdf", f"{stem}_tagged.pdf", f"{stem}.tagged.pdf"],
    )
    json_id = _resolve_output_id(
        output_lookup,
        stem=stem,
        candidates=[f"{stem}_accessibility_report.json", f"{stem}_report.json", f"{stem}.accessibility-report.json"],
    )
    xlsx_id = _resolve_output_id(
        output_lookup,
        stem=stem,
        candidates=[f"{stem}_tagged_report.xlsx", f"{stem}_report.xlsx", f"{stem}.autotag-report.xlsx"],
    )
    if row.status == PipelineRunStatus.FAILED:
        pdf_id = ""
        json_id = ""
        xlsx_id = ""
    outputs = {
        "pdf_url": f"/file-content?id={pdf_id}" if pdf_id else None,
        "json_url": f"/file-content?id={json_id}" if json_id else None,
        "xlsx_url": f"/file-content?id={xlsx_id}" if xlsx_id else None,
    }
    return outputs, pdf_id, json_id, xlsx_id


def _to_run_file_item_stored(
    row: PipelineRunFile, output_lookup: dict[str, str]
) -> PipelineRunFileItem:
    """Synchronous serializer that uses stored accessibility counts only.

    Used by the realtime dashboard snapshot endpoint to avoid per-file
    OneDrive reads — the pipeline writes accessibility counts to the DB
    when finalizing a run, so legacy rows from before that column existed
    are the only case that may render as zeros here.
    """
    outputs, _pdf_id, _json_id, _xlsx_id = _resolve_run_file_outputs(row, output_lookup)
    return PipelineRunFileItem(
        name=row.file_name,
        status=row.status,
        error=row.error_message,
        outputs=outputs,
        accessibility={
            "passed": int(getattr(row, "accessibility_passed", 0) or 0),
            "failed": int(getattr(row, "accessibility_failed", 0) or 0),
            "manual": int(getattr(row, "accessibility_manual", 0) or 0),
        },
        created_at=row.created_at,
    )


async def _to_run_file_item(
    row: PipelineRunFile,
    output_lookup: dict[str, str],
    *,
    department_id: str,
) -> PipelineRunFileItem:
    outputs, _pdf_id, json_id, _xlsx_id = _resolve_run_file_outputs(row, output_lookup)
    is_failed = row.status == PipelineRunStatus.FAILED
    stored_accessibility = {
        "passed": int(getattr(row, "accessibility_passed", 0) or 0),
        "failed": int(getattr(row, "accessibility_failed", 0) or 0),
        "manual": int(getattr(row, "accessibility_manual", 0) or 0),
    }
    has_non_zero_stored_values = any(value > 0 for value in stored_accessibility.values())
    if is_failed or not json_id or has_non_zero_stored_values:
        accessibility = stored_accessibility
    else:
        # Backfill path for legacy rows: read counts straight from OneDrive
        # JSON. Slow, so only the detail / single-run endpoints use it.
        accessibility = await _read_accessibility_counts(json_file_id=json_id, department_id=department_id)
    return PipelineRunFileItem(
        name=row.file_name,
        status=row.status,
        error=row.error_message,
        outputs=outputs,
        accessibility=accessibility,
        created_at=row.created_at,
    )


def _derive_output_stem(file_name: str) -> str:
    lower = (file_name or "").lower()
    if lower.endswith(".docx"):
        return file_name[:-5]
    if lower.endswith(".xlsx") or lower.endswith(".json"):
        return file_name.rsplit(".", 1)[0]
    if lower.endswith(".pdf") or lower.endswith(".doc"):
        return file_name.rsplit(".", 1)[0]
    return file_name


async def _build_output_catalog(db: AsyncSession, department_id: str) -> tuple[dict[str, str], dict[str, dict[str, str]]]:
    auth_service = MicrosoftAuthService()
    onedrive_client = OneDriveClient()
    cfg = (await db.execute(select(DepartmentConfig).where(DepartmentConfig.department_id == department_id))).scalars().first()
    output_folder = cfg.output_success_folder if cfg else "AdobePipeline/output/success"
    try:
        access_token = await auth_service.get_valid_token_for_dept(db, department_id)
        files = await onedrive_client.list_files(access_token=access_token, folder_path=output_folder)
        lookup = {item.get("name", ""): item.get("id", "") for item in files if item.get("name") and item.get("id")}
        grouped: dict[str, dict[str, str]] = {}
        for item in files:
            name = str(item.get("name") or "")
            file_id = str(item.get("id") or "")
            if not name or not file_id:
                continue
            if name.endswith("_tagged_pdf.pdf"):
                key = name[: -len("_tagged_pdf.pdf")]
                grouped.setdefault(key, {})["pdf"] = file_id
            elif name.endswith("_tagged.pdf"):
                key = name[: -len("_tagged.pdf")]
                grouped.setdefault(key, {})["pdf"] = file_id
            elif name.endswith("_accessibility_report.json"):
                key = name[: -len("_accessibility_report.json")]
                grouped.setdefault(key, {})["json"] = file_id
            elif name.endswith("_report.json"):
                key = name[: -len("_report.json")]
                grouped.setdefault(key, {})["json"] = file_id
            elif name.endswith("_tagged_report.xlsx"):
                key = name[: -len("_tagged_report.xlsx")]
                grouped.setdefault(key, {})["xlsx"] = file_id
            elif name.endswith("_report.xlsx"):
                key = name[: -len("_report.xlsx")]
                grouped.setdefault(key, {})["xlsx"] = file_id
            elif name.endswith(".autotag-report.xlsx"):
                key = name[: -len(".autotag-report.xlsx")]
                grouped.setdefault(key, {})["xlsx"] = file_id
        grouped = {k: v for k, v in grouped.items() if v.get("pdf") or v.get("json") or v.get("xlsx")}
        return lookup, grouped
    except (MicrosoftAuthError, OneDriveError, OneDriveNotFoundError):
        return {}, {}


def _resolve_output_id(output_lookup: dict[str, str], stem: str, candidates: list[str]) -> str:
    for name in candidates:
        file_id = output_lookup.get(name, "")
        if file_id:
            return file_id
    return ""


async def _read_accessibility_counts(json_file_id: str, department_id: str) -> dict[str, int]:
    if not json_file_id:
        return {"passed": 0, "failed": 0, "manual": 0}
    async for db in get_db():
        try:
            auth_service = MicrosoftAuthService()
            onedrive_client = OneDriveClient()
            access_token = await auth_service.get_valid_token_for_dept(db, department_id)
            content = await onedrive_client.get_file_content(access_token=access_token, file_id=json_file_id)
            payload = json.loads(content.decode("utf-8"))
            summary = payload.get("Summary") if isinstance(payload, dict) else {}
            return {
                "passed": int((summary or {}).get("Passed", 0)) + int((summary or {}).get("Passed manually", 0)),
                "failed": int((summary or {}).get("Failed", 0)) + int((summary or {}).get("Failed manually", 0)),
                "manual": int((summary or {}).get("Needs manual check", 0)),
            }
        except Exception:
            return {"passed": 0, "failed": 0, "manual": 0}
    return {"passed": 0, "failed": 0, "manual": 0}
