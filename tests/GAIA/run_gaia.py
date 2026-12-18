"""
run_gaia.py — does ANet's multi-model routing beat one good model?

Runs the same GAIA validation questions through four setups:

    anet-mixed    the engine and models in anet.config.yaml
    anet-claude   the same engine, every model on Claude
    claude-alone  Claude Code by itself
    codex-alone   Codex by itself

    python tests/GAIA/run_gaia.py                    # 20 questions, all setups
    python tests/GAIA/run_gaia.py --setup anet-mixed --sample 3
    python tests/GAIA/run_gaia.py --report

Run it from Windows with env/ (ANet's real home and CLI logins live there).
Resumable: finished questions are skipped, errors are retried. Results contain
GAIA answers, so they stay in the git-ignored results/ folder.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parents[1]
sys.path.insert(0, str(_REPO))
sys.path.insert(0, str(_HERE))
sys.path.append(str(_REPO / "tests" / "SWE_bench"))
sys.path.append(str(_HERE / "libs"))          # pyarrow, kept out of env/

from scoring import extract_answer, is_correct, leaked  # noqa: E402

SETUPS = ("anet-mixed", "anet-claude", "claude-alone", "codex-alone")
RESULTS = _HERE / "results"
DATASET = "gaia-benchmark/GAIA"
_WEB_TOOLS = ("web_search", "web_fetch", "shell_tool", "code_execution", "download_file")

PROMPT = """Answer the question below. Research, read files and compute as needed.
Do not look for this question, its answer, or any benchmark that contains it online; work the answer out from primary sources.

Finish with one line in exactly this form:
FINAL ANSWER: <answer>

The answer should be a number, or as few words as possible, or a comma-separated list of those.
For numbers: no thousands separators, and no units such as $ or % unless asked for.
For text: no articles or abbreviations, and write digits as plain numbers unless told otherwise.

