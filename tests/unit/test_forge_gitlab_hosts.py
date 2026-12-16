"""Tests for the operator GitLab host list (``PIPELINE_GITLAB_HOSTS``).

``auto`` resolution treats a remote host as GitLab when it is ``gitlab.com``,
contains ``gitlab``, or is listed in ``PIPELINE_GITLAB_HOSTS``. The remote
probe is the only external boundary, so these tests patch
``pipeline.forge._remote_url`` and never spawn git.
"""

import logging
import secrets

import pytest

from pipeline import forge as forge_mod

_VAR = "PIPELINE_GITLAB_HOSTS"
_MALFORMED_MESSAGE = "PIPELINE_GITLAB_HOSTS lists a value that is not a host name"


@pytest.fixture(autouse=True)
def _clear_forge_cache():
    """Each test starts with a cold adapter cache."""
    forge_mod._CACHE.clear()
    yield
    forge_mod._CACHE.clear()


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    """Start every test with neither forge variable set."""
    monkeypatch.delenv(_VAR, raising=False)
    monkeypatch.delenv("PIPELINE_FORGE", raising=False)


def _patch_remote(monkeypatch, url):
    """Replace the git remote probe; returns the list of probed roots."""
    probed = []

    def _fake_remote_url(repo_root):
        probed.append(repo_root)
        return url

    monkeypatch.setattr(forge_mod, "_remote_url", _fake_remote_url)
    return probed


# ---------------------------------------------------------------------------
# auto: the operator list makes a self-managed host GitLab
# ---------------------------------------------------------------------------

def test_auto_listed_host_resolves_gitlab(monkeypatch):
    monkeypatch.setenv(_VAR, "code.acme.com")
    _patch_remote(monkeypatch, "git@code.acme.com:o/r.git")

    assert forge_mod.resolve_forge_name("/repo") == "gitlab"


def test_auto_unlisted_host_without_variable_resolves_github_and_warns_once(
    monkeypatch, caplog,
):
    _patch_remote(monkeypatch, "git@code.acme.com:o/r.git")

    with caplog.at_level(logging.WARNING, logger="pipeline.forge"):
        assert forge_mod.resolve_forge_name("/repo") == "github"

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1, [r.getMessage() for r in warnings]
    assert warnings[0].remote_host == "code.acme.com"


def test_auto_gitlab_substring_host_still_resolves_gitlab_without_variable(monkeypatch):
    _patch_remote(monkeypatch, "https://gitlab.example.org/o/r.git")

    assert forge_mod.resolve_forge_name("/repo") == "gitlab"


def test_auto_listed_host_matches_case_and_whitespace_tolerant_entries(monkeypatch):
    monkeypatch.setenv(_VAR, " Code.Acme.com ,")
    _patch_remote(monkeypatch, "https://code.acme.com/o/r.git")

    assert forge_mod.resolve_forge_name("/repo") == "gitlab"


def test_auto_listed_host_with_port_in_remote_resolves_gitlab(monkeypatch):
    monkeypatch.setenv(_VAR, "code.acme.com")
    _patch_remote(monkeypatch, "https://code.acme.com:8443/o/r.git")

    assert forge_mod.resolve_forge_name("/repo") == "gitlab"


def test_explicit_github_ignores_listed_host_and_never_reads_remote(monkeypatch):
    monkeypatch.setenv("PIPELINE_FORGE", "github")
    monkeypatch.setenv(_VAR, "code.acme.com")
    probed = _patch_remote(monkeypatch, "git@code.acme.com:o/r.git")

    assert forge_mod.resolve_forge_name("/repo") == "github"
    assert probed == []


def test_malformed_entry_raises_during_auto_resolution(monkeypatch):
    monkeypatch.setenv(_VAR, "code.acme.com,https://evil.example")
    _patch_remote(monkeypatch, "git@code.acme.com:o/r.git")

    with pytest.raises(ValueError) as excinfo:
        forge_mod.resolve_forge_name("/repo")

    assert str(excinfo.value) == _MALFORMED_MESSAGE


# ---------------------------------------------------------------------------
# gitlab_hosts: parsing
# ---------------------------------------------------------------------------

