<p align="center">
  <img src="ReadmeImages/anet-clean.png" alt="ANET" width="100%">
</p>

# ANET

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.11+-3776AB?style=for-the-badge&logo=python&logoColor=white" alt="Python">
  <img src="https://img.shields.io/badge/multi--agent-orchestration-8B5CF6?style=for-the-badge" alt="Multi-agent">
  <img src="https://img.shields.io/badge/any_model-any_provider-FF6B35?style=for-the-badge" alt="Any model, any provider">
  <img src="https://img.shields.io/badge/MCP-compatible-22c55e?style=for-the-badge" alt="MCP compatible">
  <img src="https://img.shields.io/badge/License-MIT-blue?style=for-the-badge" alt="MIT">
</p>

**A local, multi-agent AI assistant that routes each request to the right specialist — on the model and provider _you_ choose.** Out of the box it researches the web, writes and runs code, manages files, and automates your Windows desktop — planned and coordinated automatically, with a confirmation gate before anything touches your shell or files. Anything beyond that (browsers, messaging, your own APIs) you add as tools, agents, and MCP servers — and bundle into shareable **packs**.

**Runs on the subscription you already pay for.** Out of the box ANet uses your **Claude Pro/Max** plan through Claude Code — no API key, no extra credits. A **ChatGPT** plan works too, through Codex, and a **Google AI** plan through Antigravity. Prefer API models? Use any model, per agent — Claude for code, Gemini for research, GPT for planning — via [OpenRouter](https://openrouter.ai), Google, OpenAI, Anthropic, or Vertex AI, set in one YAML file. No framework lock-in, no LangChain.

<table>
<tr><td><b>Multi-agent, multi-model</b></td><td>Four built-in agents (research, code, computer, checker) plus your own. Each picks its own model + provider in <code>anet.config.yaml</code>. The manager plans a DAG and runs independent steps in parallel.</td></tr>
<tr><td><b>Task-adaptive orchestration <em>(AdaptOrch)</em></b></td><td>ANet's default orchestration engine decomposes each request into a subtask dependency graph, measures its shape (parallelism ω, depth δ, coupling γ), and routes it to the right topology — <b>parallel</b>, <b>sequential</b>, <b>hierarchical</b>, or <b>hybrid</b> — runs it, then synthesizes the outputs with the operator that fits the join: <b>compose</b> (distinct parts), <b>aggregate</b> (research findings), <b>vote</b>, <b>rank</b>, or <b>resolve</b> (contradiction → arbiter + re-route). The thinking panel shows each phase live and streams the answer; the footer shows tokens used. Based on the <a href="references/AdaptOrch%20Task-Adaptive%20Multi%20Agent%20Orchestration.pdf">AdaptOrch</a> framework.</td></tr>
<tr><td><b>One loop, orchestration on demand <em>(AdaptOrch · QweenBee)</em></b></td><td>A turn starts in <b>anet's main agent loop</b>: one generalist agent with a curated toolset that answers directly and skips decomposition entirely — no planning tax on "what's the news?".<br>Orchestration is something the loop <em>calls</em>, not something it runs inside. When the agent judges a problem genuinely has several interdependent parts, <code>orchestrate_tool</code> hands it to a full engine; <code>spawn_tool</code> covers the smaller case of one specialist. Both are opt-in per turn and share a depth guard, so a delegated agent can't recurse back into orchestration.<br><b>AdaptOrch</b> decomposes into a DAG, routes each part by topology, and synthesises. <b>QweenBee</b> instead has an LLM planner generate a <b>temporal communication graph</b> per task — who messages whom, in which round — executed by a temporal executor, with a skill bank distilling Preserve/Modify/Avoid rules from prior runs and a bench (<code>python -m anet.QweenBee.bench --suite efficiency --engine all --backend claude_code:haiku</code>) that grades all three engines on correctness and measures tokens per passed task, model calls, cache share, orchestration overhead and handover context.<br>Prefer every turn decomposed up front? Set <code>orchestration.engine</code> to <code>adaptorch</code> or <code>qweenbee</code> via <b><code>/settings</code></b>.</td></tr>
<tr><td><b>Builds its own integrations</b></td><td>The <b>ToolSmith</b> (<code>/newtool</code>), <b>MCPSmith</b> (<code>/addmcp</code>), and <b>AgentSmith</b> (<code>/newagent</code>) scaffold a new tool, MCP server, or agent from your code/description, validate it, then wire it into the agents you pick — editing only <code>exanet.config.yaml</code>, never the core.</td></tr>
<tr><td><b>Shareable packs</b></td><td>Your whole setup — tools, agents, skills, MCP wiring, persona, <b>and its color theme</b> — is one folder. <b>PackSmith</b> (<code>/packsmith share</code>) bundles it into a zip (secrets stripped, README written); anyone runs <code>/packsmith add</code> + <code>/changepack</code> to get your exact setup. Switch between packs anytime.</td></tr>
<tr><td><b>Themed, per pack</b></td><td>Pick a color theme with <code>/theme</code> (cyan · emerald · amber · violet · crimson · matrix · mono). The theme is stored <em>in the pack</em>, so different packs wear different colors — you can tell which workspace you're in at a glance, and the theme ships when you share the pack.</td></tr>
<tr><td><b>Safe by default</b></td><td>Every shell command, file edit, and destructive file op pauses on a permission card showing exactly what will run — answer with one key: <code>y</code> yes · <code>a</code> yes for this turn · <code>s</code> always for this session · <code>n</code> no. Per-agent step caps and cycle detection stop runaways.</td></tr>
<tr><td><b>Remembers you</b></td><td>Long-term memory via <b>RecMem</b> — a native 3-tier recurrence memory (subconscious → episodic → semantic) on a local Chroma vector store with on-device embeddings (fastembed). Raw interactions are buffered cheaply; your LLM is invoked to consolidate durable facts <em>only when an interaction recurs</em>, so most turns cost zero memory tokens (based on the <a href="references/RecMem%20Recurrence-based%20Memory%20Consolidation%20for%20Efficient%20and%20Effective%20Long-Running%20LLM%20Agents.pdf">RecMem</a> paper). No server, no hosted service. <a href="https://github.com/mem0ai/mem0">mem0</a> remains available via <code>memory.backend: mem0</code>. See <code>/profile</code>.</td></tr>
<tr><td><b>Learns from experience</b></td><td>After a complex, self-corrected task it writes a reusable <b>skill</b>; relevant skills are injected into future tasks, and a Curator improves them over time.</td></tr>
<tr><td><b>Trims its own context <em>(AgentDiet)</em></b></td><td>Every tool result an agent collects is resent to the model on <em>every</em> later step — so one big file read early in a long task gets billed dozens of times. When enabled, a cheap model rewrites each step once the agent has moved past it, replacing stale output with a short note (<code>[… 2,890 more lines omitted …]</code>) while keeping what still matters. Measured here at <b>47% fewer input tokens</b> on a long tool-loop task, in line with the <a href="references/Reducing%20Cost%20of%20LLM%20Agents%20with%20Trajectory%20Reduction-with-annotations.pdf">paper's</a> 40–60%. Works in <em>all three</em> engines. Off by default — turn it on with a <code>diet:</code> block in <code>anet.config.yaml</code>.</td></tr>
<tr><td><b>Real developer tooling</b></td><td>Built in: LSP code intelligence (go-to-def, rename, references), ripgrep search, ruff/pyright/eslint diagnostics, git conflict resolution. Plug in any MCP server for more (e.g. a code-graph or browser server).</td></tr>
<tr><td><b>A real terminal UI</b></td><td>Animated banner, slash-command autocomplete, a live working animation, and <b>menu-driven commands</b> — arrow-key / clickable selection lists for sessions, packs, themes, settings and the smiths. <code>Ctrl+O</code> watches/answers a running shell command; <code>ESC</code> interrupts a task or backs out of a menu.</td></tr>
</table>

---

## Made with ANet

<p align="center">
  <a href="examples/one-125th/"><img src="ReadmeImages/example-one-125th.webp" alt="A vintage camera coming apart as the page scrolls" width="100%"></a>
</p>

**[1/125 of a second, taken apart](examples/one-125th/)** is a 3D scroll story about how a camera works. The prompt asked for a website with 3D scroll animation, on any topic, that looked like a professional design team built it. ANet picked the topic, designed it, wrote it and drew the camera in code. Nothing was edited by hand.

See the [prompt, token count and source](examples/one-125th/), or browse [all examples](examples/).

---

## Setup

ANet runs on your **Claude subscription** by default — no API key. Setup takes about five minutes.

### 1. What you need

- **Python 3.11+** — check with `python --version`
- **Node.js 18+** — needed to install Claude Code; check with `node --version` ([download](https://nodejs.org))
- **A Claude Pro or Max subscription** — or a ChatGPT plan, to use Codex instead (see [step 5](#5-optional-use-codex-chatgpt-plan-instead-or-as-well))

### 2. Install Claude Code and log in

```bash
npm install -g @anthropic-ai/claude-code
claude
```

Inside Claude Code, type `/login`, sign in with your Claude account in the browser, then quit with `/exit`. Check it worked:

```bash
claude auth status        # should show "loggedIn": true
```

ANet only borrows the model: Claude Code's own tools and prompt are switched off, and every action still runs inside ANet behind its permission prompt.

### 3. Install ANet

**Recommended — a global `anet` command via [pipx](https://pipx.pypa.io):**

```bash
python -m pip install --user pipx
python -m pipx ensurepath          # then open a new terminal
pipx install https://github.com/Arsh910/Anet/releases/latest/download/anet-0.0.3-py3-none-any.whl
```

<sub>Or install from a tag: `pipx install git+https://github.com/Arsh910/Anet.git@v0.0.3`. Plain `pip install …` works too.</sub>

### 4. Start it

```bash
anet
```

On first run ANet creates your workspace at `~/.anet/` (config, a starter pack, a `.env`) and starts chatting. The startup line should read:

```text
Manager: sonnet · claude_code — plans and coordinates all requests
```

Sonnet does the main work; background housekeeping (planning, summaries, memory) uses Haiku on the same plan. If Claude Code isn't installed or logged in, ANet tells you at startup and how to fix it.

To pick other Claude models, run **`/settings`** → models, or edit `~/.anet/anet_pack/anet.config.yaml`:

```yaml
manager: { provider: claude_code, model: sonnet }    # sonnet · opus · haiku
agents:
  code_agent: { provider: claude_code, model: opus }  # a stronger model just for code
```

### 5. Optional: use Codex (ChatGPT plan) instead, or as well

```bash
npm install -g @openai/codex
codex login
```

Then in `anet.config.yaml`:

```yaml
manager: { provider: codex }              # everything on Codex (omit model = Codex's default)
# — or mix them, per agent —
agents:
  research_agent: { provider: codex }
```

### 5b. Optional: use Antigravity (Google AI plan)

Install the [Antigravity CLI](https://antigravity.google/docs/cli), run `agy` once and sign in with Google, then:

```yaml
manager: { provider: antigravity, model: high }   # low · medium · high · xhigh
# — or per agent —
agents:
  research_agent: { provider: antigravity, model: low }
```

`model` takes a full id from `agy models` (e.g. `gemini-4-hydrogen-low`) or just the effort level. Omit it for Antigravity's default.

### 6. Optional: API keys

API providers (OpenRouter, Google, OpenAI, Anthropic, Vertex AI) work alongside or instead of subscriptions. Run **`/keys`** in the prompt — it opens `~/.anet/.env` in your editor — add the key (e.g. `OPENROUTER_API_KEY`), then set that provider for the manager or an agent. See [Configuration](#configuration).

To make sure nothing ever bills an API key by accident, add `allow_paid_api_fallback: false` to `anet.config.yaml` — any API-provider call then fails loudly instead.

**Node.js** is also what MCP servers run on. Telegram, Vertex AI and extra providers are all opt-in.

### Upgrading from 0.0.2

```bash
pipx install --force https://github.com/Arsh910/Anet/releases/latest/download/anet-0.0.3-py3-none-any.whl
```

Your workspace is never overwritten on upgrade, so an existing `~/.anet/anet_pack/anet.config.yaml` keeps its old models. To switch it to your Claude subscription, do steps 1–2 above and set:

```yaml
manager: { provider: claude_code, model: sonnet }
```

Remove the `model:`/`provider:` lines from agents you want to follow the manager.

### Troubleshooting

| You see | Fix |
|---|---|
| `'claude' is not installed or not on PATH` | Run step 2. If it's installed, open a new terminal so npm's global folder is on PATH, or set `backends: { claude_code: { command: "C:/path/to/claude.cmd" } }`. |
| `claude_code: not logged in` | Run `claude`, then `/login`. |
| `antigravity: not logged in` | Run `agy` and sign in with Google. |
| `… is not set — needed for …` | That agent is still on an API provider. Point it at `claude_code`, or add the key with `/keys`. |
| Replies stop with a usage-limit message | Your subscription's usage limit was reached; it resets on the plan's schedule. Switch some agents to `codex` or `haiku` to spread the load. |

> **Note:** using a Claude, ChatGPT or Google AI subscription through ANet is subject to Anthropic's, OpenAI's and Google's terms for those plans. Check that your use fits them.

---

## Usage

```bash
anet                      # start a conversation
anet --resume             # continue your last session
anet --session my-project # open (or create) a named session
anet --list-sessions      # list saved sessions
```

---

## Run from source (contributors)

```bash
git clone https://github.com/Arsh910/Anet.git
cd Anet
pip install -e .          # editable install (or: pip install -r requirements.txt)
python main.py            # same CLI; uses the repo's anet_pack/ as the live workspace
```

`python main.py` is a thin shim over `anet/cli/app.py`. From a checkout, your workspace is the repo's `anet_pack/` (edit a tool and test instantly); when installed, it's `~/.anet/anet_pack/`.

> **⚠️ Work in progress:** the web dashboard (`anet-server`) and the web UI (`anet-ui`) are **not functional yet** — they're under active development. The CLI is the supported way to use ANet today.

### What you'll see on launch

A banner and a **compact status line** — not a wall of text:

```text
Manager: sonnet · claude_code — plans and coordinates all requests

  Agents   4/4 loaded       /agents to view
  Tools    23/23 ready      /tools to view
  MCP      0/0 connected    /mcps to view
```

Then just talk to it:

```text
You: find the latest Node.js LTS and write it to version.txt
You: refactor src/api.py and run the tests
You: open notepad and type today's AI headlines
```

---

## Command reference

Every command is **menu-driven**: run it bare and ANet guides you — an arrow-key
selection list (`↑/↓`, Enter, Esc to go back, clickable) when there are options, or a
labelled prompt when it needs a path/description. Typing the argument inline still works.

| Command | What it does |
|---|---|
| `/agents` · `/tools` · `/mcps` | Show loaded agents / tools / MCP servers |
| `/settings` | Config menu → keys · models/providers · tools/agents · an agent's prompt · persona · theme · orchestration engine |
| `/theme` | Pick a color theme (per-pack — see below); `/theme <name>` to set directly |
| `/keys` | Shortcut straight to your API keys |
| `/skills` | List saved skills with usage counts |
| `/profile` | Show what Anet remembers about you (long-term memory) |
| `/sessions` | Pick a past session to resume (shows title + message count); `/new` starts fresh |
| `/forget` · `/compress` | Trim or summarise old context |
| `/newtool` | **ToolSmith** — prompts for a code path, then scaffolds, validates + registers an ExTool |
| `/newagent` | **AgentSmith** — prompts for a description, then designs + registers an agent |
| `/addmcp` | **MCPSmith** — prompts for a repo/README path, drafts + connect-tests + registers an MCP server |
| `/mcptest` | Connect-test an MCP server (pick from the pack's configured servers) |
| `/packsmith` | **PackSmith** menu → **new** (blank pack) · **share** (bundle to a zip) · **add** (install a zip) |
| `/changepack` | Switch the active pack (pick from a list) |
| `/clear` | Clear the screen and redraw the startup view |
| `/help` | Show the command list |
| `Ctrl+O` | View the running shell command live — and type input to answer any prompt it raises |
| `ESC` | Stop the running task; in a menu/prompt, cancel and go back |
| `exit` / `quit` | End the session (runs a final memory pass) |

---

## Agents & tools

| Agent | Does | Key tools |
|---|---|---|
| **research_agent** | Web research, news, image downloads | `web_search`, `web_fetch`, `download_file` |
| **code_agent** | Write, edit, refactor, test, debug — incl. all file ops | `file_tool`, `edit_tool`, `shell_tool`, `code_execution`, `grep_tool`, `lsp_tool`, `diagnose_tool` |
| **computer_agent** | Windows desktop automation | `open_app` *(Windows only)* |
| **checker_agent** | Validates other agents' results | `checker` |

These four agents and ~21 built-in tools (files & code, web, desktop, coordination — `todo_tool`, `memory_tool`, `spawn_tool`, `ask_user`, `web_fetch`, `code_execution`, …) are **core** — always present. Run `/tools` to see them all.

Agents are **tool-complete by domain**: each owns every tool it needs to finish its work end-to-end, and every agent shares a common baseline (`grep`, `glob`, `web_fetch`, `memory`, `todo`, `ask_user`, `spawn`). Agents declare capability **toolsets** (e.g. `filesystem`, `shell`, `web`) rather than hand-listing tools — see [`toolsets.py`](anet/AnetTools/toolsets.py).

Everything else is per-**pack**: your own tools/agents and any MCP servers you wire in (no core changes). The default pack ships small examples (a `wordcount` tool, a Telegram agent, a playwright MCP config — not attached until you add it to an agent's `mcp:` list) to learn from — see [Packs](#-packs--share-your-whole-setup).

Each agent defaults to a model set in `anet.config.yaml` unless overridden per agent.

---

## Configuration

Set the manager model and per-agent overrides in `anet.config.yaml` (or with `/settings`). Agents without their own entry use the manager's:

```yaml
manager:
  provider: claude_code       # your Claude subscription (the default)
  model: sonnet

agents:
  code_agent:
    provider: claude_code
    model: opus
    max_steps: 80
    mcp: [my_mcp_server]      # any MCP server you've added to the pack
  research_agent:
    provider: codex           # your ChatGPT plan
  checker_agent:
    model: google/gemini-2.5-flash
    provider: openrouter      # an API model (needs OPENROUTER_API_KEY)
```

### How the subscription backends work

The default pack runs everything on Claude Code (`manager: { provider:
claude_code, model: sonnet }`). To use Codex instead, or mix the two, install the
CLI and log in once (`claude` → `/login`, `codex login`), then name it as the
provider:

```yaml
manager:  { provider: codex }                          # omit model = the CLI's default
agents:
  code_agent:     { provider: claude_code, model: sonnet }
  research_agent: { provider: codex }
allow_paid_api_fallback: false    # any leftover paid-API call fails loudly instead
```

ANet stays the front door and does everything it normally does: engines,
memory, skills and the confirm gate. The CLI only supplies the model:

- **Claude Code:** runs `claude -p` with its built-in tools and system prompt
  switched off. ANet's tools are served to it in-process over the CLI's control
  protocol.
- **Codex:** runs one `codex app-server` with no shell or file access. ANet's
  tools are registered as dynamic tools.
- **Antigravity:** runs `agy acp` with a custom agent that carries ANet's system
  prompt and excludes Antigravity's own prompt and tools. ANet's tools are
  served to it from a local endpoint (127.0.0.1, random port and token), and
  any other tool it asks to use is refused. Its calls are kept in a separate
  data folder (`~/.gemini/anet-agy`), out of your own Antigravity history.

Either way, every tool call runs inside ANet behind the permission prompt.
`ANTHROPIC_API_KEY` is removed from Claude Code's environment (and
`GEMINI_API_KEY`/`GOOGLE_API_KEY` from Antigravity's), so it bills your
subscription, not the key.

Measured fixed overhead per call: Claude Code about 0.7k input tokens (about 52k
with its default setup). Codex about 8.2k, mostly served from cache after the
first call. Antigravity about 0.7k (about 8.4k with its default agent).
Subscription usage limits still apply.

| Provider key | Auth | Notes |
|---|---|---|
| `claude_code` | Claude Code login | Claude models on your Claude subscription |
| `codex` | `codex login` (ChatGPT) | OpenAI models on your ChatGPT subscription |
| `antigravity` | `agy` sign-in (Google) | Gemini models on your Google AI subscription |
| `openrouter` | `OPENROUTER_API_KEY` | 300+ models, free tier |
| `google` | `GOOGLE_API_KEY` | Gemini direct |
| `openai` | `OPENAI_API_KEY` | GPT models |
| `anthropic` | `ANTHROPIC_API_KEY` | Claude *(legacy alias: `claude`)* |
| `vertex_google` / `vertex_anthropic` | `VERTEX_PROJECT_ID` + ADC | Gemini / Claude on Vertex AI |

Add keys to `.env`. For Vertex AI, run `gcloud auth application-default login` once and set `VERTEX_PROJECT_ID`.

### Engine & token efficiency

```yaml
orchestration:
  engine: anet          # anet (default) · adaptorch · qweenbee — or use /settings
  delegate_engine: adaptorch   # what orchestrate_tool spins up when it delegates
  # anet:
  #   style: react      # react (default) · codeact — see below

context:
  mode: full            # full (default) · window — see below
  window_tokens: 120000 # assumed model context size, for budgeting
  compact_ratio: 0.75   # compact once the transcript passes this fraction of it
  keep_tail_turns: 3    # user turns kept verbatim after a compaction
  offload_min_chars: 2500  # bigger tool results go to a file (0 disables)
  reduce: auto          # auto · always · never — in-place trajectory trimming

# Trim stale tool output from long tool-loops (all engines). Off by default.
diet:
  enabled: true
  model: haiku                 # use a CHEAP model; defaults to the `diet` stage
  provider: claude_code
```

**anet** is the main agent loop and the default: one agent that answers directly and reaches for an orchestration engine only when it decides a problem needs one. Set `engine` to **adaptorch** or **qweenbee** instead if you want every turn decomposed up front.

**Context.** The whole turn — tool calls, tool results, the reply — is persisted and replayed verbatim next turn, so the agent keeps what it already read instead of re-deriving it, and the replayed prefix hits the provider's prompt cache (~0.1× the price of fresh input). It stays verbatim until it passes `compact_ratio` of `window_tokens`, at which point **one** call folds the old portion into a summary; between compactions the prefix does not move at all. Tool results over `offload_min_chars` are written to a scratch file the moment they're produced — the message keeps a preview and the path, and is never rewritten. `reduce: auto` keeps the older in-place trimming for providers with no cache to lose; `mode: window` restores the previous small-window + rolling-summary behaviour, which is the right choice for a local uncached model.

**Auxiliary models.** Compression, skill writing, memory consolidation, diet reflection and decomposition default to a cheap flash-class model rather than inheriting `manager` — override any of them under `orchestration.<stage>`. They show up as their own stages in the token footer.

**`style: codeact`** ([CodeAct](https://arxiv.org/abs/2402.01030)) tells the loop to prefer one `code_execution` script that composes several related file/data operations over many single-step tool calls — ~30% fewer actions in the paper. `code_execution` stays confirm-gated either way.

---

## Extend it

Add your own tools, agents, MCP servers, and skills **without touching the core `anet/` package**. Each folder has a focused how-to guide covering both the assisted (smith) path and the manual path:

| Guide | Add via smith | Add manually |
|---|---|---|
| 🔧 **[ExTools](anet_pack/ExTools/README.md)** — custom tools | `/newtool` (prompts for a code path) | `ExTools/<name>/__init__.py` + register in `exanet.config.yaml` |
| 🤖 **[ExAgents](anet_pack/ExAgents/README.md)** — custom agents | `/newagent` (prompts for a description) | inline block under `agents:` in `exanet.config.yaml` |
| 🔌 **[mcps](anet_pack/mcps/README.md)** — MCP servers | `/addmcp` (prompts for a repo/README path) | `mcps/<name>/config.yaml` + wire to an agent |
| 🧠 **[skills](anet_pack/skills/README.md)** — learned procedures | written automatically | drop a `skills/<name>.md` file |

> The smiths now **finish the integration for you**: after creating and validating, they show you the available agents (built-in + your own) and attach the new tool/MCP to the ones you pick (multi-select). They only ever write `exanet.config.yaml` — never `anet.config.yaml` or the core `anet/` package.

---

## 📦 Packs — share your whole setup

A **pack** is your entire ANet workspace as one self-contained folder: your config, your custom tools and agents, your MCP wiring, your learned skills, and your persona. It lives at `~/.anet/anet_pack/` (separate from the read-only engine), so it's trivially portable.

That makes a hard-won setup **shareable**. Spend a week building a great "DevOps" or "research analyst" workspace? Hand it to a teammate — or the community — and they get your *exact* capabilities in one step.

**The full lifecycle:**

```text
/packsmith new   →   build with the smiths   →   /packsmith share   →   /packsmith add   →   /changepack
   create a            /newtool /newagent          zip it (secrets         a friend installs     activate it
   blank pack          /addmcp                      stripped, README)        your pack             anywhere
```

Packs live under your Anet home, never in the engine:

| Location | Holds | Created by |
|---|---|---|
| `~/.anet/anet_pack/` | the **default** pack | ships with ANet |
| `~/.anet/yourpacks/<name>/` | packs **you author** | `/packsmith new` |
| `~/.anet/shared_packs/<name>/` | packs **you received** | `/packsmith add` |

`/changepack` switches the active one (the workspace ANet reads); everything below walks each step.

### Start a new pack

```text
/packsmith new devops          → creates a blank pack and switches to it
/newtool ./scripts/deploy.py   → add a tool with ToolSmith
/addmcp ../k8s-mcp             → add an MCP server with MCPSmith
/newagent an agent that triages alerts and pings Slack   → add an agent
```

`/packsmith new <name>` scaffolds a fresh pack in `~/.anet/yourpacks/<name>/` (base config + empty `ExTools`/`ExAgents`/`mcps`/`skills`) and switches you to it. From there you build it up with the smiths — a clean base for authoring something you'll share. `/changepack` flips between all your packs (default, yours, and ones you've installed).

```
~/.anet/anet_pack/          ← a pack is just this folder
├── anet.config.yaml        models / providers
├── exanet.config.yaml      which tools & agents are wired up
├── ExTools/   ExAgents/     your custom tools and agents (real code)
├── mcps/                    MCP server configs
├── skills/                  learned procedures
└── SOUL.md                  persona
```

### Share one

```text
You:  /packsmith share
Anet: inspects the pack, writes a README, strips every secret,
      → ~/.anet/anet_files/anet_pack.zip
```

`PackSmith` bundles the folder into a zip — **all `.env` secrets removed**, a step-by-step README generated from what's inside (which tools/agents it has, which API keys the recipient must supply, any prerequisites).

### Install one

```text
Friend: /packsmith add ./devops-pack.zip
Anet:   extracts it to ~/.anet/shared_packs/devops-pack,
        shows what's inside, asks for the API keys it needs,
        runs only the setup its README documents (with your approval)
Friend: /changepack devops-pack      ← now using your exact setup
```

### Switch between packs

```text
/changepack            → lists: anet_pack (default), devops-pack, research-pack …
/changepack research-pack
```

Keep several packs and flip between them — your own default, a teammate's, a community one. Great for testing, too: try a shared pack, then `/changepack` back.

### Why it's safe

- **Secrets never travel.** Export strips every `.env`; the README lists which keys *you* supply on your machine.
- **Nothing auto-runs.** Installing only unpacks and (with your `y/n/a` approval) runs the setup steps the README documents — it never executes the pack's tools.
- **It's a trust decision, like a VS Code extension.** A pack contains real, runnable code; PackSmith shows you what's inside before you activate it.

> **Example pack idea:** a "Frontend" pack = a Lighthouse-audit tool + a component-scaffolding agent + a Playwright MCP + skills for your team's conventions. Share it, and every teammate's ANet can audit and scaffold the same way on day one.

---

## Documentation

| Doc | What's inside |
|---|---|
| 🏗️ **[Architecture](architecture/README.md)** | Request lifecycle, component diagram, memory loop, sessions, project layout |
| 🔧 **[ExTools guide](anet_pack/ExTools/README.md)** | Tool contract, `/newtool`, registration, credentials |
| 🤖 **[ExAgents guide](anet_pack/ExAgents/README.md)** | Agent fields, prompts, routing, worked example |
| 🔌 **[mcps guide](anet_pack/mcps/README.md)** | Launch config, `/addmcp`, `/mcptest`, constraints |
| 🧠 **[skills guide](anet_pack/skills/README.md)** | How skills are created, injected, curated, and hand-authored |

---

## Requirements

- **Python 3.11+** (that's it for the base install — `pipx install …` pulls every dependency).
- **Node.js** — optional, only if you add MCP servers (e.g. playwright via `npx`).
- **Windows** is required only for `computer_agent` (desktop automation); its deps install automatically there and are skipped elsewhere.
- **Web dashboard & UI** (`anet-server`, `anet-ui`): **under development — not working yet.** Use the CLI for now.
- **Vertex AI** providers: run `gcloud auth application-default login` once and set `VERTEX_PROJECT_ID`.

---

## Contributing

Issues and PRs welcome. The engine has no heavy framework dependency (no LangChain) — start with [`architecture/README.md`](architecture/README.md) to find your way around, then the relevant `anet/core/` module.

---

<p align="center"><sub>MIT licensed · multi-agent · any model · no LangChain, no lock-in.</sub></p> 
