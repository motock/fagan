"""TDD tests for the GitLab ref reads of the enterprise trigger runner.

``pipeline/forge_gitlab_poll.py`` reads a project's branch head, the merge
requests of a commit, the latest pipeline of a sha, the commits of a range and
the merge commit of a merge request. ``subprocess.run`` is patched where the
adapter spawns ``glab``, so the argv and the parsed output are both observable.
No network call and no real ``glab`` runs.
"""

from __future__ import annotations

import json
import subprocess
from unittest.mock import patch

import pytest

from pipeline import forge_gitlab_poll, forge_poll
from pipeline.forge import (
    CANCELLED,
    FAIL,
    PASS,
    PENDING,
    CISnapshot,
    CIStatusUnreadable,
    ForgeReadError,
)

REPO_URL = "https://gitlab.com/acme/widgets"
PROJECT = "acme%2Fwidgets"
SHA = "a" * 40
OTHER_SHA = "b" * 40
MERGE_SHA = "c" * 40
SQUASH_SHA = "d" * 40
HANDLE = "https://gitlab.com/acme/widgets/-/merge_requests/42"
GLAB_RUN = "pipeline.forge_gitlab.subprocess.run"


@pytest.fixture(autouse=True)
def _allow_gitlab_host(monkeypatch):
    monkeypatch.setenv("PIPELINE_REPO_URL_HOSTS", "gitlab.com")


def _completed(*, stdout="", stderr="", returncode=0):
    return subprocess.CompletedProcess(["glab"], returncode, stdout, stderr)


def _argv(run) -> list[str]:
    return run.call_args.args[0]


# ---------------------------------------------------------------------------
# branch_head
# ---------------------------------------------------------------------------


def test_branch_head_reads_the_branch_commit_id_with_an_encoded_branch():
    body = json.dumps({"name": "feature/x", "commit": {"id": SHA}})
    with patch(GLAB_RUN, return_value=_completed(stdout=body)) as run:
        sha, etag = forge_gitlab_poll.branch_head(REPO_URL, "feature/x", None)

    assert _argv(run) == [
        "glab",
        "api",
        "--hostname",
        "gitlab.com",
        f"projects/{PROJECT}/repository/branches/feature%2Fx",
    ]
    assert (sha, etag) == (SHA, None)


def test_branch_head_ignores_the_etag_and_returns_none_for_it():
    body = json.dumps({"commit": {"id": SHA}})
    with patch(GLAB_RUN, return_value=_completed(stdout=body)) as run:
        sha, etag = forge_gitlab_poll.branch_head(REPO_URL, "main", 'W/"old"')

    assert (sha, etag) == (SHA, None)
    assert "If-None-Match" not in " ".join(_argv(run))


@pytest.mark.parametrize(
    "body",
    ["", "not json", json.dumps({"commit": {}}), json.dumps({"commit": {"id": "xyz"}})],
)
def test_branch_head_without_a_valid_commit_id_is_malformed(body):
    with (
        patch(GLAB_RUN, return_value=_completed(stdout=body)),
        pytest.raises(ForgeReadError) as excinfo,
    ):
        forge_gitlab_poll.branch_head(REPO_URL, "main", None)

    assert str(excinfo.value) == "malformed"


@pytest.mark.parametrize("branch", ["", "bad branch", "a..b", "x" * 201, "a;b"])
def test_branch_head_refuses_a_bad_branch_before_any_call(branch):
    with patch(GLAB_RUN) as run, pytest.raises(ValueError):
        forge_gitlab_poll.branch_head(REPO_URL, branch, None)

    run.assert_not_called()


def test_branch_head_404_is_not_found():
    with (
        patch(GLAB_RUN, return_value=_completed(returncode=1, stderr="HTTP 404")),
        pytest.raises(ForgeReadError) as excinfo,
    ):
        forge_gitlab_poll.branch_head(REPO_URL, "main", None)

    assert str(excinfo.value) == "not_found"


