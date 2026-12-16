"""The GitLab adapter pushes, authenticates and fails like the GitHub adapter.

Four defects in ``pipeline/forge_gitlab.py`` made it unsafe as a drop-in for
the GitHub adapter:

* ``open_pr`` never pushed the branch, and a refused ``glab mr create`` came
  back as an empty URL, so the review gate never saw a failure;
* ``merge_pr`` returned stdout whatever the exit code, so a refused merge was
  recorded as merged;
* ``pr_state`` ran ``glab mr view`` from the process cwd, not from the MR;
* ``_run`` spawned every ``glab`` and ``git`` with the operator's environment,
  not the bound team namespace's.

``subprocess.run`` is patched on the shared subprocess module. The fake honours
``check=True`` the way the real call does, so a refusal raises here as it would
in production. No test touches the network or a real ``glab``/``git``.
"""

from __future__ import annotations

import json
import subprocess

import pytest

from pipeline import forge_auth
from pipeline.actor import bind_namespace
from pipeline.forge_github import ForgeMergeRefused
from pipeline.forge_gitlab import MERGED, UNKNOWN, ForgeOpenRefused, GitLabForge

WORKTREE = "/some/worktree"
BRANCH = "feature/x"
TITLE = "X-1: Do the thing"
BODY = "Automated MR for X-1."
SUBJECT = "X-1: Do the thing"
URL = "https://gitlab.com/g/p/-/merge_requests/42"
SECRET = "glpat-SECRETVALUE1234567890"
TEAM = "acme/web"
TEAM_TOKEN = "team-glpat-for-tests"
OPERATOR_TOKEN = "operator-glpat-for-tests"

PUSH = ["git", "push", "--force-with-lease", "-u", "origin", BRANCH]


class FakeGlab:
    """Records every argv; replies from ``handler(argv) -> (rc, stdout, stderr)``.

    With ``check=True`` a non-zero exit raises ``CalledProcessError``, exactly
    as ``subprocess.run`` does, so the adapter's failure path is exercised.
    """

    def __init__(self, handler):
        self.handler = handler
        self.calls: list[list[str]] = []
        self.kwargs: list[dict] = []

    def __call__(self, argv, **kwargs):
        argv = list(argv)
        self.calls.append(argv)
        self.kwargs.append(kwargs)
        rc, stdout, stderr = self.handler(argv)
        if kwargs.get("check") and rc != 0:
            raise subprocess.CalledProcessError(rc, argv, output=stdout, stderr=stderr)
        return subprocess.CompletedProcess(argv, rc, stdout, stderr)


def _ok(payload=None):
    stdout = payload if isinstance(payload, str) else json.dumps(payload or {})
    return (0, stdout, "")


def _is(argv, *prefix):
    return argv[: len(prefix)] == list(prefix)


def _default_handler(*, mrs=(), create=None, push=None, merge=None):
    """Answers each verb with success unless a reply is given for it."""

    def handler(argv):
        if _is(argv, "glab", "mr", "list"):
            return _ok(list(mrs))
        if _is(argv, "glab", "mr", "create"):
            return create or _ok(URL + "\n")
        if _is(argv, "git", "push"):
            return push or _ok()
        if _is(argv, "glab", "mr", "merge"):
            return merge or _ok()
        return _ok()

    return handler


@pytest.fixture
def run(monkeypatch):
    def _install(handler):
        fake = FakeGlab(handler)
        monkeypatch.setattr("pipeline.forge_gitlab.subprocess.run", fake)
        return fake

    return _install


# -- open_pr: push first, then create or reuse ------------------------------


def test_open_pr_pushes_the_branch_from_the_worktree_before_creating(run):
    fake = run(_default_handler())

    assert GitLabForge().open_pr(WORKTREE, BRANCH, TITLE, BODY) == URL

    assert fake.calls[0][:3] == ["glab", "mr", "list"]
    assert fake.calls[1] == PUSH
    assert fake.kwargs[1]["cwd"] == WORKTREE
    assert fake.kwargs[1]["check"] is True
    assert fake.calls[2][:3] == ["glab", "mr", "create"]


def test_open_pr_with_an_existing_mr_pushes_and_updates_the_title_never_creating(run):
    fake = run(_default_handler(mrs=[{"web_url": URL}]))

    assert GitLabForge().open_pr(WORKTREE, BRANCH, TITLE, BODY) == URL

    assert fake.calls[1] == PUSH
    assert fake.calls[2] == ["glab", "mr", "update", BRANCH, "--title", TITLE]
    assert not [a for a in fake.calls if _is(a, "glab", "mr", "create")]


def test_open_pr_push_failure_raises_and_never_creates(run):
    fake = run(_default_handler(push=(1, "", "fatal: rejected")))

    with pytest.raises(subprocess.CalledProcessError):
        GitLabForge().open_pr(WORKTREE, BRANCH, TITLE, BODY)

    assert not [a for a in fake.calls if _is(a, "glab", "mr", "create")]


