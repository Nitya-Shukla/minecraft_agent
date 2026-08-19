from pathlib import Path

MEMORY_DB_PATH = Path.home() / ".mc-agent" / "memory.db"
OMNIROUTE_BASE_URL = "http://localhost:20128/v1"
LEAF_DIR = Path(__file__).resolve().parent.parent.parent / "mc-leaf"
FAST_MODEL = "auto"

# ---------------------------------------------------------------------------
# Reflex loop (spec section 4 says "~20 tps"; this is the config knob it
# also says the rate should be).
#
# Why the default is 10 Hz, not 20: each reflex tick is one get_world_state
# round-trip over the leaf's subprocess stdio JSON-RPC. The transport itself
# was measured at ~21,000 round-trips/s (0.05 ms/call, LeafClient against an
# echo subprocess returning a ~1KB world-state-shaped payload), so stdio is
# nowhere near the limit — but the measurement that CANNOT be made without a
# live server is mineflayer's per-call cost (two full entity scans, an
# 8-block ground probe) and Node event-loop contention while a pathfinder
# goto() is simultaneously in flight. 10 Hz (100 ms detection latency) is
# comfortably inside every trigger's physical timescale — creeper fuse 1.5 s,
# drowning damage 1/s, a 4-block fall ~0.55 s — while halving the load and
# leaving headroom for the unmeasured mineflayer-side cost. Raise it after
# measuring against a live server if 100 ms ever proves too slow.
# ---------------------------------------------------------------------------
REFLEX_TICK_HZ = 10
# After a mitigation, the same trigger is suppressed for this long so one
# continuous danger (e.g. still underwater while surfacing) counts as one
# firing, not one per tick — otherwise the spec's "3 firings of the same
# trigger within one episode -> abort" would trip in 300 ms on any danger.
REFLEX_RETRIGGER_COOLDOWN = 5.0
# get_world_state timeout for reflex ticks: short, because a stale answer is
# useless to a safety layer — skip the tick and read fresh next time.
REFLEX_STATE_TIMEOUT = 2.0

# ---------------------------------------------------------------------------
# Director plan/act/observe loop: termination guards so the loop can never
# spin forever burning LLM calls (each iteration is >=1 OmniRoute call).
# ---------------------------------------------------------------------------
# Absolute ceiling on planning iterations per goal. 50 primitive steps is a
# generous budget for any single v1 goal ("get wood" needs ~5).
DIRECTOR_MAX_ITERATIONS = 50
# Consecutive failed steps (unparseable LLM output after its retry, leaf
# errors/timeouts, OmniRoute failures) before the goal is marked blocked.
DIRECTOR_MAX_CONSECUTIVE_FAILURES = 3
# Consecutive times the model may choose a hard-blocked approach (each one is
# refused and re-prompted with the block named) before the goal is marked
# blocked outright.
DIRECTOR_MAX_BLOCKED_ATTEMPTS = 2
# Identical action+params proposed this many times in a row = no progress
# (e.g. the model re-issuing a move_to it already completed); goal is marked
# blocked rather than burning the remaining iteration budget.
DIRECTOR_MAX_REPEATED_ACTIONS = 4

# Per-call leaf timeouts. Actions (move_to/mine can genuinely take a while on
# real terrain) get a long budget; a world-state read is near-instant.
LEAF_ACTION_TIMEOUT = 60.0
WORLD_STATE_TIMEOUT = 5.0

# ---------------------------------------------------------------------------
# Leaf process lifecycle (spec section 6: auto-reconnect WITH backoff).
# ---------------------------------------------------------------------------
# Respawn backoff when the Node leaf keeps dying (Minecraft server down): the
# first consecutive failure is retried immediately, then the cooldown doubles
# from LEAF_BACKOFF_BASE up to LEAF_BACKOFF_MAX. Inside the window, calls fail
# fast with "leaf down, retrying in Ns" instead of spawning another doomed
# Node process 10x/second from the unstoppable reflex loop.
LEAF_BACKOFF_BASE = 1.0
LEAF_BACKOFF_MAX = 30.0
# When a call times out but the process is still alive, LeafClient probes it
# with an `abort` request. Any reply within this window proves the Node event
# loop is alive (the call was merely late) and the process is left running;
# silence means genuinely stuck, and the process is torn down.
LEAF_ABORT_PROBE_TIMEOUT = 3.0

# ---------------------------------------------------------------------------
# Startup / infra handling (spec section 6: infra issues are not game
# failures).
# ---------------------------------------------------------------------------
# How long a fresh goal waits for the bot to actually be spawned in-world
# (first successful get_world_state) before giving up. Node start + login +
# chunk load is typically 5-15s; without this grace, a set_goal issued right
# after startup burned the whole failure budget on `bot_not_spawned` in
# ~0.5s and wrote a junk failure row for a goal that never ran.
DIRECTOR_SPAWN_GRACE = 30.0
DIRECTOR_SPAWN_POLL = 0.5

# Hard cap on a single OmniRoute HTTP request. Without it, a hung gateway
# stalls a planning turn for the SDK's default (minutes) x 2 attempts x the
# failure budget. Generous enough for a slow free-tier completion.
OMNIROUTE_TIMEOUT = 60.0
