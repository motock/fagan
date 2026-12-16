from pipeline.settings_registry import REGISTRY
from pipeline.settings_resolve import resolve

ENABLED = "rule_proposals_enabled"
MIN_OCCURRENCES = "rule_proposal_min_occurrences"
WINDOW_DAYS = "rule_proposal_window_days"


def test_rule_proposals_enabled_defaults_to_off_with_no_layers():
    result = resolve(ENABLED, {})
    assert (result["value"], result["source"]) == (False, "safe_default")


def test_min_occurrences_defaults_to_three_with_no_layers():
    result = resolve(MIN_OCCURRENCES, {})
    assert (result["value"], result["source"]) == (3, "safe_default")


def test_window_days_defaults_to_thirty_with_no_layers():
    result = resolve(WINDOW_DAYS, {})
    assert (result["value"], result["source"]) == (30, "safe_default")


def test_team_enable_applies_when_nothing_above_it_is_set():
    result = resolve(ENABLED, {"team": {ENABLED: True}})
    assert (result["value"], result["source"]) == (True, "team")


def test_deployment_off_overrides_team_on_and_names_the_team_layer():
    result = resolve(ENABLED, {"deployment": {ENABLED: False}, "team": {ENABLED: True}})
    assert result["value"] is False
    assert result["source"] == "deployment"
    assert [rejection["layer"] for rejection in result["lock_rejections"]] == ["team"]


def test_min_occurrences_accepts_bounds_three_and_twenty():
    key = REGISTRY[MIN_OCCURRENCES]
    assert key.accepts(3)
    assert key.accepts(20)


def test_min_occurrences_refuses_values_outside_bounds():
    key = REGISTRY[MIN_OCCURRENCES]
    assert not key.accepts(2)
    assert not key.accepts(21)


def test_window_days_accepts_bounds_one_and_ninety():
    key = REGISTRY[WINDOW_DAYS]
    assert key.accepts(1)
    assert key.accepts(90)


def test_window_days_refuses_values_outside_bounds():
    key = REGISTRY[WINDOW_DAYS]
    assert not key.accepts(0)
    assert not key.accepts(91)


def test_min_occurrences_refuses_a_bool():
    assert not REGISTRY[MIN_OCCURRENCES].accepts(True)


def test_window_days_refuses_a_bool():
    assert not REGISTRY[WINDOW_DAYS].accepts(False)


def test_team_repo_layer_value_is_refused_for_enable_switch():
    result = resolve(ENABLED, {"team_repo": {ENABLED: True}})
    assert (result["value"], result["source"]) == (False, "safe_default")
    assert result["invalid_layers"] == ["team_repo"]


def test_team_repo_layer_value_is_refused_for_min_occurrences():
    result = resolve(MIN_OCCURRENCES, {"team_repo": {MIN_OCCURRENCES: 5}})
    assert (result["value"], result["source"]) == (3, "safe_default")
    assert result["invalid_layers"] == ["team_repo"]
