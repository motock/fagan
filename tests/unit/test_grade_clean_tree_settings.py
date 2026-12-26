import pytest

from pipeline.settings_resolve import resolve

TREE = "grade_clean_tree"
SETUP = "grade_setup"


def test_clean_tree_unset_resolves_to_off():
    assert resolve(TREE, {})["value"] == "off"


def test_setup_unset_resolves_to_empty():
    assert resolve(SETUP, {})["value"] == ""


def test_team_may_tighten_off_to_on():
    result = resolve(TREE, {"deployment": {TREE: "off"}, "team": {TREE: "on"}})
    assert (result["value"], result["source"]) == ("on", "team")


@pytest.mark.parametrize("looser", ["off", "shadow"])
def test_team_may_not_loosen_a_deployment_on(looser):
    result = resolve(TREE, {"deployment": {TREE: "on"}, "team": {TREE: looser}})
    assert (result["value"], result["source"]) == ("on", "deployment")
    assert result["lock_rejections"] == [
        {"layer": "team", "requested": looser, "by": "deployment"}
    ]


def test_shadow_is_tighter_than_off():
    result = resolve(TREE, {"deployment": {TREE: "off"}, "team": {TREE: "shadow"}})
    assert result["value"] == "shadow"


@pytest.mark.parametrize("bad", ["yes", "ON", True, False, 1])
def test_clean_tree_refuses_values_outside_the_three(bad):
    result = resolve(TREE, {"team": {TREE: bad}})
    assert (result["value"], result["source"]) == ("off", "safe_default")


def test_setup_team_repo_value_wins_over_team_value():
    result = resolve(
        SETUP, {"team": {SETUP: "make deps"}, "team_repo": {SETUP: "npm ci"}}
    )
    assert (result["value"], result["source"]) == ("npm ci", "team_repo")


@pytest.mark.parametrize("bad", [5, True, ["npm ci"]])
def test_setup_refuses_a_non_string(bad):
    result = resolve(SETUP, {"team": {SETUP: bad}})
    assert result["value"] == ""
