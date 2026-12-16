"""A team's clone and refresh authenticate with the team's own forge token.

When a team namespace is bound, ``ensure_clone`` and ``refresh_default_branch``
offer git the team's GitHub or GitLab token from the credential seam, never the
operator's token files. The default namespace keeps the operator's files and
never calls the seam. These tests drive the real askpass helper with git faked,
the same way test_repo_clone_token_scope.py does.
"""

from __future__ import annotations

import os
import stat
import subprocess
import types
from pathlib import Path

import pytest

from app.credentials import CredentialMissing
from pipeline import access_hooks, forge_auth, repo_clone, repo_read_access
from pipeline.access_hooks import AccessDecision
from pipeline.actor import bind_namespace
from pipeline.repo_clone import RepoCloneError, ensure_clone, refresh_default_branch

TEAM = "acme/web"
OTHER_TEAM = "acme/api"
FAKE_TEAM_GITHUB_TOKEN = "ghp_FAKE_TEAM_GITHUB_TOKEN_VALUE"
FAKE_TEAM_GITLAB_TOKEN = "glpat_FAKE_TEAM_GITLAB_TOKEN_VALUE"
FAKE_OPERATOR_TOKEN = "ghp_FAKE_OPERATOR_TOKEN_VALUE"
GITHUB_URL = "https://github.com/o/r"
HOSTS = (
    "github.com,gitlab.com,codeberg.org,gitlab.example.com:8443,gitlab.other.example"
)


def _token(tmp_path: Path, name: str, value: str) -> Path:
    path = tmp_path / name
    path.write_text(f"{value}\n")
    path.chmod(0o600)
    return path


def _env(root: Path, **extra: str) -> dict[str, str]:
    env = {"PIPELINE_REPOS_ROOT": str(root), "PIPELINE_REPO_URL_HOSTS": HOSTS}
    env.update(extra)
    return env


class _Recorder:
    """Fake git: records each child env and answers every call with success.

    For each call it runs the GIT_ASKPASS helper the way git would, once for a
    username and once for a password. It also records the mode of any token
    file git was pointed at while the call was running.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[list[str], dict[str, str]]] = []
        self.answers: list[dict[str, str]] = []
        self.token_modes: list[int] = []
        self.scripts: list[str] = []
        self.fail = False
        # What ``git config --list`` reports for an existing clone we wrote.
        self.config_entries: list[tuple[str, str]] = []

    def run(self, argv, **kwargs):
        child_env = dict(kwargs.get("env") or {})
        self.calls.append((list(argv), child_env))
        if "PIPELINE_GIT_TOKEN_FILE" in child_env:
            mode = os.stat(child_env["PIPELINE_GIT_TOKEN_FILE"]).st_mode
            self.token_modes.append(stat.S_IMODE(mode))
        if "GIT_ASKPASS" in child_env:
            script = child_env["GIT_ASKPASS"]
            # The helper is removed when the clone ends, so keep its text now.
            self.scripts.append(Path(script).read_text())
            answers = {}
            for prompt, key in (
                ("Username for 'https://host': ", "username"),
                ("Password for 'https://host': ", "password"),
            ):
                answers[key] = subprocess.run(
                    [script, prompt],
                    check=False,
                    capture_output=True,
                    text=True,
                    env={"PATH": "/usr/bin:/bin", **_askpass_vars(child_env)},
                ).stdout.strip()
            self.answers.append(answers)
        returncode = 128 if self.fail else 0
        if "config" in argv:
            stdout = "".join(f"{key}\n{value}\0" for key, value in self.config_entries)
        else:
            stdout = "deadbeef" * 5
        return subprocess.CompletedProcess(argv, returncode, stdout=stdout, stderr="")

    def fake_subprocess(self):
        return types.SimpleNamespace(
            run=self.run,
            TimeoutExpired=subprocess.TimeoutExpired,
            CompletedProcess=subprocess.CompletedProcess,
        )

    def git_envs(self) -> list[dict[str, str]]:
        return [child_env for _, child_env in self.calls]


def _askpass_vars(child_env: dict[str, str]) -> dict[str, str]:
    keys = ("PIPELINE_GIT_TOKEN_FILE", "PIPELINE_GIT_ASKPASS_USER")
    return {key: child_env[key] for key in keys if key in child_env}


class _Seam:
    """Stands in for ``resolve_for_injection``: a dict keyed by (namespace, name)."""

    def __init__(self) -> None:
        self.values: dict[tuple[str, str], str] = {}
        self.calls: list[tuple[str, str]] = []
        self.error: BaseException | None = None

    def __call__(self, ref, **kwargs):
        self.calls.append((ref.namespace, ref.name))
        if self.error is not None:
            raise self.error
        try:
            return self.values[(ref.namespace, ref.name)]
        except KeyError:
            raise CredentialMissing("credential_missing") from None

    def give(self, namespace: str, **values: str) -> None:
        for name, value in values.items():
            self.values[(namespace, name)] = value


@pytest.fixture()
def recorder(monkeypatch: pytest.MonkeyPatch) -> _Recorder:
    fake = _Recorder()
    monkeypatch.setattr(repo_clone, "subprocess", fake.fake_subprocess())
    return fake


@pytest.fixture()
def seam(monkeypatch: pytest.MonkeyPatch) -> _Seam:
    fake = _Seam()
    monkeypatch.setattr(forge_auth, "resolve_for_injection", fake)
    return fake


@pytest.fixture()
def hosts_env(monkeypatch: pytest.MonkeyPatch) -> None:
    # team_forge_values reads the GitLab origin allow-list from the process env.
    monkeypatch.setenv("PIPELINE_REPO_URL_HOSTS", HOSTS)


def _existing_clone(recorder: _Recorder, url: str, env: dict[str, str]) -> None:
    """Make ``url``'s managed path look like a clone this module wrote."""
    (repo_clone.managed_path(url, env) / ".git").mkdir(parents=True)
    recorder.config_entries = [
        ("remote.origin.url", url),
        ("remote.origin.fetch", repo_clone._ORIGIN_REFSPEC),
    ]


