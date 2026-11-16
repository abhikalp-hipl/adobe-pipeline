"""Storage backends.

Call sites use ``get_storage(department_id)`` and the ``Storage`` interface below;
they never build OneDrive clients or fetch Microsoft tokens themselves.
"""

from pathlib import Path
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings


class Storage(Protocol):
    """Operations the pipeline and API need from a file store.

    Errors: ``OneDriveNotFoundError`` / ``OneDriveError`` (kept as the common
    storage error types for now). ``get_item_metadata`` returns a Graph-shaped
    dict (``name``, ``file.mimeType``).
    """

    async def ensure_access(self) -> None:
        """Raise early (e.g. ``MicrosoftAuthError``) if the backend is not usable."""

    async def ensure_pipeline_folders(
        self,
        *,
        intake_folder: str | None = None,
        processed_folder: str | None = None,
        output_success_folder: str | None = None,
        output_failure_folder: str | None = None,
    ) -> None: ...

    async def list_files(self, folder_path: str) -> list[dict]: ...

    async def get_item_metadata(self, file_id: str) -> dict: ...

    async def get_file_content(self, file_id: str) -> bytes: ...

    async def get_file_content_as_pdf(self, file_id: str) -> bytes: ...

    async def download_file(self, file_id: str, local_path: str | Path) -> Path: ...

    async def upload_file(self, local_path: str | Path, folder_path: str, filename: str) -> dict: ...

    async def move_file(self, file_id: str, folder_path: str, filename: str | None = None) -> dict: ...


def get_storage(department_id: str | None = None, *, db: AsyncSession | None = None) -> Storage:
    """Return the storage backend selected by ``STORAGE_BACKEND``.

    ``db`` is an optional session reused for token lookups (OneDrive); without it
    a short-lived session is opened per call.
    """
    backend = settings.STORAGE_BACKEND
    if backend == "onedrive":
        from app.services.storage.onedrive_storage import OneDriveStorage

        return OneDriveStorage(department_id=department_id, db=db)
    if backend == "server":
        from app.services.storage.local_storage import LocalStorage

        return LocalStorage(department_id=department_id, db=db)
    raise ValueError(f"Unknown STORAGE_BACKEND '{backend}'. Expected 'onedrive' or 'server'.")
