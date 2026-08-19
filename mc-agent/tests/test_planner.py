# mc-agent/tests/test_planner.py
#
# The action contract between the Director and the fast-tier LLM, and the
# defensive parser that enforces it. FAST_MODEL is "auto" — a rotating,
# free-tier-quality model — so every test here encodes an observed real-world
# misbehavior mode: markdown fences, prose wrapping, None content, truncated
# JSON, hallucinated actions, wrong-typed params.

import pytest

from mc_agent.planner import (
    ACTION_SCHEMAS,
    Action,
    ActionParseError,
    build_planning_messages,
    build_reprompt_messages,
    parse_action,
)


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------

def test_parses_bare_json_action():
    action = parse_action('{"action": "move_to", "params": {"x": 10, "y": 64, "z": -3}}')
    assert action.name == "move_to"
    assert action.params == {"x": 10, "y": 64, "z": -3}
    assert action.approach is None


def test_parses_done_signal():
    action = parse_action('{"action": "done", "params": {"success": true, "summary": "got wood"}}')
    assert action.name == "done"
    assert action.params["success"] is True
    assert action.params["summary"] == "got wood"


def test_done_with_no_params_defaults_to_success():
    action = parse_action('{"action": "done"}')
    assert action.name == "done"
    assert action.params["success"] is True


def test_parses_approach_field():
    action = parse_action(
        '{"action": "mine", "params": {"x": 1, "y": 2, "z": 3}, '
        '"approach": "mine straight down at spawn"}'
    )
    assert action.approach == "mine straight down at spawn"


def test_non_string_approach_is_dropped_not_fatal():
    # A cheap model returning approach as a list/number must not kill an
    # otherwise-valid action; approach is advisory metadata.
    action = parse_action('{"action": "eat", "params": {}, "approach": 42}')
    assert action.name == "eat"
    assert action.approach is None


def test_craft_count_defaults_to_one():
    action = parse_action('{"action": "craft", "params": {"item": "stick"}}')
    assert action.params["count"] == 1


# ---------------------------------------------------------------------------
# Misbehavior case 1: markdown fences around the JSON
# ---------------------------------------------------------------------------

def test_survives_markdown_fences():
    content = '```json\n{"action": "move_to", "params": {"x": 1, "y": 2, "z": 3}}\n```'
    action = parse_action(content)
    assert action.name == "move_to"


def test_survives_fences_without_language_tag():
    content = '```\n{"action": "eat", "params": {}}\n```'
    assert parse_action(content).name == "eat"


# ---------------------------------------------------------------------------
# Misbehavior case 2: prose preamble/postamble around the JSON
# ---------------------------------------------------------------------------

def test_survives_prose_wrapping():
    content = (
        "Sure! Here's the next step: "
        '{"action": "mine", "params": {"x": 5, "y": 60, "z": 5}} '
        "Hope that helps!"
    )
    action = parse_action(content)
    assert action.name == "mine"
    assert action.params == {"x": 5, "y": 60, "z": 5}


def test_survives_prose_with_braces_before_the_action_object():
    # Prose containing a stray { that is NOT valid JSON must not derail the
    # scan for the real object.
    content = 'Considering {goal} carefully: {"action": "eat", "params": {}}'
    assert parse_action(content).name == "eat"


# ---------------------------------------------------------------------------
# Misbehavior case 3: None content (the API can return it)
# ---------------------------------------------------------------------------

def test_none_content_raises_parse_error_not_attribute_error():
    with pytest.raises(ActionParseError):
        parse_action(None)


def test_empty_content_raises_parse_error():
    with pytest.raises(ActionParseError):
        parse_action("   ")


# ---------------------------------------------------------------------------
# Misbehavior case 4: malformed / truncated JSON
# ---------------------------------------------------------------------------

def test_truncated_json_raises_parse_error():
    with pytest.raises(ActionParseError):
        parse_action('{"action": "move_to", "params": {"x": 1, "y": 2')


def test_pure_prose_raises_parse_error():
    with pytest.raises(ActionParseError):
        parse_action("I think the bot should go mine some iron ore to the north.")


# ---------------------------------------------------------------------------
# Misbehavior case 5: valid JSON, unknown action or missing/wrong-typed params
# ---------------------------------------------------------------------------

def test_unknown_action_raises_parse_error():
    with pytest.raises(ActionParseError):
        parse_action('{"action": "fly_to_the_moon", "params": {}}')


def test_missing_required_param_raises_parse_error():
    with pytest.raises(ActionParseError):
        parse_action('{"action": "move_to", "params": {"x": 1, "y": 2}}')  # no z


def test_wrong_typed_param_raises_parse_error():
    with pytest.raises(ActionParseError):
        parse_action('{"action": "move_to", "params": {"x": "north", "y": 64, "z": 0}}')


