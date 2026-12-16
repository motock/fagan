"""The git child environment carries the operator CA for listed forge hosts.

``PIPELINE_FORGE_CA_FILE`` and ``PIPELINE_FORGE_CA_HOSTS`` become
``http.https://<host>/.sslCAInfo`` pairs in ``GIT_CONFIG_COUNT`` form, because
the child environment ignores the global config by design. A misconfiguration
is refused before any git process starts.
"""

import subprocess
from pathlib import Path

import pytest

from pipeline import repo_clone
from pipeline.repo_clone import RepoCloneError

CERT = (
    "-----BEGIN CERTIFICATE-----\nMIIBszCCAVmgAwIBAgIUTEST\n-----END CERTIFICATE-----\n"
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


def test_child_env_carries_the_sslcainfo_pairs(
    monkeypatch: pytest.MonkeyPatch, ca_path: Path
) -> None:
    monkeypatch.setenv("PIPELINE_FORGE_CA_FILE", str(ca_path))
    monkeypatch.setenv("PIPELINE_FORGE_CA_HOSTS", "code.acme.com,git.acme.com:8443")

    env = repo_clone._child_env()

    assert env["GIT_CONFIG_COUNT"] == "2"
    assert env["GIT_CONFIG_KEY_0"] == "http.https://code.acme.com/.sslCAInfo"
    assert env["GIT_CONFIG_VALUE_0"] == str(ca_path)
    assert env["GIT_CONFIG_KEY_1"] == "http.https://git.acme.com:8443/.sslCAInfo"
    assert env["GIT_CONFIG_VALUE_1"] == str(ca_path)


def test_child_env_adds_no_config_count_when_unset() -> None:
    env = repo_clone._child_env()

    assert "GIT_CONFIG_COUNT" not in env
    assert not any(name.startswith("GIT_CONFIG_KEY_") for name in env)


def test_child_env_keeps_global_config_neutralised_with_a_ca(
    monkeypatch: pytest.MonkeyPatch, ca_path: Path
) -> None:
    monkeypatch.setenv("PIPELINE_FORGE_CA_FILE", str(ca_path))
    monkeypatch.setenv("PIPELINE_FORGE_CA_HOSTS", "code.acme.com")

    env = repo_clone._child_env()

    assert env["GIT_CONFIG_GLOBAL"] == "/dev/null"
    assert env["GIT_CONFIG_SYSTEM"] == "/dev/null"


@pytest.mark.parametrize(
    ("file_set", "hosts"),
    [(False, "code.acme.com"), (True, None)],
    ids=["hosts-without-file", "file-without-hosts"],
)
def test_misconfigured_ca_refuses_the_clone_before_any_git_call(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    ca_path: Path,
    file_set: bool,
    hosts: str | None,
) -> None:
    if file_set:
        monkeypatch.setenv("PIPELINE_FORGE_CA_FILE", str(ca_path))
    if hosts is not None:
        monkeypatch.setenv("PIPELINE_FORGE_CA_HOSTS", hosts)
    calls: list[object] = []

    def _record(*args: object, **kwargs: object) -> None:
        calls.append(args)
        raise AssertionError("git must not run for a misconfigured CA")

    monkeypatch.setattr(subprocess, "run", _record)
    environ = {
        "PIPELINE_REPOS_ROOT": str(tmp_path / "repos"),
        "PIPELINE_REPO_URL_HOSTS": "code.acme.com",
    }

    with pytest.raises(RepoCloneError) as excinfo:
        repo_clone.ensure_clone("https://code.acme.com/acme/widget", environ=environ)

    assert calls == []
    assert "PIPELINE_FORGE_CA" in str(excinfo.value)
    assert str(ca_path) not in str(excinfo.value)