def test_branch_head_401_is_auth():
    with (
        patch(GLAB_RUN, return_value=_completed(returncode=1, stderr="HTTP 401")),
        pytest.raises(ForgeReadError) as excinfo,
    ):
        forge_gitlab_poll.branch_head(REPO_URL, "main", None)

    assert str(excinfo.value) == "auth"


def test_branch_head_refuses_a_malformed_repo_url_without_a_call():
    with patch(GLAB_RUN) as run, pytest.raises(ForgeReadError) as excinfo:
        forge_gitlab_poll.branch_head("https://gitlab.com/acme", "main", None)

    assert str(excinfo.value) == "malformed"
    run.assert_not_called()


# ---------------------------------------------------------------------------
# commit_prs
# ---------------------------------------------------------------------------


def test_commit_prs_reads_the_merge_requests_of_the_commit():
    body = json.dumps(
        [{"web_url": "https://gitlab.com/acme/widgets/-/merge_requests/7"}]
    )
    with patch(GLAB_RUN, return_value=_completed(stdout=body)) as run:
        urls = forge_gitlab_poll.commit_prs(REPO_URL, SHA)

    assert (
        _argv(run)[-1] == f"projects/{PROJECT}/repository/commits/{SHA}/merge_requests"
    )
    assert urls == ["https://gitlab.com/acme/widgets/-/merge_requests/7"]


def test_commit_prs_returns_at_most_ten_urls():
    items = [
        {"web_url": f"https://gitlab.com/acme/widgets/-/merge_requests/{n}"}
        for n in range(1, 13)
    ]
    with patch(GLAB_RUN, return_value=_completed(stdout=json.dumps(items))):
        urls = forge_gitlab_poll.commit_prs(REPO_URL, SHA)

    assert len(urls) == 10
    assert urls[0].endswith("/merge_requests/1")


def test_commit_prs_with_no_merge_requests_is_empty():
    with patch(GLAB_RUN, return_value=_completed(stdout="[]")):
        assert forge_gitlab_poll.commit_prs(REPO_URL, SHA) == []


@pytest.mark.parametrize(
    "body",
    [
        json.dumps({"web_url": "x"}),
        json.dumps([{"iid": 1}]),
        json.dumps(["https://gitlab.com/acme/widgets/-/merge_requests/1"]),
        "not json",
    ],
)
def test_commit_prs_malformed_payload_is_malformed(body):
    with (
        patch(GLAB_RUN, return_value=_completed(stdout=body)),
        pytest.raises(ForgeReadError) as excinfo,
    ):
        forge_gitlab_poll.commit_prs(REPO_URL, SHA)

    assert str(excinfo.value) == "malformed"


@pytest.mark.parametrize("sha", ["", "A" * 40, "a" * 39, "g" * 40, "a" * 41])
def test_commit_prs_refuses_a_bad_sha_before_any_call(sha):
    with patch(GLAB_RUN) as run, pytest.raises(ValueError):
        forge_gitlab_poll.commit_prs(REPO_URL, sha)

    run.assert_not_called()


def test_commit_prs_429_with_retry_after_is_rate_limited_with_seconds():
    stderr = "HTTP 429\nRetry-After: 12"
    with (
        patch(GLAB_RUN, return_value=_completed(returncode=1, stderr=stderr)),
        pytest.raises(ForgeReadError) as excinfo,
    ):
        forge_gitlab_poll.commit_prs(REPO_URL, SHA)

    assert str(excinfo.value) == "rate_limited"
    assert excinfo.value.retry_after == 12.0


# ---------------------------------------------------------------------------
# branch_checks
# ---------------------------------------------------------------------------


def _pipelines(status):
    return json.dumps([{"id": 9, "status": status}])