def test_boolean_is_not_accepted_as_a_number():
    # bool is a subclass of int in Python; a naive isinstance check would let
    # {"x": true} through and send the bot to coordinate 1.
    with pytest.raises(ActionParseError):
        parse_action('{"action": "move_to", "params": {"x": true, "y": 64, "z": 0}}')


def test_numeric_string_params_are_coerced():
    # Cheap models routinely quote numbers. "12" -> 12.0 is unambiguous;
    # accept it rather than burning a re-prompt.
    action = parse_action('{"action": "move_to", "params": {"x": "12", "y": "64", "z": "-3.5"}}')
    assert action.params == {"x": 12.0, "y": 64.0, "z": -3.5}


def test_unknown_extra_params_are_stripped_not_fatal():
    action = parse_action(
        '{"action": "eat", "params": {"vigor": "high"}}'
    )
    assert action.params == {}


def test_json_array_instead_of_object_raises_parse_error():
    with pytest.raises(ActionParseError):
        parse_action('["move_to", 1, 2, 3]')


def test_missing_action_key_raises_parse_error():
    with pytest.raises(ActionParseError):
        parse_action('{"params": {"x": 1, "y": 2, "z": 3}}')


def test_place_requires_item_string():
    with pytest.raises(ActionParseError):
        parse_action('{"action": "place", "params": {"x": 1, "y": 2, "z": 3}}')
    action = parse_action('{"action": "place", "params": {"x": 1, "y": 2, "z": 3, "item": "dirt"}}')
    assert action.params["item"] == "dirt"


# ---------------------------------------------------------------------------
# Prompt builders
# ---------------------------------------------------------------------------

def test_planning_messages_carry_goal_observation_and_contract():
    messages = build_planning_messages(
        goal="get wood",
        observation={"position": {"x": 0, "y": 64, "z": 0}, "health": 20},
        reflex_notes=[{"trigger": "drowning", "action_taken": "surface"}],
        memory_context={"episodes": [], "facts": []},
        blocked_approaches=["mine_at_spawn_y11"],
        recent_steps=[{"action": "move_to", "result": {"arrived": True}}],
    )
    text = " ".join(m["content"] for m in messages)
    assert "get wood" in text
    assert "drowning" in text  # reflex note is a plain observation, no special branch
    assert "mine_at_spawn_y11" in text  # hard-blocked approaches are named
    assert '"action"' in text  # the contract itself is stated
    for name in ACTION_SCHEMAS:
        assert name in text


def test_reprompt_messages_include_the_bad_output_and_are_stricter():
    messages = build_reprompt_messages(
        build_planning_messages(
            goal="get wood", observation={}, reflex_notes=[],
            memory_context=None, blocked_approaches=[], recent_steps=[],
        ),
        bad_output="I shall venture forth!",
    )
    text = " ".join(m["content"] for m in messages)
    assert "I shall venture forth!" in text
    assert "ONLY" in text


def test_action_dataclass_repr_is_compact():
    action = Action(name="eat", params={}, approach=None)
    assert "eat" in repr(action)


# ---------------------------------------------------------------------------
# Non-finite numbers (review issue 3): Python's json happily parses NaN and
# Infinity, and the numeric-string coercion turns "1e999" into inf. Node's
# JSON.parse REJECTS literal NaN/Infinity, so any of these reaching the wire
# wedged the call for its full 60s timeout and then killed the leaf. They
# must be rejected here, at parse time, like any other garbage param.
# ---------------------------------------------------------------------------

def test_nan_coordinate_is_rejected():
    with pytest.raises(ActionParseError, match="finite"):
        parse_action('{"action": "move_to", "params": {"x": NaN, "y": 64, "z": 10}}')


def test_infinity_coordinate_is_rejected():
    with pytest.raises(ActionParseError, match="finite"):
        parse_action('{"action": "move_to", "params": {"x": Infinity, "y": 64, "z": 10}}')

    with pytest.raises(ActionParseError, match="finite"):
        parse_action('{"action": "mine", "params": {"x": 1, "y": -Infinity, "z": 10}}')


def test_numeric_string_overflowing_to_inf_is_rejected():
    # float("1e999") == inf via the numeric-string coercion path.
    with pytest.raises(ActionParseError, match="finite"):
        parse_action('{"action": "move_to", "params": {"x": "1e999", "y": 64, "z": 10}}')


def test_ordinary_finite_numbers_still_pass():
    action = parse_action('{"action": "move_to", "params": {"x": -12.5, "y": "64", "z": 1e3}}')
    assert action.params == {"x": -12.5, "y": 64.0, "z": 1000.0}
