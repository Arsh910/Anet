# ANet — Architecture

Internals and design of ANet. For installation and day-to-day usage, see the
[main README](../README.md). For extending ANet, see the per-folder guides:
[ExTools](../anet_pack/ExTools/README.md) · [ExAgents](../anet_pack/ExAgents/README.md) ·
[mcps](../anet_pack/mcps/README.md) · [skills](../anet_pack/skills/README.md).

---

## Request lifecycle

Every turn goes through **AnetLoop** (`anet/core/anet_loop.py`) — the front door.
One generalist agent, one pass through the standard agent loop: it sees the
persona, the conversation window, and a curated toolset, then answers or calls
tools until done. No decomposition, no routing, no synthesis up front, so a
turn that needs none of that pays for none of it (AdaptOrch's decomposer spends
~720 tokens classifying "hi" before any work starts).

```mermaid
flowchart TD
    U(["You — natural-language request"]) --> L["AnetLoop · one agent loop"]
    L -->|"answers directly"| O(["Reply"])
    L -->|"tool calls"| T[("Tools · file / shell / web / code_intel")]
    T --> L
    L -->|"needs a specialist"| SP["spawn_tool · one sub-agent<br/>read_only=true for research"]
    L -->|"genuinely multi-part"| OR["orchestrate_tool → AdaptOrch / QweenBee"]
    SP --> L
    OR --> L
```

**Delegation is opt-in, per turn, never forced.** The prompt states the ladder
and tells the agent to stop at the first rung that fits:

1. **Do it yourself** — most tasks are a few tool calls, and delegating one of
   those costs far more time and tokens than running it.
2. **`spawn_tool`** — one piece of work needing a specialist's skills. Pass
   `read_only=true` for research/analysis: the sub-agent is handed a tool_map
   filtered to read/search tools, so it *structurally* cannot write. That makes
   it a context firewall — it explores widely and returns a compressed report.
3. **`orchestrate_tool`** — a genuinely large problem with several interdependent
   parts. Runs a full decompose-plan-execute-synthesise pipeline, so it is the
   most expensive option and never the answer for a task that is one command.

---

## Orchestration engines (opt-in)

**AdaptOrch** is what `orchestrate_tool` spins up by default (`delegate_engine`);
it can also be made the front door with `orchestration.engine: adaptorch`. It
decomposes the request into a subtask DAG, measures the graph's shape, and picks
the execution topology that fits.

```mermaid
flowchart TD
    U(["Task from orchestrate_tool"]) --> D{"Manager · Decompose"}
    D -->|"greeting / trivial"| R(["Direct reply"])
    D -->|"real task"| G["Build subtask DAG · compute ω / δ / γ"]
    G --> RT{"Route · Algorithm 1"}
    RT -->|"chain ω=1, or 1 node"| C["Collapse → ONE agent loop<br/>with an ordered plan"]
    RT -->|"wide, low coupling"| P["τ_P parallel"]
    RT -->|"coordination"| H["τ_H hierarchical"]
    RT -->|"mixed"| X["τ_X hybrid · layered"]
    P --> SY["Synthesize · Algorithm 2"]
    H --> SY
    X --> SY
    C --> O(["Final reply"])
    SY --> O
```

**Chain collapse.** A pure chain has ω=1 — no parallelism to buy. Running it as N
agent loops would pay N system prompts, N tool-schema payloads and N cold caches,
and hand each step only a truncated *text* summary of its predecessor instead of
the real tool results. So the coordinator executes a τ_S chain (and any one-node
DAG) as a **single** agent loop with the subtasks as an ordered plan, and skips
synthesis entirely. The router is untouched — τ_S remains a correct
classification, still logged for the learned-routing dataset; only its execution
changed.

Five phases (each emits a live status line; per-phase tokens are tracked):

- **Decompose** — an LLM turns the request into subtasks with `depends_on` edges,
  each assigned an agent — or fast-paths a trivial request straight to a reply.
- **DAG** — builds the graph and computes its metrics: **ω** (parallel width),
  **δ** (weighted critical-path depth), **γ** (coupling density), and the layers.
- **Route (Algorithm 1)** — picks a topology from the shape: **τ_P** parallel,
  **τ_S** sequential, **τ_H** hierarchical, or **τ_X** hybrid (layer-by-layer).
- **Execute** — the topology's executor runs each subtask through the shared agent
  loop, threading the right context (predecessor outputs, prior layers) to each.
