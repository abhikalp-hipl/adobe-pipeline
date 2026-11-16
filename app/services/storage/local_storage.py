import logging
import mimetypes
import os
import shutil
from base64 import urlsafe_b64decode, urlsafe_b64encode
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.services.storage.onedrive import OneDriveError, OneDriveNotFoundError
from app.services.storage.validation import StoragePathError, sanitize_filename, validate_folder_name

logger = logging.getLogger(__name__)


class LocalStorage:
    """
    Local-filesystem implementation of the storage interface (see ``app.services.storage``).

    Layout: ``STORAGE_ROOT/<department_id>/<folder>``, where ``<folder>`` is the
    department's configured folder name (``DepartmentConfig.intake_folder`` etc.),
    already validated by ``validate_folder_name`` at config-save time and
    re-validated here defensively.

    File ids are opaque: base64url of ``"<folder>\\x00<filename>"``, decoded
    server-side. Every path is resolved with ``Path.resolve()`` and checked with
    ``is_relative_to()`` against the department root before any filesystem
    operation, so a crafted id can never escape ``STORAGE_ROOT/<department_id>``.

    Errors use the existing ``OneDriveError`` / ``OneDriveNotFoundError`` classes
    (shared storage error types, kept as-is rather than renamed).

    ``db`` is accepted for signature parity with ``OneDriveStorage`` (local
    storage needs no DB-backed token lookup) and is otherwise unused.
    """

    def __init__(self, department_id: str | None = None, db: AsyncSession | None = None) -> None:
        if not department_id:
            raise OneDriveError("STORAGE_BACKEND=server requires a department_id for every storage operation.")
        if not settings.STORAGE_ROOT:
            raise OneDriveError("STORAGE_ROOT is not configured.")
        self.department_id = department_id
        self._db = db
        self._root = Path(settings.STORAGE_ROOT).resolve()
        self._dept_root = (self._root / department_id).resolve()
        if not self._dept_root.is_relative_to(self._root):
            raise OneDriveError("Invalid department id.")

    # ---- Storage protocol ---------------------------------------------------

    async def ensure_access(self) -> None:
        return None

    async def ensure_pipeline_folders(
        self,
        *,
        intake_folder: str | None = None,
        processed_folder: str | None = None,
        output_success_folder: str | None = None,
        output_failure_folder: str | None = None,
    ) -> None:
        self._dept_root.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self._dept_root, 0o750)
        except OSError:
            pass

        # Intake is group-writable (setgid) so a restricted SFTP group can drop files there
        # without being in every other department folder; see the deployment doc for the
        # chgrp/chmod commands needed to actually grant that group access.
        specs = (
            ("intake", intake_folder, 0o2770),
            ("processed", processed_folder, 0o750),
            ("output_success", output_success_folder, 0o750),
            ("output_failure", output_failure_folder, 0o750),
        )
        for folder_key, folder_name, leaf_mode in specs:
            if not folder_name:
                continue
            try:
                safe_folder = validate_folder_name(folder_name)
            except StoragePathError as exc:
                logger.warning(
                    "Skipping %s folder for department_id=%s: invalid folder name %r (%s)",
                    folder_key, self.department_id, folder_name, exc,
                )
                continue
            path = (self._dept_root / safe_folder).resolve()
            if not path.is_relative_to(self._dept_root):
                logger.warning(
                    "Skipping %s folder for department_id=%s: %r escapes the department's storage root",
                    folder_key, self.department_id, folder_name,
                )
                continue
            self._mkdir_with_mode(path, leaf_mode)

    async def list_files(self, folder_path: str) -> list[dict]:
        folder_root, _safe_folder = self._folder_root(folder_path)
        if not folder_root.exists():
            return []
        items: list[dict] = []
        for entry in sorted(folder_root.iterdir(), key=lambda p: p.name.lower()):
            # Checked before is_file()/stat(), both of which follow symlinks: a symlink
            # planted here (an SFTP user has write access to intake) must never be listed
            # or processed, since its target's metadata would otherwise leak.
            if entry.is_symlink():
                continue
            if not entry.is_file():
                continue
            try:
                stat = entry.stat()
            except OSError:
                continue
            mime_type, _ = mimetypes.guess_type(entry.name)
            items.append(
                {
                    "id": self._encode_id(_safe_folder, entry.name),
                    "name": entry.name,
                    "type": "file",
                    "mime_type": mime_type or "application/octet-stream",
                    "last_modified": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(),
                    "size_bytes": stat.st_size,
                    # Not part of the Storage protocol; used only by the intake stability check.
                    "mtime_epoch": int(stat.st_mtime),
                }
            )
        return items

    async def get_item_metadata(self, file_id: str) -> dict:
        path = self._path_for_id(file_id)
        stat = path.stat()
        mime_type, _ = mimetypes.guess_type(path.name)
        return {
            "id": file_id,
            "name": path.name,
            "file": {"mimeType": mime_type or "application/octet-stream"},
            "size": stat.st_size,
            "lastModifiedDateTime": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(),
        }

    async def get_file_content(self, file_id: str) -> bytes:
        path = self._path_for_id(file_id)
        try:
            return path.read_bytes()
        except OSError as exc:
            raise OneDriveError(f"Failed to read file: {path.name}") from exc

    async def get_file_content_as_pdf(self, file_id: str) -> bytes:
        # The route layer already blocks DOC/DOCX preview in server mode with a clearer
        # message; this is a defensive fallback in case it's ever called directly.
        raise OneDriveError("DOC/DOCX preview conversion is not available when STORAGE_BACKEND=server.")

    async def download_file(self, file_id: str, local_path: str | Path) -> Path:
        source = self._path_for_id(file_id)
        destination = Path(local_path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copyfile(source, destination)
        except OSError as exc:
            raise OneDriveError(f"Failed to copy file to '{destination}'.") from exc
        return destination

    async def upload_file(self, local_path: str | Path, folder_path: str, filename: str) -> dict:
        source = Path(local_path)
        if not source.exists():
            raise OneDriveNotFoundError(f"Upload source file not found: {source}")
        folder_root, safe_folder = self._folder_root(folder_path)
        self._mkdir_with_mode(folder_root, 0o750)
        destination = self._resolve_in(folder_root, safe_folder, filename)
        try:
            shutil.copyfile(source, destination)
        except OSError as exc:
            raise OneDriveError(f"Failed to write uploaded file to '{destination}'.") from exc
        return {"id": self._encode_id(safe_folder, destination.name), "name": destination.name}

    async def move_file(self, file_id: str, folder_path: str, filename: str | None = None) -> dict:
        source = self._path_for_id(file_id)
        target_name = filename or source.name
        folder_root, safe_folder = self._folder_root(folder_path)
        self._mkdir_with_mode(folder_root, 0o750)
        try:
            safe_name = sanitize_filename(target_name)
        except StoragePathError as exc:
            raise OneDriveNotFoundError(str(exc)) from exc
        # Never overwrite an existing file in processed/failure: add a numeric suffix instead.
        destination = self._unique_destination(folder_root, safe_name)
        if not destination.is_relative_to(folder_root):
            raise OneDriveNotFoundError("Resolved path escapes the configured folder.")
        try:
            shutil.move(str(source), str(destination))
        except OSError as exc:
            raise OneDriveError(f"Failed to move file to '{destination}'.") from exc
        return {"id": self._encode_id(safe_folder, destination.name), "name": destination.name}

    def prepare_intake_upload(self, folder_path: str, filename: str) -> tuple[Path, Path]:
        """Resolve where a browser-uploaded file should land in ``folder_path``.

        Returns ``(temp_path, final_path)``: ``final_path`` never collides with an
        existing file (a numeric suffix is added instead, same as ``move_file``),
        and ``temp_path`` is a hidden ``.part`` name next to it in the same
        directory, so the intake poller (which already ignores dotfiles and
        ``*.part``) never sees a partial upload, and the eventual rename is a
        same-filesystem, near-atomic operation. The caller streams the upload
        into ``temp_path`` and renames it to ``final_path`` once complete.
        """
        folder_root, _safe_folder = self._folder_root(folder_path)
        self._mkdir_with_mode(folder_root, 0o2770)
        try:
            safe_name = sanitize_filename(filename)
        except StoragePathError as exc:
            raise OneDriveNotFoundError(str(exc)) from exc
        final_path = self._unique_destination(folder_root, safe_name)
        temp_path = folder_root / f".{final_path.name}.part"
        return temp_path, final_path

    # ---- internals ------------------------------------------------------------

    @staticmethod
    def _unique_destination(folder_root: Path, filename: str) -> Path:
        """Return a path for ``filename`` under ``folder_root`` that doesn't already
        exist, appending "_1", "_2", ... before the extension if it does."""
        candidate = folder_root / filename
        if not candidate.exists():
            return candidate
        stem = Path(filename).stem
        suffix = Path(filename).suffix
        counter = 1
        while True:
            candidate = folder_root / f"{stem}_{counter}{suffix}"
            if not candidate.exists():
                return candidate
            counter += 1

    def _folder_root(self, folder_path: str) -> tuple[Path, str]:
        try:
            safe_folder = validate_folder_name(folder_path)
        except StoragePathError as exc:
            raise OneDriveNotFoundError(str(exc)) from exc
        folder_root = (self._dept_root / safe_folder).resolve()
        if not folder_root.is_relative_to(self._dept_root):
            raise OneDriveNotFoundError("Folder escapes the department's storage root.")
        return folder_root, safe_folder

    def _resolve_in(self, folder_root: Path, safe_folder: str, filename: str) -> Path:
        try:
            safe_name = sanitize_filename(filename)
        except StoragePathError as exc:
            raise OneDriveNotFoundError(str(exc)) from exc
        candidate = (folder_root / safe_name).resolve()
        if not candidate.is_relative_to(folder_root):
            raise OneDriveNotFoundError("Resolved path escapes the configured folder.")
        return candidate

    def _resolve(self, folder_path: str, filename: str) -> Path:
        folder_root, safe_folder = self._folder_root(folder_path)
        return self._resolve_in(folder_root, safe_folder, filename)

    def _path_for_id(self, file_id: str) -> Path:
        folder_path, filename = self._decode_id(file_id)
        path = self._resolve(folder_path, filename)
        if not path.exists():
            raise OneDriveNotFoundError(f"File not found: {file_id}")
        return path

    @staticmethod
    def _mkdir_with_mode(path: Path, leaf_mode: int) -> None:
        """Create ``path`` (and any missing parents) and chmod the leaf to
        ``leaf_mode``, ignoring the process umask. Intermediate segments (for a
        multi-segment folder name like "AdobePipeline/intake") keep whatever
        mode ``mkdir`` gives them; access is still blocked above them by the
        department root's own 0o750, which has no "other" permissions."""
        path.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(path, leaf_mode)
        except OSError:
            pass

    @staticmethod
    def _encode_id(folder_path: str, filename: str) -> str:
        raw = f"{folder_path}\x00{filename}".encode("utf-8")
        return urlsafe_b64encode(raw).decode("ascii").rstrip("=")

    @staticmethod
    def _decode_id(file_id: str) -> tuple[str, str]:
        padded = file_id + "=" * (-len(file_id) % 4)
        try:
            raw = urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
        except (ValueError, UnicodeDecodeError) as exc:
            raise OneDriveNotFoundError("Malformed file id.") from exc
        folder_path, sep, filename = raw.partition("\x00")
        if not sep or not folder_path or not filename:
            raise OneDriveNotFoundError("Malformed file id.")
        return folder_path, filename