@pytest.mark.parametrize(
    ("status", "state"),
    [
        ("success", PASS),
        ("failed", FAIL),
        ("running", PENDING),
        ("canceled", CANCELLED),
        ("manual", PASS),
    ],
)
def test_branch_checks_maps_the_pipeline_status_to_the_canonical_state(status, state):
    with patch(GLAB_RUN, return_value=_completed(stdout=_pipelines(status))) as run:
        snapshot = forge_gitlab_poll.branch_checks(REPO_URL, SHA)

    assert _argv(run)[-1] == f"projects/{PROJECT}/pipelines?sha={SHA}&per_page=1"
    assert dict(snapshot) == {"pipeline": state}
    assert isinstance(snapshot, CISnapshot)
    assert snapshot.detail == f"pipeline: {state}"


def test_branch_checks_with_no_pipeline_is_an_empty_snapshot():
    with patch(GLAB_RUN, return_value=_completed(stdout="[]")):
        snapshot = forge_gitlab_poll.branch_checks(REPO_URL, SHA)

    assert dict(snapshot) == {}


def test_branch_checks_unknown_status_is_unreadable():
    with (
        patch(GLAB_RUN, return_value=_completed(stdout=_pipelines("exploded"))),
        pytest.raises(CIStatusUnreadable),
    ):
        forge_gitlab_poll.branch_checks(REPO_URL, SHA)


def test_branch_checks_a_failed_read_is_unreadable():
    with (
        patch(GLAB_RUN, return_value=_completed(returncode=1, stderr="HTTP 500")),
        pytest.raises(CIStatusUnreadable),
    ):
        forge_gitlab_poll.branch_checks(REPO_URL, SHA)


def test_branch_checks_refuses_a_bad_sha_before_any_call():
    with patch(GLAB_RUN) as run, pytest.raises(ValueError):
        forge_gitlab_poll.branch_checks(REPO_URL, "short")

    run.assert_not_called()


# ---------------------------------------------------------------------------
# compare_commits
# ---------------------------------------------------------------------------


def test_compare_commits_reads_the_straight_range_in_order():
    body = json.dumps({"commits": [{"id": SHA}, {"id": OTHER_SHA}]})
    with patch(GLAB_RUN, return_value=_completed(stdout=body)) as run:
        shas = forge_gitlab_poll.compare_commits(REPO_URL, SHA, OTHER_SHA)

    assert _argv(run)[-1] == (
        f"projects/{PROJECT}/repository/compare?from={SHA}&to={OTHER_SHA}&straight=true"
    )
    assert shas == [SHA, OTHER_SHA]


def test_compare_commits_keeps_the_newest_fifty():
    commits = [{"id": f"{n:040x}"} for n in range(1, 61)]
    with patch(
        GLAB_RUN, return_value=_completed(stdout=json.dumps({"commits": commits}))
    ):
        shas = forge_gitlab_poll.compare_commits(REPO_URL, SHA, OTHER_SHA)

    assert len(shas) == 50
    assert shas[-1] == f"{60:040x}"


@pytest.mark.parametrize(
    "body",
    [
        json.dumps({"commits": [{"id": "nothex"}]}),
        json.dumps({"commits": [{"sha": SHA}]}),
        json.dumps({"diffs": []}),
        "not json",
    ],
)
def test_compare_commits_malformed_payload_is_malformed(body):
    with (
        patch(GLAB_RUN, return_value=_completed(stdout=body)),
        pytest.raises(ForgeReadError) as excinfo,
    ):
        forge_gitlab_poll.compare_commits(REPO_URL, SHA, OTHER_SHA)

    assert str(excinfo.value) == "malformed"


def test_compare_commits_refuses_a_bad_sha_before_any_call():
    with patch(GLAB_RUN) as run, pytest.raises(ValueError):
        forge_gitlab_poll.compare_commits(REPO_URL, SHA, "not-a-sha")

    run.assert_not_called()


# ---------------------------------------------------------------------------
# default_branch
# ---------------------------------------------------------------------------


def test_default_branch_reads_the_project_default_branch():
    with patch(
        GLAB_RUN, return_value=_completed(stdout=json.dumps({"default_branch": "main"}))
    ) as run:
        branch = forge_gitlab_poll.default_branch(REPO_URL)

    assert _argv(run)[-1] == f"projects/{PROJECT}"
    assert branch == "main"


