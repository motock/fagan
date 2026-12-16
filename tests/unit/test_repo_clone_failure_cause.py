"""A caller whose repository could not be cloned is told the kind of failure, fixed.

``RepoCloneError`` carries a ``cause`` token: ``clone_access_denied`` when git's
stderr says the forge refused the credential or the repository is not visible
to it, ``clone_timed_out`` on a timeout, and ``clone_failed`` for any other git
failure. The token reaches a read answer only after the access hook has granted
the read, and never reaches a refusal. Git's text, paths and credentials are
never in an answer or in the exception message.

Only the git process (``subprocess.run``), the clone boundary
(``repo_clone.ensure_clone``) and the monotonic clock are mocked. The resolver,
the allow-list, the access hook plumbing and the read service are real.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import pipeline.server as p
from pipeline import (
    access_hooks,
    actor,
    repo_clone,
    repo_clone_auth,
    repo_read_access,
    server_tools_read,
    service,
)
from pipeline.access_hooks import ACCESS_HOOK_PLUGIN_ENV, AccessDecision
from pipeline.store_records import DEFAULT_NAMESPACE

GRANTED_REPO = "github.com/a/one"
GRANTED_URL = "https://github.com/a/one"
UNGRANTED_REPO = "github.com/b/two"
NOT_AVAILABLE = {"ok": False, "reason": "repository_not_available"}
REFUSED = {"ok": False, "reason": "repository_access_refused"}
SECRET = "SECRET-GIT-STDERR-TEXT"

ACCESS_DENIED = "clone_access_denied"
TIMED_OUT = "clone_timed_out"
FAILED = "clone_failed"

ACCESS_MARKERS = (
    "could not read username",
    "could not read password",
    "authentication failed",
    "invalid username or",
    "repository not found",
    "the requested url returned error: 401",
    "the requested url returned error: 403",
)

READ_TOOLS: dict[str, Callable[[str], dict[str, Any]]] = {
    "read_repository_file": lambda repo: server_tools_read.read_repository_file(
        repo, "README.md"
    ),
    "list_repository_directory": lambda repo: (
        server_tools_read.list_repository_directory(repo, "")
    ),
    "search_repository": lambda repo: server_tools_read.search_repository(
        repo, "needle"
    ),
}


def _clone_error(cause: str | None = None) -> repo_clone.RepoCloneError:
    """A clone failure as ``_run`` would raise it, with the cause set."""
    error = repo_clone.RepoCloneError("git clone failed")
    error.cause = cause
    return error


class StubHook:
    """Stands in for the repository access hook; grants only ``allowed``."""

    def __init__(self, allowed: tuple[str, ...] = (GRANTED_REPO,)) -> None:
        self.allowed = allowed

    def check(self, namespace, repo, action, risk):
        return AccessDecision(allowed=repo in self.allowed, reason="repo_not_granted")


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class FakeClone:
    """Stands in for ``repo_clone.ensure_clone``: makes the checkout or raises.

    ``errors`` maps a bound namespace to the error its clone raises; a namespace
    with no entry gets a successful clone.
    """

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.errors: dict[str, BaseException] = {}

    def __call__(self, url, environ=None, timeout=600):
        self.calls.append(url)
        error = self.errors.get(actor.current_namespace())
        if error is not None:
            raise error
        path = repo_clone.managed_path(url)
        path.mkdir(parents=True)
        (path / "README.md").write_text("hello one\n", encoding="utf-8")
        (path / "src").mkdir()
        (path / "src" / "app.py").write_text("needle = 1\n", encoding="utf-8")
        return path


@pytest.fixture(autouse=True)
def _no_plugin_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ACCESS_HOOK_PLUGIN_ENV, raising=False)
    monkeypatch.delenv("PIPELINE_REPO_URL_HOSTS", raising=False)
    monkeypatch.delenv("PIPELINE_REPO_URL_ALLOW_FILE", raising=False)
    monkeypatch.delenv("PIPELINE_REPO_READ_PER_MINUTE", raising=False)


@pytest.fixture(autouse=True)
def audit_records(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Capture every host audit append; no test writes the real audit chain."""
    records: list[dict[str, Any]] = []
    stub = lambda **kwargs: records.append(kwargs)
    monkeypatch.setattr(access_hooks, "append_host_audit", stub)
    monkeypatch.setattr(server_tools_read, "append_host_audit", stub)
    return records


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    fake = FakeClock()
    monkeypatch.setattr(repo_read_access, "_clock", fake)
    repo_read_access._FAILED_AT.clear()
    repo_read_access._REFRESHED_AT.clear()
    server_tools_read._READ_WINDOWS.clear()
    return fake


