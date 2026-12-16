"""Tests for the team GitLab forge environment in ``pipeline/forge_auth``.

A team namespace's GitLab commands run with the team's own token and host and
never with the operator's GitLab variables or glab login. The credential seam
is stubbed at ``forge_auth.resolve_for_injection``; no test makes a network
call or runs a real glab, gh or git remote. The only subprocess is a local
``git credential fill`` against the team's helper, with no remote involved.
"""

import logging
import os
import shutil
import subprocess

import pytest

from app.credentials import CredentialMissing, CredentialRef
from pipeline import execution, forge_auth
from pipeline.actor import bind_namespace

TEAM = "acme/web"
TEAM_GH_TOKEN = "team-gh-token-for-tests"
TEAM_GITLAB_TOKEN = "team-gitlab-token-for-tests"
ORIGIN = "https://code.acme.com"
ALLOW_ACME = "github.com,code.acme.com"
OPERATOR_VALUES = {
    "GITLAB_TOKEN": "operator-gitlab-token",
    "GLAB_TOKEN": "operator-glab-token",
    "CI_JOB_TOKEN": "operator-ci-job-token",
    "GITLAB_HOST": "https://operator.gitlab.example",
    "GL_HOST": "operator.gitlab.example",
    "GITLAB_URI": "https://operator.gitlab.example",
    "GITLAB_API_HOST": "operator.gitlab.example",
}


def _seam(values):
    """Return a stub seam answering from ``values`` keyed by (purpose, name).

    Every reference it is asked for is recorded; an unknown reference is
    ``CredentialMissing``, as the real seam answers for an unset credential.
    """
    asked = []

    def _stub(ref, **_kwargs):
        asked.append(ref)
        try:
            return values[(ref.purpose, ref.name)]
        except KeyError:
            raise CredentialMissing("credential_missing") from None

    return _stub, asked


def _team_values(origin=ORIGIN):
    values = {
        ("forge", "github_token"): TEAM_GH_TOKEN,
        ("forge", "gitlab_token"): TEAM_GITLAB_TOKEN,
    }
    if origin is not None:
        values[("forge", "gitlab_base_url")] = origin
    return values


@pytest.fixture
def allow_hosts(monkeypatch):
    monkeypatch.setenv("PIPELINE_REPO_URL_HOSTS", ALLOW_ACME)


@pytest.fixture
def operator_gitlab(monkeypatch, tmp_path):
    """Operator GitLab variables and a glab config dir holding a stored token."""
    for name, value in OPERATOR_VALUES.items():
        monkeypatch.setenv(name, value)
    operator_dir = tmp_path / "operator-glab"
    operator_dir.mkdir()
    (operator_dir / "config.yml").write_text(
        "hosts:\n  operator.gitlab.example:\n    token: operator-stored-login\n"
    )
    monkeypatch.setenv("GLAB_CONFIG_DIR", str(operator_dir))
    return operator_dir


def _team_env(monkeypatch, values, base=None):
    stub, asked = _seam(values)
    monkeypatch.setattr(forge_auth, "resolve_for_injection", stub)
    with bind_namespace(TEAM):
        return forge_auth.env_kw({} if base is None else base)["env"], asked


def test_team_with_gitlab_credentials_gets_its_token_and_origin(monkeypatch, allow_hosts):
    env, _ = _team_env(monkeypatch, _team_values())
    assert env["GITLAB_TOKEN"] == TEAM_GITLAB_TOKEN
    assert env["GITLAB_HOST"] == ORIGIN
    assert env["GH_TOKEN"] == TEAM_GH_TOKEN


def test_team_glab_config_dir_is_an_empty_dir_apart_from_the_gh_one(
    monkeypatch, allow_hosts
):
    env, _ = _team_env(monkeypatch, _team_values())
    assert os.path.isdir(env["GLAB_CONFIG_DIR"])
    assert os.listdir(env["GLAB_CONFIG_DIR"]) == []
    assert env["GLAB_CONFIG_DIR"] != env["GH_CONFIG_DIR"]


