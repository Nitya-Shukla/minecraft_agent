import re
import sqlite3
from pathlib import Path

from mc_agent.config import MEMORY_DB_PATH

_SCHEMA_PATH = Path(__file__).parent / "schema.sql"

# Schema history, tracked via PRAGMA user_version:
#   v1 — baseline: episodes, facts, skills, failures (schema.sql, frozen).
#   v2 — signature_cache (persistent input -> slug cache for memory/signature.py).
#
# To change the schema in the future: bump SCHEMA_VERSION and add a
# {version: sql} entry to _MIGRATIONS. Each entry runs exactly once per
# database, in order, against DBs below that version. schema.sql stays the
# frozen v1 baseline — all later changes (additions included) go here so a
# database's shape is fully determined by its user_version.
SCHEMA_VERSION = 2

_MIGRATIONS: dict[int, str] = {
    2: """
    CREATE TABLE IF NOT EXISTS signature_cache (
        input TEXT PRIMARY KEY,
        slug TEXT NOT NULL,
        created_at REAL
    );
    """,
}


def get_connection(db_path: Path | None = None) -> sqlite3.Connection:
    path = db_path or MEMORY_DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.row_factory = sqlite3.Row
    return conn


def run_migrations(conn: sqlite3.Connection) -> None:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version > SCHEMA_VERSION:
        raise RuntimeError(
            f"memory database is at schema version {version}, but this code "
            f"only knows up to {SCHEMA_VERSION} — refusing to touch it"
        )

    if version < 1:
        # user_version 0 is either a brand-new database or one created before
        # versioning existed (which already has the v1 tables). schema.sql is
        # pure CREATE ... IF NOT EXISTS, so one idempotent run adopts both
        # cases as the v1 baseline without touching existing data.
        conn.executescript(_SCHEMA_PATH.read_text())
        version = 1

    for step in range(version + 1, SCHEMA_VERSION + 1):
        conn.executescript(_MIGRATIONS[step])

    conn.execute(f"PRAGMA user_version = {int(SCHEMA_VERSION)}")
    conn.commit()


# ---------------------------------------------------------------------------
# Keyword search over episodes + facts (backs the MCP query_memory tool).
#
# Implementation choice: tokenized LIKE with OR-across-keywords, ranked by how
# many keywords hit. FTS5 is available in this build, but an external-content
# FTS index would need sync triggers plus a backfill migration for existing
# databases — heavy machinery for a single agent's memory, which stays small
# enough that a linear LIKE scan is instant. Tokenization also makes the
# query trivially injection-safe: only [a-z0-9_] survives, and the lone LIKE
# metacharacter that can survive (_) is escaped.
# ---------------------------------------------------------------------------

_MIN_TOKEN_LEN = 3  # drops "a", "i", "to" — pure noise as substrings


def _tokens(query: str) -> list[str]:
    """Lowercased keyword tokens, deduplicated, order-preserving. Anything
    that isn't [a-z0-9_] (quotes, %, FTS operators, punctuation) is a
    separator, so hostile input degrades to plain keywords."""
    seen: dict[str, None] = {}
    for token in re.findall(r"[a-z0-9_]+", query.lower()):
        if len(token) >= _MIN_TOKEN_LEN:
            seen.setdefault(token, None)
    return list(seen)


def _like_pattern(token: str) -> str:
    escaped = token.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _score_expr(columns: list[str], n_tokens: int) -> str:
    """SUM over tokens of (any column matches token) — each parenthesized OR
    group is a 0/1 boolean in SQLite, so the sum is the match count."""
    one_token = "(" + " OR ".join(
        f"COALESCE({col}, '') LIKE ? ESCAPE '\\'" for col in columns
    ) + ")"
    return " + ".join([one_token] * n_tokens)


def _search_table(conn, table: str, columns: list[str], order_by: str,
                  tokens: list[str], limit: int) -> list[dict]:
    params = [_like_pattern(t) for t in tokens for _ in columns]
    sql = (
        f"SELECT * FROM (SELECT *, ({_score_expr(columns, len(tokens))}) AS match_score "
        f"FROM {table}) WHERE match_score > 0 "
        f"ORDER BY match_score DESC, {order_by} LIMIT ?"
    )
    rows = conn.execute(sql, [*params, limit]).fetchall()
    return [dict(r) for r in rows]


def search(conn: sqlite3.Connection, query: str, limit: int = 10) -> dict[str, list[dict]]:
    """Keyword search over episodes and facts for the MCP query_memory tool.

    Splits `query` into keywords; a row matches when any keyword appears in
    any searched column (episodes: goal, death_cause; facts: kind, key,
    value_json), ranked by how many keywords hit, then by recency (episodes)
    or confidence/freshness (facts). Returns full rows as dicts plus a
    `match_score` key; `limit` applies to each list independently. A query
    with no usable keywords matches nothing.
    """
    tokens = _tokens(query)
    if not tokens:
        return {"episodes": [], "facts": []}
    return {
        "episodes": _search_table(
            conn, "episodes", ["goal", "death_cause"],
            "started_at DESC", tokens, limit,
        ),
        "facts": _search_table(
            conn, "facts", ["kind", "key", "value_json"],
            "confidence DESC, last_confirmed_at DESC", tokens, limit,
        ),
    }
