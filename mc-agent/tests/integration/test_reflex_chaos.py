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
   or block-placement. It does NOT hang or time out, though: mineflayer-
   pathfinder's goto() RESOLVES (does not reject) when no path exists --
   astar.js's best-node tracking never improves past the start node, and
   goto.js's noPathListener checks path.length === 0 before checking
   status === 'noPath', short-circuiting to a clean resolution -- so it
   returned in ~0.1s with `{arrived: True, position: <unchanged>}`: a
   silent lie, not a timeout. `mc-leaf/primitives.mjs`'s move_to has since
   been fixed to check the bot's actual post-goto distance to the target
   and honestly report `arrived: false` in this case -- proven directly
   below (the `vertical_target`/`vertical_result` block near the end of
   test_creeper_within_4_blocks_triggers_hostile_nearby) and in mc-leaf's
   own primitives.integration.test.mjs. This test still supplies
   `threat_position` explicitly, since this test already knows exactly
   where it placed the creeper (and it is NoAI, so it does not move), which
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

# The bot's persisted login position becomes wherever it last stood
# (server/paper/run.log confirms this: each `logged in with entity id ...`
# line matches the previous session's final position). Left at the
# PLATFORM_* coordinates -- y=150, in open sky -- the NEXT task's bot would
# spawn there, far from any tree, risking a pathfind that exceeds
# LeafClient's call timeout or a lethal fall. This test's teardown always
# builds a small guaranteed-solid patch of ground here and teleports the
# bot onto it before finishing, rather than trusting unexamined natural
# terrain at some coordinate we didn't verify. Chosen near this world's
# original spawn area (run.log's very first `logged in` line, before this
# test's platform ever existed, was `[world]-223.5, 74.0, 167.5`).
SAFE_X, SAFE_Y, SAFE_Z = -223, 74, 167


def _rcon_command(cmd: str) -> str:
    from mcrcon import MCRcon

    with MCRcon(RCON_HOST, RCON_PASSWORD, port=RCON_PORT) as mcr:
        return mcr.command(cmd)


def _return_bot_to_safe_ground(client: LeafClient) -> dict:
    """Teleport the bot off the test's high-altitude platform onto a
    small patch of ground we build and verify ourselves (rather than
    trusting unexamined natural terrain), then confirm via a real
    get_world_state call that it landed there safely (no fall damage).

    Returns the confirmed final position.
    """
    # Build a solid 3x3 stone pad with headroom, regardless of whatever is
    # naturally at this coordinate -- guarantees solid ground under the
    # bot's feet by construction, not by inspection.
    _rcon_command(
        f"fill {SAFE_X - 1} {SAFE_Y - 1} {SAFE_Z - 1} "
        f"{SAFE_X + 1} {SAFE_Y - 1} {SAFE_Z + 1} minecraft:stone"
    )
    _rcon_command(
        f"fill {SAFE_X - 1} {SAFE_Y} {SAFE_Z - 1} "
        f"{SAFE_X + 1} {SAFE_Y + 2} {SAFE_Z + 1} minecraft:air"
    )
    _rcon_command(f"tp {BOT_USERNAME} {SAFE_X} {SAFE_Y} {SAFE_Z}")
    time.sleep(2)  # let the teleport land and the bot settle

    state = client.call("get_world_state", {})
    pos = state["position"]
    assert state["health"] >= 19, (
        f"bot took damage landing on the safe teardown platform: "
        f"health={state['health']}, position={pos}"
    )
    dx = pos["x"] - SAFE_X
    dz = pos["z"] - SAFE_Z
    assert (dx**2 + dz**2) ** 0.5 < 3, (
        f"bot did not land near the intended safe teardown position: {pos}"
    )
    return pos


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

        # Prove the vertical-fallback fix directly (see reason 2 in the
        # module docstring). Reflex._flee_target's fallback -- used
        # whenever no threat_position is known -- asks move_to for exactly
        # {x, y+3, z}. Before mc-leaf/primitives.mjs's move_to was fixed,
        # this call silently resolved as {arrived: True, position:
        # <unchanged>} because mineflayer-pathfinder's goto() resolves
        # (rather than rejecting) on an empty/no-op path. From this same
        # open-sky platform (nothing to climb, no ladder/water column, and
        # this freshly-spawned bot holds no blocks to scaffold with), that
        # target is still genuinely unreachable -- but move_to must now
        # honestly report arrived:false instead of lying.
        current_pos = after_state["position"]
        vertical_target = {
            "x": current_pos["x"],
            "y": current_pos["y"] + 3,
            "z": current_pos["z"],
        }
        vertical_result = client.call("move_to", vertical_target)
        assert vertical_result["arrived"] is False, (
            "expected the vertical fallback target to be unreachable and "
            f"honestly reported as such, got {vertical_result}"
        )
    finally:
        # Return the bot to safe ground BEFORE stopping the client -- this
        # needs get_world_state (via the still-running leaf) to confirm the
        # landing. Left un-fixed, the next task's bot would spawn at this
        # test's permanent y=150 platform (see SAFE_X/SAFE_Y/SAFE_Z above).
        final_position = None
        try:
            final_position = _return_bot_to_safe_ground(client)
        except Exception as exc:  # pragma: no cover - best effort teardown
            print(f"WARNING: failed to return bot to safe ground: {exc!r}")
        finally:
            client.stop()

        # Leave the world clean and normal for whatever runs against it next.
        try:
            _rcon_command("kill @e[type=minecraft:creeper]")
            _rcon_command("gamerule doMobSpawning true")
        except Exception:
            pass

        if final_position is not None:
            print(f"bot's final position after teardown: {final_position}")


