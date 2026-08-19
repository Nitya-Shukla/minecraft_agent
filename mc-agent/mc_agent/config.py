import os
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
# After a mitigation, the same trigger is COUNTED (logged for get_status)
# at most once per this window, so one continuous danger (e.g. still
# underwater while surfacing) reads as one event, not one per tick. The
# mitigation itself still runs on every tick the condition holds.
REFLEX_RETRIGGER_COOLDOWN = 5.0
# get_world_state timeout for reflex ticks: short, because a stale answer is
# useless to a safety layer — skip the tick and read fresh next time.
REFLEX_STATE_TIMEOUT = 2.0

# Per-call leaf timeouts for the MCP actuator/perception tools. Actions
# (move_to/mine can genuinely take a while on real terrain) get a long
# budget; a world-state read is near-instant.
LEAF_ACTION_TIMEOUT = 60.0
WORLD_STATE_TIMEOUT = 5.0

# ---------------------------------------------------------------------------
# Leaf daemon lifecycle (spec section 6: auto-reconnect WITH backoff).
# ---------------------------------------------------------------------------
# The leaf is a long-lived daemon on a Unix socket that SEVERAL clients share
# (this MCP server acting, the Hermes chat plugin talking): one bot, one
# Minecraft player, doing both. Whichever client finds nothing listening
# spawns the daemon (detached; it outlives its spawner). MC_LEAF_SOCKET is
# the same env var the daemon itself honors.
LEAF_SOCKET_PATH = Path(
    os.environ.get("MC_LEAF_SOCKET", str(Path.home() / ".mc-agent" / "leaf.sock"))
).expanduser()
# Bound on one connect attempt (including spawning the daemon and waiting for
# its socket to accept). Generous enough for a cold Node start; failures are
# then throttled by the backoff below, so this is not a retry loop's period.
LEAF_CONNECT_TIMEOUT = 10.0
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

# Hard cap on a single OmniRoute HTTP request (used only for signature
# normalization in the failure index). Without it, a hung gateway stalls a
# tool call for the SDK's default (minutes) x 2 attempts. Generous enough
# for a slow free-tier completion.
OMNIROUTE_TIMEOUT = 60.0