Working directory (put any files you create here): {work}
{attachment}
Question:
{question}
"""


# ── Questions ────────────────────────────────────────────────────────────────

def load_questions(local: str = "") -> list[dict]:
    """[{task_id, question, level, answer, file}] — file is a local path or None."""
    if local:
        return [json.loads(l) for l in Path(local).read_text(encoding="utf-8").splitlines() if l.strip()]
    from huggingface_hub import hf_hub_download
    from huggingface_hub.errors import GatedRepoError
    try:
        meta = hf_hub_download(DATASET, "2023/validation/metadata.parquet", repo_type="dataset")
    except GatedRepoError:
        sys.exit("No access to GAIA yet. While signed in to Hugging Face, open\n"
                 f"  https://huggingface.co/datasets/{DATASET}\n"
                 "accept its terms, then run this again.")
    try:
        import pyarrow.parquet as pq
    except ImportError:
        sys.exit("pyarrow is missing. Install it next to this script (not into env/):\n"
                 "  env\\Scripts\\python -m pip install --target tests\\GAIA\\libs pyarrow")
    return [{"task_id": r["task_id"], "question": r["Question"], "level": int(r["Level"]),
             "answer": str(r["Final answer"]), "file": None,
             "remote_file": f"2023/validation/{r['file_name']}" if r.get("file_name") else None}
            for r in pq.read_table(meta).to_pylist()]


def is_media(task: dict) -> bool:
    """Audio/video attachment: no setup can play it, and agents would try to
    install speech software on this machine."""
    name = str(task.get("remote_file") or task.get("file") or "").lower()
    return name.endswith((".mp3", ".wav", ".m4a", ".flac", ".ogg", ".mp4", ".mov", ".avi", ".mkv"))


def pick(rows: list[dict], levels: set[int], n: int, seed: int) -> list[dict]:
    """A fixed sample, split across levels in proportion to their size."""
    rows = [r for r in rows if r["level"] in levels]
    if not n or n >= len(rows):
        return rows
    rng = random.Random(seed)
    groups = {lv: sorted((r for r in rows if r["level"] == lv), key=lambda r: r["task_id"])
              for lv in sorted({r["level"] for r in rows})}
    take = {lv: int(n * len(g) / len(rows)) for lv, g in groups.items()}
    while sum(take.values()) < n:
        lv = max(groups, key=lambda k: n * len(groups[k]) / len(rows) - take[k])
        take[lv] += 1
    out = []
    for lv, g in groups.items():
        rng.shuffle(g)
        out += g[:take[lv]]
    return out


def prepare(task: dict, work: Path) -> str:
    """Copy any attachment into the working directory and build the prompt."""
    src = task.get("file")
    if task.get("remote_file"):
        from huggingface_hub import hf_hub_download
        src = hf_hub_download(DATASET, task["remote_file"], repo_type="dataset")
    note = ""
    if src:
        name = Path(task.get("remote_file") or src).name
        shutil.copyfile(src, work / name)
        note = f"Attached file: {work / name}\n"
    return PROMPT.format(work=work, attachment=note, question=task["question"])


# ── Setups ───────────────────────────────────────────────────────────────────

class Usage(dict):
    """provider -> {input, output, cache_read, calls}; input includes cache."""

    def add(self, provider: str, inp: int, out: int, cache: int, calls: int = 1) -> None:
        row = self.setdefault(provider, {"input": 0, "output": 0, "cache_read": 0, "calls": 0})
        for k, v in (("input", inp), ("output", out), ("cache_read", cache), ("calls", calls)):
            row[k] += int(v or 0)


class AnetSetup:
    def __init__(self, backend: str):
        import generate_predictions as swe
        from anet.core import backends
        from anet.core.config_loader import load
        swe.configure(backend, learn=False)
        self.engine = swe.configured_engine()
        self.runner = swe.Runner(self.engine, "code_agent", "")
        cfg = load() or {}
        self.info = {"engine": self.engine, "manager": cfg.get("manager"),
                     "agents": cfg.get("agents") or "all on the manager's model"}
        self.usage, self.question, self.leak = Usage(), "", None
        for name in backends.names():
            self._meter(backends.get(name))
        for name in _WEB_TOOLS:
            if name in self.runner.tools:
                self._watch(self.runner.tools[name])

    def _meter(self, backend) -> None:
        """Count tokens per provider (ANet itself only counts per stage)."""
        inner = backend._run

        async def run(**kw):
            text, u = await inner(**kw)
            self.usage.add(backend.name, u.input, u.output, u.cache_read)
            return text, u
        backend._run = run

    def _watch(self, tool: dict) -> None:
        inner = tool["run"]

        async def run(args):
            result = await inner(args)
            self.leak = self.leak or leaked(self.question, json.dumps(args, default=str),
                                            json.dumps(result, default=str))
            return result
        tool["run"] = run

    async def solve(self, task: dict, prompt: str, work: Path, timeout: int) -> dict:
        from anet.core.context import on_confirm
        self.usage, self.question, self.leak = Usage(), task["question"], None
        root = work.resolve()

        async def confirm(tool: str, action: str, args: dict) -> bool:
            # Nobody is watching and agents read untrusted pages, so file tools
            # may only write inside the task folder. Shell/Python are not confined.
            if tool in ("file_tool", "edit_tool", "download_file"):
                for k, v in (args or {}).items():
                    if isinstance(v, str) and re.search(r"path|dest|folder|dir|file$", k):
                        if not (root / v).resolve().is_relative_to(root):
                            return False
            return True

        token = on_confirm.set(confirm)
        try:
            out = await asyncio.wait_for(self.runner.solve(task["task_id"], prompt, work), timeout)
        finally:
            on_confirm.reset(token)
        return {"reply": out["reply"], "by_stage": out["by_stage"]}


def _run_cli(argv: list[str], prompt: str, work: Path, timeout: int, drop: tuple) -> list[dict]:
    """Run a CLI that prints JSON lines; kill its whole process tree on timeout."""
    from anet.core.backends.base import child_env
    proc = subprocess.Popen(argv, cwd=work, env=child_env(drop), stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            encoding="utf-8", errors="replace",
                            start_new_session=os.name != "nt")
    try:
        out, err = proc.communicate(prompt, timeout=timeout)
    except subprocess.TimeoutExpired:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
        else:
            import signal
            os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate()
        raise TimeoutError
    events = []
    for line in out.splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if isinstance(e, dict):
            events.append(e)
    if not events:
        raise RuntimeError(f"exited {proc.returncode}: {(err or out).strip()[-600:]}")
    return events


class ClaudeSetup:
    def __init__(self, model: str):
        self.model, self.info = model, {"model": model}
        self.usage, self.leak = Usage(), None

    async def solve(self, task, prompt, work, timeout):
        from anet.core.backends.base import resolve_command
        self.usage, self.leak = Usage(), None
        argv = resolve_command("claude") + [
            "-p", "--output-format", "stream-json", "--verbose", "--model", self.model,
            "--strict-mcp-config", "--setting-sources", "", "--no-session-persistence",
            "--permission-mode", "dontAsk", "--allowedTools",
            "WebSearch,WebFetch,Read,Write,Edit,Glob,Grep,Bash,PowerShell,Task,ToolSearch"]
        return self.parse(await asyncio.to_thread(
            _run_cli, argv, prompt, work, timeout, ("ANTHROPIC_API_KEY",)), task["question"])

    def parse(self, events: list[dict], question: str) -> dict:
        inputs, tools, final = {}, {}, None
        for e in events:
            if e.get("type") == "result":
                final = e
            content = (e.get("message") or {}).get("content")
            for c in content if isinstance(content, list) else []:
                if c.get("type") == "tool_use":
                    inputs[c["id"]] = json.dumps(c.get("input"))
                    tools[c["name"]] = tools.get(c["name"], 0) + 1
                elif c.get("type") == "tool_result":
                    self.leak = self.leak or leaked(question, inputs.get(c.get("tool_use_id"), ""),
                                                    json.dumps(c.get("content")))
        if final is None:
            raise RuntimeError("claude ended without a result")
        # modelUsage also covers side calls (web search, sub-agents); usage does not
        for m in (final.get("modelUsage") or {}).values():
            cache = m.get("cacheReadInputTokens") or 0
            self.usage.add("claude_code", (m.get("inputTokens") or 0) + cache
                           + (m.get("cacheCreationInputTokens") or 0),
                           m.get("outputTokens"), cache, 0)
        if self.usage:
            self.usage["claude_code"]["calls"] = final.get("num_turns") or 0
        if final.get("is_error"):
            raise RuntimeError(f"claude: {final.get('result') or final.get('subtype')}")
        return {"reply": final.get("result") or "", "tools": tools}


class CodexSetup:
    def __init__(self, model: str):
        self.model, self.info = model, {"model": model}
        self.usage, self.leak = Usage(), None

    async def solve(self, task, prompt, work, timeout):
        from anet.core.backends.base import resolve_command
        self.usage, self.leak = Usage(), None
        argv = resolve_command("codex") + [
            "exec", "--json", "--ephemeral", "--ignore-user-config", "--skip-git-repo-check",
            "--approve-for-me", "-m", self.model, "-c", 'web_search="live"',
            "-c", "sandbox_workspace_write.network_access=true", "-"]
        return self.parse(await asyncio.to_thread(
            _run_cli, argv, prompt, work, timeout, ("OPENAI_API_KEY", "CODEX_API_KEY")),
            task["question"])

    def parse(self, events: list[dict], question: str) -> dict:
        reply, tools, error, done = "", {}, "", False
        for e in events:
            item = e.get("item") or {}
            kind = item.get("type")
            if e.get("type") == "item.completed" and kind == "agent_message":
                reply = item.get("text") or reply
            elif e.get("type") == "item.completed" and kind in ("web_search", "command_execution"):
                tools[kind] = tools.get(kind, 0) + 1
                sent = json.dumps([item.get("query"), item.get("action"), item.get("command")])
                got = json.dumps([item.get("query"), item.get("action"), item.get("command"),
                                  item.get("results"), item.get("aggregated_output")])
                self.leak = self.leak or leaked(question, sent, got)
            elif e.get("type") == "turn.completed":
                done, u = True, e.get("usage") or {}
                self.usage.add("codex", u.get("input_tokens"), u.get("output_tokens"),
                               u.get("cached_input_tokens"))
            elif e.get("type") in ("turn.failed", "error"):
                error = str((e.get("error") or {}).get("message") or e.get("message") or e)
        if not done:
            raise RuntimeError(f"codex: {error or 'ended without finishing the turn'}")
        return {"reply": reply, "tools": tools}


def make_setup(name: str, claude_model: str, codex_model: str):
    if name == "anet-mixed":
        return AnetSetup("")
    if name == "anet-claude":
        return AnetSetup(f"claude_code:{claude_model}")
    return ClaudeSetup(claude_model) if name == "claude-alone" else CodexSetup(codex_model)


# ── Running ──────────────────────────────────────────────────────────────────

def read_rows(path: Path) -> dict[str, dict]:
    """task_id -> latest row."""
    rows = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                rows[r["task_id"]] = r
    return rows


async def run_setup(name: str, tasks: list[dict], args) -> None:
    out = Path(args.results) / f"{name}.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    done = {i for i, r in read_rows(out).items() if not r.get("error")}
    todo = [t for t in tasks if t["task_id"] not in done]
    print(f"\n=== {name}: {len(tasks)} questions, {len(tasks) - len(todo)} done, {len(todo)} to run")
    if not todo:
        return
    setup = make_setup(name, args.claude_model, args.codex_model)
    print(f"    {json.dumps(setup.info)}")
    failed_in_a_row = 0
    for n, task in enumerate(todo, 1):
        print(f"\n[{name} {n}/{len(todo)}] {task['task_id']}  level {task['level']}", flush=True)
        row = {"task_id": task["task_id"], "level": task["level"], "setup": name,
               "info": setup.info, "has_file": bool(task.get("file") or task.get("remote_file")),
               "correct": False, "timeout": False, "error": None}
        work = Path(tempfile.mkdtemp(prefix="gaia-"))
        t0 = time.monotonic()
        try:
            prompt = prepare(task, work)
            t0 = time.monotonic()
            res = await setup.solve(task, prompt, work, args.timeout)
            answer, marked = extract_answer(res["reply"])
            row.update(answer=answer, truth=task["answer"], had_marker=marked,
                       correct=is_correct(answer, task["answer"]), reply=res["reply"][-3000:],
                       tools=res.get("tools"), by_stage=res.get("by_stage"))
        except (TimeoutError, asyncio.TimeoutError):
            row["timeout"] = True                       # a real miss, not retried
        except Exception as exc:
            row["error"] = f"{type(exc).__name__}: {exc}"[:2000]
        finally:
            shutil.rmtree(work, ignore_errors=True)
        row.update(seconds=round(time.monotonic() - t0, 1), usage=dict(setup.usage),
                   tokens=sum(u["input"] + u["output"] for u in setup.usage.values()),
                   leak=setup.leak, ts=datetime.now(timezone.utc).isoformat())
        with out.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
        verdict = (f"ERROR {row['error'][:300]}" if row["error"] else "TIMEOUT" if row["timeout"]
                   else "CORRECT" if row["correct"] else "wrong")
        print(f"  -> {verdict}  {row['tokens']:,} tokens  {row['seconds']:.0f}s"
              f"{'  LEAK: ' + row['leak'] if row['leak'] else ''}", flush=True)
        failed_in_a_row = failed_in_a_row + 1 if row["error"] else 0
        if failed_in_a_row == 3:
            print("  3 errors in a row (login or plan limit?) - stopping this setup. Rerun to resume.")
            break
    from anet.core import backends
    backends.shutdown()


# ── Report ───────────────────────────────────────────────────────────────────

def report(folder: Path) -> None:
    runs = {s: read_rows(folder / f"{s}.jsonl") for s in SETUPS}
    runs = {s: r for s, r in runs.items() if r}
    if not runs:
        print(f"No results in {folder} yet.")
        return
    finished = {s: {i for i, r in rows.items() if not r["error"]} for s, rows in runs.items()}
    common = set.intersection(*finished.values())
    tainted = {i for i in common if any(rows[i].get("leak") for rows in runs.values())}
    clean = common - tainted
    print(f"Finished by every setup: {len(common)}.  Left out, answer may have leaked: {len(tainted)}."
          f"  Compared below: {len(clean)}.\n")
    print(f"{'setup':<14}{'correct':>9}{'L1':>7}{'L2':>7}{'L3':>7}{'tok/task':>10}{'cache':>7}"
          f"{'sec/task':>10}{'timeout':>9}{'errors':>8}   tokens by provider")
    for s, rows in runs.items():
        good = [rows[i] for i in clean]
        n = len(good) or 1

        def score(lv=None):
            g = [r for r in good if lv is None or r["level"] == lv]
            return f"{sum(r['correct'] for r in g)}/{len(g)}" if g else "-"
        by: dict[str, int] = {}
        inp = cache = 0
        for r in good:
            for p, u in r["usage"].items():
                by[p] = by.get(p, 0) + u["input"] + u["output"]
                inp += u["input"]
                cache += u["cache_read"]
        total = sum(by.values())
        split = ", ".join(f"{p} {100 * v / total:.0f}%" for p, v in sorted(by.items(), key=lambda x: -x[1])) \
            if total else "-"
        print(f"{s:<14}{score():>9}{score(1):>7}{score(2):>7}{score(3):>7}"
              f"{sum(r['tokens'] for r in good) / n / 1000:>9.1f}k{100 * cache / inp if inp else 0:>6.0f}%"
              f"{sum(r['seconds'] for r in good) / n:>10.0f}{sum(r['timeout'] for r in good):>9}"
              f"{sum(bool(r['error']) for r in rows.values()):>8}   {split}")
    for s in ("anet-mixed", "anet-claude"):
        if s in runs and clean:
            multi = sum(len([k for k in (runs[s][i].get("by_stage") or {}) if k.endswith("_agent")]) > 1
                        for i in clean)
            print(f"\n{s}: {multi}/{len(clean)} questions used more than one agent.", end="")
    print("\n\nTimeouts count as wrong. With ~20 questions, a gap of 2-3 is noise.")


def main() -> None:
    ap = argparse.ArgumentParser(description="GAIA: ANet vs single-model setups")
    ap.add_argument("--setup", default="all", choices=("all", *SETUPS))
    ap.add_argument("--sample", type=int, default=20, help="questions to run (0 = all)")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--levels", default="1,2")
    ap.add_argument("--timeout", type=int, default=900, help="seconds per question")
    ap.add_argument("--claude_model", default="claude-opus-5-5")
    ap.add_argument("--codex_model", default="gpt-6.3-astra")
    ap.add_argument("--tasks", default="", help="local .jsonl of questions instead of GAIA")
    ap.add_argument("--media", action="store_true", help="include audio/video questions")
    ap.add_argument("--results", default=str(RESULTS))
    ap.add_argument("--report", action="store_true", help="print the table and exit")
    args = ap.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if not args.report:
        questions = load_questions(args.tasks)
        if not args.media:
            questions = [q for q in questions if not is_media(q)]
        tasks = pick(questions, {int(x) for x in args.levels.split(",")},
                     args.sample, args.seed)
        if args.setup == "all":
            # One process each: ANet's config is process-wide and differs per setup.
            for s in SETUPS:
                subprocess.run([sys.executable, __file__, *sys.argv[1:], "--setup", s])
        else:
            asyncio.run(run_setup(args.setup, tasks, args))
            return
    report(Path(args.results))


if __name__ == "__main__":
    main()
