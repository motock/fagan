"""Per-namespace branch names from the bound namespace, with no env variable.

A story dispatched in a non-default namespace gets ``agent/<encoded-ns>/<key>``
so two namespaces that share a repository grant and a story key never share a
branch. The default namespace and an unbound process keep ``agent/<key>``, and
``PIPELINE_BRANCH_NAMESPACE`` keeps its historical behaviour.
"""

import subprocess

import pytest

from pipeline.actor import bind_namespace
from pipeline.branch_names import record_story_branch, story_branch
from pipeline.store_records import DEFAULT_NAMESPACE


@pytest.fixture(autouse=True)
def _clear_env_namespace(monkeypatch):
    monkeypatch.delenv("PIPELINE_BRANCH_NAMESPACE", raising=False)


def _is_valid_ref(branch: str) -> bool:
    proc = subprocess.run(
        ["git", "check-ref-format", f"refs/heads/{branch}"],
        capture_output=True, text=True, check=False,
    )
    return proc.returncode == 0


def test_should_name_branch_by_bound_namespace():
    with bind_namespace("team-a"):
        assert story_branch("S1") == "agent/team-a/s1"


def test_should_give_same_key_different_branches_in_two_namespaces():
    with bind_namespace("team-a"):
        branch_a = story_branch("S1")
    with bind_namespace("team-b"):
        branch_b = story_branch("S1")
    assert branch_a != branch_b


def test_should_keep_plain_name_for_explicit_default_namespace():
    with bind_namespace(DEFAULT_NAMESPACE):
        assert story_branch("S1") == "agent/s1"


def test_should_keep_plain_name_when_nothing_is_bound():
    assert story_branch("S1") == "agent/s1"


def test_should_encode_slash_in_segmented_namespace_as_valid_ref():
    with bind_namespace("team/a"):
        branch = story_branch("S1")
    assert branch == "agent/team@a/s1"
    assert _is_valid_ref(branch)


def test_should_keep_slash_encoding_distinct_from_a_hyphen_namespace():
    with bind_namespace("team/a"):
        slashed = story_branch("S1")
    with bind_namespace("team-a"):
        hyphened = story_branch("S1")
    assert slashed != hyphened


def test_should_refuse_namespace_containing_escape_character():
    # "team@a" is the encoding of "team/a"; were it accepted, it would encode to
    # the same branch. Namespaces never carry "@", so it is refused outright.
    with bind_namespace("team@a"), pytest.raises(ValueError):
        story_branch("S1")


def test_should_refuse_invalid_bound_namespace():
    with bind_namespace("Team A"), pytest.raises(ValueError):
        story_branch("S1")


def test_should_refuse_key_equal_to_bound_namespace():
    with bind_namespace("alice"), pytest.raises(ValueError, match="alice"):
        story_branch("ALICE")


def test_should_refuse_key_equal_to_encoded_segmented_namespace():
    with bind_namespace("team/a"), pytest.raises(ValueError):
        story_branch("team@a")


def test_should_allow_key_that_only_shares_a_prefix_with_namespace():
    with bind_namespace("alice"):
        assert story_branch("alice-2") == "agent/alice/alice-2"


def test_should_prefer_recorded_branch_over_bound_namespace():
    with bind_namespace("team-a"):
        assert story_branch("S1", recorded="agent/s1") == "agent/s1"


def test_should_record_namespaced_branch_at_dispatch():
    story = {}
    with bind_namespace("team-a"):
        assert record_story_branch(story, "S1") == "agent/team-a/s1"
    assert story["branch"] == "agent/team-a/s1"


def test_should_keep_env_override_when_namespace_is_bound(monkeypatch):
    monkeypatch.setenv("PIPELINE_BRANCH_NAMESPACE", "alice")
    with bind_namespace("team-b"):
        assert story_branch("S1") == "agent/alice/s1"


def test_should_keep_env_override_when_default_namespace_is_bound(monkeypatch):
    monkeypatch.setenv("PIPELINE_BRANCH_NAMESPACE", "alice")
    with bind_namespace(DEFAULT_NAMESPACE):
        assert story_branch("S1") == "agent/alice/s1"
