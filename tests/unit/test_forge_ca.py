"""Tests for ``pipeline/forge_ca``: the operator CA for self-managed forge hosts.

``PIPELINE_FORGE_CA_FILE`` names a PEM bundle and ``PIPELINE_FORGE_CA_HOSTS``
lists the hosts that bundle is trusted for. Both are read from the environment
passed in, and every misconfiguration raises ``ValueError`` naming only the
variable, never the path or the entry.
"""

from pathlib import Path

import pytest

from pipeline import forge_ca

CERT = (
    "-----BEGIN CERTIFICATE-----\nMIIBszCCAVmgAwIBAgIUTEST\n-----END CERTIFICATE-----\n"
)


@pytest.fixture
def ca_path(tmp_path: Path) -> Path:
    path = tmp_path / "acme-ca.pem"
    path.write_text(CERT, encoding="utf-8")
    return path


def _env(ca: object = None, hosts: str | None = None) -> dict[str, str]:
    env: dict[str, str] = {}
    if ca is not None:
        env["PIPELINE_FORGE_CA_FILE"] = str(ca)
    if hosts is not None:
        env["PIPELINE_FORGE_CA_HOSTS"] = hosts
    return env


# --- ca_file -----------------------------------------------------------------


def test_ca_file_returns_the_path_of_a_pem_bundle(ca_path: Path) -> None:
    assert forge_ca.ca_file(_env(ca_path)) == ca_path


def test_ca_file_is_none_when_unset_or_empty() -> None:
    assert forge_ca.ca_file({}) is None
    assert forge_ca.ca_file({"PIPELINE_FORGE_CA_FILE": ""}) is None


@pytest.mark.parametrize("relative", ["acme-ca.pem", "./acme-ca.pem"])
def test_ca_file_refuses_a_relative_path(ca_path: Path, relative: str) -> None:
    with pytest.raises(ValueError) as excinfo:
        forge_ca.ca_file({"PIPELINE_FORGE_CA_FILE": relative})
    assert str(excinfo.value) == (
        "PIPELINE_FORGE_CA_FILE must name a readable PEM certificate bundle"
    )


def test_ca_file_refuses_a_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="readable PEM certificate bundle"):
        forge_ca.ca_file(_env(tmp_path / "absent.pem"))


def test_ca_file_refuses_a_directory(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="readable PEM certificate bundle"):
        forge_ca.ca_file(_env(tmp_path))


def test_ca_file_refuses_a_file_without_a_certificate(tmp_path: Path) -> None:
    path = tmp_path / "not-a-cert.pem"
    path.write_text("just some text\n", encoding="utf-8")
    with pytest.raises(ValueError, match="readable PEM certificate bundle"):
        forge_ca.ca_file(_env(path))


def test_ca_file_error_names_neither_the_path_nor_the_content(tmp_path: Path) -> None:
    path = tmp_path / "secret-location.pem"
    with pytest.raises(ValueError) as excinfo:
        forge_ca.ca_file(_env(path))
    assert "secret-location" not in str(excinfo.value)
    assert str(tmp_path) not in str(excinfo.value)


# --- ca_hosts ----------------------------------------------------------------


def test_ca_hosts_keeps_order_and_ports() -> None:
    hosts = forge_ca.ca_hosts(_env(hosts="code.acme.com,git.acme.com:8443"))
    assert hosts == ("code.acme.com", "git.acme.com:8443")


def test_ca_hosts_lowercases_and_deduplicates() -> None:
    hosts = forge_ca.ca_hosts(
        _env(hosts="Code.Acme.com, code.acme.com ,CODE.acme.com:443")
    )
    assert hosts == ("code.acme.com", "code.acme.com:443")


def test_ca_hosts_is_empty_when_unset() -> None:
    assert forge_ca.ca_hosts({}) == ()
    assert forge_ca.ca_hosts({"PIPELINE_FORGE_CA_HOSTS": ""}) == ()


@pytest.mark.parametrize(
    "entry",
    [
        "https://code.acme.com",
        "code.acme.com:0",
        "code.acme.com:65536",
        "code.acme.com:08443",
        "code.acme.com/x",
        "code.acme.com:",
        "code.acme.com,,git.acme.com",
        "user@code.acme.com",
        "*.acme.com",
    ],
)
def test_ca_hosts_refuses_a_malformed_entry_naming_only_the_variable(
    entry: str,
) -> None:
    with pytest.raises(ValueError) as excinfo:
        forge_ca.ca_hosts(_env(hosts=f"git.acme.com,{entry}"))
    message = str(excinfo.value)
    assert "PIPELINE_FORGE_CA_HOSTS" in message
    assert entry not in message


# --- git_ca_config -----------------------------------------------------------


def test_git_ca_config_emits_one_sslcainfo_pair_per_host(ca_path: Path) -> None:
    pairs = forge_ca.git_ca_config(_env(ca_path, "code.acme.com,git.acme.com:8443"))
    assert pairs == [
        ("http.https://code.acme.com/.sslCAInfo", str(ca_path)),
        ("http.https://git.acme.com:8443/.sslCAInfo", str(ca_path)),
    ]


def test_git_ca_config_is_empty_when_both_are_unset() -> None:
    assert forge_ca.git_ca_config({}) == []


def test_git_ca_config_refuses_hosts_without_a_file() -> None:
    with pytest.raises(ValueError) as excinfo:
        forge_ca.git_ca_config(_env(hosts="code.acme.com"))
    assert "PIPELINE_FORGE_CA_FILE" in str(excinfo.value)


def test_git_ca_config_refuses_a_file_without_hosts(ca_path: Path) -> None:
    with pytest.raises(ValueError) as excinfo:
        forge_ca.git_ca_config(_env(ca_path))
    assert "PIPELINE_FORGE_CA_HOSTS" in str(excinfo.value)
    assert str(ca_path) not in str(excinfo.value)
