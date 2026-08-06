# kimi-cli Core Engine — Reading Guide

The core engine lives in `src/kimi_cli/soul/` — everything else is plumbing around it.

## The one file that matters

**`src/kimi_cli/soul/kimisoul.py`** (1963 lines) — this is the agent loop.

Three functions, read them in this order:

| Function | Line | Purpose |
|---|---|---|
| `run()` | 659 | entry point for one user turn |
| `_agent_loop()` | 937 | the while-loop: step guard → compaction → checkpoint → step |
| `_step()` | 1111 | one LLM call + tool execution |

Both `_agent_loop` and `_step` have a numbered lifecycle docstring at the top (2a, 2b, 2e.1, 2e.2...) and the body is sectioned with matching `── 2c. ──` comments. Read the docstring, then follow the numbered markers down. That's the whole engine.

**The tell for "this is the core" in any agent codebase:** find the `while True:` that ends when the model stops requesting tools. Here it's `kimisoul.py:1002`.

## Reading order (4 sessions, don't do it all at once)

### 1. Contracts first — 30 min

- `soul/__init__.py` — the Soul Protocol (line 104). Tells you what a soul must do before you see how kimisoul does it.
- `packages/kosong/src/kosong/message.py` — Message/ContentPart types. Every loop is just a list of these growing.

### 2. The loop — the main event

- `soul/kimisoul.py` → `run` → `_agent_loop` → `_step`.
- Ignore telemetry/hook/wire_send lines on the first pass, they're noise for you right now.

### 3. What the loop calls out to

- `packages/kosong/src/kosong/_generate.py` (130 lines) — the actual LLM call. Small, read it whole.
- `soul/toolset.py` — tool dispatch, what the model can actually do
- `soul/context.py` — the message history + token accounting
- `soul/compaction.py` — what happens when history overflows

### 4. Decision-making side-paths (read only after 1–3 click)

- `soul/approval.py` — permission gating
- `soul/dynamic_injection.py` + `soul/dynamic_injections/plan_mode.py` — how extra context gets injected per-step

## Skip entirely for now

`ui/`, `web/`, `vis/`, `acp/`, `telemetry/`, `wire/`, `cli/` (2628 lines of arg parsing), `hooks/`, `notifications/`. None of it makes decisions.

## Method, since that's the actual goal

Don't read files, trace one request. Pick "list the files in this dir" and follow it:

```
__main__.py → cli/__init__.py → app.py → session.py → KimiSoul.run
  → _step → kosong LLM call → toolset dispatch → result back into context
  → loop again
```

Write the chain down as you go. When you hit something you don't understand, note it and keep going — don't rabbit-hole. Second pass fills the gaps.
