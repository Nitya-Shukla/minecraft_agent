# mc-agent — Design Spec

**Date:** 2026-08-18
**Status:** approved by user, pending spec review gate
**Repo:** `~/code/mc-agent` (local only — no remote configured, nothing pushed)

## 1. Purpose

An AI agent that plays Minecraft as a Mineflayer bot, commanded through Hermes
(existing personal agent, unmodified), powered by LLMs routed through a local
OmniRoute gateway (free-tier rotation). The agent:

- reads the world as structured data (blocks/entities/inventory), not pixels
- receives goals from the user via Hermes chat, does not invent its own curriculum (v1)
- survives short-timescale threats via a non-LLM reflex layer, since LLM turns
  (2-15s on free tiers) are too slow for combat/fall/drowning reaction times
- remembers what it has tried, learns reusable skills from what worked, and
  is structurally prevented from repeating an approach that has failed 3 times

Out of scope for v1: autonomous curriculum (Voyager-style self-directed goals),
screen/pixel-based perception, multiplayer/PvP against other humans.

## 2. Architecture & Language Split

Four processes:

```
Discord → Hermes (Python, existing, unmodified; commander + interrogator)
             │ MCP stdio — 6 coarse tools (Section 4)
             ▼
     mc-agent (NEW, Python)
       ├─ Director   — plan/act/observe loop, calls OmniRoute (fast model tier)
       ├─ Reflex      — 20 tps, zero LLM, fixed trigger list, can preempt Director
       ├─ Memory      — SQLite (WAL), 4 stores: episodes, facts, skills, failures
       └─ MCP server  — Python `mcp` SDK, exposes the 6 tools to Hermes
             │ local JSON-RPC over stdio, per-call timeout enforced by Python side
             ▼
     mc-leaf (NEW, Node — thin executor only)
       Mineflayer + pathfinder(git master, not npm — npm build is 3 years stale)
       exposes dumb primitives: move_to, mine, place, craft, get_world_state
       holds no cross-call state beyond the live game connection; no decisions,
       no LLM, no memory access
             │ Minecraft protocol, localhost only
             ▼
     Paper 1.21.4, offline-mode, local server
```

**Why split this way:** Mineflayer (game protocol, physics, pathfinding) has no
current Python equivalent — `pyCraft` is dead (last commit 2022, stalls ~1.16),
`quarry` is maintained but packet-level only, with no world model or
pathfinding. Rebuilding that stack in Python is a multi-month sub-project on
its own. Everything that requires judgment — planning, memory, failure
tracking, the reflex trigger logic, the MCP-facing tool surface — is Python.
The Node side is deliberately kept dumb enough that it should not need
revisiting after initial implementation.

**Model tiers via OmniRoute:** Director uses a fast/cheap tier (e.g.
Cerebras/Groq) suited to many small planning calls; Hermes itself uses a
larger model for the reflective, conversational layer. This is an OmniRoute
config value, not a code branch.

**Known pre-existing risk (validate via spike before building on top of it):**
`mineflayer-pathfinder` on npm is stale (last published 2023-09-04) and
`mineflayer-pvp` more so (2022-07-03). Mitigation: pin Minecraft to 1.21.4,
install pathfinder from its git master branch, and run a throwaway connect
→ walk-to-coordinate → mine-one-block spike before any other code is written.
If pathfinder is broken against 1.21.4, that changes the plan before time is
sunk into Director/Memory.

## 3. Memory Schema

SQLite at `~/.mc-agent/memory.db`, WAL mode (Director is the sole writer;
`query_memory`/`list_skills` read through a shared read connection — no
multi-writer contention exists in this design).

**episodes** — every attempt:
`id, goal, plan_json, outcome (success|failure|partial|aborted), started_at,
ended_at, death_cause, final_state_json`

**facts** — world knowledge, key-value not vector-search:
`id, kind (resource_location|structure|danger_zone|recipe_note), key, value_json,
confidence, last_confirmed_at`
Confidence decays without reconfirmation (ore veins get mined out, caves
explored) so stale facts don't outrank fresh ones.

**skills** — code, not prose:
`id, name, preconditions_json, code, verified_count, last_used_at, avg_ticks`
A skill enters this table only after a *verified success*, never on proposal.
Lets the Director recurse into fresh planning only for what it hasn't already
solved.

**failures** — the mechanism that makes "don't repeat failures" real:
`id, goal_signature, approach_signature, cause, evidence_json, occurred_at,
times_seen`

Planning sequence:
1. `signature = normalize(goal)` — canonicalized via one cheap LLM call, so
   "get iron gear" and "get me some iron pls" hash identically. This
   normalization step is load-bearing: without it the failure index is
   decorative.
2. Look up `failures` where `goal_signature` matches.
3. Inject matching blockers into the planning prompt *before* the model
   proposes an approach.
