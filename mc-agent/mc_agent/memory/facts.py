import json
import math
import time
import sqlite3


def upsert_fact(conn: sqlite3.Connection, kind: str, key: str, value: dict, confidence: float = 1.0) -> None:
    existing = conn.execute("SELECT id FROM facts WHERE kind=? AND key=?", (kind, key)).fetchone()
    now = time.time()
    if existing:
        conn.execute(
            "UPDATE facts SET value_json=?, confidence=?, last_confirmed_at=? WHERE id=?",
            (json.dumps(value), confidence, now, existing["id"]),
        )
    else:
        conn.execute(
            "INSERT INTO facts (kind, key, value_json, confidence, last_confirmed_at) VALUES (?, ?, ?, ?, ?)",
            (kind, key, json.dumps(value), confidence, now),
        )
    conn.commit()


def get_facts(conn: sqlite3.Connection, kind: str | None = None, key: str | None = None) -> list[dict]:
    query = "SELECT * FROM facts WHERE 1=1"
    params: list = []
    if kind is not None:
        query += " AND kind=?"
        params.append(kind)
    if key is not None:
        query += " AND key=?"
        params.append(key)
    rows = conn.execute(query, params).fetchall()
    return [dict(r) for r in rows]


def decay_confidence(conn: sqlite3.Connection, half_life_days: float = 7.0) -> None:
    now = time.time()
    rows = conn.execute("SELECT id, confidence, last_confirmed_at FROM facts").fetchall()
    for row in rows:
        age_days = (now - row["last_confirmed_at"]) / 86400
        decayed = row["confidence"] * math.pow(0.5, age_days / half_life_days)
        conn.execute("UPDATE facts SET confidence=? WHERE id=?", (decayed, row["id"]))
    conn.commit()
