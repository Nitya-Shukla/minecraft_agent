# mc-agent/mc_agent/memory/failures.py
import json
import threading
import time
import sqlite3

HARD_BLOCK_THRESHOLD = 3

# record_failure is a SELECT-then-INSERT/UPDATE and MCP tool calls now run in
# worker threads that genuinely overlap: two concurrent record_failure calls
# for the same (goal, approach) pair could both miss the SELECT and insert
# duplicate rows, splitting times_seen across rows and silently deferring the
# hard block. SQLite serialized mode makes each *statement* thread-safe but
# not this multi-statement read-modify-write; the schema has no unique index
# on the pair (and a live DB may hold rows we must not migrate under), so the
# atomicity is provided here instead.
_record_lock = threading.Lock()


def record_failure(conn: sqlite3.Connection, goal_signature: str, approach_signature: str,
                    cause: str, evidence: dict) -> None:
    with _record_lock:
        _record_failure_locked(conn, goal_signature, approach_signature, cause, evidence)


def _record_failure_locked(conn: sqlite3.Connection, goal_signature: str,
                           approach_signature: str, cause: str, evidence: dict) -> None:
    row = conn.execute(
        "SELECT id FROM failures WHERE goal_signature=? AND approach_signature=?",
        (goal_signature, approach_signature),
    ).fetchone()
    now = time.time()
    if row:
        # Compute the increment in SQL itself so the read-modify-write is atomic
        # at the database level, rather than racing on a Python-side increment.
        conn.execute(
            "UPDATE failures SET times_seen = times_seen + 1, cause=?, evidence_json=?, occurred_at=? WHERE id=?",
            (cause, json.dumps(evidence), now, row["id"]),
        )
    else:
        conn.execute(
            "INSERT INTO failures (goal_signature, approach_signature, cause, evidence_json, occurred_at, times_seen) "
            "VALUES (?, ?, ?, ?, ?, 1)",
            (goal_signature, approach_signature, cause, json.dumps(evidence), now),
        )
    conn.commit()


def lookup_blockers(conn: sqlite3.Connection, goal_signature: str) -> list[dict]:
    rows = conn.execute("SELECT * FROM failures WHERE goal_signature=?", (goal_signature,)).fetchall()
    return [dict(r) for r in rows]


def is_hard_blocked(conn: sqlite3.Connection, goal_signature: str, approach_signature: str) -> bool:
    row = conn.execute(
        "SELECT times_seen FROM failures WHERE goal_signature=? AND approach_signature=?",
        (goal_signature, approach_signature),
    ).fetchone()
    return bool(row and row["times_seen"] >= HARD_BLOCK_THRESHOLD)


def explain_failure(conn: sqlite3.Connection, goal_signature: str,
                    approach_signature: str | None = None) -> dict:
    rows = lookup_blockers(conn, goal_signature)
    if approach_signature is not None:
        rows = [r for r in rows if r["approach_signature"] == approach_signature]
    total_seen = sum(r["times_seen"] for r in rows)
    return {
        "times_seen": total_seen,
        "hard_blocked": any(r["times_seen"] >= HARD_BLOCK_THRESHOLD for r in rows),
        "causes": [r["cause"] for r in rows],
    }


# ---------------------------------------------------------------------------
# Approach-keyed lookup: backs the structural hard block on the actuator MCP
# tools. An actuator call carries an approach label but no goal (the goal
# lives in Hermes now), so the block resolves from the approach alone:
# hard-blocked under ANY goal means refused.
# ---------------------------------------------------------------------------

def lookup_approach_blockers(conn: sqlite3.Connection, approach_signature: str) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM failures WHERE approach_signature=?", (approach_signature,)
    ).fetchall()
    return [dict(r) for r in rows]


def is_approach_hard_blocked(conn: sqlite3.Connection, approach_signature: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM failures WHERE approach_signature=? AND times_seen >= ? LIMIT 1",
        (approach_signature, HARD_BLOCK_THRESHOLD),
    ).fetchone()
    return row is not None
