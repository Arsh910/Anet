# SWE-bench harness for Anet

Two separate steps: **generate** patches with an Anet agent (this directory),
then **score** them with the official `swebench` package (Docker required).
This directory only does step 1 — the scorer has been checked with the gold patches.

## Setup

```
pip install datasets     # already installed in this env
pip install swebench     # only needed for step 2 (scoring)
```

Step 2 also needs **Docker running** — the official harness builds one image
per repo/environment and executes the real test suite inside a container per
instance. Step 1 needs `git` on PATH and network access to GitHub.

## Step 1 — generate predictions

```
python tests/SWE_bench/generate_predictions.py --limit 5                    # your front door (engine from anet.config.yaml)
python tests/SWE_bench/generate_predictions.py --limit 5 --engine claude    # baseline: Claude Code alone
python tests/SWE_bench/summarize.py                                          # side-by-side table
```

What it does, per instance:
1. Clones the instance's repo (cached bare-clone under `.swebench_cache/`,
   reused across instances that share a repo) and checks out `base_commit`
   into a fresh dir under `.swebench_work/<instance_id>/`.
2. Solves it with the chosen `--engine`, `cwd` scoped to that checkout:
   - `config` (default): whichever engine `orchestration.engine` names.
   - `anet`, `adaptorch`, `qweenbee`: that engine's `run_turn` on a
     fresh session, the same path the CLI takes (manager, delegation, skills
     and memory recall, step budget, compaction).
   - `agent`: one agent standalone, no manager (`--agent`, default `code_agent`).
   - `claude`: plain `claude -p` with its own tools, no MCP servers and no
     user settings: the baseline ANet has to beat.
3. `git add -A && git diff --cached` in the checkout captures the edits
   (including new files) as a unified diff.
4. Appends `{"instance_id", "model_name_or_path", "model_patch"}` to
   `predictions.<name>.jsonl`, and seconds, tokens (input incl. cache,
   output, cache read/write), calls and per-stage tokens to
   `predictions.<name>.meta.jsonl`.

During a run, memory extraction is off and skill creation is off (unless
`--learn`), so nothing is written to your memory or skill library and tasks
can't learn from each other. Existing skills and memory are still read.

Note on `calls`: for ANet a whole Claude Code / Codex turn counts as one call;
for the Claude baseline it is Claude Code's own turn count. Compare tokens and
time, not calls, across the two.

Useful flags:

| Flag | Default | Purpose |
|---|---|---|
| `--engine` | `config` | `config` (the engine in anet.config.yaml, as the CLI uses it), `anet`, `adaptorch`, `qweenbee`, `agent`, `claude` |
| `--backend` | (pack config) | every model on one backend, e.g. `claude_code:haiku`, in memory only |
| `--claude_model` | (CLI default) | model for `--engine claude`, e.g. `claude-sonnet-5-5` |
| `--learn` | off | let ANet write new skills during the run |
| `--dataset` | `princeton-nlp/SWE-bench_Lite` | same task ids as `SWE-bench/SWE-bench_Lite` |
| `--limit` | `0` (no limit) | cap instance count — start small |
| `--sample` / `--seed` | off / `1` | N tasks spread over all repos, the same set every time for a given seed |
| `--instance_ids` | (all) | comma-separated list to re-run specific instances |
| `--model_name` | `anet-loop`, `anet-<engine>`, `anet-agent-<agent>`, `claude-alone[-model]` | name in the predictions file and the report |
| `--out` | `tests/SWE_bench/predictions.<name>.jsonl` | resumable — already-recorded instance_ids are skipped on rerun |

For a fair comparison use the same model on both sides, e.g.
`--backend claude_code:sonnet` and `--engine claude --claude_model sonnet`.

Runs are **sequential**, not parallel — the script `os.chdir`s into each
checkout, which is process-global state. Docker-bound scoring (step 2) is
the actual bottleneck anyway, so this isn't the place to add concurrency.

Errors on individual instances are logged to `<out>.errors.jsonl` and don't
stop the run; a rerun with the same `--out` skips everything already done.

⚠️ **No sandboxing beyond the working directory.** Anet's filesystem/shell
tools have no root jail, and this script runs headless with `on_confirm`
defaulting to auto-approve (no one is there to click "yes"). The agent gets
real shell access to whatever it's pointed at. Run this inside a VM or
container you're OK with an LLM having shell access in — the same posture
the official evaluation step already assumes (it runs everything in Docker).

## Step 2 — score with the official harness

Run from `tests/SWE_bench` (in WSL, with that folder's `env` active), so the
report lands next to the predictions where `summarize.py` finds it.

```
python -m swebench.harness.run_evaluation \
  --predictions_path predictions.anet-loop.jsonl \
  --dataset_name SWE-bench/SWE-bench_Lite \
  --run_id my_run \
  --max_workers 4
```

This applies each patch inside a built container, runs the instance's
`FAIL_TO_PASS`/`PASS_TO_PASS` tests, and writes a report
(`<model_name_or_path>.my_run.json`) with resolved/unresolved counts — that
resolve rate is the number comparable to the SWE-bench leaderboard.

## Comparing engines

Run each engine you care about (each writes its own files), score each
predictions file with its own `--run_id`, then:

```
python tests/SWE_bench/summarize.py
```

One row per run: tasks, errors, empty patches, resolved, tokens and time per
task, cache share, and the same numbers over only the instances every run
attempted (the "common" columns), so runs of different sizes compare fairly.