def test_team_gitlab_helper_is_the_third_config_pair_for_the_origin(
    monkeypatch, allow_hosts
):
    env, _ = _team_env(monkeypatch, _team_values())
    assert env["GIT_CONFIG_COUNT"] == "3"
    assert env["GIT_CONFIG_KEY_2"] == "credential.https://code.acme.com.helper"
    helper = env["GIT_CONFIG_VALUE_2"]
    assert "$GITLAB_TOKEN" in helper
    assert TEAM_GITLAB_TOKEN not in helper


def test_git_credential_fill_answers_the_team_token_for_its_origin(
    monkeypatch, allow_hosts, tmp_path
):
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    env, _ = _team_env(monkeypatch, _team_values(), base={
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
    })
    result = subprocess.run(
        ["git", "credential", "fill"],
        input="protocol=https\nhost=code.acme.com\n\n",
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env=env,
        timeout=30,
        check=True,
    )
    assert "username=oauth2" in result.stdout
    assert f"password={TEAM_GITLAB_TOKEN}" in result.stdout


def test_missing_gitlab_base_url_defaults_to_gitlab_com(monkeypatch):
    monkeypatch.setenv("PIPELINE_REPO_URL_HOSTS", "github.com,gitlab.com")
    env, _ = _team_env(monkeypatch, _team_values(origin=None))
    assert env["GITLAB_HOST"] == "https://gitlab.com"
    assert env["GITLAB_TOKEN"] == TEAM_GITLAB_TOKEN


def test_team_asks_the_seam_for_gitlab_token_and_origin_in_order(monkeypatch, allow_hosts):
    _, asked = _team_env(monkeypatch, _team_values())
    assert asked == [
        CredentialRef("forge", "github_token", namespace=TEAM),
        CredentialRef("forge", "gitlab_token", namespace=TEAM),
        CredentialRef("forge", "gitlab_base_url", namespace=TEAM),
    ]


def test_operator_gitlab_variables_are_absent_with_a_team_credential(
    monkeypatch, allow_hosts, operator_gitlab
):
    env, _ = _team_env(monkeypatch, _team_values(), base=dict(os.environ))
    for name, value in OPERATOR_VALUES.items():
        assert env.get(name) != value
    assert env["GITLAB_TOKEN"] == TEAM_GITLAB_TOKEN
    assert env["GITLAB_HOST"] == ORIGIN


def test_operator_gitlab_variables_are_absent_without_a_team_credential(
    monkeypatch, operator_gitlab
):
    env, _ = _team_env(monkeypatch, {}, base=dict(os.environ))
    for name in OPERATOR_VALUES:
        assert name not in env


def test_operator_glab_config_dir_is_not_reachable_from_a_team(
    monkeypatch, allow_hosts, operator_gitlab
):
    env, _ = _team_env(monkeypatch, _team_values(), base=dict(os.environ))
    assert env["GLAB_CONFIG_DIR"] != str(operator_gitlab)
    assert os.listdir(env["GLAB_CONFIG_DIR"]) == []


def test_default_namespace_never_asks_the_seam_for_gitlab(monkeypatch, operator_gitlab):
    stub, asked = _seam(_team_values())
    monkeypatch.setattr(forge_auth, "resolve_for_injection", stub)
    base = dict(os.environ)
    with bind_namespace("default"):
        assert forge_auth.env_kw(base) == {"env": base}
    assert asked == []


def test_origin_not_on_the_allow_list_gives_no_gitlab_values(
    monkeypatch, caplog
):
    monkeypatch.setenv("PIPELINE_REPO_URL_HOSTS", "github.com")
    with caplog.at_level(logging.WARNING, logger="pipeline.forge_auth"):
        env, _ = _team_env(monkeypatch, _team_values())
    assert "GITLAB_TOKEN" not in env
    assert "GITLAB_HOST" not in env
    assert env["GH_TOKEN"] == TEAM_GH_TOKEN
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "team gitlab origin unusable" in warnings[0].getMessage()
    assert ORIGIN not in warnings[0].getMessage()


def test_origin_on_the_allow_list_gives_gitlab_values(monkeypatch, allow_hosts, caplog):
    with caplog.at_level(logging.WARNING, logger="pipeline.forge_auth"):
        env, _ = _team_env(monkeypatch, _team_values())
    assert env["GITLAB_HOST"] == ORIGIN
    assert [r for r in caplog.records if r.levelno == logging.WARNING] == []


