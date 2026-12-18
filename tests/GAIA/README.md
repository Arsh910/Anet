# GAIA: does mixing models beat one good model?

Runs the same GAIA validation questions (web research, files, calculation,
multi-step reasoning; one exact answer each) through four setups:

| Setup | What it is | What it tells you |
|---|---|---|
| `anet-mixed` | engine and models from `anet.config.yaml` | the real product |
| `anet-claude` | same engine, every model on Claude | does mixing models help? |
| `claude-alone` | Claude Code by itself | does ANet beat the simple option? |
| `codex-alone` | Codex by itself | same, for the other plan |

## Setup (once)

1. Signed in to Hugging Face, open https://huggingface.co/datasets/gaia-benchmark/GAIA
   and accept the terms.
2. `env\Scripts\python -m pip install --target tests\GAIA\libs pyarrow`

## Run (Windows PowerShell, repo root)

```
env\Scripts\python tests\GAIA\run_gaia.py --sample 3      # try it
env\Scripts\python tests\GAIA\run_gaia.py                 # 20 questions, levels 1 and 2
env\Scripts\python tests\GAIA\run_gaia.py --report
```

`--setup`, `--levels 1,2,3`, `--seed`, `--claude_model`, `--codex_model`,
`--timeout` (seconds per question, default 900), `--media` (include audio/video
questions, left out by default because no setup can play them). Rerun to resume: finished
questions are skipped and errors retried. If you change models or engine,
use a new `--results` folder, or old rows will be mixed in.

## Reading the numbers

- Scoring follows GAIA's exact-match rules. Timeouts count as wrong.
- The table only compares questions every setup finished.
- Questions are left out of it if any setup opened a page that looks like a
  copy of the benchmark. Codex and web-search logs only show snippets, so this
  check can miss some.
- ~20 questions is a first look: a gap of 2-3 correct answers is noise.

## Good to know

- ANet's shell and Python tools run on this machine, unconfined and
  auto-approved, while agents read web pages. ANet's file tools can only write
  in the task folder. Codex keeps its sandbox; Claude Code gets a fixed tool list.
- ANet runs without MCP servers or ExAgents, never saves memory or new skills,
  but still recalls existing ones.
- `results/` holds GAIA answers and is git-ignored. GAIA's terms forbid resharing.
