import asyncio
import json
import uuid
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.db.database import SessionLocal
from app.db.models import DepartmentConfig, NotificationSettings
from app.services.auth.app_auth import CurrentUser, decode_access_token, require_dept_user
from app.services.scheduler import Scheduler

router = APIRouter(prefix="/scheduler", tags=["scheduler"])

# Keepalive cadence for idle SSE connections (proxies often kill silent
# streams after ~60s).
SSE_KEEPALIVE_SECONDS = 20


class SchedulerStatusResponse(BaseModel):
    interval: int
    schedule_enabled: bool
    status: str
    provider: str
    automation_enabled: bool
    pipeline_status: dict[str, Any] = Field(default_factory=dict)


class SchedulerIntervalUpdateRequest(BaseModel):
    interval: int = Field(ge=60)
    schedule_enabled: bool = True


class RunNowResponse(BaseModel):
    detail: str


def _get_scheduler(request: Request) -> Scheduler:
    scheduler = getattr(request.app.state, "scheduler", None)
    if scheduler is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Scheduler is not initialized.",
        )
    return scheduler


async def _get_department_scheduler_settings(department_id: str) -> tuple[int, bool]:
    async with SessionLocal() as db:
        cfg = (
            await db.execute(select(DepartmentConfig).where(DepartmentConfig.department_id == department_id))
        ).scalars().first()
        settings_row = (
            await db.execute(select(NotificationSettings).where(NotificationSettings.department_id == department_id))
        ).scalars().first()
    schedule_enabled = bool(cfg.schedule_enabled) if cfg else True
    interval = max(60, int(getattr(settings_row, "scheduler_interval_seconds", 0) or 0) if settings_row else 300)
    return interval, schedule_enabled


def _scheduler_status_response(
    scheduler: Scheduler,
    *,
    department_id: str,
    interval: int,
    schedule_enabled: bool,
) -> SchedulerStatusResponse:
    return SchedulerStatusResponse(
        interval=interval,
        schedule_enabled=schedule_enabled,
        status=scheduler.status(),
        provider=scheduler.storage_provider,
        automation_enabled=scheduler.automation_enabled,
        pipeline_status=scheduler.get_pipeline_status(department_id),
    )


@router.get("", response_model=SchedulerStatusResponse)
async def get_scheduler_status(
    request: Request,
    user: Annotated[CurrentUser, Depends(require_dept_user)],
) -> SchedulerStatusResponse:
    assert user.department_id
    scheduler = _get_scheduler(request=request)
    interval, schedule_enabled = await _get_department_scheduler_settings(user.department_id)
    return _scheduler_status_response(
        scheduler,
        department_id=user.department_id,
        interval=interval,
        schedule_enabled=schedule_enabled,
    )


@router.post("/interval", response_model=SchedulerStatusResponse)
async def update_scheduler_interval(
    payload: SchedulerIntervalUpdateRequest,
    request: Request,
    user: Annotated[CurrentUser, Depends(require_dept_user)],
) -> SchedulerStatusResponse:
    assert user.department_id
    scheduler = _get_scheduler(request=request)
    interval = max(60, payload.interval)
    await _persist_department_scheduler_settings(
        department_id=user.department_id,
        interval_seconds=interval,
        schedule_enabled=payload.schedule_enabled,
    )
    scheduler.wake_scheduler()
    return _scheduler_status_response(
        scheduler,
        department_id=user.department_id,
        interval=interval,
        schedule_enabled=payload.schedule_enabled,
    )


@router.post("/run-now", response_model=RunNowResponse)
async def run_scheduler_now(
    request: Request,
    user: Annotated[CurrentUser, Depends(require_dept_user)],
) -> RunNowResponse:
    assert user.department_id
    scheduler = _get_scheduler(request=request)
    if not scheduler.schedule_department_run_now(user.department_id):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Pipeline is already running for this department.",
        )
    return RunNowResponse(detail="Processing started")


@router.get("/events")
async def scheduler_events(
    request: Request,
    token: Annotated[str | None, Query(description="JWT token (EventSource cannot send headers).")] = None,
) -> StreamingResponse:
    """
    Server-Sent Events stream of pipeline lifecycle changes for the caller's
    department. Authenticates via either an `Authorization: Bearer <jwt>` header
    or a `?token=<jwt>` query parameter (required for the browser EventSource
    API, which cannot set custom headers).

    Each frame is a JSON object such as:
      {"pipeline_status": "running", "department_id": "...", "run_id": "...", ...}
      {"pipeline_status": "idle",    "department_id": "...", "run_id": "...", "success": true, ...}
      {"type": "snapshot", "pipeline_status": "running"|"idle", ...}    # initial state on connect
    """
    raw_token = token or ""
    if not raw_token:
        auth_header = request.headers.get("authorization") or ""
        if auth_header.lower().startswith("bearer "):
            raw_token = auth_header.split(" ", 1)[1].strip()
    if not raw_token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing token.")

    user = decode_access_token(raw_token)
    if user.role != "dept_user" or not user.department_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Department user access required.")

    scheduler = _get_scheduler(request=request)
    queue = scheduler.subscribe_events(user.department_id)

    async def event_generator():
        try:
            # Initial snapshot so the UI shows correct state immediately on connect
            # (and on every reconnect — the client can use this to recover from
            # missed events while disconnected).
            status_now = scheduler.get_pipeline_status(user.department_id)
            snapshot = {
                "type": "snapshot",
                "pipeline_status": "running" if status_now.get("is_running") else "idle",
                "department_id": user.department_id,
                "run_id": None,
                "timestamp": datetime.now(UTC).isoformat(),
                **{k: v for k, v in status_now.items() if k != "is_running"},
            }
            yield f"data: {json.dumps(snapshot, default=str)}\n\n"

            while True:
                if await request.is_disconnected():
                    break
                try:
                    payload = await asyncio.wait_for(queue.get(), timeout=SSE_KEEPALIVE_SECONDS)
                except asyncio.TimeoutError:
                    # Comment line — EventSource ignores these, but they keep
                    # intermediaries from closing an idle connection.
                    yield ": keep-alive\n\n"
                    continue
                yield f"data: {json.dumps(payload, default=str)}\n\n"
        finally:
            scheduler.unsubscribe_events(user.department_id, queue)

    headers = {
        "Cache-Control": "no-cache, no-transform",
        "X-Accel-Buffering": "no",  # disable buffering on nginx/uvicorn proxies
        "Connection": "keep-alive",
    }
    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers=headers,
    )


async def _persist_department_scheduler_settings(
    *,
    department_id: str,
    interval_seconds: int,
    schedule_enabled: bool,
) -> None:
    async with SessionLocal() as db:
        cfg = (
            await db.execute(select(DepartmentConfig).where(DepartmentConfig.department_id == department_id))
        ).scalars().first()
        if not cfg:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Department config not found.")
        cfg.schedule_enabled = schedule_enabled
        db.add(cfg)

        settings_row = (
            await db.execute(
                select(NotificationSettings)
                .where(NotificationSettings.department_id == department_id)
                .order_by(NotificationSettings.created_at.desc())
                .limit(1)
            )
        ).scalars().first()
        if not settings_row:
            settings_row = NotificationSettings(
                id=str(uuid.uuid4()),
                eod_time="18:00",
                enabled=False,
                scheduler_interval_seconds=interval_seconds,
                department_id=department_id,
            )
        else:
            settings_row.scheduler_interval_seconds = interval_seconds
        db.add(settings_row)
        await db.commit()
