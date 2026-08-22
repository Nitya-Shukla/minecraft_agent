"""Trigger-prefix gating: pure functions, no I/O, no Hermes/asyncio types.

Without this gate, every word any player types becomes an LLM turn -- a
message must start with one of the configured prefixes (default "hermes" or
"!") to reach the agent at all.
"""
from __future__ import annotations

from typing import Any, List, Optional

# A message must start with one of these to reach the LLM.
DEFAULT_TRIGGER_PREFIXES = ("hermes", "!")

# Separators accepted (and stripped) between a word-style trigger prefix and
# the actual message: "hermes get wood", "hermes, get wood", "hermes: help".
_PREFIX_SEPARATORS = " ,:;!?-"


def parse_trigger_prefixes(raw: Any) -> Optional[List[str]]:
    """Normalize the trigger-prefix config value.

    Returns ``None`` when the requirement is disabled (raw is/contains
    "*"): every chat line is dispatched. Otherwise returns the list of
    required prefixes, falling back to the defaults for empty/invalid input
    -- this must never silently fall back to "open" on a bad value.
    """
    if raw is None:
        return list(DEFAULT_TRIGGER_PREFIXES)
    if isinstance(raw, str):
        items = [p.strip() for p in raw.split(",")]
    elif isinstance(raw, (list, tuple)):
        items = [str(p).strip() for p in raw]
    else:
        return list(DEFAULT_TRIGGER_PREFIXES)
    items = [p for p in items if p]
    if any(p == "*" for p in items):
        return None
    if not items:
        return list(DEFAULT_TRIGGER_PREFIXES)
    return items


def match_trigger(text: str, prefixes: Optional[List[str]]) -> Optional[str]:
    """Return the message with its trigger prefix stripped, or None if it
    doesn't match / there's nothing left to answer.

    ``prefixes=None`` means "no prefix required": any non-empty message is
    returned as-is (stripped). A prefix ending in a letter/digit (e.g.
    "hermes") additionally requires a separator or end-of-string after it,
    so "hermesburg is nice" does not trigger. A message that is ONLY the
    prefix ("hermes") yields None -- there is nothing to answer.
    """
    if not isinstance(text, str):
        return None
    stripped = text.strip()
    if not stripped:
        return None
    if prefixes is None:
        return stripped
    lowered = stripped.lower()
    for prefix in prefixes:
        p = prefix.strip()
        if not p or not lowered.startswith(p.lower()):
            continue
        rest = stripped[len(p):]
        if p[-1].isalnum():
            # Word prefix: require a separator (or nothing) after it.
            if rest and rest[0] not in _PREFIX_SEPARATORS:
                continue
        rest = rest.lstrip(_PREFIX_SEPARATORS).strip()
        if rest:
            return rest
    return None
