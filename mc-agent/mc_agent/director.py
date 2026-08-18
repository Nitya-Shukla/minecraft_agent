import time
import uuid

from mc_agent.memory.episodes import create_episode, finish_episode, get_episode
from mc_agent.memory.failures import is_hard_blocked, record_failure
from mc_agent.memory.signature import normalize_goal, normalize_approach

REFLEX_ABORT_THRESHOLD = 3


class Director:
    def __init__(self, leaf_client, conn, omniroute):
        self._leaf = leaf_client
        self._conn = conn
        self._omniroute = omniroute
        self._goal_to_episode: dict[str, int] = {}
        self._reflex_counts: dict[str, dict[str, int]] = {}

    def _normalize_goal(self, goal: str) -> str:
        return normalize_goal(self._omniroute, goal)

    def _normalize_approach(self, approach: str) -> str:
        return normalize_approach(self._omniroute, approach)

    def set_goal(self, goal: str, priority: str = "normal", override: bool = False,
                 approach_hint: str | None = None) -> dict:
        goal_sig = self._normalize_goal(goal)

        if approach_hint and not override:
            approach_sig = self._normalize_approach(approach_hint)
            if is_hard_blocked(self._conn, goal_sig, approach_sig):
                return {"goal_id": None, "accepted": False,
                        "reason": f"approach '{approach_sig}' is hard-blocked for goal '{goal_sig}'"}

        goal_id = str(uuid.uuid4())
        episode_id = create_episode(self._conn, goal=goal, plan_json="[]")
        self._goal_to_episode[goal_id] = episode_id
        self._reflex_counts[goal_id] = {}
        return {"goal_id": goal_id, "accepted": True}

    def get_status(self, goal_id: str | None = None) -> dict:
        if goal_id is None or goal_id not in self._goal_to_episode:
            return {"state": "idle", "current_step": None, "hp": None, "hunger": None, "position": None}

        episode = get_episode(self._conn, self._goal_to_episode[goal_id])
        # episodes.outcome (success|failure|partial|aborted) and get_status.state
        # (idle|planning|acting|blocked|aborted|done, per spec Section 5) are two
        # different vocabularies for two different questions — "what happened" vs
        # "what's happening now" — reconciled here rather than conflated.
        if episode["outcome"] is None:
            state = "acting"
        elif episode["outcome"] == "aborted":
            state = "aborted"
        else:
            state = "done"
        return {"state": state, "current_step": None, "hp": None, "hunger": None, "position": None}

    def stop(self, goal_id: str | None = None, reason: str | None = None) -> dict:
        if goal_id is None or goal_id not in self._goal_to_episode:
            return {"stopped": False}
        episode_id = self._goal_to_episode[goal_id]
        finish_episode(self._conn, episode_id, outcome="aborted", death_cause=reason, final_state_json="{}")
        return {"stopped": True}

    def note_reflex_event(self, goal_id: str, event) -> None:
        if goal_id not in self._goal_to_episode:
            return
        counts = self._reflex_counts.setdefault(goal_id, {})
        counts[event.trigger] = counts.get(event.trigger, 0) + 1

        if counts[event.trigger] >= REFLEX_ABORT_THRESHOLD:
            episode_id = self._goal_to_episode[goal_id]
            episode = get_episode(self._conn, episode_id)
            goal_sig = self._normalize_goal(episode["goal"])
            record_failure(
                self._conn, goal_sig, f"reflex_{event.trigger}_repeated",
                cause=f"reflex fired '{event.trigger}' {counts[event.trigger]} times",
                evidence={"trigger": event.trigger, "count": counts[event.trigger]},
            )
            finish_episode(self._conn, episode_id, outcome="aborted",
                            death_cause=f"repeated reflex trigger: {event.trigger}", final_state_json="{}")
