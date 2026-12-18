"""
diff_view.py — how a file change looks in the terminal.

    ⎿ Updated src/camera.js  +1 -1
       297    const a = 1;
       298 -  old line                    (dark red row)
       298 +  new line                    (dark green row)

One renderable serves both the record printed after an edit and the body of the
permission card. It lays itself out when rendered, so a window resize (reflow.py)
re-wraps it at the new width.
"""
from __future__ import annotations

import difflib
import os
import re
from pathlib import Path

from rich.style import Style
from rich.syntax import Syntax
from rich.text import Span, Text

_CONTEXT = 2            # unchanged lines kept around each change
_MAX_ROWS = 40          # diff lines shown before "… +N lines"
_MAX_NEW_FILE = 10      # lines of a brand new file shown
_MAX_WRAP = 4           # screen lines one very long code line may take
_LOOKBACK = 300         # lines above a change read so strings/comments colour right
_MAX_CHARS = 2000       # longest code line highlighted (minified files)

# Anything that could move the cursor or recolour the terminal.
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")

_DARK = {"syntax": "ansi_dark", "fg": "#ffffff", "+": "#02330a", "-": "#420d10",
         "+sign": "#4ade80", "-sign": "#f87171"}
_LIGHT = {"syntax": "ansi_light", "fg": "#000000", "+": "#d3f5d8", "-": "#fbdcdc",
          "+sign": "#15803d", "-sign": "#b91c1c"}


def _colors() -> dict:
    """Dark unless the terminal says its background is light (COLORFGBG "0;15").
    Changed rows set their own text colour, so they stay readable either way."""
    bg = os.environ.get("COLORFGBG", "").rsplit(";", 1)[-1]
    return _LIGHT if bg in ("7", "15") else _DARK


def _lines(text: str) -> list[str]:
    """Split on newlines only, so the numbers match what an editor shows."""
    text = text.replace("\r\n", "\n")
    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()
    return lines


def _clean(line: str) -> str:
    if len(line) > _MAX_CHARS:
        line = line[:_MAX_CHARS] + "…"
    return _CONTROL.sub("·", line.expandtabs(4))


def short_path(path: str) -> str:
    """Relative to the working folder when inside it, else as given."""
    try:
        return str(Path(path).relative_to(Path.cwd()))
    except (ValueError, OSError):
        return str(path)


def _opcodes(old: list[str], new: list[str]):
    """Changed ranges as (i1, i2, j1, j2). The shared start and end are skipped
    first, which keeps a small edit in a big file instant."""
    lo, end = 0, min(len(old), len(new))
    while lo < end and old[lo] == new[lo]:
        lo += 1
    tail = 0
    while tail < end - lo and old[-1 - tail] == new[-1 - tail]:
        tail += 1
    sm = difflib.SequenceMatcher(None, old[lo:len(old) - tail], new[lo:len(new) - tail])
    return [(lo + i1, lo + i2, lo + j1, lo + j2)
            for tag, i1, i2, j1, j2 in sm.get_opcodes() if tag != "equal"]


