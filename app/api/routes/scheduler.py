import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.db.database import SessionLocal
from app.db.models import DepartmentConfig, NotificationSettings
from app.services.auth.app_auth import CurrentUser, require_dept_user
from app.services.scheduler import Scheduler

router = APIRouter(prefix="/scheduler", tags=["scheduler"])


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
