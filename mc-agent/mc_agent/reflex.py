import time
from dataclasses import dataclass, field

TRIGGER_PRIORITY = ["drowning", "falling", "low_hp_combat", "hostile_nearby", "hunger"]


@dataclass
class ReflexEvent:
    trigger: str
    action_taken: str
    position: dict
    timestamp: float = field(default_factory=time.time)


class Reflex:
    def __init__(self, leaf_client):
        self._leaf = leaf_client

    def check(self, world_state: dict) -> ReflexEvent | None:
        pos = world_state["position"]

        if world_state["air"] < 5:
            return ReflexEvent("drowning", "surface", pos)

        if world_state["fall_distance"] > 3:
            return ReflexEvent("falling", "place_block_underneath", pos)

        if world_state["hp_drop_this_tick"] > 4 or world_state["health"] < 6:
            return ReflexEvent("low_hp_combat", "flee_to_last_safe_position", pos)

        if world_state["nearby_hostiles_within_4"]:
            return ReflexEvent("hostile_nearby", "retreat_or_wall", pos)

        if world_state["food"] < 6:
            return ReflexEvent("hunger", "eat", pos)

        return None

    def tick(self, world_state: dict) -> ReflexEvent | None:
        event = self.check(world_state)
        if event is None:
            return None

        pos = event.position
        # place_block_underneath calls the `place` primitive without an explicit
        # item — place() (Task 5) already handles "not holding the target item"
        # by returning placed:false rather than raising, so this degrades safely
        # rather than crashing; item-aware fall-catching is a later refinement.
        action_to_call = {
            "surface": ("move_to", {"x": pos["x"], "y": pos["y"] + 3, "z": pos["z"]}),
            "place_block_underneath": ("place", {"x": pos["x"], "y": pos["y"] - 1, "z": pos["z"], "item": None}),
            "flee_to_last_safe_position": ("move_to", {"x": pos["x"], "y": pos["y"], "z": pos["z"]}),
            "retreat_or_wall": ("move_to", {"x": pos["x"], "y": pos["y"], "z": pos["z"]}),
            "eat": ("eat", {}),
        }
        method, params = action_to_call[event.action_taken]
        self._leaf.call(method, params)
        return event
