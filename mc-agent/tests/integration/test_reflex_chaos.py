"""
mc-agent/tests/integration/test_reflex_chaos.py

Reflex chaos test: proves the safety-critical Reflex layer (Task 14) genuinely
fires against a REAL creeper on a REAL running Minecraft server -- not just
against fake/mocked triggers the way tests/test_reflex.py's FakeLeaf does.

Requires: Paper server running (server/setup_paper_server.sh), started with
`--nogui` and RCON enabled in server.properties (enable-rcon=true,
rcon.port=25575, rcon.password=test) so this test can summon a creeper next
to the bot.

Three things learned empirically while building this test against the real
(reused, already-played-in) world, all load-bearing for why it's written this
way:

1. A normal (AI-enabled) creeper spawned 2 blocks from the bot starts
   swelling immediately and explodes in well under 2s -- destroying itself
   (and nearby blocks) before a poll-based get_world_state check can
   reliably observe it. The creeper is summoned with `{NoAI:1b}` instead:
   this disables its goal AI (including the swell/explode goal) while
   leaving it a completely real, present, mineflayer-visible hostile mob
   for as long as the test needs, with no explosion race.

2. Reflex.tick()'s fallback vertical (+3) retreat -- used when no
   threat_position is supplied -- requires the bot to pathfind straight up,
   which mineflayer-pathfinder cannot solve without a ladder, water column,
   or block-placement, and it hung past LeafClient's 10s call timeout. Since
   this test already knows exactly where it placed the creeper (and it is
   NoAI, so it does not move), it supplies that as `threat_position`, which
   makes Reflex._flee_target compute a horizontal retreat instead -- a real,
   pathfindable move away from a real threat position.

3. Even a horizontal flee target intermittently timed out on this world's
   natural terrain near the bot's saved spawn point (unpredictable
   caves/cliffs a few blocks out), and at night, naturally-spawned
   skeletons/zombies near that spot got real hits in on the bot while the
   test was still setting up, corrupting the "only the summoned creeper is
   responsible for the trigger" assumption the final assertions rely on.
   To make the test deterministic rather than a gamble on whatever terrain
   the shared world happens to have that day, it builds a small flat stone
   platform in open sky, disables natural mob spawning for the duration
   (doMobSpawning -- this does not suppress our own explicit /summon), and
   clears any mobs already near the platform before teleporting the bot
   there.
"""
import time

import pytest

from mc_agent.config import LEAF_DIR
from mc_agent.leaf_client import LeafClient
from mc_agent.reflex import Reflex

RCON_HOST = "127.0.0.1"
RCON_PORT = 25575
RCON_PASSWORD = "test"
BOT_USERNAME = "mc_agent"

# A platform far enough above any terrain to guarantee open, flat,
# obstruction-free ground for pathfinding, regardless of what naturally
# generated at this world's spawn point.
PLATFORM_X, PLATFORM_Y, PLATFORM_Z = -211, 150, 185


def _rcon_command(cmd: str) -> str:
    from mcrcon import MCRcon

    with MCRcon(RCON_HOST, RCON_PASSWORD, port=RCON_PORT) as mcr:
        return mcr.command(cmd)


def _prepare_arena() -> None:
    """Build a flat, mob-free platform and put the bot on it.

    See reason 3 in the module docstring for why this exists.
    """
    _rcon_command("gamerule doMobSpawning false")
    _rcon_command(
        f"fill {PLATFORM_X - 6} {PLATFORM_Y - 1} {PLATFORM_Z - 6} "
        f"{PLATFORM_X + 6} {PLATFORM_Y - 1} {PLATFORM_Z + 6} minecraft:stone"
    )
    _rcon_command(
        f"fill {PLATFORM_X - 6} {PLATFORM_Y} {PLATFORM_Z - 6} "
        f"{PLATFORM_X + 6} {PLATFORM_Y + 4} {PLATFORM_Z + 6} minecraft:air"
    )
    _rcon_command(f"tp {BOT_USERNAME} {PLATFORM_X} {PLATFORM_Y} {PLATFORM_Z}")
    time.sleep(2)  # let the teleport land before we start clearing/measuring
    _rcon_command(
        f"kill @e[type=!minecraft:player,distance=..30,"
        f"x={PLATFORM_X},y={PLATFORM_Y},z={PLATFORM_Z}]"
    )


