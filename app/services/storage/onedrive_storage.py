from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.database import SessionLocal
from app.services.auth.microsoft_auth import MicrosoftAuthService
from app.services.storage.onedrive import OneDriveClient, ensure_pipeline_folders


class OneDriveStorage:
    """
    OneDrive implementation of the storage interface (see ``app.services.storage``).

    Wraps ``OneDriveClient`` and fetches a valid Microsoft access token for the
    department on every call, so callers never deal with tokens. Errors are the
    same as before: ``MicrosoftAuthError`` for token problems and the existing
    ``OneDriveError`` / ``OneDriveNotFoundError`` for Graph problems.

    ``db`` is optional. When given it is used for the token lookup/refresh (the
    routes pass their request session); otherwise a short-lived session is opened
    per call (what the scheduler did). With no ``department_id`` the legacy
    "latest connected token" fallback is used.
    """

    def __init__(self, department_id: str | None = None, db: AsyncSession | None = None) -> None:
        self.department_id = department_id
        self._db = db
        self._client = OneDriveClient()
        self._auth_service: MicrosoftAuthService | None = None

    async def _token(self) -> str:
        if self._auth_service is None:
            self._auth_service = MicrosoftAuthService()
        if self._db is not None:
            return await self._token_for(self._db)
        async with SessionLocal() as db:
            return await self._token_for(db)

    async def _token_for(self, db: AsyncSession) -> str:
        assert self._auth_service is not None
        if self.department_id:
            return await self._auth_service.get_valid_token_for_dept(db, self.department_id)
        return await self._auth_service.get_valid_access_token(db=db)

    async def ensure_access(self) -> None:
        await self._token()

    async def ensure_pipeline_folders(
        self,
        *,
        intake_folder: str | None = None,
        processed_folder: str | None = None,
        output_success_folder: str | None = None,
        output_failure_folder: str | None = None,
    ) -> None:
        await ensure_pipeline_folders(
            await self._token(),
            intake_folder=intake_folder,
            processed_folder=processed_folder,
            output_success_folder=output_success_folder,
            output_failure_folder=output_failure_folder,
        )

    async def list_files(self, folder_path: str) -> list[dict]:
        return await self._client.list_files(access_token=await self._token(), folder_path=folder_path)

    async def get_item_metadata(self, file_id: str) -> dict:
        return await self._client.get_item_metadata(access_token=await self._token(), file_id=file_id)

    async def get_file_content(self, file_id: str) -> bytes:
        return await self._client.get_file_content(access_token=await self._token(), file_id=file_id)

    async def get_file_content_as_pdf(self, file_id: str) -> bytes:
        return await self._client.get_file_content_as_pdf(access_token=await self._token(), file_id=file_id)

    async def download_file(self, file_id: str, local_path: str | Path) -> Path:
        return await self._client.download_file(
            access_token=await self._token(),
            file_id=file_id,
            local_path=local_path,
        )

    async def upload_file(self, local_path: str | Path, folder_path: str, filename: str) -> dict:
        return await self._client.upload_file(
            access_token=await self._token(),
            local_path=local_path,
            folder_path=folder_path,
            filename=filename,
        )

    async def move_file(self, file_id: str, folder_path: str, filename: str | None = None) -> dict:
        return await self._client.move_file(
            access_token=await self._token(),
            file_id=file_id,
            folder_path=folder_path,
            filename=filename,
        )