# --- a team's GitHub token ------------------------------------------------------


def test_team_github_token_is_offered_as_x_access_token_on_clone(
    tmp_path: Path, recorder: _Recorder, seam: _Seam
) -> None:
    seam.give(TEAM, github_token=FAKE_TEAM_GITHUB_TOKEN)

    with bind_namespace(TEAM):
        ensure_clone(GITHUB_URL, environ=_env(tmp_path / "repos"))

    assert recorder.answers, "the askpass helper must have been asked"
    for answers in recorder.answers:
        assert answers == {
            "username": "x-access-token",
            "password": FAKE_TEAM_GITHUB_TOKEN,
        }


def test_team_github_token_is_offered_as_x_access_token_on_refresh(
    tmp_path: Path, recorder: _Recorder, seam: _Seam
) -> None:
    env = _env(tmp_path / "repos")
    _existing_clone(recorder, GITHUB_URL, env)
    seam.give(TEAM, github_token=FAKE_TEAM_GITHUB_TOKEN)

    with bind_namespace(TEAM):
        refresh_default_branch(GITHUB_URL, environ=env)

    assert recorder.answers, "the askpass helper must have been asked"
    for answers in recorder.answers:
        assert answers == {
            "username": "x-access-token",
            "password": FAKE_TEAM_GITHUB_TOKEN,
        }


def test_team_token_is_offered_and_operator_token_file_is_never_offered(
    tmp_path: Path, recorder: _Recorder, seam: _Seam
) -> None:
    operator_file = _token(tmp_path, "operator-token", FAKE_OPERATOR_TOKEN)
    env = _env(tmp_path / "repos", PIPELINE_GIT_TOKEN_FILE=str(operator_file))
    seam.give(TEAM, github_token=FAKE_TEAM_GITHUB_TOKEN)

    with bind_namespace(TEAM):
        ensure_clone(GITHUB_URL, environ=env)

    for answers in recorder.answers:
        assert answers["password"] == FAKE_TEAM_GITHUB_TOKEN
    for child_env in recorder.git_envs():
        assert FAKE_OPERATOR_TOKEN not in " ".join(child_env.values())
        assert child_env.get("PIPELINE_GIT_TOKEN_FILE") != str(operator_file)


