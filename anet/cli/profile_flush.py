"""profile_flush.py — the session-end memory pass, off the exit path.

When ANet exits it hands the session's NEW messages to long-term memory, which
makes a model call to extract facts. Done inline, that kept the terminal busy
for up to 15 s after "Goodbye!". Now:

  * only messages not yet given to memory are sent (a per-thread mark in the
    store), so quitting a resumed session without new chat costs nothing;
  * small talk alone ("hi", "thanks", "ok") is not sent at all;
  * the call runs in a detached child process, so ANet exits at once:

        python -m anet.cli.profile_flush <db_path> <thread_id>

The child loads the same home, .env and pack as ANet, writes nothing to the
terminal (output goes to <home>/sessions/memory_flush.log), and advances the
mark only after memory accepted the messages, so a failed run is retried by the
next exit.
"""
from __future__ import annotations

import asyncio
import os
import re
import subprocess
import sys

_WINDOW = 40          # most recent new messages handed over in one pass

# A user message made only of these words carries nothing worth remembering.
_SMALL_TALK = re.compile(
    r"^(?:hi+|hey+|hello+|yo|sup|thanks?|thank you|thx|ty|ok(?:ay)?|k|cool|nice|great|"
    r"good|fine|yes|yeah|yep|no|nope|bye|goodbye|cya|see you|good (?:morning|night|evening)|"
    r"lol|hmm+|test(?:ing)?|ping|done|sure|got it|alright|perfect|awesome)$"
)


# Filler that pads small talk: "hi there", "thanks a lot", "thank you so much".
_FILLER = {"there", "a", "lot", "so", "much", "very", "man", "bro", "again", "and", "all"}


def _is_small_talk(text: str) -> bool:
    words = [w for w in re.sub(r"[^\w\s']", " ", (text or "").lower()).split()
             if w not in _FILLER]
    if not words:
        return True
    if _SMALL_TALK.match(" ".join(words)):           # "thank you", "good night"
        return True
    return len(words) <= 4 and all(_SMALL_TALK.match(w) for w in words)   # "ok thanks"


def pending(visible: list[dict], mark: int) -> list[dict]:
    """Messages after the mark (all of them if the mark is past the end, which
    means the history was rewritten)."""
    if mark < 0 or mark > len(visible):
        mark = 0
    return visible[mark:]


def worth_saving(new: list[dict]) -> bool:
    """True if any new user message is more than small talk."""
    return any(m.get("role") == "user" and not _is_small_talk(m.get("content") or "")
               for m in new)


async def flush(db_path: str, thread_id: str, *, log=print) -> None:
    """Hand the thread's new messages to long-term memory and advance the mark."""
    from anet.core.store import ConversationStore
    async with ConversationStore(db_path) as store:
        visible = await store.load_visible(thread_id)
        mark = await store.get_memory_mark(thread_id)
        new = pending(visible, mark)
        if not worth_saving(new):
            await store.set_memory_mark(thread_id, len(visible))
            log(f"{thread_id}: nothing worth saving ({len(new)} new message(s))")
            return
        from anet.core import memory_store
        if not memory_store.is_available():
            log(f"{thread_id}: memory unavailable — will retry next exit")
            return
        res = await asyncio.to_thread(memory_store.add_conversation, new[-_WINDOW:],
                                      run_id=thread_id)
        if "skipped" in res:
            log(f"{thread_id}: {res['skipped']} — will retry next exit")
            return
        await store.set_memory_mark(thread_id, len(visible))
        log(f"{thread_id}: memory updated ({len(res.get('results') or [])} change(s))")


def spawn(db_path: str, thread_id: str) -> bool:
    """Start the flush as a detached child that outlives ANet. False if it
    could not be started (the caller then runs it inline)."""
    from anet.core import paths
    try:
        log_path = paths.sessions_dir() / "memory_flush.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        if log_path.exists() and log_path.stat().st_size > 512_000:
            log_path.unlink()                       # keep it from growing forever
        log = open(log_path, "a", encoding="utf-8")
    except OSError:
        log = subprocess.DEVNULL
    kwargs: dict = {"stdin": subprocess.DEVNULL, "stdout": log, "stderr": log,
                    "close_fds": True}
    if sys.platform == "win32":
        kwargs["creationflags"] = (subprocess.CREATE_NEW_PROCESS_GROUP
                                   | getattr(subprocess, "CREATE_NO_WINDOW", 0))
    else:
        kwargs["start_new_session"] = True
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        subprocess.Popen([sys.executable, "-m", "anet.cli.profile_flush", db_path, thread_id],
                         env=env, **kwargs)
        return True
    except OSError:
        return False
    finally:
        if log is not subprocess.DEVNULL:
            log.close()


def _main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: python -m anet.cli.profile_flush <db_path> <thread_id>", file=sys.stderr)
        return 2
    db_path, thread_id = argv
    # Same environment ANet ran with: the home .env (keys) and the active pack.
    try:
        from dotenv import load_dotenv
        from anet.core import paths
        load_dotenv(paths.env_path(), override=False)
    except Exception:
        pass
    from datetime import datetime
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    def log(msg: str) -> None:
        print(f"[{stamp}] {msg}", flush=True)
    try:
        asyncio.run(flush(db_path, thread_id, log=log))
    except Exception as exc:
        log(f"{thread_id}: failed: {exc}")
        return 1
    finally:
        try:
            from anet.core import backends
            backends.shutdown()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
