"""Clone tokens are offered only to the forge they belong to.

ensure_clone must never hand the operator's GitHub token to a GitLab host (or
the reverse). These tests drive ensure_clone with git faked, the same way
test_repo_clone.py does, and run the generated GIT_ASKPASS helper for real to
see which username and secret it answers.
"""

from __future__ import annotations

import subprocess
import types
from pathlib import Path

import pytest

from pipeline import repo_clone
from pipeline.repo_clone import RepoCloneError, ensure_clone

FAKE_GITHUB_TOKEN = "ghp_FAKE_GITHUB_TOKEN_VALUE"
FAKE_GITLAB_TOKEN = "glpat_FAKE_GITLAB_TOKEN_VALUE"
_ALL_TOKENS = (FAKE_GITHUB_TOKEN, FAKE_GITLAB_TOKEN)
_HOSTS = "github.com,gitlab.com"


def _token(tmp_path: Path, name: str, value: str, mode: int = 0o600) -> Path:
    path = tmp_path / name
    path.write_text(f"{value}\n")
    path.chmod(mode)
    return path


def _env(root: Path, **extra: str) -> dict[str, str]:
    env = {"PIPELINE_REPOS_ROOT": str(root), "PIPELINE_REPO_URL_HOSTS": _HOSTS}
    env.update(extra)
    return env


