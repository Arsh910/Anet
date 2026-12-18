"""
coordinator.py — the AdaptOrch turn coordinator.

AdaptOrchEngine subclasses BaseEngine for the shared infra (per-thread state,
rolling summary, persistence) and implements `run_turn` as the five-phase
AdaptOrch pipeline:

    Phase 1  decompose  — LLM → subtasks (trivial requests fast-path out here)
    Phase 2  DAG        — build G_T, compute ω / δ / γ / layers
    Phase 3  route      — Algorithm 1 picks a topology from the DAG shape
    Phase 4  execute    — the topology's executor runs each subtask via the agent loop
    Phase 5  synthesize — Algorithm 2 merges/arbitrates, rerouting on low consistency

One shortcut cuts across phases 4-5: a chain (τ_S, ω=1) or a one-node DAG is
collapsed into a SINGLE agent loop with an ordered plan. There is no parallelism
to buy there, and N loops would pay N system prompts and N cold caches to hand
each step a lossy text summary of the last. See _run_chain_as_single_loop.
The exception is a chain whose steps belong to DIFFERENT agents: neighbouring
steps of one agent still share a loop, and the work is handed over where the
agent changes, so each part runs on the model configured for it. See
_run_chain_with_handoffs (orchestration.chain_handoff: false turns it off).

Each phase emits an on_status line (shown live in the thinking panel) and the
routing decision + outcome is logged for the learned-routing dataset. Per-phase
token usage is captured automatically (stage tags flow through tokens.py).

Hard pipeline errors (cycle in the DAG, an unexpected exception inside a
phase) surface as a clean error EngineResult — the turn isn't silently lost,
but there is no longer a legacy fallback path.
"""
from __future__ import annotations

from anet.core import orchestrator
from anet.core.engine_base import BaseEngine, EngineResult
from anet.core.context import on_status as _status_var


