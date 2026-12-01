# ruff: noqa: F811  (imported pytest fixtures are used only as parameters)
"""Call sites that rebuild a story's branch read the namespaced name.

The CI read, the PR lookup and the worktree cleanup each resolve the branch of a
story dispatched in a non-default namespace. Only the forge adapter and the
store are stubbed (see ``test_story_ci_read``); git runs for real.
"""

import subprocess

import pytest
from test_story_ci_read import KEY, PLAN, PR_URL, FakeForge, store  # noqa: F401

from pipeline import git_ops, merge, story_ci_read, worktree_cleanup
from pipeline import pr as ppr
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


def _story_repo(path, branch, subject):
    """A repo on ``master`` plus ``branch`` carrying one commit named ``subject``."""
    subprocess.run(["git", "init", "-q", "-b", "master", str(path)], check=True)
    _git(path, "commit", "-q", "--allow-empty", "-m", "base")
    _git(path, "checkout", "-q", "-b", branch)
    _git(path, "commit", "-q", "--allow-empty", "-m", subject)
    return path


class _RecordingForge:
    def __init__(self):
        self.merged = []
        self.pushed = []

    def merge_pr(self, worktree, branch, title):
        self.merged.append(branch)
        return "merged"

    def pr_title(self, worktree, branch):
        return "title"

    def prepare_merge(self, worktree, branch):
        self.pushed.append(branch)
        return {"ok": True, "pushed_sha": "abc"}


def test_should_merge_recorded_branch_for_story_in_flight_under_bound_namespace(
    tmp_path, monkeypatch
):
    forge = _RecordingForge()
    monkeypatch.setattr(ppr, "get_forge", lambda root: forge)
    monkeypatch.setattr(ppr, "_remove_story_checkout", lambda worktree, branch: None)
    worktree = _story_repo(tmp_path / "wt", "agent/s1", "real work")
    with bind_namespace("team-a"):
        ppr._merge_pr(str(worktree), "S1", recorded="agent/s1")
    assert forge.merged == ["agent/s1"]


def test_should_merge_convention_branch_for_story_without_recorded_branch(
    tmp_path, monkeypatch
):
    forge = _RecordingForge()
    monkeypatch.setattr(ppr, "get_forge", lambda root: forge)
    monkeypatch.setattr(ppr, "_remove_story_checkout", lambda worktree, branch: None)
    worktree = _story_repo(tmp_path / "wt", "agent/s1", "real work")
    with bind_namespace("team-a"):
        ppr._merge_pr(str(worktree), "S1")
    assert forge.merged == ["agent/team-a/s1"]


@pytest.fixture
def merge_gate_store():
    """The real server store; the autouse conftest fixture isolates its plan dir."""
    from pipeline import server as pserver

    return pserver._store


def _seed_team_story(store, story):
    with bind_namespace("team-a"):
        store.save_manifest("go", {"name": "go", "repo_root": "/repos/alpha", "stories": {"S1": story}})


def test_should_push_recorded_branch_in_merge_gate_under_bound_namespace(
    tmp_path, monkeypatch, merge_gate_store
):
    forge = _RecordingForge()
    monkeypatch.setattr("pipeline.forge.get_forge", lambda root: forge)
    _seed_team_story(merge_gate_store, {"summary": "a story", "branch": "agent/s1"})
    worktree = _story_repo(tmp_path / "wt", "agent/s1", "real work")
    with bind_namespace("team-a"):
        merge._rebase_and_push_for_merge("go", "S1", "agent/team-a/s1", str(worktree))
    assert forge.pushed == ["agent/s1"]


def test_should_push_convention_branch_in_merge_gate_for_story_without_recorded_branch(
    tmp_path, monkeypatch, merge_gate_store
):
    forge = _RecordingForge()
    monkeypatch.setattr("pipeline.forge.get_forge", lambda root: forge)
    _seed_team_story(merge_gate_store, {"summary": "a story"})
    worktree = _story_repo(tmp_path / "wt", "agent/s1", "real work")
    with bind_namespace("team-a"):
        merge._rebase_and_push_for_merge("go", "S1", "agent/team-a/s1", str(worktree))
    assert forge.pushed == ["agent/team-a/s1"]


def test_should_count_new_commits_on_recorded_branch_under_bound_namespace(tmp_path):
    repo = _story_repo(tmp_path / "wt", "agent/s1", "real work")
    with bind_namespace("team-a"):
        assert git_ops._worktree_new_commits(repo, "S1", "master", "agent/s1")[0] == "yes"


def test_should_report_unknown_new_commits_for_an_unresolvable_base_under_bound_namespace(
    tmp_path,
):
    repo = _story_repo(tmp_path / "wt", "agent/s1", "real work")
    with bind_namespace("team-a"):
        assert git_ops._worktree_new_commits(repo, "S1", "no-such-base", "agent/s1")[0] == "unknown"


def test_should_count_recorded_branch_for_story_status_under_bound_namespace(tmp_path):
    from pipeline import story_status_review_reuse

    repo = _story_repo(tmp_path / "wt", "agent/s1", "real work")
    with bind_namespace("team-a"):
        assert story_status_review_reuse.agent_branch_has_commits({"branch": "agent/s1"}, str(repo), "S1", "master")


def test_should_not_count_commits_when_the_recorded_branch_does_not_exist(tmp_path):
    from pipeline import story_status_review_reuse

    repo = _story_repo(tmp_path / "wt", "agent/s1", "real work")
    with bind_namespace("team-a"):
        assert not story_status_review_reuse.agent_branch_has_commits({"branch": "agent/other"}, str(repo), "S1", "master")


def test_should_not_count_new_commits_when_only_convention_branch_is_checked(tmp_path):
    repo = _story_repo(tmp_path / "wt", "agent/s1", "real work")
    with bind_namespace("team-a"):
        assert not git_ops._worktree_has_new_commits(repo, "S1", "master")


def test_should_count_non_wip_commits_on_recorded_branch_under_bound_namespace(tmp_path):
    repo = _story_repo(tmp_path / "wt", "agent/s1", "real work")
    with bind_namespace("team-a"):
        assert git_ops._worktree_has_non_wip_commits(repo, "S1", "master", recorded="agent/s1")


def test_should_not_count_wip_checkpoint_on_recorded_branch_under_bound_namespace(tmp_path):
    repo = _story_repo(tmp_path / "wt", "agent/s1", "wip(S1): parked on step 3")
    with bind_namespace("team-a"):
        assert not git_ops._worktree_has_non_wip_commits(
            repo, "S1", "master", recorded="agent/s1"
        )


def test_should_resolve_cleanup_branch_to_recorded_branch_under_bound_namespace(tmp_path):
    worktree = _story_repo(tmp_path / "wt", "agent/s1", "real work")
    with bind_namespace("team-a"):
        assert worktree_cleanup._branch_for(str(worktree), "S1", recorded="agent/s1") == "agent/s1"