class _Recorder:
    """Fake git: records each child env and answers every call with success.

    For each call it also runs the GIT_ASKPASS helper the way git would, once
    asking for a username and once for a password, and keeps both answers.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[list[str], dict[str, str]]] = []
        self.answers: list[dict[str, str]] = []

    def run(self, argv, **kwargs):
        child_env = dict(kwargs.get("env") or {})
        self.calls.append((list(argv), child_env))
        if "GIT_ASKPASS" in child_env:
            script = child_env["GIT_ASKPASS"]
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
        return subprocess.CompletedProcess(argv, 0, stdout="deadbeef" * 5, stderr="")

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


@pytest.fixture()
def recorder(monkeypatch: pytest.MonkeyPatch) -> _Recorder:
    fake = _Recorder()
    monkeypatch.setattr(repo_clone, "subprocess", fake.fake_subprocess())
    return fake


# --- a GitLab host never receives the GitHub token file -------------------


def test_gitlab_clone_is_not_offered_the_github_token_file(
    tmp_path: Path, recorder: _Recorder
) -> None:
    github_token = _token(tmp_path, "github-token", FAKE_GITHUB_TOKEN)
    env = _env(tmp_path / "repos", PIPELINE_GIT_TOKEN_FILE=str(github_token))

    ensure_clone("https://gitlab.com/o/r", environ=env)

    assert recorder.calls, "git must still run without a token"
    for child_env in recorder.git_envs():
        assert "PIPELINE_GIT_TOKEN_FILE" not in child_env
        assert child_env["GIT_TERMINAL_PROMPT"] == "0"
    for answers in recorder.answers:
        assert FAKE_GITHUB_TOKEN not in answers["password"]


def test_github_clone_is_offered_the_github_token_file_as_x_access_token(
    tmp_path: Path, recorder: _Recorder
) -> None:
    github_token = _token(tmp_path, "github-token", FAKE_GITHUB_TOKEN)
    env = _env(tmp_path / "repos", PIPELINE_GIT_TOKEN_FILE=str(github_token))

    ensure_clone("https://github.com/o/r", environ=env)

    for child_env in recorder.git_envs():
        assert child_env["PIPELINE_GIT_TOKEN_FILE"] == str(github_token)
        assert child_env["PIPELINE_GIT_ASKPASS_USER"] == "x-access-token"
    for answers in recorder.answers:
        assert answers == {"username": "x-access-token", "password": FAKE_GITHUB_TOKEN}


# --- PIPELINE_GITLAB_TOKEN_FILE ------------------------------------------


def test_gitlab_clone_is_offered_the_gitlab_token_file_as_oauth2(
    tmp_path: Path, recorder: _Recorder
) -> None:
    gitlab_token = _token(tmp_path, "gitlab-token", FAKE_GITLAB_TOKEN)
    env = _env(tmp_path / "repos", PIPELINE_GITLAB_TOKEN_FILE=str(gitlab_token))

    ensure_clone("https://gitlab.com/o/r", environ=env)

    for child_env in recorder.git_envs():
        assert child_env["PIPELINE_GIT_TOKEN_FILE"] == str(gitlab_token)
        assert child_env["PIPELINE_GIT_ASKPASS_USER"] == "oauth2"
    for answers in recorder.answers:
        assert answers == {"username": "oauth2", "password": FAKE_GITLAB_TOKEN}


def test_gitlab_token_file_is_not_offered_to_a_github_clone(
    tmp_path: Path, recorder: _Recorder
) -> None:
    gitlab_token = _token(tmp_path, "gitlab-token", FAKE_GITLAB_TOKEN)
    env = _env(tmp_path / "repos", PIPELINE_GITLAB_TOKEN_FILE=str(gitlab_token))

    ensure_clone("https://github.com/o/r", environ=env)

    for child_env in recorder.git_envs():
        assert "PIPELINE_GIT_TOKEN_FILE" not in child_env


def test_host_listed_in_gitlab_hosts_follows_the_gitlab_rules(
    tmp_path: Path, recorder: _Recorder
) -> None:
    gitlab_token = _token(tmp_path, "gitlab-token", FAKE_GITLAB_TOKEN)
    github_token = _token(tmp_path, "github-token", FAKE_GITHUB_TOKEN)
    env = _env(
        tmp_path / "repos",
        PIPELINE_REPO_URL_HOSTS="github.com,git.acme.example",
        PIPELINE_GITLAB_HOSTS="git.acme.example",
        PIPELINE_GIT_TOKEN_FILE=str(github_token),
        PIPELINE_GITLAB_TOKEN_FILE=str(gitlab_token),
    )

    ensure_clone("https://git.acme.example/o/r", environ=env)

    for child_env in recorder.git_envs():
        assert child_env["PIPELINE_GIT_TOKEN_FILE"] == str(gitlab_token)
        assert child_env["PIPELINE_GIT_ASKPASS_USER"] == "oauth2"


# --- PIPELINE_FORGE=gitlab compatibility exception -----------------------


def test_forge_gitlab_offers_git_token_file_to_gitlab_only_as_oauth2(
    tmp_path: Path, recorder: _Recorder
) -> None:
    shared_token = _token(tmp_path, "shared-token", FAKE_GITLAB_TOKEN)
    env = _env(
        tmp_path / "repos",
        PIPELINE_FORGE="gitlab",
        PIPELINE_GIT_TOKEN_FILE=str(shared_token),
    )

    ensure_clone("https://gitlab.com/o/r", environ=env)
    gitlab_envs = recorder.git_envs()
    recorder.calls.clear()
    recorder.answers.clear()
    ensure_clone("https://github.com/o/r", environ=env)

    for child_env in gitlab_envs:
        assert child_env["PIPELINE_GIT_TOKEN_FILE"] == str(shared_token)
        assert child_env["PIPELINE_GIT_ASKPASS_USER"] == "oauth2"
    for child_env in recorder.git_envs():
        assert "PIPELINE_GIT_TOKEN_FILE" not in child_env
    for answers in recorder.answers:
        assert FAKE_GITLAB_TOKEN not in answers["password"]


# --- the askpass helper answers exactly what it should -------------------


def test_askpass_helper_prints_username_and_secret_without_embedding_either(
    tmp_path: Path, recorder: _Recorder
) -> None:
    gitlab_token = _token(tmp_path, "gitlab-token", FAKE_GITLAB_TOKEN)
    env = _env(tmp_path / "repos", PIPELINE_GITLAB_TOKEN_FILE=str(gitlab_token))

    ensure_clone("https://gitlab.com/o/r", environ=env)

    assert recorder.answers, "git must have asked the helper"
    assert recorder.answers[0] == {"username": "oauth2", "password": FAKE_GITLAB_TOKEN}


# --- negative: group-readable GitLab token file ---------------------------


def test_group_readable_gitlab_token_file_is_refused_for_a_gitlab_clone(
    tmp_path: Path, recorder: _Recorder
) -> None:
    loose = _token(tmp_path, "gitlab-token", FAKE_GITLAB_TOKEN, mode=0o640)
    env = _env(tmp_path / "repos", PIPELINE_GITLAB_TOKEN_FILE=str(loose))

    with pytest.raises(RepoCloneError) as excinfo:
        ensure_clone("https://gitlab.com/o/r", environ=env)

    message = str(excinfo.value)
    assert "PIPELINE_GITLAB_TOKEN_FILE" in message
    assert str(loose) not in message
    assert FAKE_GITLAB_TOKEN not in message
    assert recorder.calls == [], "git must not run when the token file is refused"


def test_group_readable_gitlab_token_file_is_ignored_for_a_github_clone(
    tmp_path: Path, recorder: _Recorder
) -> None:
    loose = _token(tmp_path, "gitlab-token", FAKE_GITLAB_TOKEN, mode=0o640)
    env = _env(tmp_path / "repos", PIPELINE_GITLAB_TOKEN_FILE=str(loose))

    ensure_clone("https://github.com/o/r", environ=env)

    assert recorder.calls, "a GitHub clone must not validate the GitLab file"
    for child_env in recorder.git_envs():
        assert "PIPELINE_GIT_TOKEN_FILE" not in child_env


def test_token_values_never_reach_argv_or_non_path_env_values(
    tmp_path: Path, recorder: _Recorder
) -> None:
    github_token = _token(tmp_path, "github-token", FAKE_GITHUB_TOKEN)
    gitlab_token = _token(tmp_path, "gitlab-token", FAKE_GITLAB_TOKEN)
    env = _env(
        tmp_path / "repos",
        PIPELINE_GIT_TOKEN_FILE=str(github_token),
        PIPELINE_GITLAB_TOKEN_FILE=str(gitlab_token),
    )

    ensure_clone("https://gitlab.com/o/r", environ=env)
    ensure_clone("https://github.com/o/r", environ=env)

    for argv, child_env in recorder.calls:
        assert not any(token in " ".join(argv) for token in _ALL_TOKENS)
        for key, value in child_env.items():
            if key == "PIPELINE_GIT_TOKEN_FILE":
                continue
            assert not any(token in value for token in _ALL_TOKENS), key
