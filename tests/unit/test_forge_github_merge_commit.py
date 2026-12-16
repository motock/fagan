"""TDD tests for the merge commit read of the enterprise trigger runner.

ADR 0017 decision 13: a red default branch maps to candidate merges first
through ``merged_sha`` on the team's stories. ``forge_github_refs.merge_commit``
reads ``mergeCommit.oid`` of one pull request by URL, and every failure is
``None``. ``subprocess.run`` is patched on the module under test, so the argv
and the parsed output are both observable. No network call and no real ``gh``.
"""

from __future__ import annotations

import json
import subprocess
from unittest.mock import patch

# pipeline.server is imported explicitly first: a pre-existing import cycle
# makes some pipeline modules unimportable cold in any other order.
import pipeline.server  # noqa: F401
from pipeline import forge_github_refs, forge_poll

HANDLE = "https://github.com/acme/widgets/pull/42"
OID = "c" * 40


def _completed(returncode: int = 0, stdout: str = "", stderr: str = ""):
    return subprocess.CompletedProcess(
        args=[], returncode=returncode, stdout=stdout, stderr=stderr
    )


def _view(state: str, oid: object) -> str:
    return json.dumps({"state": state, "mergeCommit": {"oid": oid}})


def test_merged_pr_returns_the_merge_commit_oid():
    with patch("pipeline.forge_github_refs.subprocess.run") as run:
        run.return_value = _completed(stdout=_view("MERGED", OID))
        assert forge_github_refs.merge_commit(HANDLE) == OID


def test_merged_pr_reads_the_pr_by_its_url_with_the_bounded_gh_call():
    with patch("pipeline.forge_github_refs.subprocess.run") as run:
        run.return_value = _completed(stdout=_view("MERGED", OID))
        forge_github_refs.merge_commit(HANDLE)
    argv = run.call_args.args[0]
    assert argv == [
        "gh",
        "pr",
        "view",
        HANDLE,
        "--json",
        "mergeCommit,state",
    ]
    assert run.call_args.kwargs["timeout"] == 30


def test_open_pr_returns_none():
    with patch("pipeline.forge_github_refs.subprocess.run") as run:
        run.return_value = _completed(stdout=_view("OPEN", None))
        assert forge_github_refs.merge_commit(HANDLE) is None


def test_closed_unmerged_pr_returns_none_even_with_an_oid():
    with patch("pipeline.forge_github_refs.subprocess.run") as run:
        run.return_value = _completed(stdout=_view("CLOSED", OID))
        assert forge_github_refs.merge_commit(HANDLE) is None


def test_merged_pr_without_a_merge_commit_returns_none():
    with patch("pipeline.forge_github_refs.subprocess.run") as run:
        run.return_value = _completed(
            stdout=json.dumps({"state": "MERGED", "mergeCommit": None})
        )
        assert forge_github_refs.merge_commit(HANDLE) is None


def test_uppercase_oid_is_rejected():
    with patch("pipeline.forge_github_refs.subprocess.run") as run:
        run.return_value = _completed(stdout=_view("MERGED", "C" * 40))
        assert forge_github_refs.merge_commit(HANDLE) is None


def test_short_oid_is_rejected():
    with patch("pipeline.forge_github_refs.subprocess.run") as run:
        run.return_value = _completed(stdout=_view("MERGED", "c" * 12))
        assert forge_github_refs.merge_commit(HANDLE) is None


def test_non_string_oid_is_rejected():
    with patch("pipeline.forge_github_refs.subprocess.run") as run:
        run.return_value = _completed(stdout=_view("MERGED", 12345))
        assert forge_github_refs.merge_commit(HANDLE) is None


def test_unparseable_output_returns_none():
    with patch("pipeline.forge_github_refs.subprocess.run") as run:
        run.return_value = _completed(stdout="not json")
        assert forge_github_refs.merge_commit(HANDLE) is None


def test_non_zero_exit_returns_none():
    with patch("pipeline.forge_github_refs.subprocess.run") as run:
        run.return_value = _completed(
            returncode=1, stdout=_view("MERGED", OID), stderr="HTTP 404"
        )
        assert forge_github_refs.merge_commit(HANDLE) is None


def test_launch_failure_returns_none():
    with patch(
        "pipeline.forge_github_refs.subprocess.run",
        side_effect=subprocess.TimeoutExpired(cmd="gh", timeout=30),
    ):
        assert forge_github_refs.merge_commit(HANDLE) is None


def _bad_handles() -> list[str]:
    return [
        "",
        "not a url",
        "http://github.com/acme/widgets/pull/42",
        "https://github.com/acme/widgets/pull/",
        "https://github.com/acme/widgets/pull/abc",
        "https://github.com/acme/widgets/issues/42",
        "https://github.com/acme/widgets/pull/42/files",
        "https://github.com/acme/widgets/pull/42?x=1",
        "https://github.com/acme/../pull/42",
        "https://github.com/acme/widgets/pull/42 --repo evil",
        "https://github.com/acme/widgets/pull/42\n",
    ]


def test_malformed_handles_return_none_without_calling_gh():
    for handle in _bad_handles():
        with patch("pipeline.forge_github_refs.subprocess.run") as run:
            assert forge_github_refs.merge_commit(handle) is None, handle
        assert run.call_count == 0, handle


def test_github_forge_delegates_to_the_refs_read():
    with patch("pipeline.forge_github_refs.subprocess.run") as run:
        run.return_value = _completed(stdout=_view("MERGED", OID))
        assert forge_poll.merge_commit("github", HANDLE) == OID


def test_gitlab_forge_returns_none_without_a_call():
    with patch("pipeline.forge_github_refs.subprocess.run") as run:
        assert forge_poll.merge_commit("gitlab", HANDLE) is None
    assert run.call_count == 0
