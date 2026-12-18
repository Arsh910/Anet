"""
file_changes.py — what a tool call did to a file, for showing to the user.

The agent loops call before() just before a tool runs and after() just after it.
The resulting FileChange goes to the on_output callback (the CLI draws it). It is
never added to the tool result, so showing a change costs the model no tokens.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

_MAX_BYTES = 2_000_000      # bigger files aren't worth reading twice to preview


@dataclass(frozen=True)
class FileChange:
    path: str
    before: str | None      # None: the file did not exist
    after: str


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def before(tool: str | None, args: dict) -> tuple[Path, str | None] | None:
    """The target file as it is now, or None when this call writes no text file
    (or it can't be previewed). Never raises: a preview must not break a tool."""
    if tool != "edit_tool" and not (tool == "file_tool" and args.get("action") == "write_file"):
        return None
    try:
        raw = str(args.get("path") or "").strip()
        if not raw:
            return None
        path = Path(raw).absolute()
        if not path.exists():
            return path, None
        if not path.is_file() or path.stat().st_size > _MAX_BYTES:
            return None
        return path, _read(path)
    except (OSError, ValueError):
        return None


def after(snapshot: tuple[Path, str | None] | None, result: object) -> FileChange | None:
    """The change the call made, or None if it failed or changed nothing."""
    if snapshot is None or (isinstance(result, dict) and "error" in result):
        return None
    path, old = snapshot
    try:
        if not path.is_file() or path.stat().st_size > _MAX_BYTES:
            return None
        new = _read(path)
    except OSError:
        return None
    return None if new == old else FileChange(str(path), old, new)