class AdaptOrchEngine(BaseEngine):
    async def run_turn(self, thread_id: str, store, user_input: str) -> EngineResult:
        try:
            return await self._adaptorch_turn(thread_id, store, user_input)
        except Exception as exc:
            self._notify(f"manager: AdaptOrch error ({exc})")
            reply = f"Sorry — something went wrong while handling that turn: {exc}"
            try:
                await self._persist(store, thread_id, user_input, reply, False)
            except Exception:
                pass
            return EngineResult(reply=reply)

    # ── The AdaptOrch pipeline ──────────────────────────────────────────────────

    async def _adaptorch_turn(self, thread_id: str, store, user_input: str) -> EngineResult:
        from anet.core import tokens
        from anet.core.AdaptOrch import decomposer, router as routermod, synthesizer
        from anet.core.AdaptOrch.executors import ExecContext, StepResult, execute
        from anet.core import context_window as cw

        on_status = _status_var.get()
        messages = await store.load(thread_id)
        convo = messages + [{"role": "user", "content": user_input}]
        summary, keep_from = await self._maintain_summary(store, thread_id, convo)
        # Working context the decomposer (and downstream executors) reason over:
        # rolling summary + verbatim recent turns, minus the current user_input
        # itself (passed separately as `task` / appears in the executor prompt's
        # "## Your task" section). Without this, AdaptOrch was blind to prior turns.
        working_ctx = cw.render_for_prompt(convo, summary, keep_from, exclude_last=True)

        # ── Phase 1 — Decomposition (+ trivial fast-path) ─────────────────────
        on_status("manager: decomposing task...")
        decomp = await decomposer.decompose(user_input, self._agents, memory_ctx=working_ctx)

        if decomp.trivial:
            reply = decomp.reply or "Done."
            await self._persist(store, thread_id, user_input, reply, False)
            return EngineResult(reply=reply)

        # ── Phase 2 — DAG construction ────────────────────────────────────────
        task_dag = decomposer.to_dag(decomp)   # raises on cycle → caught → legacy fallback

        # ── Phase 3 — Topology routing ────────────────────────────────────────
        decision = routermod.route(task_dag)
        on_status(f"manager: routed → {decision.topology.symbol} · {task_dag.summary()}")

        # ── Collapse: a chain (or a single node) is not an orchestration ──────
        # A pure chain has ω=1 — no parallelism to buy. Running it as N agent
        # loops pays N system prompts, N tool-schema payloads and N cold caches,
        # and hands each step only a 6k-char TEXT summary of its predecessor
        # instead of the real tool results. One loop with an ordered plan keeps
        # full fidelity and pays the fixed costs once. Same for a one-node DAG:
        # there is nothing to synthesise. Only a change of agent splits a chain.
        if decision.topology is routermod.Topology.SEQUENTIAL or task_dag.num_nodes == 1:
            segments = self._chain_segments(task_dag)
            if len(segments) > 1 and _chain_handoff_enabled():
                return await self._run_chain_with_handoffs(
                    store, thread_id, user_input, working_ctx,
                    segments, decision, decomp.request_class, on_status,
                )
            return await self._run_chain_as_single_loop(
                store, thread_id, user_input, working_ctx,
                task_dag, decision, decomp.request_class, on_status,
            )

        # ── Phase 4 — Execution ───────────────────────────────────────────────
        async def run_subtask(st, prompt: str) -> StepResult:
            agent = self._resolve_agent(st.agent)
            prompt = _with_request(user_input, prompt)
            try:
                result = await orchestrator.run(agent, self._tools, prompt, [], on_status)
                text = (result or {}).get("text", "")
                return StepResult(id=st.id, agent=agent["name"], description=st.description, output=text)
            except Exception as exc:
                return StepResult(id=st.id, agent=agent["name"], description=st.description,
                                  output=f"[subtask failed: {exc}]", success=False, error=str(exc))

        ctx = ExecContext(run_subtask=run_subtask, global_context=working_ctx, on_status=on_status)

        async def reroute_fn(gamma_override: float):
            d2 = routermod.route(task_dag, gamma_override=gamma_override)
            on_status(f"manager: re-routing → {d2.topology.symbol} (γ'={gamma_override:.2f})")
            return d2.topology, await execute(d2.topology, task_dag, ctx)

        layers = len(task_dag.layers)
        on_status(f"manager: executing {task_dag.num_nodes} subtasks across {layers} layer(s) "
                  f"[{decision.topology.value}]...")
        results = await execute(decision.topology, task_dag, ctx)

        # ── Phase 5 — Adaptive synthesis ──────────────────────────────────────
        on_status("manager: synthesizing...")
        synth = await synthesizer.synthesize(
            results, topology=decision.topology, task=user_input,
            dag=task_dag, request_class=decomp.request_class, reroute_fn=reroute_fn,
        )
        note = f"CS={synth.consistency:.2f}"
        if synth.rerouted:
            note += f", rerouted ×{synth.iterations - 1}"
        on_status(f"manager: {synth.operator} ({note})")

        reply = synth.output or "I worked through the task but produced no final answer."

        # Log the routing decision + outcome (the learned-routing dataset).
        usage = tokens.current()
        routermod.log_route(decision, request_class=decomp.request_class, outcome={
            "method": synth.method,
            "consistency": round(synth.consistency, 3),
            "iterations": synth.iterations,
            "rerouted": synth.rerouted,
            "tokens": usage.total if usage else None,
            "tokens_by_stage": dict(usage.by_stage) if usage else None,
        })

        await self._persist(store, thread_id, user_input, reply, False)

        step_results = [
            {"agent": r.agent, "status": "ok" if r.success else "failed", "result": r.output}
            for r in results
        ]
        return EngineResult(reply=reply, step_results=step_results)

    # ── Chain collapse ────────────────────────────────────────────────────────

    async def _run_chain_as_single_loop(
        self, store, thread_id: str, user_input: str, working_ctx: str,
        task_dag, decision, request_class, on_status,
    ) -> EngineResult:
        """Execute a chain (or a single subtask) as ONE agent loop with an ordered
        plan, skipping Phase 4's per-subtask loops and Phase 5 entirely.

        The routing decision itself is untouched — τ_S remains a correct
        classification, and it is still logged for the learned-routing dataset.
        Only its execution changes.
        """
        from collections import Counter

        from anet.core import tokens
        from anet.core.AdaptOrch import router as routermod
        from anet.core.AdaptOrch.executors import topo_order

        nodes = {s.id: s for s in task_dag.V}
        ordered = [nodes[i] for i in topo_order(task_dag) if i in nodes]

        # One agent for the whole chain: whoever was assigned the most subtasks.
        # `ordered` is topological, so scanning it breaks ties toward the agent
        # of the first subtask — the one that starts the work.
        counts = Counter(s.agent for s in ordered if s.agent)
        top = max(counts.values(), default=0)
        chosen = next((s.agent for s in ordered if counts.get(s.agent, 0) == top), "")
        agent = self._resolve_agent(chosen)

        parts: list[str] = []
        if working_ctx.strip():
            parts.append(f"## Shared context\n{working_ctx.strip()}")
        parts.append(f"## Your task\n{user_input.strip()}")
        if len(ordered) > 1:
            steps = "\n".join(f"{i}. {s.description.strip()}"
                              for i, s in enumerate(ordered, 1))
            parts.append(
                "## Plan (work through in order; use todo_tool to track)\n"
                f"{steps}\n"
                "Complete every step. If a step fails, say so and continue where possible."
            )
        prompt = "\n\n".join(parts)

        n = len(ordered)
        on_status(f"manager: chain ω={task_dag.omega} → single {agent['name']} loop "
                  f"({n} step{'s' if n != 1 else ''})")
        try:
            result = await orchestrator.run(agent, self._tools, prompt, [], on_status)
            reply = (result or {}).get("text", "") or "Done."
            ok = True
        except Exception as exc:
            reply = f"[chain failed: {exc}]"
            ok = False

        usage = tokens.current()
        routermod.log_route(decision, request_class=request_class, outcome={
            "method": "chain_collapse",
            "steps": n,
            "agent": agent["name"],
            "success": ok,
            "tokens": usage.total if usage else None,
            "tokens_by_stage": dict(usage.by_stage) if usage else None,
        })

        await self._persist(store, thread_id, user_input, reply, False)
        return EngineResult(reply=reply, step_results=[{
            "agent": agent["name"],
            "status": "ok" if ok else "failed",
            "result": reply,
        }])

    # ── Chain with handoffs ───────────────────────────────────────────────────

    def _chain_segments(self, task_dag) -> list[tuple[dict, list]]:
        """The chain in order, as (agent, consecutive subtasks of that agent)."""
        from anet.core.AdaptOrch.executors import topo_order
        nodes = {s.id: s for s in task_dag.V}
        segments: list[tuple[dict, list]] = []
        for nid in topo_order(task_dag):
            agent = self._resolve_agent(nodes[nid].agent)
            if segments and segments[-1][0]["name"] == agent["name"]:
                segments[-1][1].append(nodes[nid])
            else:
                segments.append((agent, [nodes[nid]]))
        return segments

    async def _run_chain_with_handoffs(
        self, store, thread_id: str, user_input: str, working_ctx: str,
        segments: list[tuple[dict, list]], decision, request_class, on_status,
    ) -> EngineResult:
        """Run a mixed-agent chain as one loop per segment, passing each
        segment's reply on to the later ones. The last working segment writes the
        final answer, so no synthesis call is needed. A verifier after it only
        reviews that answer; if it objects, the writer gets one correction pass.
        Stops at the first failure: later steps depend on the missing result."""
        from anet.core import tokens
        from anet.core.AdaptOrch import router as routermod

        on_status(f"manager: chain → {len(segments)} handoff segments "
                  f"({' → '.join(a['name'] for a, _ in segments)})")
        done: list[dict] = []
        reply, ok = "", True
        writer = max((i for i, (a, _) in enumerate(segments) if not a.get("verifier")),
                     default=len(segments) - 1)
        for i, (agent, steps) in enumerate(segments):
            if orchestrator._is_cancelled():
                reply, ok = reply or "Cancelled.", False
                break
            prompt = _handoff_prompt(user_input, working_ctx, done, steps,
                                     segments[i + 1:] if i < writer else None,
                                     review=i > writer)
            tokens.note_handover(sum(len(d["result"][:_HANDOFF_CHARS]) for d in done))
            on_status(f"manager: segment {i + 1}/{len(segments)} → {agent['name']}")
            try:
                result = await orchestrator.run(agent, self._tools, prompt, [], on_status)
                text = (result or {}).get("text", "") or "Done."
                done.append({"agent": agent["name"], "status": "ok", "result": text})
                if i <= writer:
                    reply = text
                elif _objects(text):
                    w = segments[writer][0]
                    on_status(f"manager: {agent['name']} objected → {w['name']} corrects")
                    result = await orchestrator.run(w, self._tools, _correction_prompt(
                        user_input, working_ctx, done), [], on_status)
                    reply = (result or {}).get("text", "") or reply
                    done.append({"agent": w["name"], "status": "ok", "result": reply})
            except Exception as exc:
                if i > writer:      # the answer exists; only its review failed
                    on_status(f"manager: review failed ({exc}), keeping the answer")
                    done.append({"agent": agent["name"], "status": "failed", "result": str(exc)})
                    break
                reply, ok = f"[chain failed: {agent['name']}: {exc}]", False
                done.append({"agent": agent["name"], "status": "failed", "result": reply})
                break

        usage = tokens.current()
        routermod.log_route(decision, request_class=request_class, outcome={
            "method": "chain_handoff",
            "steps": sum(len(steps) for _, steps in segments),
            "agents": [a["name"] for a, _ in segments],
            "success": ok,
            "tokens": usage.total if usage else None,
            "tokens_by_stage": dict(usage.by_stage) if usage else None,
        })
        await self._persist(store, thread_id, user_input, reply, False)
        return EngineResult(reply=reply, step_results=done)

    # ── Helpers ───────────────────────────────────────────────────────────────

    def _resolve_agent(self, name: str) -> dict:
        """Map a decomposer-assigned agent name to a live agent config. Falls back to
        code_agent, then the first agent, so a bad/empty assignment never crashes."""
        if name and name in self._agent_map:
            return self._agent_map[name]
        if "code_agent" in self._agent_map:
            return self._agent_map["code_agent"]
        return self._agents[0]


