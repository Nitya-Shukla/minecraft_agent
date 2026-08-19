"""The Director <-> LLM action contract, and the defensive parser enforcing it.

FAST_MODEL is "auto" — a rotating, free-tier-quality model behind OmniRoute —
so the model's output is treated as hostile input, never as data. The contract
is deliberately tiny: the model must answer every planning prompt with exactly
one JSON object

    {"action": "<name>", "params": {...}, "approach": "<one-line strategy>"}

where <name> is one of the leaf primitives (move_to, mine, place, craft, eat)
or the terminal signal "done" ({"params": {"success": bool, "summary": str}}).
`approach` is advisory metadata for the failure index (the Director normalizes
it and checks the hard-block gate against it); a missing or garbage `approach`
never invalidates an otherwise-valid action, because refusing to act over
missing bookkeeping would be worse than acting with unlabeled bookkeeping.

parse_action() survives, by design and by test, each observed misbehavior mode
of cheap models: markdown fences, prose wrapped around the JSON, None content
(the OpenAI-compatible API can genuinely return it), malformed/truncated JSON,
hallucinated action names, and missing/wrong-typed params. Anything it cannot
fully understand raises ActionParseError — a half-understood action is never
executed. The Director retries once with build_reprompt_messages() and then
fails the step honestly.
"""

import json
import math
from dataclasses import dataclass, field

# Param schemas for every action the model may name. Types are the *semantic*
# expectation; _coerce() below decides what raw JSON values satisfy them.
#   ("number", required)  — int or float (bool excluded), numeric strings coerced
#   ("string", required)  — non-empty str
#   ("boolean", optional-with-default)
#   ("integer", optional-with-default)
# Only names listed here exist. "done" is the terminal signal, not a leaf call.
_NUM = "number"
_STR = "string"
_BOOL = "boolean"
_INT = "integer"

_REQUIRED = object()  # sentinel: no default, must be present

ACTION_SCHEMAS: dict[str, dict[str, tuple[str, object]]] = {
    "move_to": {"x": (_NUM, _REQUIRED), "y": (_NUM, _REQUIRED), "z": (_NUM, _REQUIRED)},
    "mine": {"x": (_NUM, _REQUIRED), "y": (_NUM, _REQUIRED), "z": (_NUM, _REQUIRED)},
    "place": {"x": (_NUM, _REQUIRED), "y": (_NUM, _REQUIRED), "z": (_NUM, _REQUIRED),
              "item": (_STR, _REQUIRED)},
    "craft": {"item": (_STR, _REQUIRED), "count": (_INT, 1)},
    "eat": {},
    "done": {"success": (_BOOL, True), "summary": (_STR, "")},
}

# Actions that are real leaf primitives (everything but the terminal signal).
LEAF_ACTIONS = frozenset(ACTION_SCHEMAS) - {"done"}


class ActionParseError(Exception):
    """The LLM's output could not be fully understood as one valid action.

    Carries a human-readable reason the Director can put into the re-prompt
    ("your last reply was rejected because ...") and, on final failure, into
    the episode record.
    """


@dataclass
class Action:
    name: str
    params: dict
    approach: str | None = None
    raw: str = field(default="", repr=False)


def _extract_json_object(text: str) -> dict:
    """Find the first parseable JSON *object* in possibly-noisy text.

    Strategy: strip markdown fence lines, then attempt json.JSONDecoder's
    raw_decode at every '{' position in order. Prose containing stray braces
    ("Considering {goal} carefully: ...") simply fails to decode at that
    position and the scan moves on; a truncated object fails at every
    position and the whole call raises.
    """
    lines = [ln for ln in text.splitlines() if not ln.strip().startswith("```")]
    cleaned = "\n".join(lines)

    decoder = json.JSONDecoder()
    idx = cleaned.find("{")
    while idx != -1:
        try:
            obj, _end = decoder.raw_decode(cleaned, idx)
        except ValueError:
            idx = cleaned.find("{", idx + 1)
            continue
        if isinstance(obj, dict):
            return obj
        idx = cleaned.find("{", idx + 1)
    raise ActionParseError(f"no JSON object found in model output: {text[:200]!r}")


def _coerce(action_name: str, param: str, expected: str, value):
    """Validate/coerce one param value against its declared type.

    bool is a subclass of int in Python, so it is explicitly excluded from the
    numeric types — {"x": true} must not become coordinate 1. Numeric strings
    are coerced ("12" -> 12.0) because cheap models routinely quote numbers
    and the meaning is unambiguous.
    """
    where = f"{action_name}.{param}"
    if expected == _NUM:
        # Non-finite values are rejected outright: Python's json parses NaN /
        # Infinity (and float("1e999") overflows to inf via the string path),
        # but Node's JSON.parse rejects them -- one reaching the wire would
        # wedge the leaf call for its full timeout. There is also no sane
        # meaning for a NaN coordinate.
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if not math.isfinite(value):
                raise ActionParseError(f"param '{where}' must be a finite number, got {value!r}")
            return value
        if isinstance(value, str):
            try:
                coerced = float(value)
            except ValueError:
                coerced = None
            if coerced is not None:
                if not math.isfinite(coerced):
                    raise ActionParseError(
                        f"param '{where}' must be a finite number, got {value!r}")
                return coerced
        raise ActionParseError(f"param '{where}' must be a number, got {value!r}")
    if expected == _INT:
        if isinstance(value, int) and not isinstance(value, bool):
            return value
        if isinstance(value, str) and value.strip().lstrip("-").isdigit():
            return int(value)
        raise ActionParseError(f"param '{where}' must be an integer, got {value!r}")
    if expected == _STR:
        if isinstance(value, str) and value.strip():
            return value
        raise ActionParseError(f"param '{where}' must be a non-empty string, got {value!r}")
    if expected == _BOOL:
        if isinstance(value, bool):
            return value
        raise ActionParseError(f"param '{where}' must be a boolean, got {value!r}")
    raise ActionParseError(f"internal: unknown expected type {expected!r} for '{where}'")