@pytest.mark.parametrize("value", ["", "bad name", "a..b", None, 7])
def test_default_branch_refuses_an_invalid_branch_name_as_malformed(value):
    with (
        patch(
            GLAB_RUN,
            return_value=_completed(stdout=json.dumps({"default_branch": value})),
        ),
        pytest.raises(ForgeReadError) as excinfo,
    ):
        forge_gitlab_poll.default_branch(REPO_URL)

    assert str(excinfo.value) == "malformed"


def test_default_branch_403_without_rate_limit_is_auth():
    with (
        patch(GLAB_RUN, return_value=_completed(returncode=1, stderr="HTTP 403")),
        pytest.raises(ForgeReadError) as excinfo,
    ):
        forge_gitlab_poll.default_branch(REPO_URL)

    assert str(excinfo.value) == "auth"


# ---------------------------------------------------------------------------
# merge_commit
# ---------------------------------------------------------------------------


def _mr(state="merged", **shas):
    payload = {"state": state, **shas}
    return json.dumps(payload)


def test_merge_commit_prefers_the_squash_sha_when_set():
    body = _mr(squash_commit_sha=SQUASH_SHA, merge_commit_sha=MERGE_SHA)
    with patch(GLAB_RUN, return_value=_completed(stdout=body)) as run:
        sha = forge_gitlab_poll.merge_commit(HANDLE)

    assert _argv(run)[-1] == f"projects/{PROJECT}/merge_requests/42"
    assert sha == SQUASH_SHA


def test_merge_commit_falls_back_to_the_merge_sha_when_no_squash_sha():
    body = _mr(squash_commit_sha=None, merge_commit_sha=MERGE_SHA)
    with patch(GLAB_RUN, return_value=_completed(stdout=body)):
        assert forge_gitlab_poll.merge_commit(HANDLE) == MERGE_SHA


def test_merge_commit_ignores_a_malformed_squash_sha_and_uses_the_merge_sha():
    body = _mr(squash_commit_sha="zz", merge_commit_sha=MERGE_SHA)
    with patch(GLAB_RUN, return_value=_completed(stdout=body)):
        assert forge_gitlab_poll.merge_commit(HANDLE) == MERGE_SHA


@pytest.mark.parametrize("state", ["opened", "closed", "locked"])
def test_merge_commit_of_an_unmerged_request_is_none(state):
    body = _mr(state=state, squash_commit_sha=SQUASH_SHA, merge_commit_sha=MERGE_SHA)
    with patch(GLAB_RUN, return_value=_completed(stdout=body)):
        assert forge_gitlab_poll.merge_commit(HANDLE) is None


def test_merge_commit_with_no_valid_sha_is_none():
    body = _mr(squash_commit_sha=None, merge_commit_sha="not-hex")
    with patch(GLAB_RUN, return_value=_completed(stdout=body)):
        assert forge_gitlab_poll.merge_commit(HANDLE) is None


@pytest.mark.parametrize(
    "outcome",
    [
        _completed(returncode=1, stderr="HTTP 404"),
        _completed(returncode=1, stderr="HTTP 401"),
        _completed(stdout="not json"),
    ],
)
def test_merge_commit_every_failure_is_none(outcome):
    with patch(GLAB_RUN, return_value=outcome):
        assert forge_gitlab_poll.merge_commit(HANDLE) is None


def test_merge_commit_spawn_failure_is_none():
    with patch(GLAB_RUN, side_effect=OSError("no glab")):
        assert forge_gitlab_poll.merge_commit(HANDLE) is None


@pytest.mark.parametrize(
    "handle",
    [
        "",
        "not a url",
        "https://gitlab.com/acme/widgets/-/issues/42",
        "https://github.com/acme/widgets/pull/42",
        "https://gitlab.com/acme/widgets/-/merge_requests/0",
    ],
)
def test_merge_commit_of_a_malformed_handle_is_none_without_a_call(handle):
    with patch(GLAB_RUN) as run:
        assert forge_gitlab_poll.merge_commit(handle) is None

    run.assert_not_called()


