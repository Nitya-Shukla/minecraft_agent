"""The Director: the plan/act/observe loop (spec section 2).

set_goal() never blocks (spec section 5): it registers the goal, spawns a
daemon thread running the loop, and returns the goal id immediately. Each loop
iteration gathers an observation (fresh world state from the leaf, any reflex
notes since the last plan, memory context), asks the fast-tier LLM for exactly
one next action via the planner contract, validates it, executes it through
the leaf, and records the outcome.

Termination guards (all config.py values, overridable per-Director for tests):
  - the model says "done" (success or declared failure)
  - stop() via MCP, or preemption by an urgent goal
  - the hard-block gate: the planner keeps choosing an approach with 3+
    recorded failures (DIRECTOR_MAX_BLOCKED_ATTEMPTS consecutive refusals)
  - DIRECTOR_MAX_CONSECUTIVE_FAILURES consecutive GAME failures (unparseable
    LLM output after its one retry, or a primitive honestly reporting
    non-success) -> _fail(): episode `failure`, failure-index row written
  - the same threshold of consecutive INFRA failures (leaf errors/timeouts,
    world state unavailable, OmniRoute outages) -> _infra_abort(): episode
    `aborted` with an "infra:" cause and NO failure-index row (spec section
    6: the server/gateway failed, not the goal's approach)
  - DIRECTOR_MAX_REPEATED_ACTIONS identical consecutive proposals (no progress)
  - DIRECTOR_MAX_ITERATIONS as the absolute ceiling

Before the first iteration, _wait_for_spawn polls get_world_state for up to
DIRECTOR_SPAWN_GRACE seconds so a goal issued while the bot is still logging
in does not burn any budget on `bot_not_spawned`.

Every termination writes the episode honestly (success / failure / aborted)
and only GAME failure terminations feed the failure index, so the hard-block
guarantee accumulates real data and only real data.

Goal ids are session-scoped handles: they are NOT persisted, because the
memory schema is owned by memory/db.py and the durable record of an attempt is
the episode row, not the handle. After a restart get_status() says so
explicitly ("unknown goal ... ids do not survive restarts") instead of
silently reporting idle.
"""

import json
import logging
import threading
import time
import uuid
from collections import deque

from mc_agent import config, planner
from mc_agent.leaf_client import LeafError, LeafTimeoutError
from mc_agent.memory.db import search
from mc_agent.memory.episodes import create_episode, finish_episode, get_episode
from mc_agent.memory.facts import upsert_fact
from mc_agent.memory.failures import is_hard_blocked, lookup_blockers, record_failure
from mc_agent.memory.signature import (
    SlugNormalizationError,
    normalize_approach,
    normalize_goal,
)
from mc_agent.omniroute_client import OmniRouteCallFailed

log = logging.getLogger("mc_agent.director")

REFLEX_ABORT_THRESHOLD = 3

_TERMINAL_STATES = {"done", "blocked", "aborted"}

# Mined blocks worth a resource_location fact. Deliberately narrow — the spec's
# facts store is world *knowledge*, not a dump of every dirt block touched.
_VALUABLE_BLOCK_MARKERS = ("_ore", "_log", "ancient_debris")

# How each primitive reports success; used to decide whether a step counts
# toward the consecutive-failure guard. `aborted: true` results are excluded
# before this check — preemption is an observation, not a failure.
_SUCCESS_FLAGS = {"move_to": "arrived", "mine": "mined", "place": "placed",
                  "craft": "crafted", "eat": "ate"}


# Exception types that mean "the infrastructure is sick", not "this approach
# to the goal failed" (spec section 6): leaf process/transport trouble, the
# leaf reporting bot_not_spawned/disconnected (LeafError), and the OmniRoute
# gateway being unreachable. These must never write failure-index rows -- the
# hard-block guarantee depends on that index containing only real game
# failures.
_INFRA_EXCEPTIONS = (LeafError, LeafTimeoutError, OmniRouteCallFailed)


def _is_infra_exception(exc: BaseException) -> bool:
    return isinstance(exc, _INFRA_EXCEPTIONS)


def _event_to_note(event) -> dict:
    """The spec section 4 note shape: {trigger, action_taken, position, timestamp}."""
    return {
        "trigger": event.trigger,
        "action_taken": event.action_taken,
        "position": event.position,
        "timestamp": event.timestamp,
    }