def test_team_without_token_is_offered_no_token_file_and_git_still_runs(
    tmp_path: Path, recorder: _Recorder, seam: _Seam
) -> None:
    operator_file = _token(tmp_path, "operator-token", FAKE_OPERATOR_TOKEN)
    env = _env(tmp_path / "repos", PIPELINE_GIT_TOKEN_FILE=str(operator_file))

    with bind_namespace(TEAM):
        ensure_clone(GITHUB_URL, environ=env)

    assert recorder.calls, "git must still run without a team token"
    for child_env in recorder.git_envs():
        assert "PIPELINE_GIT_TOKEN_FILE" not in child_env
    for answers in recorder.answers:
        assert answers["password"] == ""


@pytest.mark.parametrize(
    "host_url", ["https://gitlab.com/o/r", "https://codeberg.org/o/r"]
)
def test_team_github_token_is_not_offered_to_a_gitlab_or_other_host(
    host_url: str, tmp_path: Path, recorder: _Recorder, seam: _Seam
) -> None:
    seam.give(TEAM, github_token=FAKE_TEAM_GITHUB_TOKEN)

    with bind_namespace(TEAM):
        ensure_clone(host_url, environ=_env(tmp_path / "repos"))

    assert recorder.calls, "git must still run without a token"
    for child_env in recorder.git_envs():
        assert "PIPELINE_GIT_TOKEN_FILE" not in child_env
    for answers in recorder.answers:
        assert FAKE_TEAM_GITHUB_TOKEN not in answers["password"]


# --- a team's GitLab token ------------------------------------------------------


def test_team_gitlab_token_is_offered_as_oauth2_to_its_own_origin_with_port(
    tmp_path: Path, recorder: _Recorder, seam: _Seam, hosts_env: None
) -> None:
    seam.give(
        TEAM,
        gitlab_token=FAKE_TEAM_GITLAB_TOKEN,
        gitlab_base_url="https://gitlab.example.com:8443",
    )

    with bind_namespace(TEAM):
        ensure_clone(
            "https://gitlab.example.com:8443/o/r", environ=_env(tmp_path / "repos")
        )

    assert recorder.answers, "the askpass helper must have been asked"
    for answers in recorder.answers:
        assert answers == {"username": "oauth2", "password": FAKE_TEAM_GITLAB_TOKEN}


def test_team_gitlab_token_is_not_offered_to_another_gitlab_host(
    tmp_path: Path, recorder: _Recorder, seam: _Seam, hosts_env: None
) -> None:
    seam.give(
        TEAM,
        gitlab_token=FAKE_TEAM_GITLAB_TOKEN,
        gitlab_base_url="https://gitlab.example.com:8443",
    )

    with bind_namespace(TEAM):
        ensure_clone(
            "https://gitlab.other.example/o/r", environ=_env(tmp_path / "repos")
        )

    assert recorder.calls, "git must still run without a token"
    for child_env in recorder.git_envs():
        assert "PIPELINE_GIT_TOKEN_FILE" not in child_env
    for answers in recorder.answers:
        assert FAKE_TEAM_GITLAB_TOKEN not in answers["password"]


# --- the default namespace keeps the operator's files ---------------------------


def test_default_namespace_is_offered_the_operator_token_file_and_seam_is_not_called(
    tmp_path: Path, recorder: _Recorder, seam: _Seam
) -> None:
    operator_file = _token(tmp_path, "operator-token", FAKE_OPERATOR_TOKEN)
    env = _env(tmp_path / "repos", PIPELINE_GIT_TOKEN_FILE=str(operator_file))

    ensure_clone(GITHUB_URL, environ=env)

    assert seam.calls == []
    for child_env in recorder.git_envs():
        assert child_env["PIPELINE_GIT_TOKEN_FILE"] == str(operator_file)
    for answers in recorder.answers:
        assert answers == {
            "username": "x-access-token",
            "password": FAKE_OPERATOR_TOKEN,
        }


# --- the token's containment -----------------------------------------------------


