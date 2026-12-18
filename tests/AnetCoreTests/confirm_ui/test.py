"""Permission prompt: one card, single-key answers, one-line record afterwards.

Keys are fed through a prompt_toolkit pipe input, so this runs headless."""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from anet.cli import app

CMD = {"command": "Get-ChildItem $HOME -Recurse -Filter '*x*' | Select-Object FullName"}


class _Live:
    def __init__(self): self.events = []
    def stop(self): self.events.append("stop")
    def start(self): self.events.append("start")


def _answer(keys, tool="shell_tool", args=None, action="run"):
    live = _Live()
    with create_pipe_input() as inp:
        inp.send_text(keys)
        with create_app_session(input=inp, output=DummyOutput()):
            fn = app._make_confirm_fn(live)
            res = asyncio.run(fn(tool, action, dict(args or CMD)))
    return res, live


def setup_function(_):
    app._SESSION_ALLOWED.clear()


def test_single_keys_answer_without_enter():
    assert _answer("y")[0] is True
    assert _answer("n")[0] is False
    assert _answer("\x1b")[0] is False          # Esc = no


def test_arrow_keys_and_enter_pick_an_option():
    assert _answer("\x1b[B\x1b[B\x1b[B\r")[0] is False   # 4th row = No
    assert _answer("\r")[0] is True                      # default row = Yes


def test_allow_all_this_turn_and_this_session():
    live = _Live()
    with create_pipe_input() as inp:
        inp.send_text("a")
        with create_app_session(input=inp, output=DummyOutput()):
            fn = app._make_confirm_fn(live)
            assert asyncio.run(fn("shell_tool", "run", dict(CMD))) is True
            # no further keys queued: a second prompt would block/fail
            assert asyncio.run(fn("edit_tool", "", {"path": "x"})) is True
    assert _answer("s")[0] is True and "shell_tool" in app._SESSION_ALLOWED
    assert _answer("n")[0] is True              # pre-approved for the session


def test_spinner_paused_and_resumed():
    _, live = _answer("y")
    assert live.events == ["stop", "start"]


def test_restarted_spinner_erases_nothing_above_it():
    """Rich remembered the old frame's height across stop/start and wiped the
    user's message after every approval. Replays the output on a tiny screen."""
    import io
    import re
    from rich.console import Console, Group
    from rich.text import Text
    f = io.StringIO()
    c = Console(file=f, width=60, height=24, force_terminal=True, color_system=None,
                legacy_windows=False)
    c.print("my prompt")
    frame = Group(*[Text(f"step{i}") for i in range(4)])
    with app._TurnLive(frame, console=c, transient=True, auto_refresh=False) as live:
        live.refresh()
        live.stop()
        c.print("approved")
        live.start()
        c.print("diff")
        live.refresh()
    c.print("answer")
    screen, y = [""], 0
    for tok in re.findall(r"\x1b\[[?0-9;]*[A-Za-z]|\r|\n|[^\x1b\r\n]+", f.getvalue()):
        if tok == "\n":
            y += 1
            if y == len(screen): screen.append("")
        elif tok == "\x1b[1A": y = max(y - 1, 0)
        elif tok == "\x1b[2K": screen[y] = ""
        elif tok[0] not in "\x1b\r": screen[y] += tok
    assert [l for l in screen if l] == ["my prompt", "approved", "diff", "answer"]


def test_card_shows_full_command_and_clips_long_bodies():
    from rich.console import Console
    title, body, short = app._confirm_view("shell_tool", "run", CMD)
    c = Console(width=100, record=True)
    c.print(body)
    assert "Select-Object FullName" in c.export_text()
    assert title == "Run this command?" and short.startswith("shell")
    code = "\n".join(f"print({i})" for i in range(30))
    c = Console(width=100, record=True)
    c.print(app._confirm_view("code_execution", "run", {"code": code})[1])
    out = c.export_text()
    assert "print(9)" in out and "print(10)" not in out and "20 more lines" in out
