"""
bench.py — engine benchmark: AnetLoop vs AdaptOrch vs QweenBee.

Runs a task suite through one or more engines with the SAME agents/tools, and
records per task: correctness (deterministic checks, see bench_checks.py),
wall-clock, tokens (input / output / cache-read), model calls, and how much of
the spend was orchestration overhead rather than work.

    python -m anet.QweenBee.bench --suite efficiency --engine all --backend claude_code:haiku
    python -m anet.QweenBee.bench --engine both --split all --limit 0     # legacy QweenBee suite

--backend runs every model (manager, agents, stages) on one subscription
backend, in memory — the pack's anet.config.yaml is not modified — and blocks
paid API calls. Omit it to use the pack config as-is.

Metrics that matter for efficiency:
  passed           every check passed (None = task has no checks)
  tokens           total input + output
  calls            model calls (a CLI-backend turn counts once)
  overhead_ratio   share of tokens spent in orchestration stages (decomposer,
                   planner, merger, arbiter, compress) rather than agent work
  handover_chars   context pasted into sub-agent prompts beyond their own task
  tokens_per_pass  total tokens / passed tasks — the headline number

No MCP servers, no ExAgents/ExTools: deliberately hermetic so every engine sees
an identical worker pool.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path


# ── Suite loading ────────────────────────────────────────────────────────────

def load_suite(path=None, split: str = "all", limit: int = 0) -> list[dict]:
    """Read bench_tasks.json (or a custom suite), filter by split, truncate."""
    if split not in ("all", "train", "val"):
        raise ValueError(f"unknown split: {split!r} (expected 'all', 'train', or 'val')")
    here = Path(__file__).resolve().parent
    aliases = {"efficiency": here / "bench_efficiency.json", "qweenbee": here / "bench_tasks.json"}
    p = aliases.get(path) if path in aliases else (Path(path) if path else here / "bench_tasks.json")
    with open(p, "r", encoding="utf-8") as f:
        tasks = json.load(f)
    if split != "all":
        tasks = [t for t in tasks if t.get("split") == split]
    if limit and limit > 0:
        tasks = tasks[:limit]
    return tasks


# ── Agent/tool construction (identical worker pool for both engines) ───────

OVERHEAD_STAGES = frozenset({"decomposer", "planner", "synthesizer", "merger",
                             "arbiter", "compress", "diet"})


def apply_backend(spec: str) -> None:
    """Run every model on one subscription backend, in memory only.

    spec: "claude_code", "claude_code:haiku", "codex", "codex:gpt-5.4". The
    manager, every agent and every stage use it (cheap stages use its cheap
    tier); paid API calls are blocked; memory extraction is off so runs don't
    write to the user's long-term memory."""
    import copy
    from anet.core import config_loader, backends
    provider, _, model = spec.partition(":")
    if not backends.is_cli(provider):
        raise ValueError(f"--backend must be one of {backends.names()} (got {provider!r})")
    cfg = copy.deepcopy(config_loader.load() or {})
    entry = {"provider": provider, **({"model": model} if model else {})}
    cfg["manager"] = dict(entry)
    cfg["agents"] = {}                    # every agent inherits the manager
    orch = dict(cfg.get("orchestration") or {})
    for stage in ("decomposer", "planner", "synthesizer", "compress", "skills", "memory", "diet"):
        orch.pop(stage, None)
    if isinstance(orch.get("anet"), dict):          # the main loop follows the manager too
        orch["anet"] = {k: v for k, v in orch["anet"].items() if k not in ("model", "provider")}
    cfg["orchestration"] = orch
    cfg["allow_paid_api_fallback"] = False
    cfg["memory"] = dict(cfg.get("memory") or {}, user_profile_enabled=False,
                         nudge_enabled=False, incremental_interval=0)
    config_loader._cache = cfg


