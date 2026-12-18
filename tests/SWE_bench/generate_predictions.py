"""
generate_predictions.py — run an Anet agent over SWE-bench instances and emit
a predictions file in the official format the swebench harness expects:

    {"instance_id": ..., "model_name_or_path": ..., "model_patch": "<unified diff>"}

This script only PRODUCES patches — it does not score them. Scoring needs
Docker and the separate `swebench` package; see README.md in this directory
for the full two-step workflow.

    python tests/SWE_bench/generate_predictions.py --limit 5                    # your front door
    python tests/SWE_bench/generate_predictions.py --limit 5 --engine claude    # Claude Code alone
    python tests/SWE_bench/summarize.py                                          # compare

Design notes:
  - --engine config (default) uses orchestration.engine from anet.config.yaml,
    i.e. whatever the CLI uses. --engine anet runs the task through AnetLoop's run_turn on a
    fresh session, exactly as the CLI does: the manager decides, delegates,
    and answers, with skills and memory recall. adaptorch / qweenbee do the
    same for those engines. --engine agent keeps the old path (one agent,
    standalone, no manager). --engine claude runs plain `claude -p` in the
    checkout as the baseline.
  - Each engine writes its own predictions.<name>.jsonl plus a
    .meta.jsonl with seconds, tokens (input incl. cache, output, cache
    read/write), model calls and per-stage tokens, per instance.
  - Memory extraction is off and, unless --learn, skill creation is off, so a
    run neither writes to the user's memory nor learns between tasks.
  - No sandboxing beyond a working-directory scope (os.chdir + an explicit
    instruction in the prompt): Anet's filesystem/shell tools have no root
    jail, and on_confirm defaults to auto-approve for a headless run. Run
    this inside a VM/container you're OK with an LLM having shell access in
    — the same posture the official evaluation step already requires (it
    runs everything in Docker).
  - Sequential, not concurrent: os.chdir is process-global state, so
    parallelizing instances would race. Docker-bound evaluation (the slow
    part) already happens in a separate, later step, so this isn't the
    bottleneck.
  - Resumable: instance_ids already present in --out are skipped, so an
    interrupted run can just be restarted with the same --out path.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

# Repo root (tests/SWE_bench/../.. == the anet package's parent).
_HERE = Path(__file__).resolve().parent
_REPO_ROOT = _HERE.parents[1]
sys.path.insert(0, str(_REPO_ROOT))

# This script is standalone (imports orchestrator/agent_runner directly, not
# anet.cli.app), so — unlike a normal `anet` session — nothing loads .env for
# it automatically. Load the repo-root .env explicitly, then fall back to
# Anet's canonical <home>/.env for anything not covered there (override=False
# by default, so a real OS env var always wins over either file).
from dotenv import load_dotenv
load_dotenv(_REPO_ROOT / ".env")
try:
    from anet.core import paths as _anet_paths
    load_dotenv(_anet_paths.env_path())
except Exception:
    pass


# ── Dataset ──────────────────────────────────────────────────────────────────

def sample_across_repos(rows: list[dict], n: int, seed: int) -> list[dict]:
    """A fixed, repo-balanced sample: every repo gets at least one task (while
    n allows), the rest go to repos in proportion to their size, and the pick
    inside each repo is a seeded shuffle. Same dataset + n + seed -> the same
    tasks, so every engine is run on an identical set."""
    import random
    by_repo: dict[str, list[dict]] = {}
    for r in rows:
        by_repo.setdefault(r["repo"], []).append(r)
    repos = sorted(by_repo)
    rng = random.Random(seed)
    for repo in repos:
        rng.shuffle(by_repo[repo])
    n = min(n, len(rows))
    take = {repo: 0 for repo in repos}
    for repo in sorted(repos, key=lambda r: -len(by_repo[r]))[:n]:
        take[repo] = 1
    while sum(take.values()) < n:
        # largest shortfall versus a proportional share gets the next slot
        repo = max((r for r in repos if take[r] < len(by_repo[r])),
                   key=lambda r: len(by_repo[r]) * n / len(rows) - take[r])
        take[repo] += 1
    picked = [row for repo in repos for row in by_repo[repo][:take[repo]]]
    return sorted(picked, key=lambda r: r["instance_id"])


def load_instances(dataset: str, split: str, limit: int = 0,
                   instance_ids: list[str] | None = None,
                   sample: int = 0, seed: int = 1) -> list[dict]:
    """Pull SWE-bench instances via the datasets library. Each row has (at
    minimum) instance_id, repo, base_commit, problem_statement."""
    from datasets import load_dataset
    ds = load_dataset(dataset, split=split)
    rows = [dict(r) for r in ds]
    if instance_ids:
        wanted = set(instance_ids)
        rows = [r for r in rows if r["instance_id"] in wanted]
    if sample and sample > 0:
        rows = sample_across_repos(rows, sample, seed)
    if limit and limit > 0:
        rows = rows[:limit]
    return rows


# ── Repo checkout (cached bare clone -> fast local clone per instance) ─────

def _run_git(args: list[str], cwd: str | Path | None = None) -> str:
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout


def _cache_repo(repo: str, cache_dir: Path) -> Path:
    """Bare-clone `repo` (SWE-bench's "owner/name" form) once into cache_dir,
    reused by every instance that shares this repo (SWE-bench repeats repos
    heavily — django/django alone backs 100+ Lite instances)."""
    slug = repo.replace("/", "__")
    bare = cache_dir / f"{slug}.git"
    if not bare.exists():
        cache_dir.mkdir(parents=True, exist_ok=True)
        _run_git(["clone", "--bare", f"https://github.com/{repo}.git", str(bare)])
    return bare


def _rmtree_force(path: Path) -> None:
    """shutil.rmtree that survives Windows' git checkouts: git marks
    .git/objects/pack/*.idx and *.pack read-only, and Windows refuses to
    delete a read-only file until the attribute is cleared (unlike Linux,
    where deletion only depends on the containing directory's permissions)."""
    import shutil
    import stat

    def _on_error(func, p, exc_info):
        os.chmod(p, stat.S_IWRITE)
        func(p)

    shutil.rmtree(path, onerror=_on_error)


def prepare_repo(instance: dict, work_dir: Path, cache_dir: Path) -> Path:
    """Return a checked-out working copy of the instance's repo at base_commit,
    fresh under work_dir/<instance_id> (removed and recreated if it exists)."""
    bare = _cache_repo(instance["repo"], cache_dir)
    inst_dir = work_dir / instance["instance_id"]
    if inst_dir.exists():
        _rmtree_force(inst_dir)
    inst_dir.parent.mkdir(parents=True, exist_ok=True)
    _run_git(["clone", str(bare), str(inst_dir)])
    _run_git(["checkout", instance["base_commit"]], cwd=inst_dir)
    return inst_dir


# ── Prompt + agent run ──────────────────────────────────────────────────────

_TASK_TEMPLATE = """You are fixing a real GitHub issue in a checked-out repository.

Repository working directory (all your file/shell operations happen here):
{repo_path}

## Issue
{problem_statement}

## Instructions
- Locate the relevant code and make the minimal change that resolves the issue.
- Don't touch tests or unrelated files.
- You may run the project's existing tests to sanity-check your fix, but don't
  spend excessive turns exploring — this repo is large; be targeted (grep/glob
  for the failing area first).
- When you believe the fix is complete, stop. Do not commit or create a PR —
  the diff is captured for you.
"""


def build_task_prompt(instance: dict, repo_path: Path) -> str:
    return _TASK_TEMPLATE.format(
        repo_path=str(repo_path),
        problem_statement=instance.get("problem_statement", "").strip(),
    )


_ENGINE_FAILURE = re.compile(r"^manager: (?:AdaptOrch|QweenBee) error \(|^anet: error \(")

ENGINES = ("config", "anet", "adaptorch", "qweenbee", "agent", "claude")


def configured_engine() -> str:
    """The engine the CLI uses for a typed message: orchestration.engine."""
    from anet.core.config_loader import load
    name = str(((load() or {}).get("orchestration") or {}).get("engine", "anet")).lower()
    return "anet" if name in ("anet", "solo") else name


def configure(backend: str, learn: bool) -> None:
    """In-memory config tweaks for a batch run (anet.config.yaml is untouched).

    --backend: every model on one subscription backend (same as the engine
    bench). Always: no memory-extraction pass and no memory nudge, so benchmark
    transcripts never land in the user's long-term memory. Unless --learn:
    no new skills either, so task N can't benefit from a lesson written on
    task N-1 and the user's skill library isn't filled with SWE-bench notes.
    Existing skills and memory are still *read*, as in a normal session."""
    import copy
    from anet.core import config_loader
    if backend:
        from anet.QweenBee.bench import apply_backend
        apply_backend(backend)
    cfg = copy.deepcopy(config_loader.load() or {})
    cfg["memory"] = dict(cfg.get("memory") or {}, user_profile_enabled=False,
                         nudge_enabled=False, incremental_interval=0)
    if not learn:
        cfg["skills"] = dict(cfg.get("skills") or {}, creation_threshold=10**9)
    config_loader._cache = cfg


class Runner:
    """One way of solving an instance: an ANet engine through its front door
    (run_turn on a fresh session, as the CLI does), one agent standalone, or
    Claude Code on its own as the baseline."""

    def __init__(self, engine: str, agent_name: str, claude_model: str):
        self.engine = engine
        self.claude_model = claude_model
        self.label = ""
        if engine == "claude":
            self.label = f"claude-alone{('-' + claude_model) if claude_model else ''}"
            return
        from anet.QweenBee.bench import build_agents_and_tools, make_engines
        agents, self.tools = build_agents_and_tools()
        # Agents carry memory_tool: let them recall, never save or delete.
        if "memory_tool" in self.tools:
            recall = self.tools["memory_tool"]["run"]

            async def read_only(args: dict) -> dict:
                if (args or {}).get("action") not in ("search", "list"):
                    return {"error": "memory is read-only in this run"}
                return await recall(args)
            self.tools["memory_tool"]["run"] = read_only
        if engine == "agent":
            from anet.AnetAgents.agents_config import AGENTS
            pool = {a["name"]: a for a in agents}
            if agent_name not in pool:       # enabled or not, it can still be run alone
                match = next((dict(a) for a in AGENTS if a.get("name") == agent_name), None)
                if match is None:
                    raise ValueError(f"no agent named {agent_name!r} (have: {sorted(pool)})")
                from anet.AnetTools.toolsets import expand_tools
                match["tools"] = [t for t in expand_tools(match) if t in self.tools]
                pool[agent_name] = match
            self.agent = pool[agent_name]
            self.label = f"anet-agent-{agent_name}"
        else:
            self.runner = make_engines([engine], agents, self.tools)[engine]
            self.label = "anet-loop" if engine == "anet" else f"anet-{engine}"

    async def solve(self, iid: str, prompt: str, repo_path: Path) -> dict:
        """Run once inside repo_path. Returns reply + usage (input counts
        cache reads/writes, the same way ANet's backends count it)."""
        if self.engine == "claude":
            return await asyncio.to_thread(self._claude, prompt, repo_path)

        import tempfile
        from anet.core import tokens

        failures: list[str] = []

        def on_status(msg: str) -> None:
            print(f"    [{msg}]", flush=True)
            # Engines catch their own crashes and turn them into a polite
            # reply ("AdaptOrch error (...)"), so watch for that here.
            if _ENGINE_FAILURE.search(msg or ""):
                failures.append(msg)

        usage = tokens.begin()
        prev_cwd = os.getcwd()
        os.chdir(repo_path)
        try:
            if self.engine == "agent":
                from anet.core import orchestrator
                result = await orchestrator.run(self.agent, self.tools, prompt, [], on_status)
                reply = (result or {}).get("text", "")
            else:
                from anet.core.store import ConversationStore
                from anet.core.context import on_status as status_var
                tk = status_var.set(on_status)
                try:
                    with tempfile.TemporaryDirectory(prefix="anet-swe-",
                                                     ignore_cleanup_errors=True) as tmp:
                        async with ConversationStore(str(Path(tmp) / "swe.db")) as store:
                            result = await self.runner.run_turn(f"swe-{iid}", store, prompt)
                finally:
                    status_var.reset(tk)
                reply = result.reply
        finally:
            os.chdir(prev_cwd)
        # A failed turn must not be recorded as an (empty) prediction: it would
        # count as unresolved and be skipped on the next run instead of retried.
        if failures:
            raise RuntimeError(failures[-1])
        if reply.lstrip().startswith("[chain failed:"):
            raise RuntimeError(reply.strip()[:600])
        if usage.calls == 0:
            raise RuntimeError(f"no model call was made: {reply.strip()[:300]}")
        return {
            "reply": reply,
            "input_tokens": usage.prompt,
            "output_tokens": usage.completion,
            "cache_read": usage.cache_read,
            "cache_write": usage.cache_creation,
            "calls": usage.calls,
            "by_stage": dict(usage.by_stage),
            "subtasks": usage.subtasks,
        }

    def _claude(self, prompt: str, repo_path: Path) -> dict:
        """Baseline: plain `claude -p` in the checkout with its own tools and
        no permission prompts. No MCP servers and no user/project settings, so
        nothing outside Claude Code itself takes part."""
        from anet.core.backends.base import resolve_command, child_env
        argv = resolve_command("claude") + [
            "-p", "--output-format", "json",
            "--permission-mode", "bypassPermissions",
            "--strict-mcp-config", "--setting-sources", "",
            "--no-session-persistence",
        ]
        if self.claude_model:
            argv += ["--model", self.claude_model]
        proc = subprocess.run(argv, input=prompt, cwd=repo_path, capture_output=True,
                              text=True, encoding="utf-8", errors="replace",
                              env=child_env(("ANTHROPIC_API_KEY",)), timeout=3600)
        try:
            data = json.loads(proc.stdout.strip().splitlines()[-1])
        except Exception:
            raise RuntimeError(f"claude exited {proc.returncode}: "
                               f"{(proc.stderr or proc.stdout).strip()[-600:]}")
        if data.get("is_error"):
            raise RuntimeError(f"claude: {data.get('result') or data.get('subtype')}")
        u = data.get("usage") or {}
        cr = int(u.get("cache_read_input_tokens") or 0)
        cw = int(u.get("cache_creation_input_tokens") or 0)
        return {
            "reply": data.get("result") or "",
            "input_tokens": int(u.get("input_tokens") or 0) + cr + cw,
            "output_tokens": int(u.get("output_tokens") or 0),
            "cache_read": cr,
            "cache_write": cw,
            "calls": int(data.get("num_turns") or 0),
            "by_stage": {},
            "subtasks": 0,
        }


# ── Patch capture ────────────────────────────────────────────────────────────

def capture_patch(repo_path: Path) -> str:
    """Stage everything (so new files are included) and diff against the
    checked-out base_commit — the standard way to turn an agent's edits into
    a SWE-bench-format unified diff."""
    _run_git(["add", "-A"], cwd=repo_path)
    diff = _run_git(["diff", "--cached"], cwd=repo_path)
    return diff


# ── Predictions I/O (resumable) ──────────────────────────────────────────────

def load_done_ids(out_path: Path) -> set[str]:
    if not out_path.exists():
        return set()
    done = set()
    with open(out_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                done.add(json.loads(line)["instance_id"])
            except Exception:
                continue
    return done


def append_prediction(out_path: Path, record: dict) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(record) + "\n")


def append_jsonl(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(record) + "\n")


def append_error(err_path: Path, instance_id: str, error: str) -> None:
    err_path.parent.mkdir(parents=True, exist_ok=True)
    with open(err_path, "a", encoding="utf-8") as f:
        f.write(json.dumps({"instance_id": instance_id, "error": error}) + "\n")


# ── Main ──────────────────────────────────────────────────────────────────────

async def main_async(args: argparse.Namespace) -> None:
    work_dir = Path(args.work_dir)
    cache_dir = Path(args.cache_dir)

    if args.engine != "claude":
        configure(args.backend, args.learn)
    if args.engine == "config":
        args.engine = configured_engine()
        print(f"engine from anet.config.yaml: {args.engine}")
    runner = Runner(args.engine, args.agent, args.claude_model)
    model_name = args.model_name or runner.label
    out_path = Path(args.out) if args.out else _HERE / f"predictions.{model_name}.jsonl"
    err_path = out_path.with_name(out_path.stem + ".errors.jsonl")
    meta_path = out_path.with_name(out_path.stem + ".meta.jsonl")

    instance_ids = [s.strip() for s in args.instance_ids.split(",")] if args.instance_ids else None
    instances = load_instances(args.dataset, args.split, args.limit, instance_ids,
                               args.sample, args.seed)

    done = load_done_ids(out_path)
    todo = [i for i in instances if i["instance_id"] not in done]
    print(f"{len(instances)} instance(s) selected, {len(done)} already done, "
          f"{len(todo)} to run  (engine={args.engine}, name={model_name}).")

    for n, instance in enumerate(todo, 1):
        iid = instance["instance_id"]
        print(f"\n[{n}/{len(todo)}] {iid}  ({instance.get('repo')})")
        t0 = time.monotonic()
        meta: dict = {"instance_id": iid, "model_name": model_name, "engine": args.engine,
                      "backend": args.backend or None}
        try:
            repo_path = prepare_repo(instance, work_dir, cache_dir)
            prompt = build_task_prompt(instance, repo_path)
            t_run = time.monotonic()
            run = await runner.solve(iid, prompt, repo_path)
            meta["seconds"] = round(time.monotonic() - t_run, 1)
            patch = capture_patch(repo_path)
            append_prediction(out_path, {
                "instance_id": iid,
                "model_name_or_path": model_name,
                "model_patch": patch,
            })
            reply = run.pop("reply", "") or ""
            meta.update(run, tokens=run["input_tokens"] + run["output_tokens"],
                        patch_lines=patch.count("\n"), reply=reply[:2000], error=None)
            status = (f"ok{'' if patch.strip() else ' (empty diff)'}  "
                      f"{meta['tokens']:,} tokens, {run['calls']} calls")
        except Exception as exc:
            append_error(err_path, iid, str(exc))
            meta.setdefault("seconds", round(time.monotonic() - t0, 1))
            meta["error"] = str(exc)[:2000]
            status = f"ERROR: {exc}"
        meta["ts"] = datetime.now(timezone.utc).isoformat()
        append_jsonl(meta_path, meta)
        print(f"  -> {status}  ({time.monotonic() - t0:.1f}s)")

    print(f"\nPredictions: {out_path}")
    print(f"Per-task log: {meta_path}")
    if err_path.exists():
        print(f"Errors:      {err_path}")
    try:
        from anet.core import backends
        backends.shutdown()
    except Exception:
        pass


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate SWE-bench predictions with an Anet agent")
    parser.add_argument("--dataset", default="princeton-nlp/SWE-bench_Lite",
                        help="HF dataset name (e.g. princeton-nlp/SWE-bench_Verified)")
    parser.add_argument("--split", default="test")
    parser.add_argument("--limit", type=int, default=0, help="0 = no limit")
    parser.add_argument("--sample", type=int, default=0,
                        help="pick N tasks spread across all repos (fixed by --seed); 0 = off")
    parser.add_argument("--seed", type=int, default=1, help="seed for --sample")
    parser.add_argument("--instance_ids", default="", help="comma-separated list to run only these")
    parser.add_argument("--engine", default="config", choices=ENGINES,
                        help="config (default): the engine anet.config.yaml sets, as the CLI uses it; "
                             "anet/adaptorch/qweenbee: that engine through the front door "
                             "(as the CLI runs it); agent: one agent standalone (--agent); "
                             "claude: Claude Code alone, the baseline")
    parser.add_argument("--agent", default="code_agent", help="agent for --engine agent")
    parser.add_argument("--backend", default="",
                        help="run every model on one subscription backend, e.g. claude_code:haiku "
                             "(in memory; default: anet.config.yaml as-is)")
    parser.add_argument("--claude_model", default="",
                        help="model for --engine claude (e.g. claude-sonnet-5-5; default: CLI default)")
    parser.add_argument("--learn", action="store_true",
                        help="let ANet write new skills during the run (off by default)")
    parser.add_argument("--model_name", default="",
                        help="model_name_or_path in the predictions file "
                             "(default: anet-loop, anet-<engine>, anet-agent-<agent> or claude-alone[-model])")
    parser.add_argument("--work_dir", default=str(_REPO_ROOT / ".swebench_work"),
                        help="scratch dir for per-instance checkouts")
    parser.add_argument("--cache_dir", default=str(_REPO_ROOT / ".swebench_cache"),
                        help="bare-clone cache dir, reused across instances of the same repo")
    parser.add_argument("--out", default="",
                        help="predictions file (default: tests/SWE_bench/predictions.<model_name>.jsonl)")
    args = parser.parse_args()
    if hasattr(sys.stdout, "reconfigure"):      # status lines use → and τ; Windows pipes are cp1252
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    asyncio.run(main_async(args))


if __name__ == "__main__":
    main()
