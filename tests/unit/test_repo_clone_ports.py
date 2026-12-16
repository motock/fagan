"""Host allow-list entries that name a port: ``host:port`` allows exactly that port.

A bare ``host`` entry never allows a non-default port. An entry ``host:443`` is
the same as ``host``. Malformed ``host:port`` entries allow nothing.
"""

from pathlib import Path

import pytest

from pipeline.repo_clone import (
    RepoUrlError,
    _canonical_url,
    allowed_hosts,
    managed_path,
    parse_repo_url,
)

ALLOW_PORTED = {"PIPELINE_REPO_URL_HOSTS": "github.com,code.acme.com:8443"}


def test_host_port_entry_allows_that_port_and_reports_host_with_port() -> None:
    assert parse_repo_url("https://code.acme.com:8443/g/p", environ=ALLOW_PORTED) == (
        "code.acme.com:8443",
        "g",
        "p",
    )


def test_canonical_url_keeps_the_port_for_a_host_port_entry() -> None:
    assert (
        _canonical_url("https://code.acme.com:8443/g/p", ALLOW_PORTED)
        == "https://code.acme.com:8443/g/p"
    )


def test_managed_paths_for_host_with_and_without_port_differ(tmp_path: Path) -> None:
    env = {
        "PIPELINE_REPO_URL_HOSTS": "github.com,code.acme.com:8443,code.acme.com",
        "PIPELINE_REPOS_ROOT": str(tmp_path),
    }
    ported = managed_path("https://code.acme.com:8443/g/p", env)
    bare = managed_path("https://code.acme.com/g/p", env)
    assert ported.relative_to(tmp_path) == Path("code.acme.com_8443/g/p")
    assert bare.relative_to(tmp_path) == Path("code.acme.com/g/p")
    assert ported != bare


def test_host_443_entry_accepts_the_bare_url_and_reports_bare_host() -> None:
    env = {"PIPELINE_REPO_URL_HOSTS": "code.acme.com:443"}
    assert parse_repo_url("https://code.acme.com/g/p", environ=env) == (
        "code.acme.com",
        "g",
        "p",
    )


def test_host_443_entry_accepts_an_explicit_443_url() -> None:
    env = {"PIPELINE_REPO_URL_HOSTS": "code.acme.com:443"}
    assert parse_repo_url("https://code.acme.com:443/g/p", environ=env) == (
        "code.acme.com",
        "g",
        "p",
    )


def test_host_port_entry_is_normalised_in_allowed_hosts() -> None:
    env = {
        "PIPELINE_REPO_URL_HOSTS": " GitHub.com , Code.Acme.com:8443 , code.acme.com:443"
    }
    assert allowed_hosts(env) == frozenset(
        {"github.com", "code.acme.com:8443", "code.acme.com"}
    )


# --- negative: a bare entry never allows another port ----------------------


def test_bare_host_entry_does_not_allow_a_non_default_port() -> None:
    env = {"PIPELINE_REPO_URL_HOSTS": "github.com,code.acme.com"}
    with pytest.raises(RepoUrlError, match="code.acme.com:8443"):
        parse_repo_url("https://code.acme.com:8443/g/p", environ=env)


def test_host_port_entry_does_not_allow_a_different_port() -> None:
    with pytest.raises(RepoUrlError, match="code.acme.com:9443"):
        parse_repo_url("https://code.acme.com:9443/g/p", environ=ALLOW_PORTED)


def test_host_port_entry_does_not_allow_the_bare_host() -> None:
    env = {"PIPELINE_REPO_URL_HOSTS": "code.acme.com:8443"}
    with pytest.raises(RepoUrlError):
        parse_repo_url("https://code.acme.com/g/p", environ=env)


def test_default_allow_list_still_refuses_github_on_8443() -> None:
    with pytest.raises(RepoUrlError):
        parse_repo_url("https://github.com:8443/o/r", environ={})


def test_userinfo_with_a_listed_port_is_still_refused() -> None:
    with pytest.raises(RepoUrlError, match="credentials"):
        parse_repo_url("https://user:pw@code.acme.com:8443/g/p", environ=ALLOW_PORTED)


@pytest.mark.parametrize(
    "entry",
    [
        "code.acme.com:0",
        ":8443",
        "code.acme.com:08443",
        "code.acme.com:99999",
        "code.acme.com:abc",
    ],
)
def test_malformed_host_port_entry_is_ignored_and_allows_nothing(entry: str) -> None:
    env = {"PIPELINE_REPO_URL_HOSTS": entry}
    assert allowed_hosts(env) == frozenset()
    port = entry.rpartition(":")[2]
    host = entry.rpartition(":")[0] or "code.acme.com"
    with pytest.raises(RepoUrlError):
        parse_repo_url(f"https://{host}:{port}/g/p", environ=env)
