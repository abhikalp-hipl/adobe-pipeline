"""Shared validation for department-configured storage folder names and filenames.

Used by the admin/department config endpoints (so a bad folder name is rejected
at save time) and defensively again inside ``LocalStorage`` (so a path can never
escape ``STORAGE_ROOT`` regardless of when the config row was written).
"""

import re
from pathlib import Path

_SEGMENT_RE = re.compile(r"^[A-Za-z0-9 _.()\-]+$")
_RESERVED_WINDOWS_STEMS = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


class StoragePathError(ValueError):
    """Raised when a folder name or filename fails validation.

    Subclasses ``ValueError`` so it doubles as a Pydantic field-validator error.
    """


def validate_folder_name(name: str) -> str:
    """Validate a department-configured storage folder name.

    Accepts "/"-separated relative segments (e.g. ``"AdobePipeline/intake"``).
    Rejects absolute paths, drive letters, backslashes, and "." / ".." / empty
    segments or anything outside a conservative allow-listed character set.
    Returns the name, unchanged but for stripped whitespace.
    """
    candidate = (name or "").strip()
    if not candidate:
        raise StoragePathError("Folder name must not be empty.")
    if "\\" in candidate:
        raise StoragePathError(f"Folder name must use '/' as a separator, not '\\\\': {name!r}")
    if candidate.startswith("/"):
        raise StoragePathError(f"Folder name must be relative, not absolute: {name!r}")
    if re.match(r"^[A-Za-z]:", candidate):
        raise StoragePathError(f"Folder name must not include a drive letter: {name!r}")

    clean_segments: list[str] = []
    for segment in candidate.split("/"):
        if segment in ("", ".", ".."):
            raise StoragePathError(f"Folder name must not contain '.', '..' or empty segments: {name!r}")
        if not _SEGMENT_RE.match(segment):
            raise StoragePathError(
                f"Folder name segment contains unsupported characters: {segment!r} "
                "(allowed: letters, digits, space, '_', '.', '-', '(', ')')"
            )
        clean_segments.append(segment)
    return "/".join(clean_segments)


def sanitize_filename(name: str) -> str:
    """Reduce an arbitrary filename to a safe basename for local storage.

    Strips any directory component, control characters, and rejects reserved
    Windows device names (the app may run on a Windows deployment target).
    """
    candidate = Path((name or "").strip()).name
    candidate = "".join(ch for ch in candidate if ch.isprintable())
    candidate = candidate.strip().strip(".")
    if not candidate:
        raise StoragePathError(f"Filename is empty after sanitization: {name!r}")
    stem = candidate.rsplit(".", 1)[0].upper()
    if stem in _RESERVED_WINDOWS_STEMS:
        raise StoragePathError(f"Filename uses a reserved device name: {name!r}")
    return candidate