def build_agents_and_tools() -> tuple[list[dict], dict]:
    """The same enabled-agents + resolved-tools setup app.py builds for the
    main engine path, minus MCP/ExAgents/ExTools (kept hermetic on purpose).
    Model/provider are resolved from the CURRENT config (agent override, else
    the manager's), so an in-memory --backend override takes effect."""
    from anet.AnetAgents.agents_config import AGENTS
    from anet.core.tool_loader import load_tools
    from anet.AnetTools.toolsets import expand_tools
    from anet.core.config_loader import agent_overrides, manager_config

    tools = load_tools()
    overrides = agent_overrides() or {}
    mgr = manager_config() or {}
    agents = [dict(a) for a in AGENTS if a.get("enabled", False)]
    for agent in agents:
        resolved = expand_tools(agent)
        agent["tools"] = [t for t in resolved if t in tools]
        ov = overrides.get(agent["name"]) or {}
        if ov:
            for k in ("model", "provider", "max_steps"):
                if k in ov:
                    agent[k] = ov[k]
        elif mgr.get("provider"):
            agent["provider"] = mgr["provider"]
            agent["model"] = mgr.get("model")

    # Delegation tools need the worker pool (AnetLoop's spawn/orchestrate).
    try:
        from anet.AnetTools import spawn_tool, orchestrate_tool
        spawn_tool.configure(tools, agents)
        orchestrate_tool.configure(tools, agents)
    except Exception:
        pass
    return agents, tools


ENGINE_NAMES = ("anet", "adaptorch", "qweenbee")


def make_engines(names: list[str], agents: list[dict], tools: dict) -> dict[str, object]:
    from anet.core.anet_loop import AnetLoop
    from anet.core.AdaptOrch.coordinator import AdaptOrchEngine
    from anet.QweenBee.coordinator import QweenBeeEngine
    table = {"anet": AnetLoop, "adaptorch": AdaptOrchEngine, "qweenbee": QweenBeeEngine}
    return {name: table[name](agents, tools, manager_tools={}) for name in names}


# ── Paths ─────────────────────────────────────────────────────────────────────

def _results_path() -> Path:
    from anet.core import paths
    return paths.home() / "orchestration" / "bench_results.jsonl"


def _qweenbee_evidence_path() -> Path:
    from anet.core import paths
    return paths.home() / "orchestration" / "queenbee_evidence.jsonl"


def _count_lines(path: Path) -> int:
    if not path.exists():
        return 0
    with open(path, "r", encoding="utf-8") as f:
        return sum(1 for line in f if line.strip())


def _rows_since(path: Path, start_count: int) -> list[dict]:
    if not path.exists():
        return []
    rows: list[dict] = []
    with open(path, "r", encoding="utf-8") as f:
        lines = [l for l in f if l.strip()]
    for line in lines[start_count:]:
        try:
            rows.append(json.loads(line))
        except Exception:
            continue
    return rows


def append_result(row: dict, path=None) -> None:
    """Best-effort append — a bad write must not kill an in-progress bench run."""
    try:
        p = Path(path) if path else _results_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
    except Exception:
        pass


# ── Running one task through one engine ─────────────────────────────────────

async def run_one(engine_name: str, engine, task: dict, *, thread_prefix: str = "bench") -> dict:
    """Run a single task through a single engine on a fresh temp-db thread, in
    its own scratch directory, then grade it. Never raises (errors are
    captured in the row)."""
    from anet.core import tokens
    from anet.core.store import ConversationStore
    from anet.QweenBee import bench_checks

    evidence_path = _qweenbee_evidence_path()
    start_evidence = _count_lines(evidence_path) if engine_name == "qweenbee" else 0

    tmp = Path(tempfile.mkdtemp(prefix=f"anet-bench-{task['id']}-{engine_name}-"))
    work = tmp / "work"
    work.mkdir()
    db_path = str(tmp / "bench.db")
    thread_id = f"{thread_prefix}-{task['id']}-{engine_name}"

    tokens.begin()
    t0 = time.monotonic()
    reply, error = "", None
    try:
        prompt = bench_checks.prepare(task, work)
        async with ConversationStore(db_path) as store:
            result = await engine.run_turn(thread_id, store, prompt)
        reply = result.reply
    except Exception as exc:
        error = str(exc)
    elapsed = time.monotonic() - t0
    usage = tokens.current()

    passed, notes = (None, [])
    if error is None:
        try:
            passed, notes = bench_checks.evaluate(task, reply, work)
        except Exception as exc:
            passed, notes = False, [f"check crashed: {exc}"]
    elif task.get("checks"):
        passed, notes = False, [f"engine error: {error}"]

    by_stage = dict(usage.by_stage) if usage else {}
    total = usage.total if usage else None
    overhead = sum(v for k, v in by_stage.items() if k in OVERHEAD_STAGES)

    row = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "engine": engine_name,
        "task_id": task["id"],
        "request_class": task.get("request_class"),
        "split": task.get("split"),
        "ok": error is None,
        "passed": passed,
        "check_notes": notes,
        "seconds": round(elapsed, 2),
        "tokens": total,
        "input_tokens": usage.prompt if usage else None,
        "output_tokens": usage.completion if usage else None,
        "cache_read": usage.cache_read if usage else None,
        "calls": usage.calls if usage else None,
        "overhead_tokens": overhead,
        "overhead_ratio": round(overhead / total, 4) if total else None,
        "handover_chars": usage.handover_chars if usage else None,
        "subtasks": usage.subtasks if usage else None,
        "by_stage": by_stage,
        "reply_chars": len(reply),
        "reply": reply[:4000],
        "work_dir": str(work),
        "error": error,
        "qweenbee": None,
    }
    if engine_name == "qweenbee":
        new_rows = _rows_since(evidence_path, start_evidence)
        if new_rows:
            r = new_rows[-1]
            out = r.get("outcome") or {}
            row["qweenbee"] = {
                "source": r.get("source"),
                "consistency": out.get("consistency"),
                "skills_used": out.get("skills_used"),
            }
    return row