@pytest.mark.integration
def test_reflex_runner_preempts_a_real_in_flight_move_to():
    """The full preemption path against live infrastructure, no fakes and no
    LLM: a real multi-second pathfinder move_to is in flight when a real
    creeper appears within the 4-block trigger radius; a single ReflexRunner
    tick must (1) detect it from the leaf's real nearby_hostiles payload via
    enrich_world_state, (2) call the real abort primitive so the in-flight
    move_to resolves promptly with aborted:true instead of running to
    completion or timing out, (3) execute a real flee mitigation that
    measurably increases distance from the creeper.

    ReflexRunner is constructed without a Director on purpose: the handoff
    note (observe_reflex -> next planning prompt) is covered by unit tests
    and needs no live server; what ONLY a live server can prove is the
    transport-level preemption of a genuinely in-flight pathfinder call.
    """
    import threading

    from mc_agent.reflex import ReflexRunner

    client = LeafClient(LEAF_DIR)
    client.start()
    try:
        time.sleep(8)  # let the real mineflayer bot connect and spawn

        _prepare_arena()
        heal_resp = _rcon_command(
            f"effect give {BOT_USERNAME} minecraft:instant_health 1 10 true"
        )
        assert "No entity was found" not in heal_resp, heal_resp
        time.sleep(1)

        state = client.call("get_world_state", {})
        start_pos = state["position"]

        # A real, slow pathfind across the platform (the arena is 13x13, so
        # aim near its far edge): long enough that the creeper summon and the
        # reflex tick land while it is genuinely in flight.
        far_target = {"x": start_pos["x"] + 5, "y": start_pos["y"], "z": start_pos["z"] + 5}
        move_result: dict = {}

        def _move():
            move_result.update(client.call("move_to", far_target, timeout=30.0))

        mover = threading.Thread(target=_move)
        mover.start()
        time.sleep(0.3)  # let goto() actually engage the pathfinder

        creeper_pos = {"x": start_pos["x"] + 2, "y": start_pos["y"], "z": start_pos["z"]}
        response = _rcon_command(
            f"summon creeper {creeper_pos['x']} {creeper_pos['y']} {creeper_pos['z']} {{NoAI:1b}}"
        )
        assert "Summoned new Creeper" in response, response
        time.sleep(0.5)  # let the entity reach the bot's world model

        runner = ReflexRunner(client, director=None)
        event = runner.tick_once()

        # The real hostile tripped the real trigger through the real adapter.
        assert event is not None, "reflex tick saw no danger despite a creeper at 2 blocks"
        assert event.trigger == "hostile_nearby"

        # The Director-side call resolved promptly and honestly: aborted, not
        # arrived, not a LeafTimeoutError.
        mover.join(timeout=10.0)
        assert not mover.is_alive(), "in-flight move_to did not resolve after abort"
        assert move_result.get("aborted") is True, move_result
        assert move_result.get("arrived") is False, move_result

        # The mitigation genuinely fled: farther from the creeper than the
        # bot was when the threat appeared.
        after = client.call("get_world_state", {})["position"]

        def _dist(a: dict, b: dict) -> float:
            return ((a["x"] - b["x"]) ** 2 + (a["z"] - b["z"]) ** 2) ** 0.5

        assert _dist(after, creeper_pos) > _dist(start_pos, creeper_pos)
    finally:
        final_position = None
        try:
            final_position = _return_bot_to_safe_ground(client)
        except Exception as exc:  # pragma: no cover - best effort teardown
            print(f"WARNING: failed to return bot to safe ground: {exc!r}")
        finally:
            client.stop()
        try:
            _rcon_command("kill @e[type=minecraft:creeper]")
            _rcon_command("gamerule doMobSpawning true")
        except Exception:
            pass
        if final_position is not None:
            print(f"bot's final position after teardown: {final_position}")