class _GoalRuntime:
    """Everything the loop thread, the MCP thread, and the reflex thread share
    about one goal. Mutations that decide the goal's fate go through
    Director._finish under Director._lock; the deques are thread-safe for the
    single-producer/single-consumer use they get."""

    def __init__(self, goal_id: str, episode_id: int, goal: str, goal_sig: str,
                 override: bool, priority: str):
        self.goal_id = goal_id
        self.episode_id = episode_id
        self.goal = goal
        self.goal_sig = goal_sig
        self.override = override
        self.priority = priority
        self.state = "planning"
        self.current_step: str | None = None
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None
        self.finished = False
        self.reflex_notes: deque = deque()  # ReflexEvents awaiting the next plan
        self.reflex_counts: dict[str, int] = {}
        self.last_reflex_event = None
        self.last_approach_sig: str | None = None
        self.steps: list[dict] = []
        self.last_observation: dict | None = None


class Director:
    def __init__(self, leaf_client, conn, omniroute,
                 max_iterations: int | None = None,
                 max_consecutive_failures: int | None = None,
                 max_blocked_attempts: int | None = None,
                 max_repeated_actions: int | None = None,
                 spawn_grace: float | None = None,
                 spawn_poll: float | None = None):
        self._leaf = leaf_client
        self._conn = conn
        self._omniroute = omniroute
        self._goals: dict[str, _GoalRuntime] = {}
        self._active_goal_id: str | None = None
        self._last_reflex_event = None  # latest event regardless of goal
        self._lock = threading.RLock()
        # One connection is shared across the MCP thread, the loop thread and
        # (via note_reflex_event) the reflex thread. Python's sqlite3 module
        # serializes statement execution, but multi-statement sequences
        # (finish episode + record failure) should land together.
        self._db_lock = threading.RLock()
        self._max_iterations = max_iterations or config.DIRECTOR_MAX_ITERATIONS
        self._max_consecutive_failures = (
            max_consecutive_failures or config.DIRECTOR_MAX_CONSECUTIVE_FAILURES)
        self._max_blocked_attempts = max_blocked_attempts or config.DIRECTOR_MAX_BLOCKED_ATTEMPTS
        self._max_repeated_actions = max_repeated_actions or config.DIRECTOR_MAX_REPEATED_ACTIONS
        self._spawn_grace = spawn_grace if spawn_grace is not None else config.DIRECTOR_SPAWN_GRACE
        self._spawn_poll = spawn_poll if spawn_poll is not None else config.DIRECTOR_SPAWN_POLL

    # ------------------------------------------------------------------
    # Signatures — always through the persistent cache (conn) so they are
    # stable across restarts, per the memory API contract.
    # ------------------------------------------------------------------
    def _normalize_goal(self, goal: str) -> str:
        return normalize_goal(self._omniroute, goal, conn=self._conn)

    def _normalize_approach(self, approach: str) -> str:
        return normalize_approach(self._omniroute, approach, conn=self._conn)

    # ------------------------------------------------------------------
    # MCP-facing surface
    # ------------------------------------------------------------------
    def set_goal(self, goal: str, priority: str = "normal", override: bool = False,
                 approach_hint: str | None = None) -> dict:
        goal_sig = self._normalize_goal(goal)

        # Gate 1: the caller volunteered an approach. Gate 2 (the one that
        # makes the guarantee real) lives inside the loop, against the
        # approach the planner actually declares — see _run_loop.
        if approach_hint and not override:
            approach_sig = self._normalize_approach(approach_hint)
            if is_hard_blocked(self._conn, goal_sig, approach_sig):
                return {"goal_id": None, "accepted": False,
                        "reason": f"approach '{approach_sig}' is hard-blocked for goal '{goal_sig}'"}

        preempted = False
        with self._lock:
            active = self._goals.get(self._active_goal_id) if self._active_goal_id else None
            if active is not None and not active.finished:
                if priority != "urgent":
                    return {
                        "goal_id": None, "accepted": False,
                        "reason": (
                            f"busy: goal '{active.goal}' ({active.goal_id}) is still "
                            "running. Stop it first, or pass priority='urgent' to preempt it."
                        ),
                    }
                # priority='urgent' is honored by preempting the active goal:
                # one bot, one body — "urgent" can only mean "instead of what
                # you are doing now".
                self._do_stop_locked(active, reason=f"preempted by urgent goal: {goal}")
                preempted = True

            goal_id = str(uuid.uuid4())
            with self._db_lock:
                episode_id = create_episode(self._conn, goal=goal, plan_json="[]")
            rt = _GoalRuntime(goal_id, episode_id, goal, goal_sig, override, priority)
            self._goals[goal_id] = rt
            self._active_goal_id = goal_id
            rt.thread = threading.Thread(
                target=self._run, args=(rt,), daemon=True,
                name=f"director-goal-{goal_id[:8]}",
            )
            rt.thread.start()
        if preempted:
            # Outside the lock: unblock the preempted goal's in-flight
            # primitive without stalling status polls behind the round-trip.
            self._abort_leaf()
        return {"goal_id": goal_id, "accepted": True}

    def get_status(self, goal_id: str | None = None) -> dict:
        with self._lock:
            if goal_id is None:
                rt = self._goals.get(self._active_goal_id) if self._active_goal_id else None
            else:
                rt = self._goals.get(goal_id)

        status: dict = {"state": "idle", "current_step": None,
                        "hp": "unknown", "hunger": "unknown", "position": "unknown",
                        "last_reflex_event": None}

        if goal_id is not None and rt is None:
            status["reason"] = (
                f"unknown goal '{goal_id}': no such goal this session. Goal ids do "
                "not survive agent restarts — the durable record is the episode; "
                "use query_memory to find it."
            )

        if rt is not None:
            status["state"] = rt.state
            status["current_step"] = rt.current_step

        # Real perception data, degrading to "unknown" on any leaf problem —
        # a status poll must never crash because the bot is disconnected.
        try:
            world = self._leaf.call("get_world_state", {}, timeout=config.WORLD_STATE_TIMEOUT)
        except Exception:
            world = None
        if isinstance(world, dict):
            status["hp"] = world.get("health", "unknown")
            status["hunger"] = world.get("food", "unknown")
            status["position"] = world.get("position", "unknown")

        event = (rt.last_reflex_event if rt is not None else None) or self._last_reflex_event
        if event is not None:
            status["last_reflex_event"] = _event_to_note(event)
        return status

    def stop(self, goal_id: str | None = None, reason: str | None = None) -> dict:
        """Interrupt the Director only. Reflex is never stoppable (spec
        section 4) — nothing here (or anywhere in this class) touches the
        reflex loop."""
        with self._lock:
            if goal_id is None:
                goal_id = self._active_goal_id
            rt = self._goals.get(goal_id) if goal_id else None
            if rt is None:
                return {"stopped": False,
                        "reason": f"unknown goal '{goal_id}': nothing to stop"}
            if rt.finished:
                return {"stopped": False,
                        "reason": f"goal '{goal_id}' already finished ({rt.state})"}
            self._do_stop_locked(rt, reason=reason or "stopped via MCP")
        # Outside the lock (review issue 8): the abort is a synchronous leaf
        # round-trip; holding Director._lock across it blocked get_status and
        # reflex bookkeeping for up to 5s on a sick leaf.
        self._abort_leaf()
        return {"stopped": True}

    def wait(self, goal_id: str, timeout: float | None = None) -> None:
        """Block until a goal's loop thread exits (tests / smoke runs)."""
        rt = self._goals.get(goal_id)
        if rt is not None and rt.thread is not None:
            rt.thread.join(timeout=timeout)

    # ------------------------------------------------------------------
    # Reflex handoff (spec section 4)
    # ------------------------------------------------------------------
    @property
    def active_goal_id(self) -> str | None:
        with self._lock:
            return self._active_goal_id

    def observe_reflex(self, event) -> None:
        """Entry point for the reflex runner: record the event globally and
        attribute it to the active goal if one is running."""
        self._last_reflex_event = event
        gid = self.active_goal_id
        if gid is not None:
            self.note_reflex_event(gid, event)

    def note_reflex_event(self, goal_id: str, event) -> None:
        rt = self._goals.get(goal_id)
        if rt is None:
            return
        rt.last_reflex_event = event
        self._last_reflex_event = event
        rt.reflex_notes.append(event)
        rt.reflex_counts[event.trigger] = rt.reflex_counts.get(event.trigger, 0) + 1

        # Spec section 4: 3+ firings of the same trigger within one episode
        # auto-mark it aborted and write it to failures, even if the
        # Director's own plan never technically failed. goal_sig was computed
        # at set_goal time, so this path makes NO LLM call — it may run on the
        # reflex thread, which must never block on OmniRoute.
        if rt.reflex_counts[event.trigger] >= REFLEX_ABORT_THRESHOLD and not rt.finished:
            count = rt.reflex_counts[event.trigger]
            with self._db_lock:
                record_failure(
                    self._conn, rt.goal_sig, f"reflex_{event.trigger}_repeated",
                    cause=f"reflex fired '{event.trigger}' {count} times",
                    evidence={"trigger": event.trigger, "count": count},
                )
            self._finish(rt, outcome="aborted", state="aborted",
                         cause=f"repeated reflex trigger: {event.trigger}")
            rt.stop_event.set()
            self._abort_leaf()

    # ------------------------------------------------------------------
    # The loop
    # ------------------------------------------------------------------
    def _run(self, rt: _GoalRuntime) -> None:
        try:
            self._run_loop(rt)
        except Exception as exc:  # noqa: BLE001 — the loop thread must never die silently
            log.exception("goal %s: loop crashed", rt.goal_id)
            self._finish(rt, outcome="failure", state="blocked",
                         cause=f"internal error: {exc}")

    def _run_loop(self, rt: _GoalRuntime) -> None:
        # Spawn grace (spec section 6, review issue 2): the leaf may be up
        # while the bot is still logging in / loading chunks. Wait for one
        # successful world-state read before the first planning iteration --
        # WITHOUT burning the failure budget -- so a goal issued seconds after
        # startup does not instantly write a junk failure row for a goal that
        # never ran.
        if not self._wait_for_spawn(rt):
            return

        memory_context = self._safe_memory_search(rt.goal)
        advisory, hard_blocked = self._load_blockers(rt.goal_sig)

        # Two separate budgets (spec section 6): game failures (unparseable
        # plans, honest in-game non-success) feed the failure index via
        # _fail(); infra failures (leaf/server/gateway sick) stop planning via
        # _infra_abort() WITHOUT marking the goal failed.
        consecutive_failures = 0
        consecutive_infra = 0
        blocked_attempts = 0
        repeat_count = 0
        last_action_key = None

        for _iteration in range(self._max_iterations):
            if rt.stop_event.is_set() or rt.finished:
                self._finish(rt, outcome="aborted", state="aborted", cause="stopped")
                return

            rt.state = "planning"
            rt.current_step = "observing world state"

            observation = self._observe(rt)
            notes = self._drain_reflex_notes(rt)
            if rt.finished:  # a 3-strikes abort can land during the drain
                return

            if observation is None:
                # No world state, no point asking the LLM to plan against
                # nothing. This is the leaf/server being sick -- an infra
                # condition, never a failure of the goal's approach.
                consecutive_infra += 1
                if consecutive_infra >= self._max_consecutive_failures:
                    self._infra_abort(rt, "world state unavailable "
                                          f"{consecutive_infra} times in a row")
                    return
                time.sleep(0.1)
                continue

            action, plan_infra = self._plan_one_step(rt, observation, notes,
                                                     memory_context,
                                                     advisory, hard_blocked)
            memory_context = None  # heavyweight context only on the first prompt
            if rt.stop_event.is_set() or rt.finished:
                self._finish(rt, outcome="aborted", state="aborted", cause="stopped")
                return
            if action is None:
                if plan_infra:
                    consecutive_infra += 1
                    if consecutive_infra >= self._max_consecutive_failures:
                        self._infra_abort(rt, "LLM gateway unavailable "
                                              f"{consecutive_infra} times in a row")
                        return
                else:
                    consecutive_failures += 1
                    if consecutive_failures >= self._max_consecutive_failures:
                        self._fail(rt, f"planner output unusable {consecutive_failures} "
                                       "times in a row (after re-prompts)")
                        return
                continue

            # No-progress guard: the same exact proposal over and over.
            action_key = (action.name, json.dumps(action.params, sort_keys=True))
            repeat_count = repeat_count + 1 if action_key == last_action_key else 1
            last_action_key = action_key
            if repeat_count >= self._max_repeated_actions:
                self._fail(rt, f"no progress: '{action.name}' proposed with identical "
                               f"params {repeat_count} times in a row")
                return

            # Gate 2 of the hard-block guarantee: the approach the planner
            # ACTUALLY chose, not one a caller volunteered.
            approach_sig = self._safe_approach_sig(rt, action.approach)
            if approach_sig is not None:
                rt.last_approach_sig = approach_sig
                if not rt.override and is_hard_blocked(self._conn, rt.goal_sig, approach_sig):
                    blocked_attempts += 1
                    if approach_sig not in hard_blocked:
                        hard_blocked.append(approach_sig)
                    if blocked_attempts >= self._max_blocked_attempts:
                        self._fail(rt, f"planner kept choosing hard-blocked approach "
                                       f"'{approach_sig}' ({blocked_attempts} times)")
                        return
                    continue  # refused: never executed; re-prompt names the block
                blocked_attempts = 0

            if action.name == "done":
                self._finish_done(rt, action)
                return

            result, step_failed, step_infra = self._execute(rt, action)
            rt.steps.append({"action": action.name, "params": action.params,
                             "result": result})
            del rt.steps[:-20]

            if step_infra:
                consecutive_infra += 1
                if consecutive_infra >= self._max_consecutive_failures:
                    self._infra_abort(rt, f"leaf call '{action.name}' hit infra errors "
                                          f"{consecutive_infra} times in a row")
                    return
            elif step_failed:
                consecutive_infra = 0
                consecutive_failures += 1
                if consecutive_failures >= self._max_consecutive_failures:
                    self._fail(rt, f"step '{action.name}' failed {consecutive_failures} "
                                   "times in a row")
                    return
            else:
                consecutive_failures = 0
                consecutive_infra = 0
                self._record_facts_from_step(action, result)

        self._fail(rt, f"iteration ceiling reached ({self._max_iterations}) without 'done'")

    # ------------------------------------------------------------------
    # Loop pieces
    # ------------------------------------------------------------------
    def _wait_for_spawn(self, rt: _GoalRuntime) -> bool:
        """Poll get_world_state until the bot is really in-world, bounded by
        the spawn grace period. Returns True when ready; False when it
        finished the goal itself (grace expired -> infra abort, or stopped).
        Nothing here touches the failure budget or the failure index."""
        deadline = time.monotonic() + self._spawn_grace
        rt.current_step = "waiting for bot to spawn"
        last_error: Exception | None = None
        while True:
            if rt.stop_event.is_set() or rt.finished:
                self._finish(rt, outcome="aborted", state="aborted", cause="stopped")
                return False
            try:
                world = self._leaf.call("get_world_state", {},
                                        timeout=config.WORLD_STATE_TIMEOUT)
                if isinstance(world, dict):
                    rt.last_observation = world
                    return True
                last_error = None
            except Exception as exc:  # noqa: BLE001 -- every flavor of "not ready yet"
                last_error = exc
            if time.monotonic() >= deadline:
                self._infra_abort(
                    rt,
                    f"bot not spawned within the {self._spawn_grace:.0f}s grace "
                    f"period (last error: {last_error})")
                return False
            time.sleep(self._spawn_poll)

    def _observe(self, rt: _GoalRuntime) -> dict | None:
        try:
            world = self._leaf.call("get_world_state", {},
                                    timeout=config.WORLD_STATE_TIMEOUT)
        except Exception as exc:
            log.warning("goal %s: get_world_state failed: %s", rt.goal_id, exc)
            return None
        if not isinstance(world, dict):
            return None
        rt.last_observation = world
        return world

    def _drain_reflex_notes(self, rt: _GoalRuntime) -> list[dict]:
        notes = []
        while rt.reflex_notes:
            event = rt.reflex_notes.popleft()
            notes.append(_event_to_note(event))
            self._record_danger_fact(event)
        return notes

    def _plan_one_step(self, rt, observation, notes, memory_context,
                       advisory, hard_blocked):
        """One LLM planning turn: ask, parse, and on unparseable output retry
        once with a stricter re-prompt. Returns (action, infra_failure):
        a validated Action and False on success; (None, True) when the
        gateway itself failed (infra -- must not feed the failure index);
        (None, False) when the model answered but unusably (a real planning
        failure). Never returns a half-understood action."""
        messages = planner.build_planning_messages(
            goal=rt.goal,
            observation=observation,
            reflex_notes=notes,
            memory_context=memory_context,
            blocked_approaches=list(hard_blocked),
            recent_steps=rt.steps[-5:],
            advisory_blockers=advisory,
        )
        try:
            content = self._omniroute.chat(messages)
        except Exception as exc:
            log.warning("goal %s: planning call failed: %s", rt.goal_id, exc)
            return None, _is_infra_exception(exc)

        try:
            return planner.parse_action(content), False
        except planner.ActionParseError as first_error:
            log.info("goal %s: unparseable planner output (%s); re-prompting once",
                     rt.goal_id, first_error)

        reprompt = planner.build_reprompt_messages(
            messages, bad_output=content if isinstance(content, str) else repr(content))
        try:
            content = self._omniroute.chat(reprompt)
            return planner.parse_action(content), False
        except Exception as exc:  # noqa: BLE001 — ActionParseError or a failed retry call
            log.warning("goal %s: re-prompt also unusable: %s", rt.goal_id, exc)
            return None, _is_infra_exception(exc)

    def _safe_approach_sig(self, rt: _GoalRuntime, approach: str | None) -> str | None:
        if not approach:
            return None
        try:
            return self._normalize_approach(approach)
        except Exception:  # noqa: BLE001 — includes SlugNormalizationError and gateway failures
            # An unlabelable approach must not kill an otherwise-valid step;
            # the hard-block gate simply gets no signature to check this turn.
            log.warning("goal %s: could not normalize approach %r", rt.goal_id, approach)
            return None

    def _execute(self, rt: _GoalRuntime, action) -> tuple[dict | None, bool, bool]:
        """Run one primitive. Returns (result, step_failed, infra): an
        exception from the transport/leaf/gateway is an INFRA failure (spec
        section 6 -- stop planning, don't mark the goal failed); an honest
        in-game non-success (arrived/mined/... false) is a GAME failure."""
        rt.state = "acting"
        rt.current_step = f"{action.name}({json.dumps(action.params, sort_keys=True)})"
        try:
            result = self._leaf.call(action.name, action.params,
                                     timeout=config.LEAF_ACTION_TIMEOUT)
        except Exception as exc:
            log.warning("goal %s: leaf call %s failed: %s", rt.goal_id, action.name, exc)
            return {"error": str(exc)}, True, _is_infra_exception(exc)

        if not isinstance(result, dict):
            return {"result": result}, False, False
        if result.get("aborted"):
            # Preemption (reflex seized control, or stop) is an observation
            # for the next planning tick, never a step failure.
            return result, False, False
        flag = _SUCCESS_FLAGS.get(action.name)
        failed = flag is not None and not result.get(flag)
        return result, failed, False

    # ------------------------------------------------------------------
    # Memory writes
    # ------------------------------------------------------------------
    def _safe_memory_search(self, goal: str) -> dict | None:
        try:
            with self._db_lock:
                return search(self._conn, goal, limit=5)
        except Exception:  # noqa: BLE001 — memory context is a nice-to-have
            return None

    def _load_blockers(self, goal_sig: str) -> tuple[list[dict], list[str]]:
        """Advisory blockers (<3 occurrences: context, not a veto) and hard
        blocked approach signatures (>=3: excluded outright) — spec section 3."""
        with self._db_lock:
            rows = lookup_blockers(self._conn, goal_sig)
        advisory = [
            {"approach": r["approach_signature"], "cause": r["cause"],
             "times_seen": r["times_seen"]}
            for r in rows if r["times_seen"] < REFLEX_ABORT_THRESHOLD
        ]
        hard = [r["approach_signature"] for r in rows
                if r["times_seen"] >= REFLEX_ABORT_THRESHOLD]
        return advisory, hard

    def _record_facts_from_step(self, action, result: dict | None) -> None:
        """Focused fact writes: only mined blocks worth remembering. The facts
        store is knowledge, not a world-state dump."""
        if action.name != "mine" or not isinstance(result, dict) or not result.get("mined"):
            return
        block = result.get("block") or ""
        if not any(marker in block for marker in _VALUABLE_BLOCK_MARKERS):
            return
        x, y, z = (int(action.params.get(k, 0)) for k in ("x", "y", "z"))
        try:
            with self._db_lock:
                upsert_fact(self._conn, kind="resource_location",
                            key=f"{block}@{x},{y},{z}",
                            value={"block": block, "position": {"x": x, "y": y, "z": z}})
        except Exception:  # noqa: BLE001 — a fact write must never kill the loop
            log.warning("failed to record resource_location fact", exc_info=True)

    def _record_danger_fact(self, event) -> None:
        pos = event.position or {}
        try:
            x, z = int(pos.get("x", 0)), int(pos.get("z", 0))
            with self._db_lock:
                upsert_fact(self._conn, kind="danger_zone",
                            key=f"{event.trigger}@{x},{z}",
                            value=_event_to_note(event))
        except Exception:  # noqa: BLE001
            log.warning("failed to record danger_zone fact", exc_info=True)

    # ------------------------------------------------------------------
    # Termination
    # ------------------------------------------------------------------
    def _abort_leaf(self) -> None:
        """Best-effort: unblock any in-flight primitive. abort never errors
        when idle, so this is always safe to send."""
        try:
            self._leaf.call("abort", {}, timeout=config.WORLD_STATE_TIMEOUT)
        except Exception:  # noqa: BLE001
            log.warning("abort call to leaf failed", exc_info=True)

    def _do_stop_locked(self, rt: _GoalRuntime, reason: str) -> None:
        """Bookkeeping half of a stop; runs under self._lock. The leaf abort
        (a synchronous round-trip, up to 5s on a sick leaf) is deliberately
        NOT here -- callers issue it after releasing the lock so get_status
        and reflex bookkeeping are never blocked behind it."""
        rt.stop_event.set()
        self._finish(rt, outcome="aborted", state="aborted", cause=reason)

    def _finish_done(self, rt: _GoalRuntime, action) -> None:
        success = bool(action.params.get("success", True))
        summary = action.params.get("summary") or None
        if success:
            self._finish(rt, outcome="success", state="done", cause=summary)
            return
        # The model declared the goal unachievable: an honest failure that
        # must feed the failure index like any other.
        with self._db_lock:
            record_failure(
                self._conn, rt.goal_sig,
                rt.last_approach_sig or "unknown_approach",
                cause=summary or "planner declared the goal unachievable",
                evidence={"steps": rt.steps[-5:]},
            )
        self._finish(rt, outcome="failure", state="done", cause=summary)

    def _infra_abort(self, rt: _GoalRuntime, cause: str) -> None:
        """Infra went away (spec section 6): stop planning, finish the
        episode `aborted` with an infra cause, and write NOTHING to the
        failure index -- the goal's approach did not fail, the server or
        gateway did. Visible via get_status as 'blocked', same as other
        can't-proceed terminations."""
        log.warning("goal %s: stopping on infra failure: %s", rt.goal_id, cause)
        self._finish(rt, outcome="aborted", state="blocked", cause=f"infra: {cause}")

    def _fail(self, rt: _GoalRuntime, cause: str) -> None:
        """A guard tripped: episode is a failure, visible via get_status as
        'blocked', and recorded in the failure index."""
        with self._db_lock:
            record_failure(
                self._conn, rt.goal_sig,
                rt.last_approach_sig or "unknown_approach",
                cause=cause,
                evidence={"steps": rt.steps[-5:]},
            )
        self._finish(rt, outcome="failure", state="blocked", cause=cause)

    def _finish(self, rt: _GoalRuntime, outcome: str, state: str, cause: str | None) -> None:
        """Single, idempotent exit point: whoever gets here first decides the
        goal's fate; everyone else no-ops. Guarded so the MCP thread (stop),
        the reflex thread (3-strikes) and the loop thread cannot double-write
        the episode."""
        with self._lock:
            if rt.finished:
                return
            rt.finished = True
            rt.state = state
            rt.current_step = None
            if self._active_goal_id == rt.goal_id:
                self._active_goal_id = None
        # Notes that arrived after the loop's last drain (e.g. mid-final-plan)
        # still deserve their danger_zone facts before the episode closes.
        self._drain_reflex_notes(rt)
        final_state = {
            "steps": rt.steps[-10:],
            "reflex_counts": rt.reflex_counts,
            "last_world_state": rt.last_observation,
        }
        with self._db_lock:
            finish_episode(self._conn, rt.episode_id, outcome=outcome,
                           death_cause=cause,
                           final_state_json=json.dumps(final_state, default=str))