def test_gitlab_hosts_unset_is_empty_set():
    assert forge_mod.gitlab_hosts({}) == frozenset()


@pytest.mark.parametrize("value", ["", " ", ",", " , ,, "])
def test_gitlab_hosts_empty_or_only_separators_is_empty_set(value):
    assert forge_mod.gitlab_hosts({_VAR: value}) == frozenset()


def test_gitlab_hosts_splits_strips_and_lowercases():
    hosts = forge_mod.gitlab_hosts({_VAR: " Code.Acme.com ,git.Other.io,,"})

    assert hosts == frozenset({"code.acme.com", "git.other.io"})


def test_gitlab_hosts_reads_environment_on_every_call(monkeypatch):
    monkeypatch.setenv(_VAR, "first.example.com")
    assert forge_mod.gitlab_hosts() == frozenset({"first.example.com"})

    monkeypatch.setenv(_VAR, "second.example.com")
    assert forge_mod.gitlab_hosts() == frozenset({"second.example.com"})


def test_gitlab_hosts_accepts_host_name_at_253_character_limit():
    name = "a" * 253

    assert forge_mod.gitlab_hosts({_VAR: name}) == frozenset({name})


@pytest.mark.parametrize(
    "entry",
    [
        "https://code.acme.com",   # scheme
        "code.acme.com:443",       # port
        "code.acme.com/path",      # path
        "user@code.acme.com",      # userinfo
        "code acme.com",           # space inside
        "*.acme.com",              # wildcard
        "-code.acme.com",          # leading hyphen
        "a" * 254,                 # longer than 253 characters
    ],
)
def test_gitlab_hosts_rejects_malformed_entry_without_echoing_it(monkeypatch, entry):
    with pytest.raises(ValueError) as excinfo:
        forge_mod.gitlab_hosts({_VAR: f"ok.example.com,{entry}"})

    message = str(excinfo.value)
    assert message == _MALFORMED_MESSAGE
    assert entry not in message


# ---------------------------------------------------------------------------
# is_gitlab_host: the shared classifier
# ---------------------------------------------------------------------------

def test_is_gitlab_host_listed_host_with_port_is_true():
    assert forge_mod.is_gitlab_host("code.acme.com:8443", {_VAR: "code.acme.com"})


def test_is_gitlab_host_gitlab_dot_com_is_true():
    assert forge_mod.is_gitlab_host("gitlab.com", {})


def test_is_gitlab_host_substring_rule_is_true():
    assert forge_mod.is_gitlab_host("gitlab.example.org", {})


def test_is_gitlab_host_unlisted_host_is_false():
    assert not forge_mod.is_gitlab_host("code.acme.com", {})


def test_is_gitlab_host_empty_host_is_false():
    assert not forge_mod.is_gitlab_host("", {_VAR: "code.acme.com"})


def test_is_gitlab_host_malformed_list_raises():
    with pytest.raises(ValueError) as excinfo:
        forge_mod.is_gitlab_host("gitlab.com", {_VAR: "code.acme.com:443"})

    assert str(excinfo.value) == _MALFORMED_MESSAGE


# ---------------------------------------------------------------------------
# Public surface
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name", ["gitlab_hosts", "is_gitlab_host"])
def test_new_helpers_are_exported(name):
    assert name in forge_mod.__all__


def test_auto_unrecognised_remote_warning_omits_url_credentials(monkeypatch, caplog):
    # A per-run random secret, not a literal: no credential-bearing URL is
    # hard-coded in the source, yet the check still proves the password is
    # never logged.
    token = secrets.token_hex(16)
    _patch_remote(monkeypatch, f"https://ci-bot:{token}@code.acme.com/o/r.git")

    with caplog.at_level(logging.WARNING, logger="pipeline.forge"):
        assert forge_mod.resolve_forge_name("/repo") == "github"

    logged = " ".join(f"{r.getMessage()} {r.__dict__}" for r in caplog.records)
    assert token not in logged
    assert "ci-bot" not in logged
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1, [r.getMessage() for r in warnings]
    assert warnings[0].remote_host == "code.acme.com"
