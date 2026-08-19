import re
import sqlite3
import time
import weakref

_SLUG_PROMPT = (
    "Reduce the following to a short lowercase_snake_case slug identifying its "
    "core intent, no more than 5 words, no punctuation besides underscores. "
    "Respond with only the slug.\n\n{text}"
)


class SlugNormalizationError(RuntimeError):
    """The LLM produced nothing a signature can be built from (None/empty
    content, or pure prose with no slug-shaped token in it).

    This is raised instead of silently falling back to a locally-derived slug:
    a local fallback would produce signatures on a *different* canonicalization
    scheme than the LLM-derived ones, so semantically identical goals could
    stop matching in the failure index without anyone noticing — the exact
    silent breakage the signature exists to prevent. Raising is also
    consistent with how gateway failure is already handled: OmniRouteCallFailed
    propagates out of normalize_* today, and the MCP layer converts any
    exception into a readable is_error result for Hermes to relay.
    """


# Per-client in-run memoization: one OmniRoute client instance exists per run
# in production, so keying by client makes "one input -> one signature within
# a run" hold even though FAST_MODEL='auto' may route the same text to
# different providers on different calls. Keying by client (weakly, so we
# never pin one alive) rather than module-globally also keeps independent
# clients — e.g. separate test fakes — from contaminating each other.
_client_caches: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()

_TRAILING_PUNCT = ".,!?;:"
# The slug prompt demands "no more than 5 words"; any candidate canonicalizing
# to more than this is prose that happened to dodge the punctuation filter.
_MAX_SLUG_WORDS = 5
# A line/token is "slug-shaped" when it contains nothing but word characters,
# whitespace, and hyphens — i.e. it reads as an answer, not as prose
# (prose carries commas/colons/apostrophes mid-line).
_SLUG_LINE_RE = re.compile(r"^[A-Za-z0-9_\s\-]+$")
_SLUG_TOKEN_RE = re.compile(r"^[A-Za-z0-9_\-]+$")


def _slugify(text: str) -> str:
    """Collapse an already slug-shaped fragment into canonical lowercase_snake_case."""
    slug = re.sub(r"[\s\-]+", "_", text.lower())
    slug = re.sub(r"[^a-z0-9_]", "", slug)
    return re.sub(r"_+", "_", slug).strip("_")


def _extract_slug(raw: str) -> str:
    """Pull the slug out of a possibly-noisy LLM response.

    Cheap fast-tier models routinely disobey "respond with only the slug" in
    BOTH directions: preambles ("Sure, the slug is:") and postambles ("Hope
    that helps!"). The old rules traded one for the other. Extraction now
    works on *candidates* with two hard filters plus a preference order:

    1. Drop markdown fence lines (```), strip surrounding backticks and
       trailing sentence punctuation from each line.
    2. A line is a CANDIDATE only if it is slug-shaped (only word chars /
       spaces / hyphens -- prose disqualifies itself via commas, colons,
       apostrophes) AND canonicalizes to no more than _MAX_SLUG_WORDS words
       (the prompt demands <= 5; a longer line is prose, not an answer).
    3. Among candidates, prefer (in order):
         a. the LAST one containing an underscore or hyphen -- the prompt
            demands snake_case, so a real answer self-identifies, while a
            postamble like "Hope that helps" never does;
         b. the LAST single-word candidate (a one-word slug has no
            underscore to self-identify with);
         c. the LAST candidate of any kind (e.g. a model answering
            "get wood" with spaces).
    4. If no whole line qualifies, look for a "label: answer" shape: take
       whatever follows the LAST colon (e.g. "The slug is: get_wood.") if
       it is slug-shaped and within the word cap.
    5. Failing that, take the last whitespace token that contains an
       underscore. Deliberately NOT any bare word: prose almost always ends
       in a clean word, and promoting one to a signature would be exactly
       the silent instability this function exists to prevent.
    6. Otherwise return "" -- the caller raises SlugNormalizationError.
    """
    candidates: list[tuple[str, str]] = []  # (cleaned line, canonical slug)
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("```"):
            continue
        cleaned = stripped.strip("`").strip().rstrip(_TRAILING_PUNCT).strip()
        if not cleaned or not _SLUG_LINE_RE.match(cleaned):
            continue
        slug = _slugify(cleaned)
        if slug and len(slug.split("_")) <= _MAX_SLUG_WORDS:
            candidates.append((cleaned, slug))

    for cleaned, slug in reversed(candidates):
        if "_" in cleaned or "-" in cleaned:
            return slug
    for cleaned, slug in reversed(candidates):
        if len(slug.split("_")) == 1:
            return slug
    if candidates:
        return candidates[-1][1]

    flat = raw.replace("```", " ").replace("`", " ")
    if ":" in flat:
        after_colon = flat.rsplit(":", 1)[1].strip().rstrip(_TRAILING_PUNCT).strip()
        if after_colon and _SLUG_LINE_RE.match(after_colon):
            slug = _slugify(after_colon)
            if slug and len(slug.split("_")) <= _MAX_SLUG_WORDS:
                return slug

    for token in reversed(flat.split()):
        token = token.rstrip(_TRAILING_PUNCT)
        if token and "_" in token and _SLUG_TOKEN_RE.match(token):
            slug = _slugify(token)
            if slug and len(slug.split("_")) <= _MAX_SLUG_WORDS:
                return slug

    return ""


def _cache_key(text: str) -> str:
    """Canonicalize the *raw input* for cache lookup — before any LLM call —
    so trivially-different spellings of the same text share one entry."""
    return re.sub(r"\s+", " ", text).strip().lower()


def _cache_for(client) -> dict | None:
    try:
        return _client_caches.setdefault(client, {})
    except TypeError:
        # Client can't be weak-referenced or hashed (exotic mocks/proxies);
        # skip in-run memoization rather than fail.
        return None


def _normalize(client, text: str, conn: sqlite3.Connection | None) -> str:
    key = _cache_key(text)
    if not key:
        raise SlugNormalizationError("cannot build a signature from empty text")

    cache = _cache_for(client)
    if cache is not None and key in cache:
        return cache[key]

    # Persistent cache (signature_cache table, created by run_migrations):
    # makes one input map to one signature across runs, not just within one.
    if conn is not None:
        row = conn.execute(
            "SELECT slug FROM signature_cache WHERE input=?", (key,)
        ).fetchone()
        if row is not None:
            slug = row[0]
            if cache is not None:
                cache[key] = slug
            return slug

    raw = client.chat([{"role": "user", "content": _SLUG_PROMPT.format(text=text)}])
    if not isinstance(raw, str) or not raw.strip():
        raise SlugNormalizationError(
            f"LLM returned no usable content for slug normalization: {raw!r}"
        )
    slug = _extract_slug(raw)
    if not slug:
        raise SlugNormalizationError(
            f"could not extract a slug from LLM response: {raw!r}"
        )

    if cache is not None:
        cache[key] = slug
    if conn is not None:
        conn.execute(
            "INSERT OR REPLACE INTO signature_cache (input, slug, created_at) VALUES (?, ?, ?)",
            (key, slug, time.time()),
        )
        conn.commit()
    return slug


def normalize_goal(client, goal: str, conn: sqlite3.Connection | None = None) -> str:
    return _normalize(client, goal, conn)


def normalize_approach(client, approach: str, conn: sqlite3.Connection | None = None) -> str:
    return _normalize(client, approach, conn)
