"""TDD tests for the GitHub ref reads of the enterprise trigger runner.

``pipeline/forge_github_refs.py`` reads a repository's default branch and its
head sha (with ``If-None-Match``), the PRs of a commit, the check runs of a
commit and the commits between two shas. ``subprocess.run`` is patched on the
module under test, so the argv the module issues and the output it parses are
both observable. No network call and no real ``gh`` runs.
"""

from __future__ import annotations

import json
import subprocess
from unittest.mock import patch

import pytest

# pipeline.server is imported explicitly first: a pre-existing import cycle
# makes some pipeline modules unimportable cold in any other order.
import pipeline.server  # noqa: F401
from pipeline import forge_github, forge_github_refs, forge_poll
from pipeline.forge import (
    FAIL,
    PASS,
    PENDING,
    CISnapshot,
    CIStatusUnreadable,
    ForgeReadError,
)

REPO_URL = "https://github.com/acme/widgets"
SHA = "a" * 40
OTHER_SHA = "b" * 40
ETAG = 'W/"abc123"'
NEW_ETAG = 'W/"def456"'


def _completed(returncode: int = 0, stdout: str = "", stderr: str = ""):
    return subprocess.CompletedProcess(
        args=[], returncode=returncode, stdout=stdout, stderr=stderr
    )


def _response(status: str, etag: str | None = None, body: str = "") -> str:
    """Return ``gh api --include`` stdout: status line, headers, blank line, body."""
    lines = [f"HTTP/2.0 {status}"]
    if etag is not None:
        lines.append(f"Etag: {etag}")
    return "\r\n".join(lines) + "\r\n\r\n" + body


def _argv(run) -> list[str]:
    return list(run.call_args.args[0])


# --------------------------------------------------------------------------
# branch_head
# --------------------------------------------------------------------------


def test_branch_head_200_returns_sha_and_new_etag():
    with patch("pipeline.forge_github_refs.subprocess.run") as run:
        run.return_value = _completed(0, _response("200 OK", NEW_ETAG, SHA + "\n"))

        result = forge_github_refs.branch_head(REPO_URL, "main", ETAG)

    assert result == (SHA, NEW_ETAG)


def test_branch_head_sends_if_none_match_and_sha_accept_header():
    with patch("pipeline.forge_github_refs.subprocess.run") as run:
        run.return_value = _completed(0, _response("200 OK", NEW_ETAG, SHA))

        forge_github_refs.branch_head(REPO_URL, "main", ETAG)

    argv = _argv(run)
    assert f"If-None-Match: {ETAG}" in argv
    assert "Accept: application/vnd.github.sha" in argv
    assert "repos/acme/widgets/commits/main" in argv


def test_branch_head_200_without_etag_header_returns_none_etag():
    with patch("pipeline.forge_github_refs.subprocess.run") as run:
        run.return_value = _completed(0, _response("200 OK", None, SHA))

        result = forge_github_refs.branch_head(REPO_URL, "main", None)

    assert result == (SHA, None)


def test_branch_head_304_is_unchanged_even_when_gh_exits_nonzero():
    with patch("pipeline.forge_github_refs.subprocess.run") as run:
        run.return_value = _completed(1, _response("304 Not Modified", ETAG))

        result = forge_github_refs.branch_head(REPO_URL, "main", ETAG)

    assert result == (None, ETAG)


def test_branch_head_200_body_that_is_not_a_sha_is_malformed():
    with patch("pipeline.forge_github_refs.subprocess.run") as run:
        run.return_value = _completed(0, _response("200 OK", NEW_ETAG, "not-a-sha"))

        with pytest.raises(ForgeReadError) as excinfo:
            forge_github_refs.branch_head(REPO_URL, "main", None)

    assert str(excinfo.value) == "malformed"


def test_branch_head_uppercase_sha_body_is_malformed():
    with patch("pipeline.forge_github_refs.subprocess.run") as run:
        run.return_value = _completed(0, _response("200 OK", NEW_ETAG, "A" * 40))

        with pytest.raises(ForgeReadError) as excinfo:
            forge_github_refs.branch_head(REPO_URL, "main", None)

    assert str(excinfo.value) == "malformed"


def test_branch_head_404_is_not_found():
    with patch("pipeline.forge_github_refs.subprocess.run") as run:
        run.return_value = _completed(1, "", "gh: Not Found (HTTP 404)")

        with pytest.raises(ForgeReadError) as excinfo:
            forge_github_refs.branch_head(REPO_URL, "nope", None)

    assert str(excinfo.value) == "not_found"


