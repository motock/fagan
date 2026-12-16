"""The repository identity a correction signal is filed under (ADR 0018)."""

from __future__ import annotations

import pytest

from pipeline.repo_identity import repo_identity_from_url


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://github.com/acme/widgets.git", "github.com/acme/widgets"),
        ("https://GitHub.com/Acme/Widgets/", "github.com/Acme/Widgets"),
        ("https://github.com/acme/widgets", "github.com/acme/widgets"),
        ("git@gitlab.com:grp/app.git", "gitlab.com/grp/app"),
        ("ssh://git@github.com/acme/widgets.git", "github.com/acme/widgets"),
    ],
)
def test_should_return_host_owner_and_name_for_supported_forms(url, expected):
    assert repo_identity_from_url(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "https://u:p@github.com/a/b",
        "https://u@github.com/a/b",
        "ssh://deploy:secret@github.com/a/b",
        "ssh://alice@github.com/a/b",
        "https://github.com/a/b?x=1",
        "https://github.com/a/b#frag",
        "https://github.com/a",
        "https://github.com/a/b/c",
        "https://github.com/../b",
        "https://github.com/a/.",
        "https://github.com/a/b c",
        "https://github.com:8443/a/b",
        "http://github.com/a/b",
        "file:///x/a/b",
        "",
        "github.com/a/b",
        42,
        None,
    ],
)
def test_should_return_none_for_urls_outside_the_identity_grammar(url):
    assert repo_identity_from_url(url) is None