# ── Prompt helpers ────────────────────────────────────────────────────────────

def _with_request(user_input: str, prompt: str) -> str:
    """Put the user's own words in front of a subtask prompt. The planner's
    one-line description can drop details the agent needs (a file path, a unit,
    a constraint)."""
    from anet.core import tokens
    head = ("## The user's full request (context only: other agents handle the rest; "
            f"do just the part under \"Your task\")\n{user_input.strip()}\n\n")
    tokens.note_handover(len(head))
    return head + prompt


_HANDOFF_CHARS = 8000   # how much of each earlier segment's reply is passed on


def _chain_handoff_enabled() -> bool:
    """orchestration.chain_handoff (default true)."""
    try:
        from anet.core.config_loader import load
        return bool(((load() or {}).get("orchestration") or {}).get("chain_handoff", True))
    except Exception:
        return True


def _objects(verdict: str) -> bool:
    """Did a verifier find something to fix? Only a clear partial/failure counts."""
    import re
    m = re.search(r'"status"\s*:\s*"(\w+)"', verdict or "")
    return bool(m) and m.group(1).lower() in ("partial", "failure")


def _handoff_context(user_input: str, working_ctx: str, done: list[dict]) -> list[str]:
    parts: list[str] = []
    if working_ctx.strip():
        parts.append(f"## Shared context\n{working_ctx.strip()}")
    parts.append(f"## The user's full request\n{user_input.strip()}")
    for d in done:
        text = d["result"].strip()
        if len(text) > _HANDOFF_CHARS:
            text = text[:_HANDOFF_CHARS] + "\n[... cut]"
        parts.append(f"## Already done by {d['agent']}\n{text}")
    return parts