@pytest.mark.parametrize(
    "origin",
    [
        "http://code.acme.com",
        "https://user:pw@code.acme.com",
        "https://code.acme.com/group",
        "https://code.acme.com?x=1",
        "https://code.acme.com#frag",
        "https://code.acme.com:0",
        "https://code.acme.com:70000",
        "https://code.acme.com:",
        "code.acme.com",
        "",
    ],
)
def test_unusable_origin_fails_closed_with_one_warning(
    monkeypatch, allow_hosts, caplog, origin
):
    with caplog.at_level(logging.WARNING, logger="pipeline.forge_auth"):
        env, _ = _team_env(monkeypatch, _team_values(origin=origin))
    assert "GITLAB_TOKEN" not in env
    assert "GITLAB_HOST" not in env
    assert env["GH_TOKEN"] == TEAM_GH_TOKEN
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "team gitlab origin unusable" in warnings[0].getMessage()
    assert "code.acme.com" not in caplog.text


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("https://code.acme.com", "https://code.acme.com"),
        ("https://code.acme.com/", "https://code.acme.com"),
        ("https://Code.Acme.COM", "https://code.acme.com"),
        ("https://code.acme.com:443", "https://code.acme.com"),
        ("https://code.acme.com:8443", "https://code.acme.com:8443"),
        ("https://203.0.113.7", "https://203.0.113.7"),
        ("https://[2001:db8::1]:8443", "https://[2001:db8::1]:8443"),
    ],
)
def test_parse_gitlab_origin_normalises_a_plain_origin(value, expected):
    assert forge_auth.parse_gitlab_origin(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "http://code.acme.com",
        "https://user:pw@code.acme.com",
        "https://user@code.acme.com",
        "https://code.acme.com/group",
        "https://code.acme.com//",
        "https://code.acme.com?x=1",
        "https://code.acme.com#frag",
        "https://code.acme.com:0",
        "https://code.acme.com:65536",
        "https://code.acme.com:port",
        "https://code.acme.com:",
        "https://[2001:db8::1",
        "https://[code.acme.com]",
        "https://-bad.acme.com",
        "https://bad-.acme.com",
        "https://code..acme.com",
        "https://code acme.com",
        "code.acme.com",
        "",
        " https://code.acme.com",
    ],
)
def test_parse_gitlab_origin_refuses_anything_else(value):
    assert forge_auth.parse_gitlab_origin(value) is None


def test_parse_gitlab_origin_refuses_a_non_string():
    # The seam is a plugin boundary, so a non-str reply must be refused, not raise.
    assert forge_auth.parse_gitlab_origin(None) is None


def test_operator_gitlab_host_never_reaches_a_default_namespace_agent(
    monkeypatch, operator_gitlab
):
    with bind_namespace("default"):
        env = execution._local_agent_env(dict(os.environ))
    for name in OPERATOR_VALUES:
        assert name not in env


def test_team_agent_env_carries_its_gitlab_values_and_no_operator_values(
    monkeypatch, allow_hosts, operator_gitlab
):
    stub, _ = _seam(_team_values())
    monkeypatch.setattr(forge_auth, "resolve_for_injection", stub)
    with bind_namespace(TEAM):
        env = execution._local_agent_env(dict(os.environ))
    assert env["GH_TOKEN"] == TEAM_GH_TOKEN
    assert env["GITLAB_TOKEN"] == TEAM_GITLAB_TOKEN
    assert env["GITLAB_HOST"] == ORIGIN
    for name, value in OPERATOR_VALUES.items():
        assert env.get(name) != value


def test_team_agent_env_without_credentials_carries_no_forge_values(
    monkeypatch, allow_hosts, operator_gitlab
):
    stub, _ = _seam({})
    monkeypatch.setattr(forge_auth, "resolve_for_injection", stub)
    with bind_namespace(TEAM):
        env = execution._local_agent_env(dict(os.environ))
    for name in ("GH_TOKEN", "GITLAB_TOKEN", "GITLAB_HOST"):
        assert name not in env
    for name in OPERATOR_VALUES:
        assert name not in env