def test_team_token_is_absent_from_argv_env_and_script_and_file_is_private_then_removed(
    tmp_path: Path, recorder: _Recorder, seam: _Seam
) -> None:
    seam.give(TEAM, github_token=FAKE_TEAM_GITHUB_TOKEN)

    with bind_namespace(TEAM):
        ensure_clone(GITHUB_URL, environ=_env(tmp_path / "repos"))

    assert recorder.token_modes, "the team token file must be offered to git"
    assert set(recorder.token_modes) == {0o600}
    for argv, child_env in recorder.calls:
        assert FAKE_TEAM_GITHUB_TOKEN not in " ".join(argv)
        assert FAKE_TEAM_GITHUB_TOKEN not in " ".join(child_env.values())
    assert recorder.scripts, "the askpass helper must have been written"
    for script in recorder.scripts:
        assert FAKE_TEAM_GITHUB_TOKEN not in script
    token_path = Path(recorder.git_envs()[0]["PIPELINE_GIT_TOKEN_FILE"])
    assert not token_path.exists()


def test_team_token_file_is_removed_after_a_failed_clone(
    tmp_path: Path, recorder: _Recorder, seam: _Seam
) -> None:
    recorder.fail = True
    seam.give(TEAM, github_token=FAKE_TEAM_GITHUB_TOKEN)

    with bind_namespace(TEAM), pytest.raises(RepoCloneError):
        ensure_clone(GITHUB_URL, environ=_env(tmp_path / "repos"))

    assert recorder.token_modes, "the team token file must have been offered to git"
    token_path = Path(recorder.git_envs()[0]["PIPELINE_GIT_TOKEN_FILE"])
    assert not token_path.exists()


# --- deny by default -------------------------------------------------------------


def test_unexpected_seam_error_propagates_and_no_git_command_runs(
    tmp_path: Path, recorder: _Recorder, seam: _Seam
) -> None:
    seam.error = RuntimeError("seam unavailable")

    with bind_namespace(TEAM), pytest.raises(RuntimeError, match="seam unavailable"):
        ensure_clone(GITHUB_URL, environ=_env(tmp_path / "repos"))

    assert recorder.calls == []


# --- a failed first read does not back off the other team -----------------------

REPO_URL = "https://github.com/a/new"


@pytest.fixture()
def read_clone(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every first-read clone attempt fails; records the URL of each attempt."""
    calls: list[str] = []

    def failing_clone(url, environ=None, timeout=600):
        calls.append(url)
        raise RepoCloneError("git clone failed")

    monkeypatch.setattr(repo_clone, "ensure_clone", failing_clone)
    return calls


@pytest.fixture()
def read_clock(monkeypatch: pytest.MonkeyPatch) -> types.SimpleNamespace:
    clock = types.SimpleNamespace(now=1000.0)
    monkeypatch.setattr(repo_read_access, "_clock", lambda: clock.now)
    repo_read_access._FAILED_AT.clear()
    return clock


@pytest.fixture()
def read_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root = tmp_path / "repos"
    root.mkdir()
    monkeypatch.setenv("PIPELINE_REPOS_ROOT", str(root))
    monkeypatch.delenv("PIPELINE_REPO_URL_HOSTS", raising=False)
    monkeypatch.delenv("PIPELINE_REPO_URL_ALLOW_FILE", raising=False)
    monkeypatch.delenv(access_hooks.ACCESS_HOOK_PLUGIN_ENV, raising=False)
    monkeypatch.setattr(access_hooks, "append_host_audit", lambda **kwargs: None)
    allow_all = types.SimpleNamespace(
        check=lambda namespace, repo, action, risk: AccessDecision(
            allowed=True, reason="ok"
        )
    )
    monkeypatch.setattr(access_hooks, "_hook", lambda: allow_all)


def test_failed_first_read_for_one_team_does_not_back_off_another_team(
    read_env: None, read_clone: list[str], read_clock: types.SimpleNamespace
) -> None:
    with bind_namespace("acme/a"):
        repo_read_access.read_root_kwargs(REPO_URL)
    assert read_clone == [REPO_URL]

    with bind_namespace("acme/b"):
        repo_read_access.read_root_kwargs(REPO_URL)
    assert read_clone == [REPO_URL, REPO_URL], "team b must get its own attempt"

    read_clock.now += 10
    with bind_namespace("acme/a"):
        repo_read_access.read_root_kwargs(REPO_URL)
    assert read_clone == [REPO_URL, REPO_URL], (
        "team a is still backed off for 60 seconds"
    )
