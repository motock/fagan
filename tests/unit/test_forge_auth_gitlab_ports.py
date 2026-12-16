"""A team GitLab origin with a port is judged by the allow-list's ``host:port`` form.

``forge_auth`` reads the same ``PIPELINE_REPO_URL_HOSTS`` reader as the clone
path. The credential seam is stubbed; no test makes a network call.
"""

import pytest

from app.credentials import CredentialMissing, CredentialRef
from pipeline import forge_auth
from pipeline.actor import bind_namespace

TEAM = "acme/web"
TEAM_GITLAB_TOKEN = "team-gitlab-token-for-tests"
ORIGIN = "https://code.acme.com:8443"


def _stub(values):
    def _resolve(ref: CredentialRef, **_kwargs):
        try:
            return values[(ref.purpose, ref.name)]
        except KeyError:
            raise CredentialMissing(ref.name) from None

    return _resolve


def _team_env(monkeypatch, allow_list: str) -> dict[str, str]:
    monkeypatch.setenv("PIPELINE_REPO_URL_HOSTS", allow_list)
    monkeypatch.setattr(
        forge_auth,
        "resolve_for_injection",
        _stub(
            {
                ("forge", "gitlab_token"): TEAM_GITLAB_TOKEN,
                ("forge", "gitlab_base_url"): ORIGIN,
            }
        ),
    )
    with bind_namespace(TEAM):
        return forge_auth.env_kw({})["env"]


def test_team_origin_with_listed_port_gets_gitlab_values(monkeypatch):
    env = _team_env(monkeypatch, "github.com,code.acme.com:8443")
    assert env["GITLAB_TOKEN"] == TEAM_GITLAB_TOKEN
    assert env["GITLAB_HOST"] == ORIGIN


def test_team_origin_with_only_the_bare_host_listed_gets_no_gitlab_values(monkeypatch):
    env = _team_env(monkeypatch, "github.com,code.acme.com")
    assert "GITLAB_TOKEN" not in env
    assert "GITLAB_HOST" not in env


@pytest.mark.parametrize("allow_list", ["code.acme.com:9443", "code.acme.com:08443"])
def test_team_origin_with_a_different_or_malformed_entry_gets_no_gitlab_values(
    monkeypatch, allow_list
):
    env = _team_env(monkeypatch, f"github.com,{allow_list}")
    assert "GITLAB_TOKEN" not in env
    assert "GITLAB_HOST" not in env