- **Synthesize (Algorithm 2)** — combines the outputs with the operator that fits
  the join: **compose** (distinct parts), **aggregate** (research findings),
  **vote** (redundant answers → majority), **rank** (candidates), or **resolve**
  (a genuine contradiction → arbiter, with a bounded re-route loop). Streams the
  final answer. Consistency score is a signal *inside* vote/resolve — it no longer
  gates the whole merge, so distinct parallel outputs are composed, not arbitrated.

---

## Component architecture

```mermaid
flowchart LR
    subgraph CLI["CLI · main.py"]
        IN["Prompt + slash commands"]
    end
    subgraph FD["Front door · anet_loop.py (BaseEngine)"]
        AL["AnetLoop.run_turn — window + persona + curated tools"]
    end
    subgraph ENG["Orchestration engines (opt-in) · AdaptOrch / QweenBee"]
        DE["Decompose"] --> DG["DAG · ω/δ/γ"] --> RO["Route"] --> EX["Execute"] --> SY["Synthesize"]
    end
    subgraph RUN["Agent loop · orchestrator.py + agent_runner"]
        LOOP["Agentic loop · cycle detection · offload · recitation"]
    end

    IN --> AL
    AL --> IN
    AL --> LOOP
    AL -->|"orchestrate_tool"| DE
    SY --> AL
    EX --> LOOP
    LOOP --> TOOLS[("Built-in tools<br/>+ ExTools")]
    LOOP --> MCP[("MCP servers<br/>(from the active pack)")]
    AL --> STORE[("conversations.db<br/>full trajectories, keyed by thread")]
    RUN --> MEM[("RecMem<br/>(Chroma + fastembed)")]
    RUN --> SK[("skills/<br/>learned procedures")]
```

| Module | Responsibility |
|---|---|
| `anet/core/anet_loop.py` | **AnetLoop** — the front door. One generalist agent per turn; replays the persisted trajectory as history, persists the new one append-only, and delegates only when the task asks for it |
| `anet/core/engine_base.py` | **BaseEngine** — engine-agnostic infra every engine inherits: per-thread state, short-term memory (threshold compaction / legacy rolling window), the persistence helper, shared manager-model resolution |
| `anet/core/AdaptOrch/coordinator.py` | **AdaptOrchEngine** — an opt-in orchestration engine (subclasses `BaseEngine`); `run_turn` drives the five phases, collapsing chains and one-node DAGs into a single agent loop. A hard pipeline error surfaces as a clean error result — there is no legacy fallback |
| `anet/core/AdaptOrch/{dag,decomposer,router,executors,synthesizer,stage_models}` | **AdaptOrch** phases — decompose → DAG metrics ω/δ/γ → topology router (Algorithm 1) → parallel/sequential/hierarchical/hybrid executors → adaptive synthesis (Algorithm 2, the 5-operator dispatcher). `stage_models` resolves each stage's model. Each `run_subtask` runs an agent via the shared orchestrator loop |
| `anet/core/orchestrator.py` | The agentic loop for one agent: model ↔ tool-call iterations, cycle detection, confirmation gate, skill tracking. Shared — runs every subtask and `spawn_tool` |
| `anet/core/agent_runner.py` | One model call; provider dispatch (OpenAI-compatible, Anthropic, Vertex) |
| `anet/core/tokens.py` | Per-turn token accounting — running total in the spinner, per-stage breakdown in the routing log |
| `anet/AnetTools/toolsets.py` | Capability bundles + the COMMON baseline every agent inherits |
| `anet/core/store.py` | `aiosqlite` conversation store — one shared DB keyed by `thread`. Rows are FULL messages: the `meta` column carries `tool_calls` / `tool_call_id` / provider extras, so a trajectory round-trips unchanged. `load_visible()` is the text-only view for humans |
| `anet/core/context_window.py` | Short-term memory: threshold compaction and the legacy token-budgeted window, turn-boundary snapping, token accounting (pure logic; driven by `BaseEngine._maintain_summary`) |
| `anet/core/memory_store/` | Long-term memory — a **backend-pluggable** package: re-exports `recmem_store` (default) or `mem0_store`, selected by `memory.backend` |
| `anet/memory/recmem/` + `anet/memory/adapters.py` | Native **RecMem** engine (subconscious → episodic → semantic, recurrence-triggered consolidation) + its fastembed / chromadb / LLM provider adapters |
| `anet/core/skill_manager.py` | Self-improving skills — search, create, curate |
| `anet/core/mcp_loader.py` | MCP server lifecycle (launch, list tools, keep alive) |
| `anet/core/ex_loader.py` | Load ExTools/ExAgents from `exanet.config.yaml` |
| `anet/cli/banner.py` | Animated startup banner + README image export |