@pytest.fixture
def repos_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty managed-clone root with GitHub as the allowed host."""
    root = tmp_path / "repos"
    root.mkdir()
    monkeypatch.setenv("PIPELINE_REPOS_ROOT", str(root))
    monkeypatch.setenv("PIPELINE_REPO_URL_HOSTS", "github.com")
    return root


@pytest.fixture
def hook(monkeypatch: pytest.MonkeyPatch) -> StubHook:
    stub = StubHook()
    monkeypatch.setattr(access_hooks, "_hook", lambda: stub)
    return stub


@pytest.fixture
def clone(monkeypatch: pytest.MonkeyPatch) -> FakeClone:
    fake = FakeClone()
    monkeypatch.setattr(repo_clone, "ensure_clone", fake)
    return fake


def _root(repos_root: Path, owner: str, name: str) -> str:
    return str(repo_clone.managed_path(f"https://github.com/{owner}/{name}"))


# --- classifying git's stderr -------------------------------------------------


@pytest.mark.parametrize("marker", ACCESS_MARKERS)
def test_each_access_marker_in_mixed_case_classifies_as_access_denied(
    marker: str,
) -> None:
    stderr = f"fatal: {marker.title()}: check your credentials"

    assert repo_clone_auth.cause_of(stderr) == ACCESS_DENIED


@pytest.mark.parametrize(
    "stderr",
    [
        "",
        "fatal: unable to access 'https://github.com/a/one/': Could not resolve host",
        "fatal: the remote end hung up unexpectedly",
    ],
)
def test_stderr_without_a_known_marker_classifies_as_failed(stderr: str) -> None:
    assert repo_clone_auth.cause_of(stderr) == FAILED


# --- the cause travels from git through ensure_clone ---------------------------


def _git_outcome(
    monkeypatch: pytest.MonkeyPatch, *, returncode: int = 128, stderr: str = ""
):
    def run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, returncode, stdout="", stderr=stderr)

    monkeypatch.setattr(repo_clone.subprocess, "run", run)


def test_git_timeout_gives_the_timed_out_cause(
    repos_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def run(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs.get("timeout"))

    monkeypatch.setattr(repo_clone.subprocess, "run", run)

    with pytest.raises(repo_clone.RepoCloneError) as info:
        repo_clone.ensure_clone(GRANTED_URL)

    assert info.value.cause == TIMED_OUT


@pytest.mark.parametrize(
    ("stderr", "expected"),
    [
        (
            "fatal: could not read Username for 'https://github.com': terminal prompts disabled",
            ACCESS_DENIED,
        ),
        (
            "fatal: unable to access 'https://github.com/a/one/': Could not resolve host",
            FAILED,
        ),
    ],
)
def test_git_nonzero_exit_gives_the_classified_cause(
    repos_root: Path, monkeypatch: pytest.MonkeyPatch, stderr: str, expected: str
) -> None:
    _git_outcome(monkeypatch, stderr=stderr)

    with pytest.raises(repo_clone.RepoCloneError) as info:
        repo_clone.ensure_clone(GRANTED_URL)

    assert info.value.cause == expected


def test_missing_git_binary_gives_no_cause(
    repos_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def run(argv, **kwargs):
        raise FileNotFoundError(argv[0])

    monkeypatch.setattr(repo_clone.subprocess, "run", run)

    with pytest.raises(repo_clone.RepoCloneError) as info:
        repo_clone.ensure_clone(GRANTED_URL)

    assert info.value.cause is None


def test_clone_error_message_never_carries_git_stderr(
    repos_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _git_outcome(
        monkeypatch,
        stderr=f"fatal: could not read Username: {SECRET}",
    )

    with pytest.raises(repo_clone.RepoCloneError) as info:
        repo_clone.ensure_clone(GRANTED_URL)

    assert SECRET not in str(info.value)


# --- the read tools answer the cause -------------------------------------------


@pytest.mark.parametrize("tool", sorted(READ_TOOLS))
def test_read_tool_answers_the_access_denied_cause(
    tool: str, repos_root: Path, hook: StubHook, clone: FakeClone
) -> None:
    clone.errors[DEFAULT_NAMESPACE] = _clone_error(ACCESS_DENIED)

    result = READ_TOOLS[tool](GRANTED_REPO)

    assert result == {**NOT_AVAILABLE, "cause": ACCESS_DENIED}


@pytest.mark.parametrize("tool", sorted(READ_TOOLS))
def test_read_tool_inside_the_back_off_answers_the_cause_without_cloning(
    tool: str, repos_root: Path, hook: StubHook, clone: FakeClone
) -> None:
    clone.errors[DEFAULT_NAMESPACE] = _clone_error(ACCESS_DENIED)
    READ_TOOLS[tool](GRANTED_REPO)

    result = READ_TOOLS[tool](GRANTED_REPO)

    assert result == {**NOT_AVAILABLE, "cause": ACCESS_DENIED}
    assert len(clone.calls) == 1


def test_failure_with_no_known_cause_answers_only_the_two_keys(
    repos_root: Path, hook: StubHook, clone: FakeClone
) -> None:
    clone.errors[DEFAULT_NAMESPACE] = _clone_error(None)

    result = server_tools_read.read_repository_file(GRANTED_REPO, "README.md")

    assert result == NOT_AVAILABLE


def test_cause_is_never_answered_to_another_team(
    repos_root: Path, hook: StubHook, clone: FakeClone
) -> None:
    clone.errors["acme/a"] = _clone_error(ACCESS_DENIED)
    clone.errors["acme/b"] = _clone_error(None)
    with actor.bind_namespace("acme/a"):
        server_tools_read.read_repository_file(GRANTED_REPO, "README.md")

    with actor.bind_namespace("acme/b"):
        result = server_tools_read.read_repository_file(GRANTED_REPO, "README.md")

    assert result == NOT_AVAILABLE


def test_successful_retry_clears_the_remembered_cause(
    repos_root: Path, hook: StubHook, clone: FakeClone, clock: FakeClock
) -> None:
    clone.errors[DEFAULT_NAMESPACE] = _clone_error(ACCESS_DENIED)
    server_tools_read.read_repository_file(GRANTED_REPO, "README.md")
    clock.now += repo_read_access.FAILED_CLONE_RETRY_SECONDS + 1
    del clone.errors[DEFAULT_NAMESPACE]

    result = server_tools_read.read_repository_file(GRANTED_REPO, "README.md")

    assert result["ok"] is True
    assert repo_read_access.clone_failure_cause(_root(repos_root, "a", "one")) is None


def test_ungranted_repository_answers_refusal_without_any_cause(
    repos_root: Path, hook: StubHook, clone: FakeClone
) -> None:
    clone.errors[DEFAULT_NAMESPACE] = _clone_error(ACCESS_DENIED)
    server_tools_read.read_repository_file(GRANTED_REPO, "README.md")
    hook.allowed = ()

    result = server_tools_read.read_repository_file(GRANTED_REPO, "README.md")

    assert result == REFUSED


def test_ungranted_repository_is_refused_without_a_clone_and_without_a_cause(
    repos_root: Path, hook: StubHook, clone: FakeClone
) -> None:
    result = server_tools_read.read_repository_file(UNGRANTED_REPO, "README.md")

    assert result == REFUSED
    assert clone.calls == []


# --- save_plan answers the cause -----------------------------------------------


def test_save_plan_with_a_refused_clone_returns_the_cause(
    tmp_path: Path,
    repos_root: Path,
    clone: FakeClone,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan_dir = tmp_path / "plans"
    plan_dir.mkdir()
    monkeypatch.setattr(p, "PLAN_DIR", plan_dir)
    clone.errors[DEFAULT_NAMESPACE] = _clone_error(ACCESS_DENIED)
    plan = {"name": "p1", "repo_url": GRANTED_URL, "epics": [{"stories": [{}]}]}

    result = service.PipelineService().save_plan("p1", json.dumps(plan))

    assert result["ok"] is False
    assert result["cause"] == ACCESS_DENIED
    assert not (plan_dir / "p1.json").exists()
