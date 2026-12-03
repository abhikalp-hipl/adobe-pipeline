import asyncio
import logging
import threading
import time
import uuid
import json
import tempfile
from io import BytesIO
from pathlib import Path
from collections import Counter
from typing import Callable

from sqlalchemy.exc import IntegrityError
from sqlalchemy import func, select, and_
from openpyxl import Workbook

from datetime import date, datetime, UTC
from datetime import timedelta
from zoneinfo import ZoneInfo

from app.core.config import settings
from app.db.database import SessionLocal
from app.db.models import (
    Department,
    DepartmentConfig,
    DepartmentEmailMember,
    DepartmentOAuthToken,
    Document,
    DocumentStatus,
    EmailGroup,
    NotificationSettings,
    PipelineRun,
    PipelineRunFile,
    PipelineRunStatus,
)
from app.services.auth.microsoft_auth import MicrosoftAuthError, MicrosoftAuthService
from app.services.email_service import EmailServiceError, send_email
from app.services.pdf.accessibility_xlsx import stamp_department_metadata
from app.services.email_templates import build_eod_summary_email, build_pipeline_email
from app.services.orchestrator import Orchestrator, OrchestratorError
from app.services.storage import get_storage
from app.services.storage.onedrive import (
    INTAKE_FOLDER,
    PROCESSED_FOLDER,
    OUTPUT_SUCCESS_FOLDER,
    OUTPUT_FAILURE_FOLDER,
    OneDriveClient,
    OneDriveError,
    OneDriveNotFoundError,
)

logger = logging.getLogger(__name__)

IGNORED_SUFFIXES = {".tmp", ".part", ".swp"}
# Matches the documents.filename column width; see _build_server_dedupe_key.
SERVER_DEDUPE_KEY_MAX_LENGTH = 512
ALLOWED_INPUT_EXTENSIONS = {".pdf", ".doc", ".docx"}
DENIED_EXTENSIONS = {".xlsx", ".json", ".html"}
GENERATED_ARTIFACT_SUFFIXES = (
    ".converted.pdf",
    ".tagged.pdf",
    "_tagged_pdf.pdf",
    "_accessibility_report.json",
    "_tagged_report.xlsx",
    ".autotag-report.xlsx",
)

_GLOBAL_STATUS_KEY = "__global__"
# Max sleep before reloading intervals from DB (e.g. after dashboard settings change).
SCHEDULE_RECHECK_CAP_SECONDS = 60


def _empty_pipeline_status() -> dict[str, object]:
    return {
        "is_running": False,
        "current_step": None,
        "current_file": None,
        "progress": 0,
        "error": None,
        "failed_step": None,
    }


class _EventBroker:
    """
    Lightweight async pub/sub used to push scheduler lifecycle events to SSE
    subscribers. Safe to publish from background threads (pipeline runs on
    threading workers) — publishes are marshalled onto the main asyncio loop
    via `call_soon_threadsafe`. Each subscriber is a per-department
    `asyncio.Queue`.

    In-memory only — fine for the current single-worker deployment. For a
    multi-worker / multi-host setup, swap the queues for Redis pub/sub or
    PostgreSQL LISTEN/NOTIFY without changing call sites.
    """

    def __init__(self) -> None:
        self._subscribers: dict[str, set[asyncio.Queue]] = {}
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None

    def attach_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def subscribe(self, key: str) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=256)
        with self._lock:
            self._subscribers.setdefault(key, set()).add(queue)
        return queue

    def unsubscribe(self, key: str, queue: asyncio.Queue) -> None:
        with self._lock:
            bucket = self._subscribers.get(key)
            if not bucket:
                return
            bucket.discard(queue)
            if not bucket:
                self._subscribers.pop(key, None)

    def publish(self, key: str, payload: dict[str, object]) -> None:
        with self._lock:
            queues = list(self._subscribers.get(key, ()))
        if not queues:
            return
        loop = self._loop
        for queue in queues:
            if loop is not None and loop.is_running():
                loop.call_soon_threadsafe(self._safe_put_nowait, queue, payload)
            else:
                try:
                    queue.put_nowait(payload)
                except asyncio.QueueFull:
                    # Drop oldest then enqueue so live state never starves on backlog.
                    try:
                        queue.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                    try:
                        queue.put_nowait(payload)
                    except Exception:
                        pass

    @staticmethod
    def _safe_put_nowait(queue: asyncio.Queue, payload: dict[str, object]) -> None:
        try:
            queue.put_nowait(payload)
        except asyncio.QueueFull:
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
            try:
                queue.put_nowait(payload)
            except Exception:
                pass


