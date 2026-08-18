import json
import time
import sqlite3


def promote_skill(conn: sqlite3.Connection, name: str, preconditions: dict, code: str) -> None:
    existing = conn.execute("SELECT id, verified_count FROM skills WHERE name=?", (name,)).fetchone()
    now = time.time()
    if existing:
        conn.execute(
            "UPDATE skills SET preconditions_json=?, code=?, verified_count=?, last_used_at=? WHERE id=?",
            (json.dumps(preconditions), code, existing["verified_count"] + 1, now, existing["id"]),
        )
    else:
        conn.execute(
            "INSERT INTO skills (name, preconditions_json, code, verified_count, last_used_at) "
            "VALUES (?, ?, ?, 1, ?)",
            (name, json.dumps(preconditions), code, now),
        )
    conn.commit()


def get_skill(conn: sqlite3.Connection, name: str) -> dict | None:
    row = conn.execute("SELECT * FROM skills WHERE name=?", (name,)).fetchone()
    return dict(row) if row else None


def list_skills(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute("SELECT * FROM skills").fetchall()
    return [dict(r) for r in rows]
