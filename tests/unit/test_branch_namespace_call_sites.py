# ruff: noqa: F811  (imported pytest fixtures are used only as parameters)
"""Call sites that rebuild a story's branch read the namespaced name.

The CI read, the PR lookup and the worktree cleanup each resolve the branch of a
story dispatched in a non-default namespace. Only the forge adapter and the
store are stubbed (see ``test_story_ci_read``); git runs for real.
"""

import subprocess

import pytest
from test_story_ci_read import KEY, PLAN, PR_URL, FakeForge, store  # noqa: F401

from pipeline import pr as ppr
from pipeline import story_ci_read, worktree_cleanup
from pipeline.actor import bind_namespace
from pipeline.branch_names import NAMESPACE_ENV
from pipeline.forge import PASS


@pytest.fixture(autouse=True)
def _clear_env_namespace(monkeypatch):
    monkeypatch.delenv(NAMESPACE_ENV, raising=False)


@pytest.fixture
def team_store(store):
    store.add(
        PLAN,
        {KEY: {"summary": "a story", "status": "done", "pr_url": PR_URL}},
        namespace="team-a",
    )
    return store


@pytest.fixture
def team_forge(team_store, monkeypatch):
    fake = FakeForge(snapshot={"test": PASS})
    monkeypatch.setattr(story_ci_read, "get_forge", lambda root: fake)
    return fake


def _git(repo, *args):
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@e", *args],
        check=True,
        capture_output=True,
    )


def _repo_on_branch(path, branch):
    subprocess.run(["git", "init", "-q", "-b", branch, str(path)], check=True)
    _git(path, "commit", "-q", "--allow-empty", "-m", "i")
    return path


def test_should_ask_forge_for_namespaced_branch_when_story_has_no_recorded_branch(
    team_forge,
):
    with bind_namespace("team-a"):
        story_ci_read.get_story_ci(PLAN, KEY)
    assert team_forge.snapshot_calls[0][0] == "agent/team-a/s-1"


def test_should_ask_forge_for_recorded_branch_over_bound_namespace(
    team_store, team_forge
):
    team_store.manifests[("team-a", PLAN)]["stories"][KEY]["branch"] = "agent/s-1"
    with bind_namespace("team-a"):
        story_ci_read.get_story_ci(PLAN, KEY)
    assert team_forge.snapshot_calls[0][0] == "agent/s-1"


def test_should_resolve_pr_branch_to_namespaced_worktree_branch(tmp_path):
    worktree = _repo_on_branch(tmp_path / "wt", "agent/team-a/s1")
    with bind_namespace("team-a"):
        assert ppr._resolve_story_branch(str(worktree), "S1") == "agent/team-a/s1"


def test_should_not_adopt_another_namespaces_worktree_branch_for_pr_lookup(tmp_path):
    worktree = _repo_on_branch(tmp_path / "wt", "agent/team-a/s1")
    with bind_namespace("team-b"):
        assert ppr._resolve_story_branch(str(worktree), "S1") == "agent/team-b/s1"


def test_should_resolve_cleanup_branch_to_namespaced_worktree_branch(tmp_path):
    worktree = _repo_on_branch(tmp_path / "wt", "agent/team-a/s1")
    with bind_namespace("team-a"):
        assert worktree_cleanup._branch_for(str(worktree), "S1") == "agent/team-a/s1"


def test_should_resolve_pr_branch_to_recorded_branch_without_bound_namespace(tmp_path):
    worktree = _repo_on_branch(tmp_path / "wt", "agent/team-a/s1")
    assert (
        ppr._resolve_story_branch(str(worktree), "S1", recorded="agent/team-a/s1")
        == "agent/team-a/s1"
    )