def test_open_pr_create_refusal_raises_with_the_redacted_stderr_tail(run):
    stderr = "x" * 1000 + " denied for " + SECRET + " END-MARKER"
    run(_default_handler(create=(1, "", stderr)))

    with pytest.raises(ForgeOpenRefused) as excinfo:
        GitLabForge().open_pr(WORKTREE, BRANCH, TITLE, BODY)

    message = str(excinfo.value)
    assert message.startswith("glab mr create failed (exit 1): ")
    assert "END-MARKER" in message
    assert "x" * 501 not in message
    assert SECRET not in message
    assert "[redacted]" in message


def test_open_pr_create_exit_zero_without_a_url_raises(run):
    run(_default_handler(create=_ok("Creating merge request...\n")))

    with pytest.raises(ForgeOpenRefused) as excinfo:
        GitLabForge().open_pr(WORKTREE, BRANCH, TITLE, BODY)

    assert str(excinfo.value) == "glab mr create printed no merge request URL"


# -- merge_pr: a refusal is a failure, not a merge -------------------------


def test_merge_pr_refusal_raises_forge_merge_refused_with_the_stderr(run):
    stderr = f"X MR !42 cannot be merged; token {SECRET}\n"
    run(_default_handler(merge=(1, "", stderr)))

    with pytest.raises(ForgeMergeRefused) as excinfo:
        GitLabForge().merge_pr(WORKTREE, BRANCH, SUBJECT)

    error = excinfo.value
    assert isinstance(error, subprocess.CalledProcessError)
    assert error.returncode == 1
    message = str(error)
    assert message.startswith("glab mr merge failed (exit 1): ")
    assert "X MR !42 cannot be merged" in message
    assert SECRET not in message
    assert "cmd: glab mr merge feature/x --squash --yes --message" in message


def test_merge_pr_success_returns_stdout_and_passes_the_subject(run):
    fake = run(_default_handler(merge=_ok("merged\n")))

    assert GitLabForge().merge_pr(WORKTREE, BRANCH, SUBJECT) == "merged"

    (argv,) = [a for a in fake.calls if _is(a, "glab", "mr", "merge")]
    assert argv == [
        "glab", "mr", "merge", BRANCH, "--squash", "--yes",
        "--message", SUBJECT,
    ]
    assert fake.kwargs[-1]["check"] is True


# -- pr_state: query the MR's own host and project --------------------------


def test_pr_state_queries_the_handle_host_and_project_by_api(run):
    fake = run(lambda argv: _ok({"state": "merged"}))

    handle = "https://code.acme.com:8443/grp/sub/proj/-/merge_requests/7"
    assert GitLabForge().pr_state(handle) == MERGED

    assert fake.calls == [
        [
            "glab", "api", "--hostname", "code.acme.com:8443",
            "projects/grp%2Fsub%2Fproj/merge_requests/7",
        ]
    ]


@pytest.mark.parametrize(
    "handle",
    [
        "",
        "https://gitlab.com/g/p/-/merge_requests/abc",
        "https://gitlab.com/g/p/-/merge_requests/0",
        "http://gitlab.com/g/p/-/merge_requests/1",
        "https://github.com/o/r/pull/7",
        "https://user:pw@gitlab.com/g/p/-/merge_requests/1",
    ],
)
def test_pr_state_rejects_a_malformed_handle_without_calling_glab(run, handle):
    fake = run(lambda argv: _ok({"state": "merged"}))

    assert GitLabForge().pr_state(handle) == UNKNOWN
    assert fake.calls == []


# -- team namespace: glab and git carry the team's token only ---------------


@pytest.fixture
def team_token(monkeypatch):
    monkeypatch.setenv("PIPELINE_REPO_URL_HOSTS", "gitlab.com")
    monkeypatch.setenv("GITLAB_TOKEN", OPERATOR_TOKEN)

    def _resolve(ref):
        return TEAM_TOKEN if ref.name == "gitlab_token" else None

    monkeypatch.setattr(forge_auth, "resolve_for_injection", _resolve)


def test_team_namespace_glab_and_git_calls_carry_the_team_token(run, team_token):
    fake = run(_default_handler(mrs=[{"web_url": URL}]))

    with bind_namespace(TEAM):
        GitLabForge().open_pr(WORKTREE, BRANCH, TITLE, BODY)

    assert fake.calls, "expected glab and git calls"
    for kwargs in fake.kwargs:
        env = kwargs["env"]
        assert env["GITLAB_TOKEN"] == TEAM_TOKEN
        assert OPERATOR_TOKEN not in env.values()


def test_default_namespace_calls_pass_no_env_kwarg(run, team_token):
    fake = run(_default_handler(mrs=[{"web_url": URL}]))

    with bind_namespace("default"):
        GitLabForge().open_pr(WORKTREE, BRANCH, TITLE, BODY)

    assert fake.calls
    for kwargs in fake.kwargs:
        assert "env" not in kwargs