4. **Hard block after 3:** an `approach_signature` with `times_seen >= 3` is
   excluded from the plan outright — the Director cannot select it. Only an
   explicit `set_goal(..., override=true)` from Hermes can force it. Below 3
   occurrences, failures are advisory context only, not a veto.

## 4. Reflex / Planner Handoff

Reflex runs in-process at ~20 tps, calls no LLM, touches no memory, and has a
fixed trigger list (v1, not model-configurable):

| Trigger | Response |
|---|---|
| hostile mob within 4 blocks + LoS | retreat / place block wall |
| HP drop >4 in one tick | flee toward last-safe-position |
| HP < 6 | eat if available, else flee |
| falling >3 blocks, nothing below | place block underneath if possible |
| hunger < 6 | eat |
| air < 5 (drowning) | surface |

Severity order when triggers conflict: drowning > falling > low-HP-combat >
hostile-nearby > hunger. Highest wins; others queue for next tick.

Handoff contract:
- Reflex can seize control mid-primitive at any tick, without asking.
- On firing, it pauses the current action (goal stays queued), writes
  `{trigger, action_taken, position, timestamp}`.
- Control returns to Director on the next planning tick; the Director reads
  the note as a normal observation — there is no special-cased "reflex
  happened" branch in the planning prompt.
- If reflex fires 3+ times for the same trigger within one episode, the
  episode is auto-marked `aborted` and written to `failures`, even if the
  Director's own plan never technically failed. Without this, a bot
  repeatedly saved by reflex at the same danger spot never generates a
  failure record.
- Reflex is never stoppable, including via the `stop` MCP tool (Section 5) —
  `stop` only interrupts the Director.

## 5. MCP Tool Surface (Hermes-facing)

Six tools. `set_goal` never blocks — a Minecraft goal runs minutes to hours,
Hermes calls are request/response, so everything else is a poll or a memory
read.

```
set_goal(goal: str, priority: "normal"|"urgent" = "normal", override: bool = false)
  -> {goal_id, accepted: bool, reason?}
  - Returns immediately; does not wait for completion.
  - If approach_signature is hard-blocked and override is not true,
    accepted=false with reason naming the block.

get_status(goal_id?: str)
  -> {state: idle|planning|acting|blocked|aborted|done, current_step,
      hp, hunger, position, last_reflex_event?, eta_estimate?}

stop(goal_id?: str, reason?: str) -> {stopped: bool}
  - Interrupts the Director only; reflex is never stoppable.

query_memory(question: str) -> {facts: [...], episodes: [...]}
  - FTS over facts + episodes.

list_skills() -> [{name, verified_count, preconditions, last_used_at}]

explain_failure(goal_or_approach: str) -> {times_seen, hard_blocked, causes: [...]}
```

All tools return structured `reason`/`cause` strings on error rather than
raising — Hermes needs something it can relay as a sentence, not a stack
trace.

## 6. Error Handling

| Failure | Handling |
|---|---|
| `mc-leaf` crash or stdio hang | Python enforces a per-call timeout; timeout/crash → treated as `unknown` state (same path as a detected threat: stop, don't blind-retry); `mc-leaf` is respawned and reconnected. |
| Minecraft server down | `mc-leaf` reports `disconnected`; Director stops planning without marking the goal failed (infra issue, not a game failure); auto-reconnect with backoff. |
| OmniRoute call fails | OmniRoute already fails over across providers internally; a failure past that is hard, not looped — one retry, then the current step is marked `blocked`, visible via `get_status`. |
| Memory DB contention | WAL mode; Director is the only writer, so no locking strategy beyond WAL is required. |
| Reflex/Director race in the same tick | Reflex always wins; Director's in-flight call either completes or errors, and the next Director tick re-reads world state fresh rather than trusting stale state. |

## 7. Testing Strategy

1. **Pure unit tests** (no MC, no LLM): memory schema, failure-index signature
   matching, hard-block-after-3 logic, reflex trigger priority ordering. Run
   constantly.
2. **`mc-leaf` integration tests**: against a real local Paper 1.21.4 instance
   — move_to/mine/craft actually work against the protocol. Run before
   merging changes to the Node leaf.
3. **Reflex chaos test**: scripted scenarios (spawn a creeper adjacent, drop
   the bot off a ledge) verifying triggers fire and hand back control with a
   correct note. Highest scrutiny — this is the safety-critical path.
4. **End-to-end smoke test**: one full goal ("get wood") from `set_goal`
   through `done`. Manual, not CI — needs a live LLM call and a running
   world. Run before calling any milestone finished.

## 8. Explicit Non-Goals (v1)

- No autonomous/self-directed curriculum.
- No screen/pixel perception or synthetic mouse/keyboard input.
- No PvP against other real players.
- No remote deployment — local Paper server, local processes, nothing pushed
  to any remote git host.