class DiffView:
    """`header`: "record" (⎿ Updated path +1 -1) or "card" (path +1 -1).
    `numbers=False` when the real position in the file isn't known."""

    def __init__(self, path: str, before: str | None, after: str, *,
                 header: str = "record", max_rows: int = _MAX_ROWS, numbers: bool = True):
        self.full_path = path
        self.path = short_path(path)
        self.header = header
        self.numbers = numbers
        self.created = before is None
        old, new = _lines(before or ""), _lines(after)
        # (sign, line index in its own side) — None marks a gap between changes.
        rows: list[tuple[str, int] | None] = []
        if self.created:
            rows = [(" ", j) for j in range(len(new))]
            max_rows = min(max_rows, _MAX_NEW_FILE)
            self.added, self.removed = len(new), 0
        else:
            ops = _opcodes(old, new)
            self.added = sum(j2 - j1 for _, _, j1, j2 in ops)
            self.removed = sum(i2 - i1 for i1, i2, _, _ in ops)
            shown = 0                          # new-side lines already covered
            for n, (i1, i2, j1, j2) in enumerate(ops):
                start = max(shown, j1 - _CONTEXT)
                if n and start > shown:
                    rows.append(None)
                rows += [(" ", j) for j in range(start, j1)]
                rows += [("-", i) for i in range(i1, i2)]
                rows += [("+", j) for j in range(j1, j2)]
                limit = ops[n + 1][2] if n + 1 < len(ops) else len(new)
                shown = min(j2 + _CONTEXT, limit)
                rows += [(" ", j) for j in range(j2, shown)]
        self.hidden = sum(r is not None for r in rows[max_rows:])
        self.rows = rows[:max_rows]
        while self.rows and self.rows[-1] is None:
            self.rows.pop()
        self._code = {
            "-": self._highlight(old, [r[1] for r in self.rows if r and r[0] == "-"]),
            "+": self._highlight(new, [r[1] for r in self.rows if r and r[0] != "-"]),
        }

    def to_dict(self) -> dict:
        """The drawn change as JSON data (just the rows shown, not the files), so
        a resumed session can show it again. See from_dict."""
        def row(r):
            if r is None:
                return None
            code = self._code["-" if r[0] == "-" else "+"][r[1]]
            return [r[0], r[1], code.plain,
                    [[s.start, s.end, str(s.style)] for s in code.spans]]
        return {"path": self.full_path, "created": self.created, "added": self.added,
                "removed": self.removed, "hidden": self.hidden,
                "rows": [row(r) for r in self.rows]}

    @classmethod
    def from_dict(cls, d: dict) -> "DiffView":
        view = cls(str(d["path"]), None if d["created"] else "", "")
        view.added, view.removed, view.hidden = int(d["added"]), int(d["removed"]), int(d["hidden"])
        for r in d["rows"]:
            if r is None:
                view.rows.append(None)
                continue
            sign, i, plain, spans = r
            view.rows.append((sign, int(i)))
            view._code["-" if sign == "-" else "+"][int(i)] = Text(
                _clean(plain), spans=[Span(a, b, style) for a, b, style in spans])
        return view

    def _highlight(self, lines: list[str], wanted: list[int]) -> dict[int, Text]:
        """{line index: coloured Text}. Colours whole runs, not single lines, so
        the inside of a multi-line string or comment is recognised as one."""
        out: dict[int, Text] = {}
        runs: list[list[int]] = []
        for i in wanted:
            if runs and i - runs[-1][1] <= _LOOKBACK:
                runs[-1][1] = i
            else:
                runs.append([i, i])
        for first, last in runs:
            start = max(0, first - _LOOKBACK)
            chunk = [_clean(l) for l in lines[start:last + 1]]
            try:
                code = "\n".join(chunk)
                lexer = Syntax.guess_lexer(self.path, code)
                done = Syntax(code, lexer, theme=_colors()["syntax"],
                              background_color="default").highlight(code)
                styled = list(done.split("\n", allow_blank=True))[:len(chunk)]
            except Exception:
                styled = []
            if [t.plain for t in styled] != chunk:      # never show altered code
                styled = [Text(l) for l in chunk]
            for i in range(first, last + 1):
                styled[i - start].style = ""
                out[i] = styled[i - start]
        return out

    def _header(self) -> Text:
        t = Text()
        if self.header == "record":
            t.append("  ⎿ ", style="dim")
            t.append("Created " if self.created else "Updated ")
        t.append(_clean(self.path), style="bold")
        if self.added:
            t.append(f"  +{self.added}", style="green")
        if self.removed:
            t.append(f"{' ' if self.added else '  '}-{self.removed}", style="red")
        if not self.added and not self.removed:
            t.append("  empty file" if self.created else "  line endings only", style="dim")
        return t

    def __rich_console__(self, console, options):
        colors = _colors()
        width = options.max_width
        yield self._header()

        indent = "     " if self.header == "record" else ""
        digits = len(str(max((r[1] + 1 for r in self.rows if r), default=1)))
        num_w = digits + 1 if self.numbers else 0
        code_w = max(width - len(indent) - num_w - 2, 8)
        for row in self.rows:
            if row is None:
                yield Text(f"{indent}{'⋮':>{max(digits, 1)}}", style="dim")
                continue
            sign, i = row
            changed = sign != " "
            code = self._code["-" if sign == "-" else "+"][i]
            parts = list(code.wrap(console, code_w, overflow="fold")) or [Text("")]
            if len(parts) > _MAX_WRAP:
                parts = parts[:_MAX_WRAP]
                parts[-1].truncate(code_w - 1)
                parts[-1].append("…")
            for n, part in enumerate(parts):
                body = Text(style=Style(color=colors["fg"]) if changed else "")
                num = f"{i + 1:>{digits}} " if self.numbers else ""
                mark = colors[sign + "sign"] if changed else "dim"
                body.append(num if n == 0 else " " * num_w, style=mark)
                body.append(f"{sign} " if n == 0 else "  ", style=mark)
                body.append_text(part)
                if changed:
                    body.pad_right(max(width - len(indent) - body.cell_len, 0))
                    body.stylize(Style(bgcolor=colors[sign]))
                line = Text(indent, no_wrap=True, overflow="crop")
                line.append_text(body)
                yield line
        if self.hidden:
            yield Text(f"{indent}… +{self.hidden} line{'s' if self.hidden != 1 else ''}",
                       style="dim")


def edit_preview(args: dict) -> DiffView:
    """Card body for a pending edit_tool call: the diff it will make. If the text
    can't be placed in the file, the two snippets are compared without numbers."""
    from anet.AnetTools.edit_tool.fuzzy_match import fuzzy_find_and_replace
    from anet.core import file_changes
    old, new = str(args.get("old_string") or ""), str(args.get("new_string") or "")
    path = str(args.get("path") or "?")
    snap = file_changes.before("edit_tool", args)
    if snap and snap[1] is not None and old:
        try:
            updated, _n, _strategy, error = fuzzy_find_and_replace(
                snap[1], old, new, bool(args.get("replace_all", False)))
            if not error:
                return DiffView(path, snap[1], updated, header="card", max_rows=12)
        except Exception:
            pass
    if not old:
        return DiffView(path, None, new, header="card", max_rows=12)
    return DiffView(path, old, new, header="card", max_rows=12, numbers=False)


def write_preview(args: dict) -> DiffView:
    """Card body for a pending file_tool write_file call."""
    from anet.core import file_changes
    path, content = str(args.get("path") or "?"), str(args.get("content") or "")
    snap = file_changes.before("file_tool", {**args, "action": "write_file"})
    old = snap[1] if snap else None
    new = (old or "") + content if args.get("mode") == "append" else content
    return DiffView(path, old, new, header="card", max_rows=12)