async def run_suite(engine_name: str, engine, tasks: list[dict], *,
                    results_path=None, quiet: bool = False) -> list[dict]:
    """Run every task through one engine, appending + returning result rows.
    Shared by bench's CLI and evolve.py's val passes."""
    rows = []
    for i, task in enumerate(tasks, 1):
        if not quiet:
            print(f"[{engine_name}] {task['id']} ({i}/{len(tasks)})...", flush=True)
        row = await run_one(engine_name, engine, task)
        append_result(row, results_path)
        rows.append(row)
        if not quiet:
            if not row["ok"]:
                status = f"ERROR: {row['error']}"
            elif row.get("passed") is None:
                status = "unchecked"
            else:
                status = "PASS" if row["passed"] else "FAIL " + "; ".join(row["check_notes"])[:160]
            extra = f"  [{row['qweenbee']['source']}]" if row.get("qweenbee") else ""
            oh = row.get("overhead_ratio")
            print(f"  -> {status}  {row['seconds']}s  {row['tokens']} tok  "
                  f"{row.get('calls')} calls  overhead {oh if oh is not None else '-'}{extra}")
    return rows


# ── Aggregation (pure — unit-testable without any LLM call) ────────────────

def aggregate_results(rows: list[dict]) -> dict[tuple[str, str], dict]:
    """Latest row per (engine, task_id) wins — a rerun task doesn't double-count."""
    latest: dict[tuple[str, str], dict] = {}
    for r in rows:
        latest[(r["engine"], r["task_id"])] = r
    return latest


def _mean(xs: list, nd: int = 1):
    xs = [x for x in xs if x is not None]
    return round(sum(xs) / len(xs), nd) if xs else None


def summarize(rows: list[dict]) -> dict[str, dict]:
    """Per-engine aggregates over the latest-row-per-task set."""
    latest = list(aggregate_results(rows).values())
    by_engine: dict[str, list[dict]] = {}
    for r in latest:
        by_engine.setdefault(r["engine"], []).append(r)

    summary: dict[str, dict] = {}
    for engine, rs in by_engine.items():
        n = len(rs)
        ok = sum(1 for r in rs if r.get("ok"))
        checked = [r for r in rs if r.get("passed") is not None]
        passed = sum(1 for r in checked if r.get("passed"))
        tok = [r["tokens"] for r in rs if r.get("tokens") is not None]
        qb_rows = [r["qweenbee"] for r in rs if r.get("qweenbee")]
        cons = [q["consistency"] for q in qb_rows if q.get("consistency") is not None]
        fallbacks = sum(1 for q in qb_rows if q.get("source") == "fallback")
        total_tok = sum(tok) if tok else 0
        overhead_tok = sum(r.get("overhead_tokens") or 0 for r in rs)
        summary[engine] = {
            "n": n,
            "ok": ok,
            "checked": len(checked),
            "passed": passed,
            "pass_rate": round(passed / len(checked), 3) if checked else None,
            "mean_seconds": _mean([r.get("seconds") for r in rs], 2),
            "mean_tokens": _mean(tok, 1),
            "total_tokens": total_tok or None,
            "tokens_per_pass": round(total_tok / passed, 1) if passed and tok else None,
            "mean_calls": _mean([r.get("calls") for r in rs], 2),
            "cache_read_share": (round(sum(r.get("cache_read") or 0 for r in rs)
                                       / max(1, sum(r.get("input_tokens") or 0 for r in rs)), 3)
                                 if any(r.get("input_tokens") for r in rs) else None),
            "overhead_ratio": round(overhead_tok / total_tok, 3) if total_tok else None,
            "mean_handover_chars": _mean([r.get("handover_chars") for r in rs], 0),
            "mean_consistency": round(sum(cons) / len(cons), 3) if cons else None,
            "fallback_rate": round(fallbacks / len(qb_rows), 3) if qb_rows else None,
        }
    return summary