def test_branch_head_unlaunchable_gh_is_unavailable():
    with patch("pipeline.forge_github_refs.subprocess.run") as run:
        run.side_effect = OSError("no gh binary")

        with pytest.raises(ForgeReadError) as excinfo:
            forge_github_refs.branch_head(REPO_URL, "main", None)

    assert str(excinfo.value) == "unavailable"


@pytest.mark.parametrize("branch", ["../x", "a b", "a" * 201, "", "a..b"])
def test_branch_head_refuses_invalid_branch_before_any_call(branch):
    with (
        patch("pipeline.forge_github_refs.subprocess.run") as run,
        pytest.raises(ValueError),
    ):
        forge_github_refs.branch_head(REPO_URL, branch, None)

    run.assert_not_called()


def test_branch_head_accepts_a_200_character_branch():
    branch = "a" * 200
    with patch("pipeline.forge_github_refs.subprocess.run") as run:
        run.return_value = _completed(0, _response("200 OK", None, SHA))

        forge_github_refs.branch_head(REPO_URL, branch, None)

    run.assert_called_once()


@pytest.mark.parametrize("etag", ['W/"x"\nX-Evil: 1', "tag\r", "e" * 201])
def test_branch_head_refuses_etag_with_control_characters_or_too_long(etag):
    with (
        patch("pipeline.forge_github_refs.subprocess.run") as run,
        pytest.raises(ValueError),
    ):
        forge_github_refs.branch_head(REPO_URL, "main", etag)

    run.assert_not_called()


# --------------------------------------------------------------------------
# commit_prs
# --------------------------------------------------------------------------


def _pr_list(count: int) -> str:
    return json.dumps(
        [
            {"html_url": f"https://github.com/acme/widgets/pull/{i}"}
            for i in range(1, count + 1)
        ]
    )


def test_commit_prs_maps_html_url_in_order():
    with patch("pipeline.forge_github_refs.subprocess.run") as run:
        run.return_value = _completed(0, _pr_list(2))

        result = forge_github_refs.commit_prs(REPO_URL, SHA)

    assert result == [
        "https://github.com/acme/widgets/pull/1",
        "https://github.com/acme/widgets/pull/2",
    ]
    assert f"repos/acme/widgets/commits/{SHA}/pulls" in _argv(run)


def test_commit_prs_caps_at_ten():
    with patch("pipeline.forge_github_refs.subprocess.run") as run:
        run.return_value = _completed(0, _pr_list(12))

        result = forge_github_refs.commit_prs(REPO_URL, SHA)

    assert len(result) == 10
    assert result[-1] == "https://github.com/acme/widgets/pull/10"


def test_commit_prs_with_no_pull_requests_is_empty():
    with patch("pipeline.forge_github_refs.subprocess.run") as run:
        run.return_value = _completed(0, "[]")

        assert forge_github_refs.commit_prs(REPO_URL, SHA) == []


def test_commit_prs_payload_that_is_not_a_list_is_malformed():
    with patch("pipeline.forge_github_refs.subprocess.run") as run:
        run.return_value = _completed(0, '{"message": "Not Found"}')

        with pytest.raises(ForgeReadError) as excinfo:
            forge_github_refs.commit_prs(REPO_URL, SHA)

    assert str(excinfo.value) == "malformed"


def test_commit_prs_entry_without_html_url_is_malformed():
    with patch("pipeline.forge_github_refs.subprocess.run") as run:
        run.return_value = _completed(0, json.dumps([{"number": 1}]))

        with pytest.raises(ForgeReadError) as excinfo:
            forge_github_refs.commit_prs(REPO_URL, SHA)

    assert str(excinfo.value) == "malformed"


@pytest.mark.parametrize("sha", ["xyz", "A" * 40, "a" * 39, "a" * 41, ""])
def test_commit_prs_refuses_a_non_sha_before_any_call(sha):
    with (
        patch("pipeline.forge_github_refs.subprocess.run") as run,
        pytest.raises(ValueError),
    ):
        forge_github_refs.commit_prs(REPO_URL, sha)

    run.assert_not_called()


def test_commit_prs_404_is_not_found():
    with patch("pipeline.forge_github_refs.subprocess.run") as run:
        run.return_value = _completed(1, "", "gh: Not Found (HTTP 404)")

        with pytest.raises(ForgeReadError) as excinfo:
            forge_github_refs.commit_prs(REPO_URL, SHA)

    assert str(excinfo.value) == "not_found"


