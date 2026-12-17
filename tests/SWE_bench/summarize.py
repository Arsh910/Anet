"""
summarize.py — one table comparing every run in this folder.

Reads each predictions.<name>.meta.jsonl (tokens/time per instance, written by
generate_predictions.py) and, when present, the harness report
<name>.<run_id>.json (resolved ids, written by run_evaluation in whatever
folder it ran from). Only instances that every listed run attempted are used
for the "common" columns, so runs of different sizes still compare fairly.

    python tests/SWE_bench/summarize.py
    python tests/SWE_bench/summarize.py --reports /path/to/reports/dir
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

_HERE = Path(__file__).resolve().parent


def _read_jsonl(path: Path) -> list[dict]:
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return rows


def load_runs(folder: Path) -> dict[str, dict[str, dict]]:
    """name -> instance_id -> latest meta row (a rerun replaces the old row)."""
    runs: dict[str, dict[str, dict]] = {}
    for p in sorted(folder.glob("predictions.*.meta.jsonl")):
        name = p.name[len("predictions."):-len(".meta.jsonl")]
        latest: dict[str, dict] = {}
        for r in _read_jsonl(p):
            latest[r["instance_id"]] = r
        runs[name] = latest
    return runs


def load_resolved(folders: list[Path], name: str) -> tuple[set[str] | None, str | None]:
    """Resolved ids from the newest report for this name, or None if not scored."""
    reports = []
    for d in folders:
        reports += [p for p in d.glob(f"{name.replace('/', '__')}.*.json")]
    if not reports:
        return None, None
    newest = max(reports, key=lambda p: p.stat().st_mtime)
    data = json.loads(newest.read_text(encoding="utf-8"))
    return set(data.get("resolved_ids") or []), newest.name


def _mean(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None


def _k(n):
    if n is None:
        return "-"
    return f"{n / 1000:.1f}k" if n >= 1000 else f"{n:.0f}"


def main() -> None:
    ap = argparse.ArgumentParser(description="Compare SWE-bench runs")
    ap.add_argument("--dir", default=str(_HERE), help="folder with predictions.*.meta.jsonl")
    ap.add_argument("--reports", default="", help="extra folder with harness report .json files")
    args = ap.parse_args()

    folder = Path(args.dir)
    runs = load_runs(folder)
    if not runs:
        print(f"No predictions.*.meta.jsonl in {folder} yet.")
        return
    report_dirs = [folder, Path.cwd()] + ([Path(args.reports)] if args.reports else [])

    ok_sets = [{i for i, r in rows.items() if not r.get("error")} for rows in runs.values()]
    common = set.intersection(*ok_sets) if ok_sets else set()

    header = (f"{'run':<34} {'tasks':>5} {'errors':>6} {'empty':>5} {'resolved':>9} "
              f"{'tok/task':>9} {'out/task':>9} {'cache%':>6} {'calls':>5} {'sec/task':>8} "
              f"| {'common':>6} {'resolved':>8} {'tok/task':>9}")
    print(header)
    print("-" * len(header))
    for name, rows in runs.items():
        good = [r for r in rows.values() if not r.get("error")]
        errors = len(rows) - len(good)
        empty = sum(1 for r in good if not r.get("patch_lines"))
        resolved, report = load_resolved(report_dirs, name)
        res_txt = "-" if resolved is None else f"{len(resolved & set(rows))}/{len(good)}"
        inp = sum(r.get("input_tokens") or 0 for r in good)
        cache = sum(r.get("cache_read") or 0 for r in good)
        com = [rows[i] for i in common]
        com_res = "-" if resolved is None else str(len(resolved & common))
        print(f"{name:<34} {len(rows):>5} {errors:>6} {empty:>5} {res_txt:>9} "
              f"{_k(_mean([r.get('tokens') for r in good])):>9} "
              f"{_k(_mean([r.get('output_tokens') for r in good])):>9} "
              f"{(100 * cache / inp if inp else 0):>5.0f}% "
              f"{_mean([r.get('calls') for r in good]) or 0:>5.1f} "
              f"{_mean([r.get('seconds') for r in good]) or 0:>8.0f} "
              f"| {len(common):>6} {com_res:>8} {_k(_mean([r.get('tokens') for r in com])):>9}")
    print()
    print("tok/task = input (incl. cache) + output.  resolved '-' = not scored yet:")
    print("  python -m swebench.harness.run_evaluation --dataset_name SWE-bench/SWE-bench_Lite \\")
    print("    --predictions_path predictions.<run>.jsonl --run_id <id> --max_workers 2")


if __name__ == "__main__":
    main()
