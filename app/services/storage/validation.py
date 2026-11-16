"""Shared validation for department-configured storage folder names and filenames.

Used by the admin/department config endpoints (so a bad folder name is rejected
at save time) and defensively again inside ``LocalStorage`` (so a path can never
escape ``STORAGE_ROOT`` regardless of when the config row was written).
"""

import re
from pathlib import Path

# Blocklist, not an ASCII allow-list: real OneDrive folder names routinely contain
# Unicode letters, apostrophes and "&", none of which are path-dangerous. What's
# actually forbidden is a small, fixed set: characters Windows/NTFS reject outright,
# control characters, and the path-structural characters (/, \, drive letters, "..").
_FORBIDDEN_CHARS = set('<>:"|?*')
_RESERVED_WINDOWS_STEMS = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
_MAX_SEGMENT_LENGTH = 255
_MAX_FOLDER_LENGTH = 500


class StoragePathError(ValueError):
    """Raised when a folder name or filename fails validation.

    Subclasses ``ValueError`` so it doubles as a Pydantic field-validator error.
    """


def _has_control_chars(segment: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in segment)


def validate_folder_name(name: str) -> str:
    """Validate a department-configured storage folder name.

    Accepts "/"-separated relative segments (e.g. ``"AdobePipeline/intake"``)
    containing any Unicode letters, spaces, or "&'()-_." — real OneDrive folder
    names are not restricted to ASCII. Rejects only what is actually
    path-dangerous: absolute paths, drive letters, backslashes, "." / ".." /
    empty segments, control characters (including NUL), and the characters
    Windows/NTFS forbid outright (``< > : " | ? *``). Returns the name,
    unchanged but for stripped whitespace.
    """
    candidate = (name or "").strip()
    if not candidate:
        raise StoragePathError("Folder name must not be empty.")
    if len(candidate) > _MAX_FOLDER_LENGTH:
        raise StoragePathError(f"Folder name is too long (max {_MAX_FOLDER_LENGTH} characters): {name!r}")
    if "\\" in candidate:
        raise StoragePathError(f"Folder name must use '/' as a separator, not '\\\\': {name!r}")
    if candidate.startswith("/") or candidate.endswith("/"):
        raise StoragePathError(f"Folder name must not start or end with '/': {name!r}")
    if re.match(r"^[A-Za-z]:", candidate):
        raise StoragePathError(f"Folder name must not include a drive letter: {name!r}")

    clean_segments: list[str] = []
    for segment in candidate.split("/"):
        if not segment.strip() or segment in (".", ".."):
            raise StoragePathError(f"Folder name must not contain '.', '..' or empty segments: {name!r}")
        if len(segment) > _MAX_SEGMENT_LENGTH:
            raise StoragePathError(f"Folder name segment is too long (max {_MAX_SEGMENT_LENGTH} characters): {segment!r}")
        if _has_control_chars(segment):
            raise StoragePathError(f"Folder name segment contains control characters: {segment!r}")
        forbidden = _FORBIDDEN_CHARS.intersection(segment)
        if forbidden:
            raise StoragePathError(
                f"Folder name segment contains forbidden characters {sorted(forbidden)!r}: {segment!r}"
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