def parse_action(content: str | None) -> Action:
    """Parse raw LLM output into exactly one validated Action, or raise.

    Never executes anything; never returns a half-understood action. Every
    failure mode raises ActionParseError with a reason usable in a re-prompt.
    """
    # Misbehavior case 3: the API can return None content. str methods on it
    # would raise AttributeError deep in the loop; catch it here explicitly.
    if not isinstance(content, str) or not content.strip():
        raise ActionParseError(f"model returned no usable content: {content!r}")

    obj = _extract_json_object(content)

    name = obj.get("action")
    if not isinstance(name, str) or name not in ACTION_SCHEMAS:
        raise ActionParseError(
            f"unknown or missing action {name!r}; valid actions: "
            f"{', '.join(sorted(ACTION_SCHEMAS))}"
        )

    raw_params = obj.get("params")
    if raw_params is None:
        raw_params = {}
    if not isinstance(raw_params, dict):
        raise ActionParseError(f"'params' for {name} must be an object, got {raw_params!r}")

    schema = ACTION_SCHEMAS[name]
    params: dict = {}
    for pname, (ptype, default) in schema.items():
        if pname in raw_params:
            params[pname] = _coerce(name, pname, ptype, raw_params[pname])
        elif default is _REQUIRED:
            raise ActionParseError(f"required param '{name}.{pname}' is missing")
        else:
            params[pname] = default
    # Unknown extra params are stripped, not fatal: the declared ones fully
    # determine the leaf call, so extras cannot change what gets executed.

    approach = obj.get("approach")
    if not isinstance(approach, str) or not approach.strip():
        approach = None  # advisory metadata; garbage here never voids the action

    return Action(name=name, params=params, approach=approach, raw=content)


# ---------------------------------------------------------------------------
# Prompt builders
# ---------------------------------------------------------------------------

_CONTRACT = (
    "Respond with EXACTLY ONE JSON object and nothing else — no prose, no "
    "markdown, no explanation:\n"
    '{"action": "<name>", "params": {...}, "approach": "<one short line naming '
    'your overall strategy>"}\n'
    "Valid actions and their params:\n"
    '  move_to: {"x": num, "y": num, "z": num} — walk to a coordinate\n'
    '  mine:    {"x": num, "y": num, "z": num} — dig the block at a coordinate\n'
    '  place:   {"x": num, "y": num, "z": num, "item": str} — place a block\n'
    '  craft:   {"item": str, "count": int} — craft an item\n'
    '  eat:     {} — eat food from inventory\n'
    '  done:    {"success": bool, "summary": str} — the goal is finished '
    "(success=false if it cannot be achieved)\n"
    "Choose ONE next step toward the goal."
)


def _compact(value, limit: int = 2000) -> str:
    try:
        text = json.dumps(value, default=str)
    except (TypeError, ValueError):
        text = str(value)
    return text[:limit]


def build_planning_messages(
    goal: str,
    observation: dict | None,
    reflex_notes: list[dict],
    memory_context: dict | None,
    blocked_approaches: list[str],
    recent_steps: list[dict],
    advisory_blockers: list[dict] | None = None,
) -> list[dict]:
    """One planning turn. Reflex notes are rendered as plain observations in
    the same section as everything else — per spec section 4 there is no
    special-cased "reflex happened" branch in the planning prompt."""
    parts = [f"You are a Minecraft bot. Current goal: {goal}"]

    if observation:
        parts.append(f"Current world state: {_compact(observation)}")
    else:
        parts.append("Current world state: unavailable this tick.")

    if reflex_notes:
        # Plain observation, same voice as the world state.
        parts.append(f"Recent events observed: {_compact(reflex_notes)}")

    if recent_steps:
        parts.append(f"Your recent actions and their results: {_compact(recent_steps)}")

    if memory_context and (memory_context.get("episodes") or memory_context.get("facts")):
        parts.append(f"Relevant memory (past episodes and known facts): {_compact(memory_context)}")

    if advisory_blockers:
        parts.append(
            "Approaches that have failed before (avoid unless you have a reason): "
            + _compact(advisory_blockers)
        )

    if blocked_approaches:
        parts.append(
            "FORBIDDEN approaches (failed 3+ times, you MUST NOT use these): "
            + ", ".join(blocked_approaches)
        )

    parts.append(_CONTRACT)
    return [{"role": "user", "content": "\n\n".join(parts)}]


def build_reprompt_messages(previous_messages: list[dict], bad_output: str) -> list[dict]:
    """Stricter retry after an unparseable reply: show the model its own bad
    output, restate the contract, allow nothing else."""
    return previous_messages + [
        {"role": "assistant", "content": bad_output},
        {
            "role": "user",
            "content": (
                "Your previous reply could not be parsed as a valid action:\n"
                f"{bad_output[:500]!r}\n\n"
                "Reply again with ONLY the JSON object — no other text of any "
                "kind. " + _CONTRACT
            ),
        },
    ]
