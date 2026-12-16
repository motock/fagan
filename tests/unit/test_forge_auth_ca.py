"""The team forge environment carries the operator CA pairs after its credentials.

A team's pipeline-side git commands must trust the same self-managed GitLab CA
the clone path does. The pairs are appended after the credential helper pairs
so the existing ``GIT_CONFIG_COUNT`` ordering holds. The default namespace gets
no environment of its own, so it stays on the operator's git config.
"""

from pathlib import Path

import pytest

from pipeline import forge_auth
from pipeline.actor import bind_namespace

TEAM = "acme/web"
TEAM_TOKEN = "team-token-for-tests"
CERT = (
    "-----BEGIN CERTIFICATE-----\nMIIBszCCAVmgAwIBAgIUTEST\n-----END CERTIFICATE-----\n"
)


@pytest.fixture
def seam(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        forge_auth, "resolve_for_injection", lambda _ref, **_kwargs: TEAM_TOKEN
    )


@pytest.fixture
def ca_path(tmp_path: Path) -> Path:
    path = tmp_path / "acme-ca.pem"
    path.write_text(CERT, encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def _no_ambient_ca(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PIPELINE_FORGE_CA_FILE", raising=False)
    monkeypatch.delenv("PIPELINE_FORGE_CA_HOSTS", raising=False)


def test_team_env_appends_the_ca_pairs_after_the_credential_pairs(
    seam: None, monkeypatch: pytest.MonkeyPatch, ca_path: Path
) -> None:
    monkeypatch.setenv("PIPELINE_FORGE_CA_FILE", str(ca_path))
    monkeypatch.setenv("PIPELINE_FORGE_CA_HOSTS", "code.acme.com")

    with bind_namespace(TEAM):
        env = forge_auth.env_kw({})["env"]

    assert env["GIT_CONFIG_COUNT"] == "3"
    assert env["GIT_CONFIG_KEY_0"] == "credential.helper"
    assert env["GIT_CONFIG_KEY_1"] == "credential.https://github.com.helper"
    assert env["GIT_CONFIG_KEY_2"] == "http.https://code.acme.com/.sslCAInfo"
    assert env["GIT_CONFIG_VALUE_2"] == str(ca_path)


def test_team_env_keeps_the_count_when_the_ca_is_unset(seam: None) -> None:
    with bind_namespace(TEAM):
        env = forge_auth.env_kw({})["env"]

    assert env["GIT_CONFIG_COUNT"] == "2"
    assert not any(value.endswith(".sslCAInfo") for value in env.values())


def test_default_namespace_stays_empty_with_a_ca_configured(
    monkeypatch: pytest.MonkeyPatch, ca_path: Path
) -> None:
    monkeypatch.setenv("PIPELINE_FORGE_CA_FILE", str(ca_path))
    monkeypatch.setenv("PIPELINE_FORGE_CA_HOSTS", "code.acme.com")

    with bind_namespace("default"):
        assert forge_auth.env_kw() == {}
