"""File changes: what is captured around a tool call, and how it is drawn."""
import asyncio
import io
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from rich.console import Console

from anet.cli.diff_view import DiffView, edit_preview, write_preview
from anet.core import file_changes

BASE = "".join(f"line{i}\n" for i in range(1, 101))


def render(view, width=80, ansi=False):
    c = Console(file=io.StringIO(), width=width, force_terminal=ansi,
                color_system="truecolor" if ansi else None, legacy_windows=False)
    c.print(view)
    return c.file.getvalue()


def rows(view, width=80):
    return [l.strip() for l in render(view, width).splitlines()]


def test_mixed_change_has_counts_numbers_and_two_context_lines():
    out = rows(DiffView("a.txt", BASE, BASE.replace("line50\n", "new50\nnew51\n")))
    assert out == ["⎿ Updated a.txt  +2 -1", "48   line48", "49   line49", "50 - line50",
                   "50 + new50", "51 + new51", "52   line51", "53   line52"]


def test_separate_changes_get_a_gap_and_close_ones_do_not_repeat_lines():
    far = BASE.replace("line10\n", "X\n").replace("line60\n", "Y\n")
    out = rows(DiffView("a.txt", BASE, far))
    assert out.count("⋮") == 1 and "10 + X" in out and "60 + Y" in out
    near = BASE.replace("line10\n", "X\n").replace("line13\n", "Y\n")
    out = rows(DiffView("a.txt", BASE, near))
    assert "⋮" not in out and sum("line11" in l for l in out) == 1
    assert sum("line12" in l for l in out) == 1


def test_start_end_and_whole_file_changes():
    assert "1 - line1" in rows(DiffView("a", BASE, BASE[6:]))
    assert rows(DiffView("a", BASE, BASE + "end\n"))[-1] == "101 + end"
    assert rows(DiffView("a", "x\ny\n", ""))[0].endswith("-2")
    assert rows(DiffView("a", "", "x\n"))[0].endswith("+1")
    assert rows(DiffView("a", "x", "x\n")) == ["⎿ Updated a  line endings only"]


def test_sql_comment_is_a_removed_line_not_a_header():
    out = rows(DiffView("q.sql", "-- old note\nselect 1\n", "select 1\n"))
    assert "1 - -- old note" in out


def test_long_changes_and_new_files_are_clipped():
    out = rows(DiffView("a", BASE, "".join(f"n{i}\n" for i in range(100))))
    assert out[-1] == "… +160 lines" and len(out) == 42
    out = rows(DiffView("new.md", None, "".join(f"n{i}\n" for i in range(24))))
    assert out[0] == "⎿ Created new.md  +24" and out[-1] == "… +14 lines" and len(out) == 12
    assert rows(DiffView("e", None, ""))[0] == "⎿ Created e  empty file"


def test_fits_any_width_and_wraps_under_the_code():
    long = "    const value = " + "abc def " * 30 + "\n"
    for w in (120, 60, 30):
        out = render(DiffView("a.js", "x\n", "x\n" + long), w, ansi=False).splitlines()
        assert max(len(l) for l in out) <= w
    out = render(DiffView("a.js", "x\n", "x\n" + "z" * 100 + "\n"), 60).splitlines()
    i = next(i for i, l in enumerate(out) if " + " in l)
    assert out[i + 1].index("z") == out[i].index("z")
    # One minified line can't flood the screen.
    assert len(rows(DiffView("a.js", "x\n", "x\n" + "y" * 500_000))) < 10


def test_changed_rows_are_coloured_across_the_whole_row():
    out = render(DiffView("a.py", "a = 1\nb = 2\n", "a = 1\nb = 3\n"), ansi=True)
    assert "48;2;2;51;10" in out and "48;2;66;13;16" in out
    from rich.ansi import AnsiDecoder
    for t in AnsiDecoder().decode(out):
        if " + " in t.plain or " - " in t.plain:
            assert t.cell_len == 80


def test_file_text_cannot_control_the_terminal():
    out = render(DiffView("a", "x\n", "x\n\x1b[2J\x1b]0;hi\x07\r\x9bmoo\n"))
    assert not any(ch in out for ch in "\x1b\x07\r\x9b")


def test_colours_know_they_are_inside_a_multiline_string():
    old = '"""\n' + "text\n" * 20 + 'if for\n"""\n'
    v = DiffView("a.py", old, old.replace("if for", "while for"))
    styles = {str(s.style) for s in v._code["+"][21].spans}
    assert not any("blue" in s for s in styles), styles


def test_big_file_is_fast():
    big = "".join(f"x = {i}\n" for i in range(50_000))
    t = time.perf_counter()
    render(DiffView("a.py", big, big.replace("x = 40000\n", "y = 1\n")))
    assert time.perf_counter() - t < 2


