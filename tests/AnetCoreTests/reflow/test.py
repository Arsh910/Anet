"""Resize reflow: the transcript is recorded and re-laid out at the new width."""
import asyncio
import io
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from rich.box import HORIZONTALS
from rich.console import Console
from rich.live import Live
from rich.markdown import Markdown
from rich.panel import Panel

from anet.cli.reflow import Reflow, _CLEAR_ALL

TEXT = "Artemis II was a crewed test flight, not a landing mission. " * 3


def _console(width):
    return Console(file=io.StringIO(), width=width, force_terminal=True, color_system=None)


def _lines(out):
    return [l for l in out.split("\n")]


def test_records_persistent_prints_only():
    c = _console(120)
    r = Reflow(c)
    c.print("hello")
    with c.capture():
        c.print("captured, not transcript")
    with Live("spinner", console=c, transient=True, auto_refresh=False) as live:
        live.refresh()
        c.print("printed above live")
    assert [o[0][0] for o in r.items] == ["hello", "printed above live"]


def test_replay_clears_and_rewraps_at_new_width():
    c = _console(160)
    r = Reflow(c)
    c.print(Panel(Markdown(TEXT), title="Anet", box=HORIZONTALS))
    wide = c.file.getvalue()
    assert max(len(l) for l in _lines(wide)) == 160
    c.width = 60
    c.file = io.StringIO()
    assert r.changed()
    r.replay()
    out = c.file.getvalue()
    assert out.startswith(_CLEAR_ALL)
    body = out[len(_CLEAR_ALL):]
    assert max(len(l) for l in _lines(body)) <= 60
    assert "landing mission" in body
    assert not r.changed()


def test_watch_redraws_when_idle_and_defers_when_busy():
    c = _console(100)
    r = Reflow(c)
    c.print("x")
    idle = [False]

    async def go():
        t = asyncio.create_task(r.watch(lambda: idle[0], interval=0.01, settle=0.02))
        c.width = 70
        await asyncio.sleep(0.15)
        assert r.pending                       # busy → deferred
        await r.replay_if_changed()            # next prompt catches it
        assert not r.pending and r.width == 70
        idle[0] = True
        c.file = io.StringIO()
        c.width = 50
        await asyncio.sleep(0.15)
        t.cancel()
        assert c.file.getvalue().startswith(_CLEAR_ALL) and r.width == 50
    asyncio.run(go())


def test_reset_forgets_transcript():
    c = _console(80)
    r = Reflow(c)
    c.print("a")
    r.reset()
    assert r.items == []


def test_redraws_under_an_open_menu_or_prompt():
    c = _console(100)
    r = Reflow(c)
    c.print("x")

    class App:
        is_running = True
        def __init__(self): self.calls = []
        class renderer:
            @staticmethod
            def reset(): pass
        def _request_absolute_cursor_position(self): self.calls.append("pos")
        def invalidate(self): self.calls.append("inv")
    app = App()

    async def go():
        t = asyncio.create_task(r.watch(interval=0.01, settle=0.02))
        with r.track(app):
            c.file = io.StringIO()
            c.width = 60
            await asyncio.sleep(0.15)
        t.cancel()
    asyncio.run(go())
    assert c.file.getvalue().startswith(_CLEAR_ALL)
    assert app.calls == ["pos", "inv"] and r._apps == []


def test_permission_card_is_rendered_for_the_current_width():
    from anet.cli import app as cli
    title, body, _ = cli._confirm_view("shell_tool", "run", {"command": "echo " + "x" * 300})
    from rich.panel import Panel
    from rich.padding import Padding
    for w in (120, 70, 45):
        c = _console(w)
        c.print(Padding(Panel(body, width=max(min(w - 4, 110), 20)), (1, 0, 0, 2), expand=False))
        assert max(len(l.rstrip("\n")) for l in c.file.getvalue().split("\n")) <= w - 2


def test_background_notes_print_above_an_open_prompt():
    """A skill saved while the prompt waits must not land on the typing line."""
    import threading
    from prompt_toolkit import PromptSession
    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.data_structures import Size
    from prompt_toolkit.output.vt100 import Vt100_Output

    screen = io.StringIO()                     # prompt and console share it
    c = Console(file=screen, width=80, force_terminal=True, color_system=None)
    r = Reflow(c)
    real = sys.stderr

    async def go():
        with create_pipe_input() as inp, create_app_session(
            input=inp, output=Vt100_Output(screen, lambda: Size(rows=24, columns=80))
        ):
            session = PromptSession(erase_when_done=True)

            async def background():
                await asyncio.sleep(0.1)
                inp.send_text("hel")
                await asyncio.sleep(0.1)
                mark = len(screen.getvalue())
                print("[skill saved] my-skill", file=sys.stderr)
                await asyncio.sleep(0.2)
                after = screen.getvalue()[mark:]
                threading.Thread(target=lambda: print("from a thread", file=sys.stderr)).start()
                await asyncio.sleep(0.2)
                print("no newline", end="", file=sys.stderr)
                inp.send_text("lo\r")
                return after

            task = asyncio.create_task(background())
            with r.track(session.app):
                typed = await session.prompt_async("You: ")
            return typed, await task

    typed, after = asyncio.run(asyncio.wait_for(go(), 10))
    assert typed == "hello"                    # typing was not disturbed
    assert sys.stderr is real
    note = after.index("  [skill saved] my-skill")
    assert "\x1b[J" in after[:note]            # prompt erased first…
    assert "You: hel" in after[note:]          # …then repainted below, text kept
    # Kept in the transcript, so a resize doesn't lose them.
    assert [str(o[0][0]).strip() for o in r.items] == [
        "[skill saved] my-skill", "from a thread", "no newline"]