def _fmt(v) -> str:
    return "-" if v is None else str(v)


def print_summary(summary: dict[str, dict]) -> None:
    cols = [("engine", 10), ("pass", 7), ("tok/pass", 10), ("mean_tok", 10), ("calls", 6),
            ("cache%", 7), ("overhead%", 10), ("handover", 9), ("mean_s", 8)]
    print("\n" + " ".join(f"{c:>{w}}" if i else f"{c:<{w}}" for i, (c, w) in enumerate(cols)))
    for engine, s in summary.items():
        pas = f"{s['passed']}/{s['checked']}" if s.get("checked") else f"{s['ok']}/{s['n']}*"
        pct = lambda v: "-" if v is None else f"{v * 100:.0f}"
        vals = [engine, pas, _fmt(s.get("tokens_per_pass")), _fmt(s.get("mean_tokens")),
                _fmt(s.get("mean_calls")), pct(s.get("cache_read_share")),
                pct(s.get("overhead_ratio")), _fmt(s.get("mean_handover_chars")),
                _fmt(s.get("mean_seconds"))]
        print(" ".join(f"{v:>{w}}" if i else f"{v:<{w}}" for i, (v, (_, w)) in enumerate(zip(vals, cols))))
    if any(not s.get("checked") for s in summary.values()):
        print("  * no checks in this suite: 'pass' is runs without an exception, not correctness")


# ── CLI ───────────────────────────────────────────────────────────────────────

async def main_async(args: argparse.Namespace) -> None:
    if args.backend:
        apply_backend(args.backend)
    agents, tools = build_agents_and_tools()
    if args.engine == "both":
        names = ["adaptorch", "qweenbee"]
    elif args.engine == "all":
        names = list(ENGINE_NAMES)
    else:
        names = [n.strip() for n in args.engine.split(",") if n.strip()]
    unknown = [n for n in names if n not in ENGINE_NAMES]
    if unknown:
        raise SystemExit(f"unknown engine(s): {unknown} (choose from {ENGINE_NAMES})")
    engines = make_engines(names, agents, tools)
    tasks = load_suite(args.suite, args.split, args.limit)
    if args.tasks:
        wanted = {t.strip() for t in args.tasks.split(",")}
        tasks = [t for t in tasks if t["id"] in wanted]
    print(f"Bench: {len(tasks)} task(s), engine(s)={names}"
          + (f", backend={args.backend}" if args.backend else "") + "\n")

    all_rows: list[dict] = []
    try:
        for name in names:
            rows = await run_suite(name, engines[name], tasks)
            all_rows.extend(rows)
    finally:
        try:
            from anet.core import backends
            backends.shutdown()
        except Exception:
            pass

    print_summary(summarize(all_rows))
    print(f"\nrows appended to {_results_path()}")


def main() -> None:
    parser = argparse.ArgumentParser(description="ANet engine benchmark")
    parser.add_argument("--engine", default="both",
                        help="anet | adaptorch | qweenbee | comma list | all | both (adaptorch,qweenbee)")
    parser.add_argument("--split", choices=["all", "train", "val"], default="all")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--suite", default=None,
                        help="'efficiency', 'qweenbee' (default), or a path to a suite JSON")
    parser.add_argument("--tasks", default=None, help="comma list of task ids to run")
    parser.add_argument("--backend", default=None,
                        help="run everything on a subscription: claude_code[:model] | codex[:model] | antigravity[:model]")
    args = parser.parse_args()
    asyncio.run(main_async(args))


if __name__ == "__main__":
    main()