def test_capture_around_tools():
    from anet.AnetTools import edit_tool, file_tool
    with tempfile.TemporaryDirectory() as d:
        p = str(Path(d) / "f.txt")

        def call(name, tool, args):
            snap = file_changes.before(name, args)
            res = asyncio.run(tool.run(args))
            return file_changes.after(snap, res), res

        ch, _ = call("file_tool", file_tool, {"action": "write_file", "path": p, "content": "a\nb\n"})
        assert ch.before is None and ch.after == "a\nb\n"
        ch, res = call("edit_tool", edit_tool, {"path": p, "old_string": "b", "new_string": "c"})
        assert (ch.before, ch.after) == ("a\nb\n", "a\nc\n")
        assert "@@" in res["result"]                      # model's view is unchanged
        ch, _ = call("file_tool", file_tool, {"action": "write_file", "path": p, "content": "d\n", "mode": "append"})
        assert ch.after == "a\nc\nd\n"
        ch, res = call("edit_tool", edit_tool, {"path": p, "old_string": "nope", "new_string": "c"})
        assert ch is None and "error" in res
        assert file_changes.before("file_tool", {"action": "read_file", "path": p}) is None
        assert file_changes.before("edit_tool", {"path": d}) is None


def test_permission_card_shows_the_real_position():
    from anet.cli import app
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "f.txt"
        p.write_text(BASE, encoding="utf-8")
        args = {"path": str(p), "old_string": "line50\n", "new_string": "new\n"}
        out = render(app._confirm_view("edit_tool", "run", args)[1])
        assert "50 - line50" in out and "50 + new" in out
        assert p.read_text(encoding="utf-8") == BASE
        out = render(edit_preview({**args, "old_string": "absent"}))
        assert "\n- absent" in out and "\n+ new" in out     # position unknown: no numbers
        title = lambda **k: app._confirm_view("file_tool", "write_file", {"path": str(p), **k})[0]
        assert title(content="x") == "Overwrite this file?"
        assert title(content="x", mode="append") == "Append to this file?"
        assert title(content="x", path=str(p) + "2") == "Create this file?"
        assert "101 + tail" in render(write_preview({"path": str(p), "content": "tail\n", "mode": "append"}))


def test_saved_change_draws_the_same():
    import json
    py = 'def f():\n    """doc\n    if for\n    """\n    return 1\n' + BASE
    for v in (DiffView("a.py", py, py.replace("if for", "x\ty").replace("line90\n", "")),
              DiffView("n.md", None, BASE), DiffView("e", None, ""), DiffView("a", "x", "x\n")):
        saved = json.loads(json.dumps(v.to_dict()))
        again = DiffView.from_dict(saved)
        for w in (100, 40):
            assert render(again, w, ansi=True) == render(v, w, ansi=True)
    big = DiffView("a", "", "y" * 1_000_000 + "\n").to_dict()
    assert len(json.dumps(big)) < 5000             # rows shown, not whole files


def test_one_blank_line_around_each_change():
    from anet.cli import app
    app._reflow.items.clear()
    ch = file_changes.FileChange("a.txt", "x\n", "y\n")
    old, app.console.file = app.console.file, io.StringIO()
    try:
        app.console.print("before")
        app._print_file_change(ch)
        app._print_file_change(ch)
        app.console.print("after")
        out = [l.strip() for l in app.console.file.getvalue().splitlines()]
    finally:
        app.console.file = old
        app._reflow.items.clear()
    one = ["⎿ Updated a.txt  +1 -1", "1 - x", "1 + y", ""]
    assert out == ["before", "", *one, *one, "after"]


def test_both_agent_loops_show_the_change():
    from anet.AnetTools import edit_tool
    from anet.core import backends, config_loader, orchestrator
    from anet.core.backends.base import CliBackend, Usage
    from anet.core.context import on_output

    class Fake(CliBackend):
        name = "codex"
        results = []
        def accepts_model(self, model): return True
        async def _run(self, *, call_tool, **kw):
            for new in ("b", "c"):
                self.results.append(await call_tool("edit_tool", {
                    "path": str(p), "old_string": "a" if new == "b" else "missing", "new_string": new}))
            return "done", Usage(input=1, output=1)

    tools = {"edit_tool": {"run": edit_tool.run, "schema": edit_tool.SCHEMA}}
    agent = {"name": "t", "provider": "codex", "model": "gpt-x", "system_prompt": "S",
             "tools": ["edit_tool"], "max_steps": 5}
    seen, load, had = [], config_loader.load, backends._instances.get("codex")
    tok = on_output.set(seen.append)
    try:
        config_loader.load = lambda: {}
        backends._instances["codex"] = fake = Fake()
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "f.txt"
            p.write_text("a\n", encoding="utf-8")
            asyncio.run(orchestrator.run(agent, tools, "x", [], lambda s: None))
            assert [(c.before, c.after) for c in seen] == [("a\n", "b\n")]   # failed edit: nothing
            assert "@@" in fake.results[0][0]                 # the model still gets its diff
            # The API loop's executor.
            plan = {"resolved": "edit_tool", "args": {"path": str(p), "old_string": "b", "new_string": "c"}}
            asyncio.run(orchestrator._run_planned(plan, tools))
            assert (plan["change"].before, plan["change"].after) == ("b\n", "c\n")
    finally:
        on_output.reset(tok)
        config_loader.load = load
        if had is None: backends._instances.pop("codex", None)
        else: backends._instances["codex"] = had


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn(); print("ok", name)
