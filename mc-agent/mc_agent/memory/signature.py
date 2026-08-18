# mc-agent/mc_agent/memory/signature.py
import re

_SLUG_PROMPT = (
    "Reduce the following to a short lowercase_snake_case slug identifying its "
    "core intent, no more than 5 words, no punctuation besides underscores. "
    "Respond with only the slug.\n\n{text}"
)


def _clean_slug(raw: str) -> str:
    """Defensively normalize an LLM's slug response into clean lowercase_snake_case.

    The hard-block mechanism depends on exact-string matching between signatures,
    so we can't trust the LLM to always return exactly what the prompt asked for
    (trailing punctuation, mixed case, a stray preamble line, etc). This collapses
    any such noise down to a canonical slug.
    """
    stripped = raw.strip()
    if not stripped:
        return ""
    first_line = stripped.splitlines()[0]
    lowered = first_line.lower()
    slug = re.sub(r"[\s\-]+", "_", lowered)
    slug = re.sub(r"[^a-z0-9_]", "", slug)
    slug = re.sub(r"_+", "_", slug).strip("_")
    return slug


def normalize_goal(client, goal: str) -> str:
    raw = client.chat([{"role": "user", "content": _SLUG_PROMPT.format(text=goal)}])
    return _clean_slug(raw)


def normalize_approach(client, approach: str) -> str:
    raw = client.chat([{"role": "user", "content": _SLUG_PROMPT.format(text=approach)}])
    return _clean_slug(raw)