@pytest.mark.integration
def test_creeper_within_4_blocks_triggers_hostile_nearby():
    client = LeafClient(LEAF_DIR)
    client.start()
    try:
        time.sleep(8)  # let the real mineflayer bot connect and spawn

        _prepare_arena()

        # Reset health/food to full so this test's outcome does not depend on
        # damage left over from a previous chaos run against this same
        # (reused) world -- makes the test deterministic and re-runnable.
        heal_resp = _rcon_command(
            f"effect give {BOT_USERNAME} minecraft:instant_health 1 10 true"
        )
        assert "No entity was found" not in heal_resp, heal_resp
        time.sleep(1)

        state = client.call("get_world_state", {})
        pos = state["position"]
        assert state["health"] >= 6, f"heal did not take effect: {state['health']}"

        # Summon a REAL creeper via RCON, 2 blocks away from the bot -- well
        # within the reflex's 4-block hostile-proximity radius. NoAI keeps
        # it from exploding (see module docstring) and keeps it stationary,
        # so we know its exact position for threat_position below.
        creeper_pos = {"x": pos["x"] + 2, "y": pos["y"], "z": pos["z"]}
        response = _rcon_command(
            f"summon creeper {creeper_pos['x']} {creeper_pos['y']} {creeper_pos['z']} {{NoAI:1b}}"
        )
        assert "Summoned new Creeper" in response, response

        time.sleep(1)  # let mc-leaf's next get_world_state see the new mob

        state = client.call("get_world_state", {})

        # Prove detection actually happened before asking Reflex anything:
        # the real creeper must show up in the real entity list mc-leaf
        # reports, close enough to trip the reflex's threshold. If this
        # fails, the assertions below would not be testing anything real.
        hostile_hits = [
            e for e in state["nearby_entities"] if e["type"] == "hostile" and e["distance"] < 4
        ]
        assert hostile_hits, (
            f"no hostile within 4 blocks in nearby_entities: {state['nearby_entities']}"
        )
        assert any(e["name"] == "creeper" for e in hostile_hits), hostile_hits

        reflex = Reflex(client)
        world_state = {
            "position": state["position"],
            "health": state["health"],
            "food": state["food"],
            "air": 20,
            "fall_distance": 0,
            "nearby_hostiles_within_4": bool(hostile_hits),
            "hp_drop_this_tick": 0,
            "threat_position": creeper_pos,
        }
        event = reflex.tick(world_state)

        # A freshly-healed bot on a cleared, mob-free platform, with no
        # other trigger conditions true, can only reach "hostile_nearby"
        # because of the creeper we just summoned and confirmed above -- if
        # detection or dispatch were broken, event would be None, and this
        # assertion would genuinely fail rather than pass by construction.
        assert event is not None
        assert event.trigger == "hostile_nearby"
        assert event.action_taken == "retreat_or_wall"

        # tick() already issued a real move_to to the real leaf and it
        # returned (not timed out) -- confirm the bot actually ended up
        # farther from the creeper than it started, i.e. the reflex did not
        # just report a trigger but genuinely fled it.
        after_state = client.call("get_world_state", {})
        after_pos = after_state["position"]

        def _dist(a: dict, b: dict) -> float:
            return ((a["x"] - b["x"]) ** 2 + (a["z"] - b["z"]) ** 2) ** 0.5

        assert _dist(after_pos, creeper_pos) > _dist(pos, creeper_pos)
    finally:
        client.stop()
        # Leave the world clean and normal for whatever runs against it next.
        try:
            _rcon_command("kill @e[type=minecraft:creeper]")
            _rcon_command("gamerule doMobSpawning true")
        except Exception:
            pass
