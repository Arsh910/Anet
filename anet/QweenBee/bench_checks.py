"""
bench_checks.py — deterministic correctness checks for bench tasks.

A task may carry `checks`; the run passes only if every check passes. Types:

    reply_regex  {pattern}         the final reply matches (case-insensitive)
    file_regex   {path, pattern}   <work>/<path> exists and its text matches
                                   (multiline, case-insensitive)
    python       {code}            the snippet exits 0 when run with cwd=<work>
                                   — hidden tests of the code the agent wrote

`{work}` in a prompt is the per-run scratch directory. `setup` maps relative
paths to file contents written there before the run.

Tasks without checks are reported as unchecked (pass=None), never as passing:
"no exception" is not evidence of a correct answer.
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

_PY_TIMEOUT = 60


def prepare(task: dict, work: Path) -> str:
    """Write the task's setup files into `work` and return its rendered prompt."""
    for rel, content in (task.get("setup") or {}).items():
        p = work / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    return task["prompt"].replace("{work}", work.as_posix())


def _one(check: dict, reply: str, work: Path) -> tuple[bool, str]:
    kind = check.get("type")
    if kind == "reply_regex":
        ok = re.search(check["pattern"], reply or "", re.IGNORECASE | re.MULTILINE) is not None
        return ok, "" if ok else f"reply lacks /{check['pattern']}/"
    if kind == "file_regex":
        p = work / check["path"]
        if not p.is_file():
            return False, f"missing file {check['path']}"
        text = p.read_text(encoding="utf-8", errors="replace")
        ok = re.search(check["pattern"], text, re.IGNORECASE | re.MULTILINE) is not None
        return ok, "" if ok else f"{check['path']} lacks /{check['pattern']}/ (got {text[:80]!r})"
    if kind == "python":
        try:
            proc = subprocess.run([sys.executable, "-c", check["code"]], cwd=str(work),
                                  capture_output=True, text=True, timeout=_PY_TIMEOUT)
        except subprocess.TimeoutExpired:
            return False, "python check timed out"
        if proc.returncode == 0:
            return True, ""
        tail = (proc.stderr or proc.stdout).strip().splitlines()[-1:] or ["exit != 0"]
        return False, f"python check failed: {tail[0][:200]}"
    return False, f"unknown check type {kind!r}"


def evaluate(task: dict, reply: str, work: Path) -> tuple[bool | None, list[str]]:
    """(passed, failure notes). passed is None when the task has no checks."""
    checks = task.get("checks") or []
    if not checks:
        return None, []
    notes = []
    for c in checks:
        ok, note = _one(c, reply, work)
        if not ok:
            notes.append(note)
    return not notes, notes