# --------------------------------------------------------------------------
# branch_checks
# --------------------------------------------------------------------------


def _check_lines(*runs: dict) -> str:
    return "\n".join(json.dumps(run) for run in runs)


def test_branch_checks_classifies_success_failure_and_pending():
    stdout = _check_lines(
        {"name": "lint", "status": "completed", "conclusion": "success"},
        {"name": "tests", "status": "completed", "conclusion": "failure"},
        {"name": "build", "status": "in_progress", "conclusion": None},
    )
    with patch("pipeline.forge_github_refs.subprocess.run") as run:
        run.return_value = _completed(0, stdout)

        snapshot = forge_github_refs.branch_checks(REPO_URL, SHA)

    assert isinstance(snapshot, CISnapshot)
    assert snapshot == {"lint": PASS, "tests": FAIL, "build": PENDING}
    argv = _argv(run)
    assert f"repos/acme/widgets/commits/{SHA}/check-runs" in argv
    assert ".check_runs[] | {name, status, conclusion}" in argv


def test_branch_checks_delegates_to_the_github_classifier_once():
    stdout = _check_lines(
        {"name": "lint", "status": "completed", "conclusion": "success"}
    )
    classified = CISnapshot({"lint": PASS})
    with patch("pipeline.forge_github_refs.subprocess.run") as run:
        run.return_value = _completed(0, stdout)
        with patch.object(
            forge_github.GitHubForge, "_classify_check_runs", return_value=classified
        ) as classify:
            snapshot = forge_github_refs.branch_checks(REPO_URL, SHA)

    classify.assert_called_once_with(stdout)
    assert snapshot is classified


def test_branch_checks_with_no_check_runs_is_an_empty_snapshot():
    with patch("pipeline.forge_github_refs.subprocess.run") as run:
        run.return_value = _completed(0, "")

        snapshot = forge_github_refs.branch_checks(REPO_URL, SHA)

    assert snapshot == {}


def test_branch_checks_unparseable_output_is_unreadable():
    with patch("pipeline.forge_github_refs.subprocess.run") as run:
        run.return_value = _completed(0, "{not json")

        with pytest.raises(CIStatusUnreadable):
            forge_github_refs.branch_checks(REPO_URL, SHA)


def test_branch_checks_unrecognised_conclusion_is_unreadable():
    stdout = _check_lines(
        {"name": "lint", "status": "completed", "conclusion": "mystery"}
    )
    with patch("pipeline.forge_github_refs.subprocess.run") as run:
        run.return_value = _completed(0, stdout)

        with pytest.raises(CIStatusUnreadable):
            forge_github_refs.branch_checks(REPO_URL, SHA)


def test_branch_checks_failed_gh_call_is_unreadable_without_host_text():
    with patch("pipeline.forge_github_refs.subprocess.run") as run:
        run.return_value = _completed(
            1, "", "gh: Bad credentials (HTTP 401) ghp_secret"
        )

        with pytest.raises(CIStatusUnreadable) as excinfo:
            forge_github_refs.branch_checks(REPO_URL, SHA)

    assert "ghp_secret" not in str(excinfo.value)


def test_branch_checks_refuses_a_non_sha_before_any_call():
    with (
        patch("pipeline.forge_github_refs.subprocess.run") as run,
        pytest.raises(ValueError),
    ):
        forge_github_refs.branch_checks(REPO_URL, "main")

    run.assert_not_called()


# --------------------------------------------------------------------------
# compare_commits
# --------------------------------------------------------------------------


def _compare(shas: list[str]) -> str:
    return json.dumps({"commits": [{"sha": sha} for sha in shas]})


def test_compare_commits_returns_shas_in_order():
    with patch("pipeline.forge_github_refs.subprocess.run") as run:
        run.return_value = _completed(0, _compare([SHA, OTHER_SHA]))

        result = forge_github_refs.compare_commits(REPO_URL, SHA, OTHER_SHA)

    assert result == [SHA, OTHER_SHA]
    assert f"repos/acme/widgets/compare/{SHA}...{OTHER_SHA}" in _argv(run)


def test_compare_commits_caps_at_the_newest_fifty():
    shas = [f"{i:040x}" for i in range(60)]
    with patch("pipeline.forge_github_refs.subprocess.run") as run:
        run.return_value = _completed(0, _compare(shas))

        result = forge_github_refs.compare_commits(REPO_URL, SHA, OTHER_SHA)

    assert result == shas[10:]