def test_facade_routes_gitlab_merge_commit_to_the_merge_request_read():
    body = _mr(squash_commit_sha=SQUASH_SHA, merge_commit_sha=MERGE_SHA)
    with patch(GLAB_RUN, return_value=_completed(stdout=body)) as run:
        assert forge_poll.merge_commit("gitlab", HANDLE) == SQUASH_SHA

    assert _argv(run)[-1] == f"projects/{PROJECT}/merge_requests/42"


# ---------------------------------------------------------------------------
# forge_poll facade: the five ref verbs route "gitlab" to the GitLab reads
# ---------------------------------------------------------------------------


def test_facade_routes_gitlab_branch_head_to_the_branch_read():
    body = json.dumps({"commit": {"id": SHA}})
    with patch(GLAB_RUN, return_value=_completed(stdout=body)) as glab:
        sha, etag = forge_poll.branch_head("gitlab", REPO_URL, "main", None)

    assert (sha, etag) == (SHA, None)
    assert _argv(glab)[-1] == f"projects/{PROJECT}/repository/branches/main"
    assert glab.call_count == 1 and _argv(glab)[0] == "glab"


def test_facade_routes_gitlab_commit_prs_to_the_commit_read():
    body = json.dumps(
        [{"web_url": "https://gitlab.com/acme/widgets/-/merge_requests/7"}]
    )
    with patch(GLAB_RUN, return_value=_completed(stdout=body)) as glab:
        urls = forge_poll.commit_prs("gitlab", REPO_URL, SHA)

    assert urls == ["https://gitlab.com/acme/widgets/-/merge_requests/7"]
    assert _argv(glab)[-1] == (
        f"projects/{PROJECT}/repository/commits/{SHA}/merge_requests"
    )
    assert glab.call_count == 1 and _argv(glab)[0] == "glab"


def test_facade_routes_gitlab_branch_checks_to_the_pipeline_read():
    with patch(GLAB_RUN, return_value=_completed(stdout=_pipelines("success"))) as glab:
        snapshot = forge_poll.branch_checks("gitlab", REPO_URL, SHA)

    assert dict(snapshot) == {"pipeline": PASS}
    assert _argv(glab)[-1] == f"projects/{PROJECT}/pipelines?sha={SHA}&per_page=1"
    assert glab.call_count == 1 and _argv(glab)[0] == "glab"


def test_facade_routes_gitlab_compare_commits_to_the_range_read():
    body = json.dumps({"commits": [{"id": SHA}, {"id": OTHER_SHA}]})
    with patch(GLAB_RUN, return_value=_completed(stdout=body)) as glab:
        shas = forge_poll.compare_commits("gitlab", REPO_URL, SHA, OTHER_SHA)

    assert shas == [SHA, OTHER_SHA]
    assert _argv(glab)[-1] == (
        f"projects/{PROJECT}/repository/compare?from={SHA}&to={OTHER_SHA}&straight=true"
    )
    assert glab.call_count == 1 and _argv(glab)[0] == "glab"


def test_facade_routes_gitlab_default_branch_to_the_project_read():
    body = json.dumps({"default_branch": "main"})
    with patch(GLAB_RUN, return_value=_completed(stdout=body)) as glab:
        branch = forge_poll.default_branch("gitlab", REPO_URL)

    assert branch == "main"
    assert _argv(glab)[-1] == f"projects/{PROJECT}"
    assert glab.call_count == 1 and _argv(glab)[0] == "glab"


def test_facade_still_refuses_an_unknown_forge_without_a_call():
    with patch(GLAB_RUN) as glab, pytest.raises(ForgeReadError) as excinfo:
        forge_poll.default_branch("bitbucket", REPO_URL)

    assert str(excinfo.value) == "unsupported"
    glab.assert_not_called()
