-- Frozen v1 baseline schema. Do NOT add or change tables here: schema
-- changes go in _MIGRATIONS in db.py with a SCHEMA_VERSION bump, so a
-- database's shape is fully determined by its PRAGMA user_version.

CREATE TABLE IF NOT EXISTS episodes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    goal TEXT NOT NULL,
    plan_json TEXT NOT NULL,
    outcome TEXT CHECK(outcome IN ('success','failure','partial','aborted')),
    started_at REAL NOT NULL,
    ended_at REAL,
    death_cause TEXT,
    final_state_json TEXT
);

CREATE TABLE IF NOT EXISTS facts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL CHECK(kind IN ('resource_location','structure','danger_zone','recipe_note')),
    key TEXT NOT NULL,
    value_json TEXT NOT NULL,
    confidence REAL NOT NULL DEFAULT 1.0,
    last_confirmed_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS skills (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    preconditions_json TEXT NOT NULL,
    code TEXT NOT NULL,
    verified_count INTEGER NOT NULL DEFAULT 0,
    last_used_at REAL,
    avg_ticks REAL
);

CREATE TABLE IF NOT EXISTS failures (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    goal_signature TEXT NOT NULL,
    approach_signature TEXT NOT NULL,
    cause TEXT NOT NULL,
    evidence_json TEXT,
    occurred_at REAL NOT NULL,
    times_seen INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_failures_goal ON failures(goal_signature);