def _correction_prompt(user_input: str, working_ctx: str, done: list[dict]) -> str:
    return "\n\n".join(_handoff_context(user_input, working_ctx, done) + [
        "## Your steps\nThe last block above is a review of your answer. Fix what it is right "
        "about; ignore points that are wrong or not part of the request. Then write the "
        "complete final reply to the user's request, in the format they asked for. Do not "
        "mention the review. The user sees only that reply."])


def _handoff_prompt(user_input: str, working_ctx: str, done: list[dict],
                    steps: list, upcoming: list | None, review: bool = False) -> str:
    """Prompt for one segment. `upcoming` is the rest of the chain, or None for
    the segment that answers the user. `review`: a verifier judging that answer."""
    parts = _handoff_context(user_input, working_ctx, done)
    if review:
        parts.append("## Your task\nJudge whether the last block above is a correct and "
                     "complete reply to the user's request, using the evidence in the other blocks.")
        return "\n\n".join(parts)
    parts.append("## Your steps\n" + "\n".join(
        f"{n}. {s.description.strip()}" for n, s in enumerate(steps, 1)))
    if upcoming:
        rest = "\n".join(f"- {a['name']}: {s.description.strip()}"
                         for a, ss in upcoming for s in ss)
        parts.append(
            "Do only your steps. Other agents then continue with:\n" + rest + "\n"
            "They see only your final reply, so put in it everything they need: exact "
            "values, sources, full file paths, and anything uncertain. Be concise.")
    else:
        parts.append(
            "You write the answer: do your steps, building on the work above instead "
            "of repeating it. Then write the complete final reply to the user's request, "
            "in the format they asked for. The user sees only that reply.")
    return "\n\n".join(parts)
