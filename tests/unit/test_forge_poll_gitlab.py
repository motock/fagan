"""The forge_poll facade routes the GitLab merge-request verbs to forge_gitlab_poll.

``subprocess.run`` is patched where the GitLab adapter spawns ``glab``; no test
makes a network call or runs a real ``glab``. ``repo_notes`` stays unsupported
for GitLab because GitLab has no repository-wide notes endpoint.
"""

from __future__ import annotations

import json
import subprocess
from unittest.mock import patch

import pytest

from pipeline import forge_gitlab_poll, forge_poll
from pipeline.forge import ForgeReadError, RateBudget

HANDLE = "https://gitlab.com/acme/widgets/-/merge_requests/42"
REPO_URL = "https://gitlab.com/acme/widgets"
GLAB_RUN = "pipeline.forge_gitlab.subprocess.run"


@pytest.fixture(autouse=True)
def _clear_recorded_budgets(monkeypatch):
    monkeypatch.setenv("PIPELINE_REPO_URL_HOSTS", "gitlab.com")
    forge_gitlab_poll._budgets.clear()
    yield
    forge_gitlab_poll._budgets.clear()


def _completed(*, stdout="", stderr="", returncode=0):
    return subprocess.CompletedProcess(["glab"], returncode, stdout, stderr)


def _with_headers(body, headers):
    lines = ["HTTP/2.0 200 OK"] + [f"{k}: {v}" for k, v in headers.items()]
    return "\r\n".join(lines) + "\r\n\r\n" + body


def _kind_of(exc) -> str:
    return exc.value.kind


def test_poll_pr_notes_routes_gitlab_to_the_merge_request_read():
    payload = json.dumps(
        [
            {
                "id": 5,
                "author": {"id": 7, "username": "reviewer"},
                "created_at": "2026-12-01T10:00:00.000Z",
                "body": "looks good",
                "system": False,
            }
        ]
    )

    with patch(GLAB_RUN, return_value=_completed(stdout=payload)) as run:
        notes = forge_poll.pr_notes("gitlab", HANDLE, None)

    assert [note.body for note in notes] == ["looks good"]
    assert run.call_args.args[0][:3] == ["glab", "api", "--hostname"]
    assert "merge_requests/42/notes" in run.call_args.args[0][-1]


def test_poll_post_reply_routes_gitlab_with_the_body_on_stdin():
    with patch(GLAB_RUN, return_value=_completed()) as run:
        forge_poll.post_reply("gitlab", HANDLE, "reply text")

    argv = run.call_args.args[0]
    assert "--method" in argv and "POST" in argv
    assert "reply text" not in argv
    assert json.loads(run.call_args.kwargs["input"]) == {"body": "reply text"}


def test_poll_rate_budget_for_gitlab_is_none_before_any_read():
    assert forge_poll.rate_budget("gitlab", REPO_URL) is None


def test_poll_rate_budget_for_gitlab_reports_the_last_read_headers():
    headers = {
        "RateLimit-Remaining": "1900",
        "RateLimit-Limit": "2000",
        "RateLimit-Reset": "1800000000",
    }
    with patch(GLAB_RUN, return_value=_completed(stdout=_with_headers("[]", headers))):
        forge_poll.pr_notes("gitlab", HANDLE, None)

    assert forge_poll.rate_budget("gitlab", REPO_URL) == RateBudget(
        remaining=1900, limit=2000, reset_at=1800000000.0
    )


NOT_AN_MR = "https://gitlab.com/acme/widgets/-/issues/42"


@pytest.mark.parametrize(
    "call",
    [
        lambda: forge_poll.pr_notes("gitlab", NOT_AN_MR, None),
        lambda: forge_poll.post_reply("gitlab", NOT_AN_MR, "reply"),
    ],
    ids=["pr_notes", "post_reply"],
)
def test_poll_gitlab_mr_verbs_refuse_a_malformed_handle_without_a_call(call):
    with patch(GLAB_RUN) as run, pytest.raises(ForgeReadError) as exc:
        call()

    assert _kind_of(exc) == "malformed"
    run.assert_not_called()


def test_poll_repo_notes_stays_unsupported_for_gitlab_without_a_call():
    with patch(GLAB_RUN) as run, pytest.raises(ForgeReadError) as exc:
        forge_poll.repo_notes("gitlab", REPO_URL, None)

    assert _kind_of(exc) == "unsupported"
    run.assert_not_called()