def test_compare_commits_with_no_new_commits_is_empty():
    with patch("pipeline.forge_github_refs.subprocess.run") as run:
        run.return_value = _completed(0, _compare([]))

        assert forge_github_refs.compare_commits(REPO_URL, SHA, SHA) == []


def test_compare_commits_entry_that_is_not_a_sha_is_malformed():
    with patch("pipeline.forge_github_refs.subprocess.run") as run:
        run.return_value = _completed(0, _compare(["not-a-sha"]))

        with pytest.raises(ForgeReadError) as excinfo:
            forge_github_refs.compare_commits(REPO_URL, SHA, OTHER_SHA)

    assert str(excinfo.value) == "malformed"


def test_compare_commits_payload_without_commits_is_malformed():
    with patch("pipeline.forge_github_refs.subprocess.run") as run:
        run.return_value = _completed(0, '{"status": "ahead"}')

        with pytest.raises(ForgeReadError) as excinfo:
            forge_github_refs.compare_commits(REPO_URL, SHA, OTHER_SHA)

    assert str(excinfo.value) == "malformed"


@pytest.mark.parametrize(("base", "head"), [("main", OTHER_SHA), (SHA, "x" * 40)])
def test_compare_commits_refuses_a_non_sha_before_any_call(base, head):
    with (
        patch("pipeline.forge_github_refs.subprocess.run") as run,
        pytest.raises(ValueError),
    ):
        forge_github_refs.compare_commits(REPO_URL, base, head)

    run.assert_not_called()


# --------------------------------------------------------------------------
# default_branch
# --------------------------------------------------------------------------


def test_default_branch_returns_the_field():
    with patch("pipeline.forge_github_refs.subprocess.run") as run:
        run.return_value = _completed(0, json.dumps({"default_branch": "main"}))

        assert forge_github_refs.default_branch(REPO_URL) == "main"

    assert "repos/acme/widgets" in _argv(run)


def test_default_branch_refuses_a_traversal_name():
    with patch("pipeline.forge_github_refs.subprocess.run") as run:
        run.return_value = _completed(0, json.dumps({"default_branch": "../x"}))

        with pytest.raises(ForgeReadError) as excinfo:
            forge_github_refs.default_branch(REPO_URL)

    assert str(excinfo.value) == "malformed"


def test_default_branch_missing_field_is_malformed():
    with patch("pipeline.forge_github_refs.subprocess.run") as run:
        run.return_value = _completed(0, json.dumps({"name": "widgets"}))

        with pytest.raises(ForgeReadError) as excinfo:
            forge_github_refs.default_branch(REPO_URL)

    assert str(excinfo.value) == "malformed"


# --------------------------------------------------------------------------
# poll-side facade
# --------------------------------------------------------------------------


def test_facade_default_branch_delegates_for_github():
    with patch("pipeline.forge_github_refs.subprocess.run") as run:
        run.return_value = _completed(0, json.dumps({"default_branch": "trunk"}))

        assert forge_poll.default_branch("github", REPO_URL) == "trunk"


def test_facade_branch_head_delegates_for_github():
    with patch("pipeline.forge_github_refs.subprocess.run") as run:
        run.return_value = _completed(0, _response("200 OK", NEW_ETAG, SHA))

        assert forge_poll.branch_head("github", REPO_URL, "main", None) == (
            SHA,
            NEW_ETAG,
        )


@pytest.mark.parametrize(
    "call",
    [
        lambda forge: forge_poll.branch_head(forge, REPO_URL, "main", ETAG),
        lambda forge: forge_poll.commit_prs(forge, REPO_URL, SHA),
        lambda forge: forge_poll.branch_checks(forge, REPO_URL, SHA),
        lambda forge: forge_poll.compare_commits(forge, REPO_URL, SHA, OTHER_SHA),
        lambda forge: forge_poll.default_branch(forge, REPO_URL),
    ],
    ids=[
        "branch_head",
        "commit_prs",
        "branch_checks",
        "compare_commits",
        "default_branch",
    ],
)
@pytest.mark.parametrize("forge", ["gitlab", "bitbucket"])
def test_facade_refuses_non_github_forges_without_a_call(call, forge):
    with (
        patch("pipeline.forge_github_refs.subprocess.run") as run,
        pytest.raises(ForgeReadError) as excinfo,
    ):
        call(forge)

    assert str(excinfo.value) == "unsupported"
    run.assert_not_called()


def test_facade_exports_the_new_verbs():
    for name in (
        "branch_head",
        "commit_prs",
        "branch_checks",
        "compare_commits",
        "default_branch",
    ):
        assert name in forge_poll.__all__
