import time
import sqlite3


def create_episode(conn: sqlite3.Connection, goal: str, plan_json: str) -> int:
    cur = conn.execute(
        "INSERT INTO episodes (goal, plan_json, started_at) VALUES (?, ?, ?)",
        (goal, plan_json, time.time()),
    )
    conn.commit()
    return cur.lastrowid


def finish_episode(
    conn: sqlite3.Connection,
    episode_id: int,
    outcome: str,
    death_cause: str | None,
    final_state_json: str,
) -> None:
    conn.execute(
        "UPDATE episodes SET outcome=?, ended_at=?, death_cause=?, final_state_json=? WHERE id=?",
        (outcome, time.time(), death_cause, final_state_json, episode_id),
    )
    conn.commit()


def get_episode(conn: sqlite3.Connection, episode_id: int) -> dict | None:
    row = conn.execute("SELECT * FROM episodes WHERE id=?", (episode_id,)).fetchone()
    return dict(row) if row else None