class Scheduler:
    def __init__(self, interval: int | None = None, status_listener: Callable[[dict[str, object]], None] | None = None) -> None:
        configured_interval = interval or settings.SCHEDULER_INTERVAL_SECONDS
        self.interval = max(1, configured_interval)
        self.max_files_per_cycle = max(1, settings.MAX_FILES_PER_CYCLE)
        self.max_cycles_per_run = max(1, settings.MAX_CYCLES_PER_RUN)
        self.processing_delay_seconds = max(0, settings.PROCESSING_DELAY_SECONDS)
        self.storage_provider = settings.STORAGE_PROVIDER
        self.automation_enabled = True
        self.auth_service = MicrosoftAuthService() if self.storage_provider == "onedrive" else None
        self.onedrive_client = OneDriveClient() if self.storage_provider == "onedrive" else None
        self._thread: threading.Thread | None = None
        self._eod_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._wakeup_event = threading.Event()
        self.last_failure: dict | None = None
        self._status_listener = status_listener
        self._status_lock = threading.Lock()
        self._dept_running_lock = threading.Lock()
        self._dept_running: set[str] = set()
        self._dept_status: dict[str, dict[str, object]] = {}
        self._ensured_dept_folders: set[str] = set()
        # Server-mode intake stability tracking: department_id -> {file_id: {size, mtime, first_seen_at}}.
        self._intake_watch: dict[str, dict[str, dict[str, object]]] = {}
        self._events = _EventBroker()
        self._current_run_ids: dict[str, str] = {}

    @staticmethod
    def _status_key(department_id: str | None) -> str:
        return department_id or _GLOBAL_STATUS_KEY

    def _get_or_create_dept_status(self, department_id: str | None) -> dict[str, object]:
        key = self._status_key(department_id)
        with self._status_lock:
            if key not in self._dept_status:
                self._dept_status[key] = _empty_pipeline_status()
            return self._dept_status[key]

    def is_department_running(self, department_id: str) -> bool:
        key = self._status_key(department_id)
        with self._dept_running_lock:
            return key in self._dept_running

    def _try_acquire_department_run(self, department_id: str | None) -> bool:
        key = self._status_key(department_id)
        with self._dept_running_lock:
            if key in self._dept_running:
                return False
            self._dept_running.add(key)
            return True

    def _release_department_run(self, department_id: str | None) -> None:
        key = self._status_key(department_id)
        with self._dept_running_lock:
            self._dept_running.discard(key)

    def _record_failure(
        self,
        *,
        department_id: str | None,
        filename: str,
        failed_step: str,
        error: str,
        progress: int,
    ) -> None:
        self.last_failure = {
            "at": datetime.now(UTC),
            "current_file": filename,
            "failed_step": failed_step,
            "error": error,
            "progress": progress,
        }
        self._set_pipeline_status(
            department_id,
            current_step="FAILED",
            current_file=filename,
            progress=int(max(0, min(100, progress))),
            error=error,
            failed_step=failed_step,
        )

    def _set_pipeline_status(self, department_id: str | None, **updates: object) -> None:
        key = self._status_key(department_id)
        snapshot: dict[str, object]
        with self._status_lock:
            if key not in self._dept_status:
                self._dept_status[key] = _empty_pipeline_status()
            self._dept_status[key].update(updates)
            snapshot = dict(self._dept_status[key])
        if self._status_listener:
            try:
                self._status_listener(snapshot)
            except Exception:
                logger.exception("Failed to publish pipeline status update")

    def _mark_pipeline_started(self, department_id: str | None, *, run_id: str | None = None) -> None:
        self._set_pipeline_status(
            department_id,
            is_running=True,
            current_step="RUNNING",
            current_file=None,
            progress=0,
            error=None,
            failed_step=None,
        )
        key = self._status_key(department_id)
        if run_id:
            self._current_run_ids[key] = run_id
        self._publish_pipeline_event(
            department_id=department_id,
            pipeline_status="running",
            run_id=self._current_run_ids.get(key),
        )

    def _mark_pipeline_progress(self, *, department_id: str | None, filename: str, progress: int) -> None:
        self._set_pipeline_status(
            department_id,
            is_running=True,
            current_step="RUNNING",
            current_file=filename,
            progress=int(max(0, min(99, progress))),
            error=None,
            failed_step=None,
        )
        self._publish_pipeline_event(
            department_id=department_id,
            pipeline_status="running",
            run_id=self._current_run_ids.get(self._status_key(department_id)),
            current_file=filename,
            progress=int(max(0, min(99, progress))),
        )

    def _mark_pipeline_finished(self, department_id: str | None, *, success: bool, run_id: str | None = None) -> None:
        self._set_pipeline_status(
            department_id,
            is_running=False,
            current_step="COMPLETED" if success else "FAILED",
            current_file=None,
            progress=0,
        )
        key = self._status_key(department_id)
        active_run_id = run_id or self._current_run_ids.pop(key, None)
        self._publish_pipeline_event(
            department_id=department_id,
            pipeline_status="idle",
            run_id=active_run_id,
            success=bool(success),
        )

    def get_pipeline_status(self, department_id: str | None = None) -> dict[str, object]:
        key = self._status_key(department_id)
        with self._status_lock:
            status = self._dept_status.get(key)
            if status is None:
                return _empty_pipeline_status()
            return dict(status)

    # --- SSE pub/sub surface ----------------------------------------------------------
    def attach_event_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """Wire the main asyncio loop so background threads can publish events."""
        self._events.attach_loop(loop)

    def subscribe_events(self, department_id: str | None) -> asyncio.Queue:
        return self._events.subscribe(self._status_key(department_id))

    def unsubscribe_events(self, department_id: str | None, queue: asyncio.Queue) -> None:
        self._events.unsubscribe(self._status_key(department_id), queue)

    def _publish_pipeline_event(
        self,
        *,
        department_id: str | None,
        pipeline_status: str,
        run_id: str | None = None,
        **extra: object,
    ) -> None:
        payload: dict[str, object] = {
            "type": "pipeline",
            "pipeline_status": pipeline_status,
            "department_id": department_id,
            "run_id": run_id,
            "timestamp": datetime.now(UTC).isoformat(),
        }
        payload.update(extra)
        self._events.publish(self._status_key(department_id), payload)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            logger.info("Scheduler already running")
            return

        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, name="document-scheduler", daemon=True)
        self._eod_thread = threading.Thread(target=self._run_eod_loop, name="eod-scheduler", daemon=True)
        self._thread.start()
        self._eod_thread.start()
        logger.info(
            "Scheduler started: db_interval_driven=true recheck_cap=%ss storage_provider=%s",
            SCHEDULE_RECHECK_CAP_SECONDS,
            self.storage_provider,
        )

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5)
        if self._eod_thread and self._eod_thread.is_alive():
            self._eod_thread.join(timeout=5)
        logger.info("Scheduler stopped")

    def status(self) -> str:
        if self._thread and self._thread.is_alive():
            return "running"
        return "stopped"

    def update_interval(self, new_interval: int) -> None:
        self.interval = max(1, new_interval)
        logger.info("Scheduler interval updated: interval=%s seconds", self.interval)
        self.wake_scheduler()

    def wake_scheduler(self) -> None:
        """Interrupt scheduler sleep so DB interval / enable flags are reloaded."""
        self._wakeup_event.set()

    @staticmethod
    def _coerce_utc(dt: datetime | None) -> datetime | None:
        if dt is None:
            return None
        if dt.tzinfo is None:
            return dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)

    @staticmethod
    def _interval_seconds(raw: int | None) -> int:
        return max(60, int(raw or 0) or 300)

    @staticmethod
    def _next_run_at_utc(last_run_at: datetime | None, interval_seconds: int) -> datetime:
        interval = max(60, interval_seconds)
        now = datetime.now(UTC)
        if last_run_at is None:
            return now
        last = Scheduler._coerce_utc(last_run_at)
        assert last is not None
        return last + timedelta(seconds=interval)

    async def _load_interval_map(self, department_ids: list[str]) -> dict[str, int]:
        if not department_ids:
            return {}
        async with SessionLocal() as db:
            settings_rows = (
                await db.execute(
                    select(NotificationSettings)
                    .where(NotificationSettings.department_id.in_(department_ids))
                    .order_by(NotificationSettings.created_at.desc())
                )
            ).scalars().all()
        intervals: dict[str, int] = {}
        for row in settings_rows:
            dept_id = row.department_id
            if dept_id and dept_id not in intervals:
                intervals[dept_id] = self._interval_seconds(row.scheduler_interval_seconds)
        return intervals

    async def _load_scheduled_department_rows(self) -> list[tuple[str, int, datetime | None]]:
        """(department_id, interval_seconds, last_scheduled_run_at) for enabled scheduled departments."""
        async with SessionLocal() as db:
            if self.storage_provider == "onedrive":
                cfg_rows = (
                    await db.execute(
                        select(DepartmentConfig)
                        .join(
                            DepartmentOAuthToken,
                            DepartmentOAuthToken.department_id == DepartmentConfig.department_id,
                        )
                        .where(DepartmentConfig.schedule_enabled.is_(True))
                    )
                ).scalars().all()
            else:
                cfg_rows = (
                    await db.execute(select(DepartmentConfig).where(DepartmentConfig.schedule_enabled.is_(True)))
                ).scalars().all()

        if not cfg_rows:
            return []

        dept_ids = [cfg.department_id for cfg in cfg_rows]
        interval_map = await self._load_interval_map(dept_ids)
        rows: list[tuple[str, int, datetime | None]] = []
        for cfg in cfg_rows:
            interval_seconds = interval_map.get(cfg.department_id, 300)
            rows.append((cfg.department_id, interval_seconds, cfg.last_scheduled_run_at))
        return rows

    async def _seconds_until_next_scheduled_run(self) -> float:
        now = datetime.now(UTC)
        rows = await self._load_scheduled_department_rows()
        if not rows:
            return float(SCHEDULE_RECHECK_CAP_SECONDS)

        earliest_next: datetime | None = None
        any_due = False
        for _dept_id, interval_seconds, last_run_at in rows:
            next_run = self._next_run_at_utc(last_run_at, interval_seconds)
            if next_run <= now:
                any_due = True
            if earliest_next is None or next_run < earliest_next:
                earliest_next = next_run

        if any_due:
            return 1.0
        assert earliest_next is not None
        sleep_seconds = (earliest_next - now).total_seconds()
        return max(1.0, min(sleep_seconds, float(SCHEDULE_RECHECK_CAP_SECONDS)))

    @staticmethod
    def _department_interval_due(
        *,
        now: datetime,
        last_run_at: datetime | None,
        interval_seconds: int,
    ) -> bool:
        interval = max(60, interval_seconds)
        if last_run_at is None:
            return True
        last = Scheduler._coerce_utc(last_run_at)
        now_utc = now if now.tzinfo else now.replace(tzinfo=UTC)
        assert last is not None
        elapsed = (now_utc - last).total_seconds()
        return elapsed >= interval

    async def _mark_department_interval_run(self, department_id: str, ran_at: datetime) -> None:
        async with SessionLocal() as db:
            cfg = (
                await db.execute(select(DepartmentConfig).where(DepartmentConfig.department_id == department_id))
            ).scalars().first()
            if not cfg:
                return
            cfg.last_scheduled_run_at = ran_at
            db.add(cfg)
            await db.commit()

    async def _load_interval_scheduled_departments(self) -> list[tuple[str, int]]:
        """Return (department_id, interval_seconds) for departments due now."""
        now = datetime.now(UTC)
        due: list[tuple[str, int]] = []
        for department_id, interval_seconds, last_run_at in await self._load_scheduled_department_rows():
            if self._department_interval_due(
                now=now,
                last_run_at=last_run_at,
                interval_seconds=interval_seconds,
            ):
                due.append((department_id, interval_seconds))
        return due

    async def _run_scheduled_departments(self) -> None:
        due_departments = await self._load_interval_scheduled_departments()
        if not due_departments:
            return

        to_run: list[str] = []
        for department_id, interval_seconds in due_departments:
            if self.is_department_running(department_id):
                logger.info(
                    "Interval run deferred: department_id=%s already running (interval=%ss)",
                    department_id,
                    interval_seconds,
                )
                continue
            to_run.append(department_id)

        if not to_run:
            return

        claimed_at = datetime.now(UTC)
        for department_id in to_run:
            await self._mark_department_interval_run(department_id, claimed_at)

        logger.info(
            "Starting parallel scheduled runs: department_count=%d department_ids=%s",
            len(to_run),
            ",".join(to_run),
        )
        results = await asyncio.gather(
            *[
                self._run_pipeline_for_department(department_id=department_id, trigger="scheduled")
                for department_id in to_run
            ],
            return_exceptions=True,
        )
        for department_id, result in zip(to_run, results, strict=True):
            if isinstance(result, Exception):
                logger.exception(
                    "Scheduled pipeline run failed: department_id=%s",
                    department_id,
                    exc_info=result,
                )

    async def run_once(self, *, department_id: str | None = None) -> None:
        if self.storage_provider == "onedrive":
            if department_id:
                async with SessionLocal() as db:
                    tok = (
                        await db.execute(
                            select(DepartmentOAuthToken).where(
                                DepartmentOAuthToken.department_id == department_id
                            )
                        )
                    ).scalars().first()
                if not tok:
                    logger.warning(
                        "Manual run skipped: department_id=%s has no Microsoft OAuth connected.",
                        department_id,
                    )
                    self._mark_pipeline_started(department_id)
                    self._mark_pipeline_finished(department_id, success=True)
                    return
                await self._run_pipeline_for_department(department_id=department_id, trigger="manual")
                return

            await self._run_scheduled_departments()
            return
        if department_id:
            await self._run_pipeline_for_department(department_id=department_id, trigger="manual")
            return
        await self._run_scheduled_departments()

    def schedule_department_run_now(self, department_id: str) -> bool:
        """Acquire the dept lock, mark running, and start the pipeline in the background."""
        if not self._try_acquire_department_run(department_id):
            return False
        self._mark_pipeline_started(department_id)
        asyncio.create_task(
            self._run_pipeline_for_department(department_id=department_id, lock_already_held=True)
        )
        return True

    async def _run_pipeline_for_department(
        self,
        department_id: str | None,
        *,
        lock_already_held: bool = False,
        trigger: str = "manual",
    ) -> bool:
        if not lock_already_held:
            if not self._try_acquire_department_run(department_id):
                logger.info(
                    "Pipeline run skipped: department_id=%s already running.",
                    department_id or "n/a",
                )
                return False

        try:
            run_id = str(uuid.uuid4())
            started_at = datetime.now(UTC)
            # Always emit a started event tagged with the new run_id so SSE
            # subscribers can correlate. If schedule_department_run_now already
            # published a preliminary "running" event, this is a harmless
            # re-publish that just attaches the run_id.
            self._mark_pipeline_started(department_id, run_id=run_id)
            logger.info(
                "%s scheduler run started: run_id=%s department_id=%s",
                trigger.capitalize(),
                run_id,
                department_id or "n/a",
            )
            run_db_id = await self._create_pipeline_run(run_id=run_id, start_time=started_at, department_id=department_id)

            files_summary: list[dict[str, object]] = []
            access_passed = 0
            access_failed = 0
            access_manual = 0
            run_failed = False

            try:
                run_result = await self._drain_intake_for_run(department_id=department_id)
                files_summary = run_result.get("files", [])
                access = run_result.get("accessibility", {})
                access_passed = int(access.get("passed", 0))
                access_failed = int(access.get("failed", 0))
                access_manual = int(access.get("manual", 0))
            except Exception:
                run_failed = True
                raise
            finally:
                finished_at = datetime.now(UTC)
                duration = self._format_duration(finished_at - started_at)
                total_files = len(files_summary)
                success_count = sum(1 for item in files_summary if item.get("status") == DocumentStatus.COMPLETED.value)
                failure_count = sum(1 for item in files_summary if item.get("status") == DocumentStatus.FAILED.value)
                final_status = PipelineRunStatus.FAILED if run_failed else PipelineRunStatus.COMPLETED

                if run_db_id:
                    await self._store_pipeline_run_files(run_db_id=run_db_id, files_summary=files_summary)
                    await self._finalize_pipeline_run(
                        run_db_id=run_db_id,
                        end_time=finished_at,
                        duration=duration,
                        total_files=total_files,
                        success_count=success_count,
                        failure_count=failure_count,
                        status=final_status,
                    )

                department_name = await Scheduler._get_department_name(department_id)
                run_data = {
                    "run_id": run_id,
                    "duration": duration,
                    "department_name": department_name,
                    "total_files": total_files,
                    "success_count": success_count,
                    "failure_count": failure_count,
                    "files": files_summary,
                    "passed": access_passed,
                    "failed": access_failed,
                    "manual": access_manual,
                    "dashboard_url": settings.FRONTEND_DASHBOARD_URL,
                }

                try:
                    recipient_emails = await self._get_notification_emails(department_id=department_id)
                    if not recipient_emails:
                        logger.info("Skipping email notification (no configured recipients): run_id=%s", run_id)
                    else:
                        dept_label = department_name
                        if total_files == 0:
                            subject = f"{dept_label} ℹ️ Scheduled Run | No Files To Process"
                        elif failure_count == 0:
                            subject = f"{dept_label} ✅ Pipeline Completed | {total_files} Files"
                        else:
                            subject = f"{dept_label} ❌ Pipeline Completed with Errors | {failure_count} Failed"
                        html_content = build_pipeline_email(run_data)
                        for recipient in recipient_emails:
                            await send_email(to_email=recipient, subject=subject, html_content=html_content)
                        logger.info(
                            "Pipeline summary email sent: run_id=%s recipients=%s total_files=%s",
                            run_id,
                            ",".join(recipient_emails),
                            total_files,
                        )
                except EmailServiceError:
                    logger.exception("Email notification failed: run_id=%s", run_id)
                except Exception:
                    logger.exception("Unexpected error while sending email: run_id=%s", run_id)

                self._mark_pipeline_finished(department_id, success=not run_failed, run_id=run_id)
                logger.info("%s scheduler run finished: run_id=%s duration=%s", trigger.capitalize(), run_id, duration)

            return run_failed
        finally:
            self._release_department_run(department_id)

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                sleep_seconds = asyncio.run(self._seconds_until_next_scheduled_run())
            except Exception:
                logger.exception("Failed to compute next scheduled run from DB intervals")
                sleep_seconds = float(SCHEDULE_RECHECK_CAP_SECONDS)

            signaled = self._wakeup_event.wait(sleep_seconds)
            if self._stop_event.is_set():
                break
            if signaled:
                self._wakeup_event.clear()
                continue

            try:
                asyncio.run(self.run_once())
            except Exception:
                logger.exception("Scheduled pipeline cycle failed")

    def _run_eod_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self._maybe_send_eod_summary()
            except Exception:
                logger.exception("EOD summary check failed")
            self._stop_event.wait(60)

    async def _drain_intake_for_run(self, department_id: str | None = None) -> dict[str, object]:
        files_summary: list[dict[str, object]] = []
        total_processed = 0
        total_failed = 0
        total_skipped = 0
        access_passed = 0
        access_failed = 0
        access_manual = 0
        cycle_number = 0

        while cycle_number < self.max_cycles_per_run:
            cycle_number += 1
            if self.storage_provider == "onedrive":
                cycle_result = await self.process_onedrive_intake(department_id=department_id)
            elif self.storage_provider == "server":
                cycle_result = await self.process_server_intake(department_id=department_id)
            else:
                raise RuntimeError(
                    f"Unsupported storage provider '{self.storage_provider}'. "
                    "Expected one of: onedrive, server."
                )

            processed_this_cycle = int(cycle_result.get("processed", 0))
            failed_this_cycle = int(cycle_result.get("failed", 0))
            skipped_this_cycle = int(cycle_result.get("skipped", 0))
            cycle_access = cycle_result.get("accessibility", {})

            total_processed += processed_this_cycle
            total_failed += failed_this_cycle
            total_skipped += skipped_this_cycle
            access_passed += int(cycle_access.get("passed", 0))
            access_failed += int(cycle_access.get("failed", 0))
            access_manual += int(cycle_access.get("manual", 0))
            files_summary.extend(cycle_result.get("files", []))

            if processed_this_cycle == 0:
                logger.info(
                    "Scheduler drain cycle stopped: cycle=%d processed_this_cycle=%d reason=no_files_processed",
                    cycle_number,
                    processed_this_cycle,
                )
                break

            logger.info(
                "Scheduler drain cycle complete: cycle=%d processed_this_cycle=%d",
                cycle_number,
                processed_this_cycle,
            )

            if cycle_number >= self.max_cycles_per_run:
                logger.info(
                    "Scheduler drain cycle stopped: cycle=%d processed_this_cycle=%d reason=max_cycles_reached max_cycles_per_run=%d",
                    cycle_number,
                    processed_this_cycle,
                    self.max_cycles_per_run,
                )
                break

        return {
            "files": files_summary,
            "processed": total_processed,
            "failed": total_failed,
            "skipped": total_skipped,
            "cycle_count": cycle_number,
            "accessibility": {"passed": access_passed, "failed": access_failed, "manual": access_manual},
        }

    async def process_onedrive_intake(self, department_id: str | None = None) -> dict:
        if not self.onedrive_client:
            raise OneDriveError("OneDrive client is not initialized.")
        if not self.auth_service:
            raise MicrosoftAuthError("Microsoft auth service is not initialized.")

        if department_id is not None:
            return await self._process_onedrive_intake_for_department(department_id)

        async with SessionLocal() as db:
            dept_ids = list((await db.execute(select(DepartmentOAuthToken.department_id))).scalars().all())
        merged: dict[str, object] = {
            "processed": 0,
            "skipped": 0,
            "failed": 0,
            "files": [],
            "accessibility": {"passed": 0, "failed": 0, "manual": 0},
        }
        for did in dept_ids:
            part = await self._process_onedrive_intake_for_department(did)
            merged["processed"] = int(merged["processed"]) + int(part.get("processed", 0))
            merged["skipped"] = int(merged["skipped"]) + int(part.get("skipped", 0))
            merged["failed"] = int(merged["failed"]) + int(part.get("failed", 0))
            merged["files"] = list(merged["files"]) + list(part.get("files", []))
            acc = part.get("accessibility") or {}
            macc = merged["accessibility"] if isinstance(merged["accessibility"], dict) else {}
            merged["accessibility"] = {
                "passed": int(macc.get("passed", 0)) + int(acc.get("passed", 0)),
                "failed": int(macc.get("failed", 0)) + int(acc.get("failed", 0)),
                "manual": int(macc.get("manual", 0)) + int(acc.get("manual", 0)),
            }
        return merged

    async def _process_onedrive_intake_for_department(self, department_id: str) -> dict:
        async with SessionLocal() as db:
            cfg = (await db.execute(select(DepartmentConfig).where(DepartmentConfig.department_id == department_id))).scalars().first()
            if not cfg:
                raise OneDriveError(f"Missing department config for department_id={department_id}")
            intake_folder = cfg.intake_folder
            processed_folder = cfg.processed_folder
            output_success_folder = cfg.output_success_folder
            output_failure_folder = cfg.output_failure_folder

        storage = get_storage(department_id)
        # Fail early (MicrosoftAuthError) if the department has no usable Microsoft connection.
        await storage.ensure_access()

        if department_id not in self._ensured_dept_folders:
            try:
                await storage.ensure_pipeline_folders(
                    intake_folder=intake_folder,
                    processed_folder=processed_folder,
                    output_success_folder=output_success_folder,
                    output_failure_folder=output_failure_folder,
                )
                self._ensured_dept_folders.add(department_id)
            except Exception:
                logger.exception("Failed to ensure required OneDrive pipeline folders before intake processing.")

        try:
            all_files = await storage.list_files(folder_path=intake_folder)
        except (OneDriveError, MicrosoftAuthError):
            logger.exception("Scheduler failed to list OneDrive intake folder: folder=%s", intake_folder)
            raise

        candidate_files: list[dict[str, str]] = []
        for remote_file in sorted(all_files, key=lambda item: item["name"].lower()):
            filename = Path(remote_file["name"]).name
            is_processible, reason = self._is_processible_filename(filename)
            if is_processible:
                candidate_files.append(remote_file)
                continue
            if reason == "generated":
                logger.info("Scheduler skipped generated OneDrive file: filename=%s file_id=%s", filename, remote_file["id"])
            elif reason == "invalid":
                logger.info("Scheduler skipped invalid OneDrive file: filename=%s file_id=%s", filename, remote_file["id"])

        async with SessionLocal() as db:
            candidate_source_ids = [item["id"] for item in candidate_files]
            existing_source_ids: set[str] = set()
            if candidate_source_ids:
                existing_rows = (
                    await db.execute(
                        select(Document.filename).where(
                            and_(Document.filename.in_(candidate_source_ids), Document.department_id == department_id)
                        )
                    )
                ).all()
                existing_source_ids = {row[0] for row in existing_rows}

        process_batch = []
        for remote_file in candidate_files:
            if remote_file["id"] in existing_source_ids:
                continue
            process_batch.append(remote_file)
            if len(process_batch) >= self.max_files_per_cycle:
                break
        logger.info(
            "OneDrive intake batch prepared: department_id=%s candidates=%d unprocessed=%d processing_now=%d deferred=%d max_per_cycle=%d",
            department_id,
            len(candidate_files),
            max(0, len(candidate_files) - len(existing_source_ids)),
            len(process_batch),
            max(0, len(candidate_files) - len(existing_source_ids) - len(process_batch)),
            self.max_files_per_cycle,
        )

        processed_count = 0
        skipped_count = len(candidate_files) - len(process_batch)
        failed_count = 0
        files_summary: list[dict[str, object]] = []
        access_passed = 0
        access_failed = 0
        access_manual = 0
        for index, remote_file in enumerate(process_batch):
            file_id = remote_file["id"]
            filename = Path(remote_file["name"]).name
            total_files = max(1, len(process_batch))
            self._mark_pipeline_progress(
                department_id=department_id,
                filename=filename,
                progress=int((index / total_files) * 100),
            )
            try:
                with tempfile.TemporaryDirectory(prefix="onedrive-intake-") as temp_dir:
                    local_path = Path(temp_dir) / f"{file_id}_{filename}"
                    await storage.download_file(file_id=file_id, local_path=local_path)
                    logger.info("File fetched from OneDrive: file_id=%s filename=%s local_path=%s", file_id, filename, local_path)
                    result = await self._register_and_trigger_onedrive(
                        file_path=local_path,
                        source_id=file_id,
                        original_filename=filename,
                        department_id=department_id,
                        processed_folder=processed_folder,
                        output_success_folder=output_success_folder,
                        output_failure_folder=output_failure_folder,
                    )
                if result:
                    processed_count += 1
                    rp = str(result.get("report_path") or "")
                    summary = result.get("accessibility") or {"passed": 0, "failed": 0, "manual": 0}
                    files_summary.append(
                        {
                            "name": result.get("name", ""),
                            "status": result.get("status", ""),
                            "error": result.get("error", ""),
                            "output_stem": Scheduler._output_stem_from_report_path(rp),
                            "accessibility": summary,
                        }
                    )
                    access_passed += int(summary.get("passed", 0))
                    access_failed += int(summary.get("failed", 0))
                    access_manual += int(summary.get("manual", 0))
                else:
                    skipped_count += 1
            except OneDriveNotFoundError:
                failed_count += 1
                logger.error("OneDrive file no longer exists: file_id=%s filename=%s", file_id, filename)
                files_summary.append(
                    {
                        "name": filename,
                        "status": DocumentStatus.FAILED.value,
                        "error": "OneDrive file no longer exists",
                        "output_stem": "",
                    }
                )
            except OneDriveError:
                failed_count += 1
                logger.exception("Failed to download/process OneDrive file: file_id=%s filename=%s", file_id, filename)
                files_summary.append(
                    {
                        "name": filename,
                        "status": DocumentStatus.FAILED.value,
                        "error": "Failed to download/process OneDrive file",
                        "output_stem": "",
                    }
                )
            if index < len(process_batch) - 1 and self.processing_delay_seconds > 0:
                self._stop_event.wait(self.processing_delay_seconds)

        return {
            "processed": processed_count,
            "skipped": skipped_count,
            "failed": failed_count,
            "files": files_summary,
            "accessibility": {"passed": access_passed, "failed": access_failed, "manual": access_manual},
        }

    async def _register_and_trigger_onedrive(
        self,
        file_path: Path,
        source_id: str,
        original_filename: str,
        *,
        department_id: str,
        processed_folder: str,
        output_success_folder: str,
        output_failure_folder: str,
    ) -> dict[str, str] | None:
        document: Document | None = None
        async with SessionLocal() as db:
            try:
                existing = (
                    await db.execute(
                        select(Document).where(
                            and_(Document.filename == source_id, Document.department_id == department_id),
                        )
                    )
                ).scalars().first()
                if existing:
                    logger.info(
                        "Skipping file because it was already processed: filename=%s source_id=%s document_id=%s. Action required: rename the file or upload a different file.",
                        original_filename,
                        source_id,
                        existing.id,
                    )
                    return {
                        "name": original_filename,
                        "status": existing.status.value,
                        "error": "This file was already processed earlier. Please rename the file or upload a different file.",
                        "report_path": "",
                    }

                document = Document(filename=source_id, status=DocumentStatus.UPLOADED, department_id=department_id)
                db.add(document)
                await db.commit()
                await db.refresh(document)
                logger.info(
                    "Created document for OneDrive file: document_id=%s source_id=%s filename=%s",
                    document.id,
                    source_id,
                    original_filename,
                )

                storage = get_storage(department_id, db=db)
                # Fail early (MicrosoftAuthError) before spending Adobe quota if OneDrive is not usable.
                await storage.ensure_access()
                orchestrator = Orchestrator(db=db)
                result = await orchestrator.process_document(document_id=document.id, input_path=file_path)
                await storage.move_file(
                    file_id=source_id,
                    folder_path=processed_folder,
                    filename=original_filename,
                )
                logger.info("OneDrive original moved to processed: file_id=%s filename=%s", source_id, original_filename)
                await self._upload_onedrive_outputs(
                    tagged_pdf_path=result["tagged_pdf_path"],
                    report_path=result["report_path"],
                    autotag_report_path=result.get("autotag_report_path"),
                    department_id=department_id,
                    output_success_folder=output_success_folder,
                )
                report_path = str(result.get("report_path") or "")
                summary = self._read_accessibility_summary(report_path) if report_path else {"passed": 0, "failed": 0, "manual": 0}
                logger.info("Processed OneDrive file successfully: source_id=%s document_id=%s", source_id, document.id)
                return {
                    "name": original_filename,
                    "status": DocumentStatus.COMPLETED.value,
                    "error": "",
                    "report_path": report_path,
                    "accessibility": summary,
                }
            except IntegrityError:
                await db.rollback()
                logger.info("Duplicate OneDrive document insert ignored: source_id=%s", source_id)
                return {"name": original_filename, "status": "SKIPPED", "error": "Duplicate insert ignored.", "report_path": ""}
            except OrchestratorError as exc:
                logger.exception("Processing failed for OneDrive file: source_id=%s filename=%s", source_id, original_filename)
                try:
                    # Fresh session (no db passed): the request session may be in a failed state here.
                    await get_storage(department_id).move_file(
                        file_id=source_id,
                        folder_path=output_failure_folder,
                        filename=original_filename,
                    )
                    logger.info("OneDrive original moved to failure: file_id=%s filename=%s", source_id, original_filename)
                except OneDriveError:
                    logger.exception("Failed to move OneDrive original to failure: file_id=%s", source_id)
                failed_step = getattr(exc, "failed_step", "") or "unknown"
                progress_map = {"fetch": 5, "convert_to_pdf": 30, "precheck": 45, "auto_tag": 60, "check_accessibility": 80}
                self._record_failure(
                    department_id=department_id,
                    filename=original_filename,
                    failed_step=failed_step,
                    error=str(exc) or "Pipeline failed.",
                    progress=int(progress_map.get(failed_step, 40)),
                )
                return {
                    "name": original_filename,
                    "status": DocumentStatus.FAILED.value,
                    "error": str(exc) or "Pipeline failed.",
                    "report_path": "",
                    "accessibility": {"passed": 0, "failed": 0, "manual": 0},
                }
            except OneDriveError:
                if document:
                    document.status = DocumentStatus.FAILED
                    db.add(document)
                    await db.commit()
                logger.exception("Upload failed for OneDrive outputs: source_id=%s document_id=%s", source_id, document.id if document else "n/a")
                return {
                    "name": original_filename,
                    "status": DocumentStatus.FAILED.value,
                    "error": "Upload failed for OneDrive outputs.",
                    "report_path": "",
                    "accessibility": {"passed": 0, "failed": 0, "manual": 0},
                }

    # --- Server (local filesystem) storage intake -------------------------------------

    async def process_server_intake(self, department_id: str | None = None) -> dict:
        if not department_id:
            raise ValueError("STORAGE_BACKEND=server requires a department_id for intake processing.")
        return await self._process_server_intake_for_department(department_id)

    async def _process_server_intake_for_department(self, department_id: str) -> dict:
        async with SessionLocal() as db:
            cfg = (await db.execute(select(DepartmentConfig).where(DepartmentConfig.department_id == department_id))).scalars().first()
            if not cfg:
                raise OneDriveError(f"Missing department config for department_id={department_id}")
            intake_folder = cfg.intake_folder
            processed_folder = cfg.processed_folder
            output_success_folder = cfg.output_success_folder
            output_failure_folder = cfg.output_failure_folder

        storage = get_storage(department_id)
        await storage.ensure_access()

        if department_id not in self._ensured_dept_folders:
            try:
                await storage.ensure_pipeline_folders(
                    intake_folder=intake_folder,
                    processed_folder=processed_folder,
                    output_success_folder=output_success_folder,
                    output_failure_folder=output_failure_folder,
                )
                self._ensured_dept_folders.add(department_id)
            except Exception:
                logger.exception("Failed to ensure required local storage pipeline folders before intake processing.")

        try:
            all_files = await storage.list_files(folder_path=intake_folder)
        except OneDriveError:
            logger.exception("Scheduler failed to list local intake folder: department_id=%s folder=%s", department_id, intake_folder)
            raise

        candidate_files: list[dict] = []
        for remote_file in sorted(all_files, key=lambda item: item["name"].lower()):
            filename = Path(remote_file["name"]).name
            is_processible, reason = self._is_processible_filename(filename)
            if is_processible:
                candidate_files.append(remote_file)
                continue
            if reason == "generated":
                logger.info("Scheduler skipped generated local intake file: filename=%s", filename)
            elif reason == "invalid":
                logger.info("Scheduler skipped invalid local intake file: filename=%s", filename)

        # Only files whose size/mtime have been unchanged for INTAKE_STABLE_SECONDS are
        # candidates at all, so a file mid-upload (browser) or mid-copy (SFTP) is never grabbed.
        stable_files = self._stable_server_candidates(department_id, candidate_files)

        dedupe_pairs: list[tuple[dict, str]] = []
        for item in stable_files:
            try:
                dedupe_key = self._build_server_dedupe_key(
                    item["name"], int(item.get("size_bytes") or 0), int(item.get("mtime_epoch") or 0)
                )
            except ValueError:
                logger.exception("Skipping local intake file with an unusable dedupe key: filename=%s", item["name"])
                continue
            dedupe_pairs.append((item, dedupe_key))

        async with SessionLocal() as db:
            dedupe_keys = [key for _, key in dedupe_pairs]
            existing_keys: set[str] = set()
            if dedupe_keys:
                existing_rows = (
                    await db.execute(
                        select(Document.filename).where(
                            and_(Document.filename.in_(dedupe_keys), Document.department_id == department_id)
                        )
                    )
                ).all()
                existing_keys = {row[0] for row in existing_rows}

        process_batch: list[tuple[dict, str]] = []
        for item, dedupe_key in dedupe_pairs:
            if dedupe_key in existing_keys:
                continue
            process_batch.append((item, dedupe_key))
            if len(process_batch) >= self.max_files_per_cycle:
                break

        logger.info(
            "Local intake batch prepared: department_id=%s candidates=%d stable=%d unprocessed=%d processing_now=%d max_per_cycle=%d",
            department_id,
            len(candidate_files),
            len(stable_files),
            max(0, len(dedupe_pairs) - len(existing_keys)),
            len(process_batch),
            self.max_files_per_cycle,
        )

        processed_count = 0
        skipped_count = len(candidate_files) - len(process_batch)
        failed_count = 0
        files_summary: list[dict[str, object]] = []
        access_passed = 0
        access_failed = 0
        access_manual = 0
        for index, (remote_file, dedupe_key) in enumerate(process_batch):
            file_id = remote_file["id"]
            filename = Path(remote_file["name"]).name
            total_files = max(1, len(process_batch))
            self._mark_pipeline_progress(
                department_id=department_id,
                filename=filename,
                progress=int((index / total_files) * 100),
            )
            try:
                with tempfile.TemporaryDirectory(prefix="server-intake-") as temp_dir:
                    local_path = Path(temp_dir) / f"{file_id}_{filename}"
                    await storage.download_file(file_id=file_id, local_path=local_path)
                    logger.info("File copied from local intake: file_id=%s filename=%s local_path=%s", file_id, filename, local_path)
                    result = await self._register_and_trigger_server(
                        file_path=local_path,
                        file_id=file_id,
                        dedupe_key=dedupe_key,
                        original_filename=filename,
                        department_id=department_id,
                        processed_folder=processed_folder,
                        output_success_folder=output_success_folder,
                        output_failure_folder=output_failure_folder,
                    )
                if result:
                    processed_count += 1
                    rp = str(result.get("report_path") or "")
                    summary = result.get("accessibility") or {"passed": 0, "failed": 0, "manual": 0}
                    files_summary.append(
                        {
                            "name": result.get("name", ""),
                            "status": result.get("status", ""),
                            "error": result.get("error", ""),
                            "output_stem": Scheduler._output_stem_from_report_path(rp),
                            "accessibility": summary,
                        }
                    )
                    access_passed += int(summary.get("passed", 0))
                    access_failed += int(summary.get("failed", 0))
                    access_manual += int(summary.get("manual", 0))
                else:
                    skipped_count += 1
            except OneDriveNotFoundError:
                failed_count += 1
                logger.error("Local intake file no longer exists: file_id=%s filename=%s", file_id, filename)
                files_summary.append(
                    {
                        "name": filename,
                        "status": DocumentStatus.FAILED.value,
                        "error": "File no longer exists in the intake folder",
                        "output_stem": "",
                    }
                )
            except OneDriveError:
                failed_count += 1
                logger.exception("Failed to copy/process local intake file: file_id=%s filename=%s", file_id, filename)
                files_summary.append(
                    {
                        "name": filename,
                        "status": DocumentStatus.FAILED.value,
                        "error": "Failed to copy/process local intake file",
                        "output_stem": "",
                    }
                )
            if index < len(process_batch) - 1 and self.processing_delay_seconds > 0:
                self._stop_event.wait(self.processing_delay_seconds)

        return {
            "processed": processed_count,
            "skipped": skipped_count,
            "failed": failed_count,
            "files": files_summary,
            "accessibility": {"passed": access_passed, "failed": access_failed, "manual": access_manual},
        }

    def _stable_server_candidates(self, department_id: str, items: list[dict]) -> list[dict]:
        """Only return items whose size and mtime have been unchanged for
        INTAKE_STABLE_SECONDS. Tracks each file by its storage id with an
        in-memory (size, mtime, first_seen_at) record and resets the timer
        if the file changes again. Ignores *.part/*.tmp/dotfiles are already
        filtered out by _is_processible_filename before this is called."""
        now = time.monotonic()
        watch = self._intake_watch.setdefault(department_id, {})
        seen_ids: set[str] = set()
        stable: list[dict] = []
        for item in items:
            file_id = item["id"]
            seen_ids.add(file_id)
            size = int(item.get("size_bytes") or 0)
            mtime = int(item.get("mtime_epoch") or 0)
            record = watch.get(file_id)
            if record is None or record["size"] != size or record["mtime"] != mtime:
                watch[file_id] = {"size": size, "mtime": mtime, "first_seen_at": now}
                continue
            if now - float(record["first_seen_at"]) >= settings.INTAKE_STABLE_SECONDS:
                stable.append(item)
        # Drop watch entries for files no longer listed, so memory doesn't grow unbounded.
        for stale_id in list(watch.keys()):
            if stale_id not in seen_ids:
                watch.pop(stale_id, None)
        return stable

    @staticmethod
    def _build_server_dedupe_key(filename: str, size_bytes: int, mtime_epoch: int) -> str:
        """Synthetic dedupe key for server mode: name + size + mtime (whole seconds).

        Reuses the same Document.filename column OneDrive's item id uses, so no
        schema change is needed. Whole-second mtime avoids filesystem/SFTP/move
        precision differences producing different keys for the same file. This
        key is ONLY for duplicate detection — the real LocalStorage file id is
        kept separate (see _register_and_trigger_server) for move/download calls,
        since it must stay resolvable to a path regardless of content changes.
        """
        key = f"{filename}|{size_bytes}|{mtime_epoch}"
        if len(key) > SERVER_DEDUPE_KEY_MAX_LENGTH:
            raise ValueError(
                f"Dedupe key too long for the documents.filename column "
                f"({len(key)} > {SERVER_DEDUPE_KEY_MAX_LENGTH} chars): filename={filename!r}"
            )
        return key

    async def _register_and_trigger_server(
        self,
        file_path: Path,
        file_id: str,
        dedupe_key: str,
        original_filename: str,
        *,
        department_id: str,
        processed_folder: str,
        output_success_folder: str,
        output_failure_folder: str,
    ) -> dict[str, str] | None:
        """Server-mode counterpart of _register_and_trigger_onedrive.

        Not a literal reuse of that function: there, the same parameter is both
        the dedupe key (Document.filename) and the file id passed to move_file.
        In server mode those must be different values (dedupe_key encodes
        name+size+mtime; file_id is the opaque, path-resolvable LocalStorage id),
        so this mirrors its structure with the two kept separate.
        """
        document: Document | None = None
        async with SessionLocal() as db:
            try:
                existing = (
                    await db.execute(
                        select(Document).where(
                            and_(Document.filename == dedupe_key, Document.department_id == department_id),
                        )
                    )
                ).scalars().first()
                if existing:
                    logger.info(
                        "Skipping file because it was already processed: filename=%s dedupe_key=%s document_id=%s.",
                        original_filename,
                        dedupe_key,
                        existing.id,
                    )
                    return {
                        "name": original_filename,
                        "status": existing.status.value,
                        "error": "This file was already processed earlier. It must change (name, size or modified time) to be reprocessed.",
                        "report_path": "",
                    }

                document = Document(filename=dedupe_key, status=DocumentStatus.UPLOADED, department_id=department_id)
                db.add(document)
                await db.commit()
                await db.refresh(document)
                logger.info(
                    "Created document for local intake file: document_id=%s dedupe_key=%s filename=%s",
                    document.id,
                    dedupe_key,
                    original_filename,
                )

                storage = get_storage(department_id, db=db)
                await storage.ensure_access()
                orchestrator = Orchestrator(db=db)
                result = await orchestrator.process_document(document_id=document.id, input_path=file_path)
                await storage.move_file(
                    file_id=file_id,
                    folder_path=processed_folder,
                    filename=original_filename,
                )
                logger.info("Local intake original moved to processed: file_id=%s filename=%s", file_id, original_filename)
                await self._upload_onedrive_outputs(
                    tagged_pdf_path=result["tagged_pdf_path"],
                    report_path=result["report_path"],
                    autotag_report_path=result.get("autotag_report_path"),
                    department_id=department_id,
                    output_success_folder=output_success_folder,
                )
                report_path = str(result.get("report_path") or "")
                summary = self._read_accessibility_summary(report_path) if report_path else {"passed": 0, "failed": 0, "manual": 0}
                logger.info("Processed local intake file successfully: file_id=%s document_id=%s", file_id, document.id)
                return {
                    "name": original_filename,
                    "status": DocumentStatus.COMPLETED.value,
                    "error": "",
                    "report_path": report_path,
                    "accessibility": summary,
                }
            except IntegrityError:
                await db.rollback()
                logger.info("Duplicate local intake document insert ignored: dedupe_key=%s", dedupe_key)
                return {"name": original_filename, "status": "SKIPPED", "error": "Duplicate insert ignored.", "report_path": ""}
            except OrchestratorError as exc:
                logger.exception("Processing failed for local intake file: file_id=%s filename=%s", file_id, original_filename)
                try:
                    # Fresh session (no db passed): the request session may be in a failed state here.
                    await get_storage(department_id).move_file(
                        file_id=file_id,
                        folder_path=output_failure_folder,
                        filename=original_filename,
                    )
                    logger.info("Local intake original moved to failure: file_id=%s filename=%s", file_id, original_filename)
                except OneDriveError:
                    logger.exception("Failed to move local intake original to failure: file_id=%s", file_id)
                failed_step = getattr(exc, "failed_step", "") or "unknown"
                progress_map = {"fetch": 5, "convert_to_pdf": 30, "precheck": 45, "auto_tag": 60, "check_accessibility": 80}
                self._record_failure(
                    department_id=department_id,
                    filename=original_filename,
                    failed_step=failed_step,
                    error=str(exc) or "Pipeline failed.",
                    progress=int(progress_map.get(failed_step, 40)),
                )
                return {
                    "name": original_filename,
                    "status": DocumentStatus.FAILED.value,
                    "error": str(exc) or "Pipeline failed.",
                    "report_path": "",
                    "accessibility": {"passed": 0, "failed": 0, "manual": 0},
                }
            except OneDriveError:
                if document:
                    document.status = DocumentStatus.FAILED
                    db.add(document)
                    await db.commit()
                logger.exception("Upload failed for local intake outputs: file_id=%s document_id=%s", file_id, document.id if document else "n/a")
                return {
                    "name": original_filename,
                    "status": DocumentStatus.FAILED.value,
                    "error": "Upload failed for local intake outputs.",
                    "report_path": "",
                    "accessibility": {"passed": 0, "failed": 0, "manual": 0},
                }

    @staticmethod
    def _format_duration(delta: timedelta) -> str:
        seconds = int(max(0, delta.total_seconds()))
        if seconds < 60:
            return f"{seconds}s"
        minutes, sec = divmod(seconds, 60)
        if minutes < 60:
            return f"{minutes}m {sec}s"
        hours, minutes = divmod(minutes, 60)
        return f"{hours}h {minutes}m {sec}s"

    @staticmethod
    def _output_stem_from_report_path(report_path: str) -> str:
        """Stem used for *_accessibility_report.json / OneDrive uploads (may differ from display file_name)."""
        if not report_path:
            return ""
        name = Path(report_path).name
        lower = name.lower()
        for suffix in ("_accessibility_report.json", "_report.json"):
            if lower.endswith(suffix.lower()):
                return name[: -len(suffix)]
        if lower.endswith(".accessibility-report.json"):
            return name[: -len(".accessibility-report.json")]
        return ""

    @staticmethod
    def _read_accessibility_summary(report_path: str) -> dict[str, int]:
        try:
            path = Path(report_path)
            if not path.exists():
                return {"passed": 0, "failed": 0, "manual": 0}
            raw = path.read_text(encoding="utf-8", errors="replace")
            payload = json.loads(raw)
            summary = payload.get("Summary") or {}
            passed = int(summary.get("Passed", 0)) + int(summary.get("Passed manually", 0))
            failed = int(summary.get("Failed", 0)) + int(summary.get("Failed manually", 0))
            manual = int(summary.get("Needs manual check", 0))
            return {"passed": passed, "failed": failed, "manual": manual}
        except Exception:
            logger.exception("Failed to parse accessibility report summary: path=%s", report_path)
            return {"passed": 0, "failed": 0, "manual": 0}

    @staticmethod
    async def _get_department_name(department_id: str | None) -> str:
        if not department_id:
            return "Default"
        async with SessionLocal() as db:
            name = (
                await db.execute(select(Department.name).where(Department.id == department_id))
            ).scalar_one_or_none()
        return (name or "").strip() or "Default"

    @staticmethod
    async def _get_notification_emails(department_id: str | None) -> list[str]:
        async with SessionLocal() as db:
            if department_id:
                rows = (
                    await db.execute(
                        select(DepartmentEmailMember.email)
                        .where(DepartmentEmailMember.department_id == department_id)
                        .order_by(DepartmentEmailMember.created_at.asc())
                    )
                ).all()
            else:
                rows = (await db.execute(select(EmailGroup.email).order_by(EmailGroup.created_at.asc()))).all()
            emails = [row[0].strip().lower() for row in rows if row and row[0]]
            return list(dict.fromkeys(emails))

    @staticmethod
    async def _create_pipeline_run(run_id: str, start_time: datetime, department_id: str | None = None) -> str:
        async with SessionLocal() as db:
            try:
                row = PipelineRun(
                    run_id=run_id,
                    start_time=start_time,
                    status=PipelineRunStatus.COMPLETED,
                    department_id=department_id,
                )
                db.add(row)
                await db.commit()
                await db.refresh(row)
                return row.id
            except Exception:
                await db.rollback()
                logger.exception("Failed to create pipeline run row: run_id=%s", run_id)
                return ""

    @staticmethod
    async def _store_pipeline_run_files(run_db_id: str, files_summary: list[dict[str, object]]) -> None:
        if not run_db_id or not files_summary:
            return
        async with SessionLocal() as db:
            try:
                for item in files_summary:
                    file_status = item.get("status")
                    status = PipelineRunStatus.COMPLETED if file_status == DocumentStatus.COMPLETED.value else PipelineRunStatus.FAILED
                    stem_val = str(item.get("output_stem") or "").strip() or None
                    accessibility = item.get("accessibility") or {}
                    db.add(
                        PipelineRunFile(
                            run_id=run_db_id,
                            file_name=str(item.get("name") or ""),
                            output_stem=stem_val,
                            status=status,
                            error_message=str(item.get("error") or ""),
                            accessibility_passed=int(accessibility.get("passed", 0)),
                            accessibility_failed=int(accessibility.get("failed", 0)),
                            accessibility_manual=int(accessibility.get("manual", 0)),
                        )
                    )
                await db.commit()
            except Exception:
                await db.rollback()
                logger.exception("Failed to store pipeline run file rows: run_db_id=%s", run_db_id)

    @staticmethod
    async def _finalize_pipeline_run(
        run_db_id: str,
        end_time: datetime,
        duration: str,
        total_files: int,
        success_count: int,
        failure_count: int,
        status: PipelineRunStatus,
    ) -> None:
        if not run_db_id:
            return
        async with SessionLocal() as db:
            try:
                row = (await db.execute(select(PipelineRun).where(PipelineRun.id == run_db_id))).scalars().first()
                if not row:
                    return
                row.end_time = end_time
                row.duration = duration
                row.total_files = int(total_files)
                row.success_count = int(success_count)
                row.failure_count = int(failure_count)
                row.status = status
                db.add(row)
                await db.commit()
            except Exception:
                await db.rollback()
                logger.exception("Failed to finalize pipeline run row: run_db_id=%s", run_db_id)

    def _maybe_send_eod_summary(self) -> None:
        asyncio.run(self._maybe_send_eod_summary_async())

    async def _maybe_send_eod_summary_async(self) -> None:
        async with SessionLocal() as db:
            try:
                settings_row = (
                    await db.execute(select(NotificationSettings).order_by(NotificationSettings.created_at.asc()))
                ).scalars().first()
                if not settings_row:
                    settings_row = NotificationSettings(eod_time="18:00", enabled=False)
                    db.add(settings_row)
                    await db.commit()
                    await db.refresh(settings_row)

                if not settings_row.enabled:
                    return

                now = datetime.now(ZoneInfo(settings.APP_TIMEZONE))
                current_hhmm = now.strftime("%H:%M")
                if current_hhmm != settings_row.eod_time:
                    return

                today = now.date()
                if settings_row.last_sent_date == today:
                    return

                day_start = datetime.combine(today, datetime.min.time())
                day_end = day_start + timedelta(days=1)
                dept_scope = getattr(settings_row, "department_id", None)
                run_base_filters = [PipelineRun.created_at >= day_start, PipelineRun.created_at < day_end]
                if dept_scope:
                    run_base_filters.append(PipelineRun.department_id == dept_scope)
                runs = (
                    await db.execute(
                        select(PipelineRun).where(*run_base_filters).order_by(PipelineRun.start_time.asc())
                    )
                ).scalars().all()
                total_runs = len(runs)
                total_files = sum(int(item.total_files or 0) for item in runs)
                total_success_files = sum(int(item.success_count or 0) for item in runs)
                total_failed_files = sum(int(item.failure_count or 0) for item in runs)
                total_success_runs = sum(1 for item in runs if item.status == PipelineRunStatus.COMPLETED)
                total_failed_runs = sum(1 for item in runs if item.status == PipelineRunStatus.FAILED)

                run_rows = [
                    {
                        "run_id": item.run_id,
                        "start_time": item.start_time,
                        "total_files": item.total_files,
                        "success_count": item.success_count,
                        "failure_count": item.failure_count,
                        "duration": item.duration,
                        "status": item.status.value,
                    }
                    for item in runs
                ]

                file_rows_result = (
                    await db.execute(
                        select(PipelineRun.run_id, PipelineRunFile)
                        .join(PipelineRun, PipelineRun.id == PipelineRunFile.run_id)
                        .where(*run_base_filters)
                        .order_by(PipelineRun.start_time.asc(), PipelineRunFile.created_at.asc())
                    )
                ).all()
                file_rows = [
                    {
                        "run_id": run_id,
                        "file_name": item.file_name,
                        "status": item.status.value,
                        "error_message": item.error_message,
                        "output_stem": item.output_stem or "",
                        "accessibility_passed": int(item.accessibility_passed or 0),
                        "accessibility_failed": int(item.accessibility_failed or 0),
                        "accessibility_manual": int(item.accessibility_manual or 0),
                        "created_at": item.created_at,
                    }
                    for run_id, item in file_rows_result
                ]

                failure_messages = (
                    await db.execute(
                        select(PipelineRunFile.error_message, func.count(PipelineRunFile.id))
                        .join(PipelineRun, PipelineRun.id == PipelineRunFile.run_id)
                        .where(
                            *run_base_filters,
                            PipelineRunFile.status == PipelineRunStatus.FAILED,
                            PipelineRunFile.error_message != "",
                        )
                        .group_by(PipelineRunFile.error_message)
                    )
                ).all()
                if failure_messages:
                    common_error = Counter({msg: count for msg, count in failure_messages}).most_common(1)[0][0]
                else:
                    common_error = ""

                payload = {
                    "date": today,
                    "runs": run_rows,
                    "totals": {
                        "runs": total_runs,
                        "files": total_files,
                        "success_runs": total_success_runs,
                        "failed_runs": total_failed_runs,
                        "success_files": total_success_files,
                        "failed_files": total_failed_files,
                    },
                    "common_error": common_error,
                }
                subject = f"📊 Daily Pipeline Summary | {today.isoformat()}"
                html_content = build_eod_summary_email(payload)
                attachment_name = f"daily_pipeline_summary_{today.isoformat()}.xlsx"
                attachment_bytes = self._build_eod_summary_xlsx(
                    report_date=today,
                    runs=run_rows,
                    files=file_rows,
                    totals={
                        "runs": total_runs,
                        "files": total_files,
                        "success_runs": total_success_runs,
                        "failed_runs": total_failed_runs,
                        "success_files": total_success_files,
                        "failed_files": total_failed_files,
                    },
                )
                recipients = await Scheduler._get_notification_emails(department_id=dept_scope)
                if not recipients:
                    logger.info("Skipping EOD summary email: no recipients")
                else:
                    for recipient in recipients:
                        await send_email(
                            to_email=recipient,
                            subject=subject,
                            html_content=html_content,
                            attachments=[
                                (
                                    attachment_name,
                                    attachment_bytes,
                                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                                )
                            ],
                        )
                    logger.info("EOD summary sent: date=%s recipients=%s", today.isoformat(), ",".join(recipients))

                settings_row.last_sent_date = today
                db.add(settings_row)
                await db.commit()
            except EmailServiceError:
                await db.rollback()
                logger.exception("Failed to send EOD summary email")
            except Exception:
                await db.rollback()
                logger.exception("Failed during EOD summary processing")

    @staticmethod
    def _build_eod_summary_xlsx(
        report_date: date,
        runs: list[dict[str, object]],
        files: list[dict[str, object]],
        totals: dict[str, int],
    ) -> bytes:
        workbook = Workbook()
        runs_sheet = workbook.active
        runs_sheet.title = "Runs"
        runs_sheet.append(["Run ID", "Time", "Duration", "Files", "Success", "Failed", "Status"])
        for run in runs:
            start_time_raw = run.get("start_time")
            if isinstance(start_time_raw, datetime):
                start_time_value = start_time_raw.isoformat()
            else:
                start_time_value = str(start_time_raw or "")
            runs_sheet.append(
                [
                    str(run.get("run_id") or ""),
                    start_time_value,
                    str(run.get("duration") or "-"),
                    int(run.get("total_files") or 0),
                    int(run.get("success_count") or 0),
                    int(run.get("failure_count") or 0),
                    str(run.get("status") or ""),
                ]
            )

        files_sheet = workbook.create_sheet("Files")
        files_sheet.append(
            [
                "Run ID",
                "File Name",
                "Status",
                "Error Message",
                "Output Stem",
                "Accessibility Passed",
                "Accessibility Failed",
                "Accessibility Manual",
                "Created At",
            ]
        )
        for item in files:
            created_at_raw = item.get("created_at")
            if isinstance(created_at_raw, datetime):
                created_at_value = created_at_raw.isoformat()
            else:
                created_at_value = str(created_at_raw or "")
            files_sheet.append(
                [
                    str(item.get("run_id") or ""),
                    str(item.get("file_name") or ""),
                    str(item.get("status") or ""),
                    str(item.get("error_message") or ""),
                    str(item.get("output_stem") or ""),
                    int(item.get("accessibility_passed") or 0),
                    int(item.get("accessibility_failed") or 0),
                    int(item.get("accessibility_manual") or 0),
                    created_at_value,
                ]
            )

        output = BytesIO()
        workbook.save(output)
        return output.getvalue()

    async def _upload_onedrive_outputs(
        self,
        tagged_pdf_path: str,
        report_path: str,
        autotag_report_path: str | None = None,
        *,
        department_id: str | None = None,
        output_success_folder: str | None = None,
    ) -> None:
        # Storage-agnostic despite the name: get_storage() below dispatches to whichever
        # backend is configured, so this is reused for server mode's output upload too.
        target_folder = output_success_folder or OUTPUT_SUCCESS_FOLDER
        tagged_path_obj = Path(tagged_pdf_path)
        report_path_obj = Path(report_path)
        department_name = await Scheduler._get_department_name(department_id)
        # No department_id -> the storage falls back to the latest connected token (legacy behaviour).
        storage = get_storage(department_id)
        await storage.upload_file(
            local_path=tagged_path_obj,
            folder_path=target_folder,
            filename=tagged_path_obj.name,
        )
        logger.info("Upload success to OneDrive: local=%s target_folder=%s", tagged_path_obj, target_folder)
        await storage.upload_file(
            local_path=report_path_obj,
            folder_path=target_folder,
            filename=report_path_obj.name,
        )
        logger.info("Upload success to OneDrive: local=%s target_folder=%s", report_path_obj, target_folder)
        if autotag_report_path:
            autotag_report_obj = Path(autotag_report_path)
            if autotag_report_obj.exists():
                stamp_department_metadata(autotag_report_obj, department_name)
                await storage.upload_file(
                    local_path=autotag_report_obj,
                    folder_path=target_folder,
                    filename=autotag_report_obj.name,
                )
                logger.info("Upload success to OneDrive: local=%s target_folder=%s", autotag_report_obj, target_folder)

    @staticmethod
    def _is_processible_file(path: Path) -> tuple[bool, str]:
        if not path.is_file():
            return False, "ignore"
        return Scheduler._is_processible_filename(path.name)

    @staticmethod
    def _is_processible_filename(name: str) -> tuple[bool, str]:
        if name.startswith(".") or name.startswith("~"):
            return False, "ignore"
        if Path(name).suffix.lower() in IGNORED_SUFFIXES:
            return False, "ignore"

        lower_name = name.lower()
        if any(lower_name.endswith(suffix) for suffix in GENERATED_ARTIFACT_SUFFIXES):
            return False, "generated"

        suffix = Path(name).suffix.lower()
        if suffix in DENIED_EXTENSIONS:
            return False, "invalid"
        if suffix not in ALLOWED_INPUT_EXTENSIONS:
            return False, "invalid"
        return True, "valid"