---

## Context & token efficiency

One rule underpins all of it: **on a provider that serves prompt-cached input,
never mutate a message after it enters the transcript.** Caches key on
byte-identical prefixes, so rewriting message *k* re-bills everything after it at
full price — the "saving" costs more than the resend it avoided, since cached
input reads at roughly 0.1×.

| Mechanism | What it does | Config |
|---|---|---|
| **Full-trajectory persistence** | The whole turn — the user message as sent, every tool call, every tool result, the reply — is stored and replayed verbatim next turn. The agent keeps what it already read and ran instead of re-deriving it, and the replayed prefix is a cache hit rather than fresh input | — |
| **Threshold compaction** | The transcript stays verbatim until it passes a fraction of the model's window, then **one** call folds the old portion into a rich summary and the last few turns stay verbatim. Between compactions the prefix does not move at all | `context.mode` (`full` / `window`), `window_tokens`, `compact_ratio`, `keep_tail_turns` |
| **Write-time offload** | A tool result over the threshold is written to `<home>/tool_offload/<date>/` *as it is produced*; the message carries a head preview plus the path and is never rewritten. Restorable with one `file_tool` read — no re-running the tool | `context.offload_min_chars` (0 disables) |
| **Cache-gated reduction** | The older in-place passes (prune, AgentDiet reflect) only run when the provider gives us no cache to lose — the right mechanism for local/uncached models, the wrong one everywhere else | `context.reduce` (`auto` / `always` / `never`) |
| **Plan recitation** | Every 10 steps of a long loop, the task and todo state are **appended** near the tail, pulling the goal back into recent attention. Append-only, and silent for agents with no todos | — |
| **Cheap auxiliary models** | Compression, skill writing, memory consolidation, diet reflection and decomposition default to a flash-class model instead of inheriting the manager's. Only the doer loop needs the strong one | `orchestration.{compress,skills,memory,diet,decomposer}` |

`context.mode: window` keeps the legacy behaviour — a small verbatim window plus
a rolling summary rebuilt on every overflow. That is the right choice for a local
model with no prompt cache, where a resent token costs full price.

---

## Safety mechanisms

| Guard | Behaviour |
|---|---|
| **Confirmation gate** | `shell_tool` (every command), `edit_tool` (every edit), and destructive `file_tool` actions pause for explicit `y` / `n` / `a` approval |
| **Per-agent step cap** | each agent has a `max_steps` limit (defaults: research 10, code 60, computer 20, checker 8) |
| **Cycle detection** | the same write operation repeated 3× in a sliding window stops the loop (reads are exempt) |
| **Spawn depth limit** | `spawn_tool` nesting is capped at 2 to prevent runaway delegation |

---

## Memory & learning loop

```mermaid
flowchart TD
    T["Conversation turns"] -->|"every 5 turns"| BG["observe() → subconscious"]
    T -->|"every 10 turns"| NUDGE["Memory nudge to active agent"]
    EXIT(["Clean exit"]) --> FINAL["Final observe() pass"]
    BG --> SUB[("subconscious<br/>raw snippets")]
    SUB -->|"recurrence detected"| CONS["LLM consolidation"]
    CONS --> EPI[("episodic + semantic<br/>durable memory")]
    NUDGE -->|"memory_tool save"| EPI
    FINAL --> SUB
    EPI -->|"recalled next session"| KNOW["Manager already knows you"]
```

- **Short-term memory (threshold compaction)** — each turn the model is given the
  conversation verbatim (`context_window.py`, driven by
  `BaseEngine._maintain_summary`). It stays verbatim until it passes
  `compact_ratio` of `window_tokens` (default 0.75 × 120k), at which point **one**
  LLM call folds everything but the last `keep_tail_turns` user turns into a
  durable summary. Both the summary and the boundary are persisted per-thread, so
  they survive `/session` switches and `--resume` — and between compactions
  neither moves, which is what keeps the prompt prefix cacheable. Boundaries
  always land on a turn start, so a tool result is never orphaned from the call
  that produced it. `context.mode: window` restores the old rolling-summary
  behaviour for uncached local models. The AdaptOrch decomposer and its executors
  reason over **summary + verbatim recent turns** (`render_for_prompt`, text-only
  and capped so the bigger verbatim region can't balloon a stage prompt), not the
  summary alone. `/forget` and `/compress` are manual overrides.
- **Long-term memory (RecMem, the default backend)** — a native **3-tier
  recurrence memory** (`anet/memory/recmem/`): raw interactions land in the
  **subconscious** (a cheap embedding buffer, no LLM). Every `incremental_interval`
  turns (default 5) and once on clean exit, recent turns are `observe()`d there.
  When an incoming interaction finds enough semantically-similar snippets already
  buffered (a **recurrence**), and only then, the LLM is invoked once to consolidate
  the cluster into durable **episodic** (event summaries) and **semantic** (facts)
  memory — so most turns cost **zero** memory tokens. Storage is fully local: three
  **Chroma** collections under `~/.anet/memory/recmem/` with **fastembed**
  (on-device) embeddings — no server, no hosted service. `/profile` shows what's
  stored. (Set `memory.backend: mem0` to use the mem0 backend instead, stored under
  `~/.anet/memory/chroma/`.)
- **Memory classification (no hardcoded tags)** — when a memory is saved explicitly
  via `memory_tool`, the LLM classifies it into a **category defined in
  `memory.categories`** (config, not code) and decides which agents it `applies_to`.
  It's stored verbatim in the durable tier with that metadata. Categories marked
  `always_inject: true` (e.g. `preference`, `identity`) reach their agents on every
  task — even when they share no keywords with the request — which is how a standing
  style rule like "prefix functions `anet_`" gets applied. Everything else is
  retrieved by relevance. The classification and scoping are the model's, against
  editable config — no magic tags. (This standing-preference layer is carried in
  per-memory metadata, so it works identically on both backends.)
- **Memory nudge** — every `nudge_interval` turns (default 10), the active agent
  is prompted to persist genuinely new facts via `memory_tool`.
- **Context compression** — past ~40 messages, ANet offers **[f] forget**
  (keep last 20) or **[c] compress** (summarise). Also `/forget`, `/compress`.
- **Self-improving skills** — see [skills/README.md](../anet_pack/skills/README.md).

---

## Sessions & persistence

All sessions share a single `conversations.db`, keyed by a `thread` column. This
makes `/session <name>` switching instant and lossless — switching is a string
change, not a database reconnect. Each session also keeps a small folder for
metadata (e.g. `title.txt`).

```text
<anet-home>/                 # e.g. ~/.anet  (or ANET_HOME)
├── memory/                  # long-term memory — recmem/ (RecMem: 3 Chroma
│                            #   collections) or chroma/ + history.db (mem0)
└── sessions/
    ├── conversations.db     # one shared store for ALL sessions, keyed by thread
    └── <session_id>/        # per-session folder — metadata only (title.txt)
```

> Legacy per-session `checkpoint.db` files (from older versions) are folded into
> the shared store automatically on first run.

---

## The Smiths — assisted integration

ANet ships three standalone agents (never seen by the manager) that scaffold,
**validate**, and **wire up** integrations for you.

```mermaid
flowchart LR
    P["/newtool &lt;path&gt;"] --> E["Explore the source"]
    E --> Q["Confirm name + capability with you"]
    Q --> W["Write ExTools/&lt;name&gt;/__init__.py"]
    W --> V{"extool_validator"}
    V -->|"fix &amp; retry"| W
    V -->|"PASS"| REG["registrar: register + attach to chosen agents"]
    REG --> CFG[("exanet.config.yaml")]
```

| Smith | Command | Validates with | Then |
|---|---|---|---|
| **ToolSmith** | `/newtool <path>` | `extool_validator` | registers the ExTool, attaches it to agents you pick |
| **MCPSmith** | `/addmcp <path>` | `mcp_doctor` | attaches the server to agents you pick |
| **AgentSmith** | `/newagent <desc>` | — | writes the prompt + registers the agent with your chosen tools/MCP |
| **PackSmith** | `/packsmith new` / `share` / `add` | `pack_tool` | scaffolds a blank pack / bundles a pack to a zip (secrets stripped) / installs a received zip |

### The `registrar` tool — the safety boundary

All smith config changes go through one built-in tool, `registrar`
(`anet/AnetTools/registrar/`). It **only ever writes `exanet.config.yaml`** — it
is structurally incapable of touching `anet.config.yaml` or the core `anet/`
package. Attaching a tool/MCP to a **built-in** agent is recorded in an `attach:`
section of `exanet.config.yaml`, which the loader merges at startup — so built-in
agents gain capabilities without any edit to `anet.config.yaml`.

| `registrar` action | Effect |
|---|---|
| `list_agents` / `list_tools` / `list_mcps` | Discovery — what's available to attach (drives the multi-select) |
| `register_tool` | Add a `tools:` entry to `exanet.config.yaml` |
| `register_agent` | Add an `agents:` entry to `exanet.config.yaml` |
| `attach` | Add (never remove) tools/MCP to chosen agents (external → their block; built-in → `attach:`) |

**Who can attach to built-in agents:** extending a core (built-in) agent is limited
to the **ToolSmith and MCPSmith** — the registrar checks the calling agent's name
(injected as `_agent_name`) and refuses a built-in attach from anyone else
(e.g. the AgentSmith). External ExAgents have no such limit.

Details: [ExTools](../anet_pack/ExTools/README.md) · [ExAgents](../anet_pack/ExAgents/README.md) · [mcps](../anet_pack/mcps/README.md).

---

## Packs & the active workspace

A **pack** is a self-contained workspace folder (config + ExTools/ExAgents/mcps/
skills + SOUL.md). Which pack is "live" is resolved by `paths.workspace_root()`:

```mermaid
flowchart TD
    R["workspace_root()"] --> A{"active_pack.txt"}
    A -->|"'anet_pack' (default)"| D{"source checkout?"}
    D -->|"yes (dev)"| RP["&lt;repo&gt;/anet_pack/"]
    D -->|"no (installed)"| HP["&lt;home&gt;/anet_pack/"]
    A -->|"a named pack"| SP["&lt;home&gt;/yourpacks/&lt;name&gt;/<br/>or shared_packs/&lt;name&gt;/"]
```

- Packs you **create** (`/packsmith new`) live in `<home>/yourpacks/<name>/`; packs you
  **receive** (`/packsmith add`) live in `<home>/shared_packs/<name>/`. Resolving a named
  active pack searches `yourpacks/` then `shared_packs/`.
- **`<home>/active_pack.txt`** holds the selected pack name (default `anet_pack`).
- `/changepack` writes that pointer, calls `config_loader.reset_cache()`, and sets a
  reload flag so the main loop rebuilds the engine against the new pack before the
  next turn. Every loader reads `workspace_root()`, so the switch is global.
- **Sharing** (`anet/AnetTools/pack_tool/`): `export` copies a pack → zip with all
  `.env`/secrets and heavy junk stripped + an embedded README; `import_pack`
  extracts into `shared_packs/<name>`; both are pure file ops — **pack code is never
  executed**. The PackSmith agent adds the judgment (README writing, secret
  collection, README-documented setup via the approval-gated `shell_tool`).
- First-run **seeding** always targets the *default* pack (`default_pack_root()`), so
  switching the active pack never affects what gets seeded.

---

## Full project layout

```text
Anet/
├── main.py                  # CLI entry point
├── server.py                # Web dashboard
│
├── anet/                    # the read-only core (engine + built-ins)
│   ├── AnetAgents/          # Built-in agent definitions
│   ├── AnetTools/           # Built-in tool implementations (+ registrar)
│   ├── memory/              # RecMem engine (recmem/) + provider adapters (adapters.py)
│   ├── cli/banner.py        # Animated startup banner + README image export
│   └── core/                # engine_base (BaseEngine) · AdaptOrch/ (coordinator + dag, decomposer, router, executors, synthesizer, stage_models) · orchestrator, agent_runner · context_window · tokens, store · memory_store/ (recmem|mem0 dispatch) · skills, loaders, paths, workspace
│
├── anet_pack/               # the DEFAULT PACK (ships with ANet; the dev workspace)
│   ├── __init__.py          # makes it an importable package (so it ships in the wheel)
│   ├── anet.config.yaml     # default models/persona/memory/skills config
│   ├── exanet.config.yaml   # external tools/agents registry (+ attach: for built-ins)
│   ├── SOUL.md              # default persona
│   ├── ExTools/             # example tools (wordcount, tele_tool) + ExTools guide
│   ├── ExAgents/            # example agents (tele_agent) + ExAgents guide
│   ├── mcps/                # example MCP configs (playwright) + mcps guide
│   └── skills/              # example skill + skills guide
│
├── architecture/            # ← you are here
└── <anet-home>/             # the user's data, e.g. ~/.anet  (NOT in the repo)
    ├── anet_pack/           # the user's editable pack (seeded from the bundled one)
    ├── memory/              # long-term memory — recmem/ (RecMem) or chroma/+history.db (mem0)
    ├── anet_files/          # downloads + agent output
    └── sessions/            # conversations.db + per-session metadata
```

> **Dev vs installed:** running `python main.py` from a checkout uses the repo's
> `anet_pack/` as the live workspace (edit-and-test instantly). An installed
> `anet` uses `<home>/anet_pack/`, seeded once from the bundled default pack.
