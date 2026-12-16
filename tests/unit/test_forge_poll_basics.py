"""TDD tests for the poll-side forge read types and ``pipeline/forge_poll.py``.

The enterprise trigger runner polls a (team, repository) slot from the
scheduler tick. These tests pin the value types the poller reads (``PrNote``
with its new defaults, ``ForgeReadError`` with its closed kind vocabulary,
``RateBudget``), the one place ``gh`` stderr is classified, and the
repository-explicit ``rate_budget`` facade. ``subprocess.run`` is patched on
the module under test, so no network call and no real ``gh`` runs.
"""

from __future__ import annotations

import dataclasses
import json
import math
import subprocess
from unittest.mock import patch

import pytest

# pipeline.server is imported explicitly first: a pre-existing import cycle
# makes some pipeline modules unimportable cold in any other order.
import pipeline.server  # noqa: F401
from pipeline import forge, forge_poll
from pipeline.forge import (
    NOTE_KINDS,
    READ_ERROR_KINDS,
    ForgeReadError,
    PrNote,
    RateBudget,
)

REPO_URL = "https://github.com/acme/widgets"
PLANTED_SECRET = "ghp_secret"


def _completed(returncode: int = 0, stdout: str = "", stderr: str = ""):
    return subprocess.CompletedProcess(
        args=[], returncode=returncode, stdout=stdout, stderr=stderr
    )


def _rate_payload(core_remaining: int, graphql_remaining: int) -> str:
    return json.dumps(
        {
            "resources": {
                "core": {"limit": 5000, "remaining": core_remaining, "reset": 1700},
                "graphql": {
                    "limit": 5000,
                    "remaining": graphql_remaining,
                    "reset": 1800,
                },
            }
        }
    )


# --------------------------------------------------------------------------
# PrNote
# --------------------------------------------------------------------------


class TestPrNote:
    def test_original_four_values_get_the_new_defaults(self):
        note = PrNote("42", "octocat", "2026-12-01T00:00:00Z", "looks good")

        assert note.note_id == ""
        assert note.kind == "conversation"
        assert note.path is None
        assert note.line is None
        assert note.edited_by_other is False
        assert note.pr_handle == ""

    def test_full_construction_round_trips_every_field(self):
        note = PrNote(
            author_forge_id="42",
            author_username="octocat",
            created_at="2026-12-01T00:00:00Z",
            body="rename this",
            note_id="n-1",
            kind="inline",
            path="pipeline/x.py",
            line=7,
            edited_by_other=True,
            pr_handle="https://github.com/acme/widgets/pull/3",
        )

        assert dataclasses.asdict(note) == {
            "author_forge_id": "42",
            "author_username": "octocat",
            "created_at": "2026-12-01T00:00:00Z",
            "body": "rename this",
            "note_id": "n-1",
            "kind": "inline",
            "path": "pipeline/x.py",
            "line": 7,
            "edited_by_other": True,
            "pr_handle": "https://github.com/acme/widgets/pull/3",
        }

    def test_note_is_frozen(self):
        note = PrNote("42", "octocat", "2026-12-01T00:00:00Z", "ok")

        with pytest.raises(dataclasses.FrozenInstanceError):
            note.body = "changed"  # type: ignore[misc]

    def test_note_kinds_are_the_three_documented_kinds(self):
        assert "conversation" in NOTE_KINDS
        assert "review" in NOTE_KINDS
        assert "inline" in NOTE_KINDS


# --------------------------------------------------------------------------
# ForgeReadError
# --------------------------------------------------------------------------


class TestForgeReadError:
    @pytest.mark.parametrize("kind", READ_ERROR_KINDS)
    def test_every_documented_kind_is_accepted(self, kind):
        assert str(ForgeReadError(kind)) == kind

    def test_unknown_kind_is_refused(self):
        with pytest.raises(ValueError):
            ForgeReadError("bogus")

    def test_str_is_exactly_the_kind_token(self):
        assert str(ForgeReadError("auth")) == "auth"

    def test_retry_after_is_kept_as_seconds(self):
        exc = ForgeReadError("rate_limited", retry_after=30)

        assert exc.retry_after == 30.0
        assert exc.kind == "rate_limited"

    def test_retry_after_defaults_to_none(self):
        assert ForgeReadError("unavailable").retry_after is None

    def test_negative_retry_after_is_refused(self):
        with pytest.raises(ValueError):
            ForgeReadError("rate_limited", retry_after=-1)

    @pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf])
    def test_non_finite_retry_after_is_refused(self, bad):
        with pytest.raises(ValueError):
            ForgeReadError("rate_limited", retry_after=bad)


# --------------------------------------------------------------------------
# RateBudget
# --------------------------------------------------------------------------


class TestRateBudget:
    def test_zero_limit_has_zero_fraction(self):
        assert RateBudget(0, 0, None).fraction == 0.0

    def test_fraction_is_remaining_over_limit(self):
        assert RateBudget(500, 5000, None).fraction == pytest.approx(0.1)

    def test_negative_limit_has_zero_fraction(self):
        assert RateBudget(10, -1, None).fraction == 0.0


# --------------------------------------------------------------------------
# rate_budget
# --------------------------------------------------------------------------


class TestRateBudget_Github:
    def test_returns_the_budget_with_the_smaller_fraction(self):
        with patch.object(
            forge_poll.subprocess,
            "run",
            return_value=_completed(stdout=_rate_payload(4000, 500)),
        ):
            budget = forge_poll.rate_budget("github", REPO_URL)

        assert budget == RateBudget(remaining=500, limit=5000, reset_at=1800.0)

    def test_core_budget_wins_when_it_is_the_lower_one(self):
        with patch.object(
            forge_poll.subprocess,
            "run",
            return_value=_completed(stdout=_rate_payload(100, 4000)),
        ):
            budget = forge_poll.rate_budget("github", REPO_URL)

        assert budget == RateBudget(remaining=100, limit=5000, reset_at=1700.0)

    def test_argv_names_the_repository_host_and_nothing_else(self):
        with patch.object(
            forge_poll.subprocess,
            "run",
            return_value=_completed(stdout=_rate_payload(4000, 4000)),
        ) as run:
            forge_poll.rate_budget("github", REPO_URL)

        assert run.call_args.args[0] == [
            "gh",
            "api",
            "--hostname",
            "github.com",
            "rate_limit",
        ]

    def test_non_zero_exit_yields_no_budget(self):
        with patch.object(
            forge_poll.subprocess,
            "run",
            return_value=_completed(returncode=1, stderr="HTTP 401"),
        ):
            assert forge_poll.rate_budget("github", REPO_URL) is None

    def test_invalid_json_yields_no_budget(self):
        with patch.object(
            forge_poll.subprocess,
            "run",
            return_value=_completed(stdout="not json"),
        ):
            assert forge_poll.rate_budget("github", REPO_URL) is None

    def test_payload_without_resources_yields_no_budget(self):
        with patch.object(
            forge_poll.subprocess, "run", return_value=_completed(stdout="{}")
        ):
            assert forge_poll.rate_budget("github", REPO_URL) is None

    def test_resource_entry_that_is_not_an_object_yields_no_budget(self):
        payload = json.dumps({"resources": {"core": [1], "graphql": {}}})
        with patch.object(
            forge_poll.subprocess, "run", return_value=_completed(stdout=payload)
        ):
            assert forge_poll.rate_budget("github", REPO_URL) is None

    def test_os_error_yields_no_budget(self):
        with patch.object(forge_poll.subprocess, "run", side_effect=OSError("gone")):
            assert forge_poll.rate_budget("github", REPO_URL) is None

    def test_timeout_yields_no_budget(self):
        with patch.object(
            forge_poll.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired(cmd="gh", timeout=30),
        ):
            assert forge_poll.rate_budget("github", REPO_URL) is None


class TestRateBudget_Gitlab:
    def test_gitlab_returns_no_budget_in_this_story(self, monkeypatch):
        monkeypatch.setenv("PIPELINE_REPO_URL_HOSTS", "gitlab.com")
        with patch.object(forge_poll.subprocess, "run") as run:
            budget = forge_poll.rate_budget("gitlab", "https://gitlab.com/acme/widgets")

        assert budget is None
        run.assert_not_called()


# --------------------------------------------------------------------------
# rate_budget refusals
# --------------------------------------------------------------------------


class TestRateBudget_Refusals:
    @pytest.mark.parametrize(
        "repo_url",
        ["file:///x", "https://github.com/only-owner", "https://evil.example/a/b"],
    )
    def test_a_repo_url_parse_repo_url_refuses_is_malformed(self, repo_url):
        with (
            patch.object(forge_poll.subprocess, "run") as run,
            pytest.raises(ForgeReadError) as excinfo,
        ):
            forge_poll.rate_budget("github", repo_url)

        assert str(excinfo.value) == "malformed"
        run.assert_not_called()

    def test_an_unknown_forge_is_unsupported(self):
        with (
            patch.object(forge_poll.subprocess, "run") as run,
            pytest.raises(ForgeReadError) as excinfo,
        ):
            forge_poll.rate_budget("bitbucket", REPO_URL)

        assert str(excinfo.value) == "unsupported"
        run.assert_not_called()


# --------------------------------------------------------------------------
# classify_gh_failure
# --------------------------------------------------------------------------


class TestClassifyGhFailure:
    def test_http_401_is_auth(self):
        exc = forge_poll.classify_gh_failure(1, "HTTP 401: Bad credentials")

        assert str(exc) == "auth"

    def test_http_403_without_rate_limit_text_is_auth(self):
        exc = forge_poll.classify_gh_failure(1, "HTTP 403: Resource not accessible")

        assert str(exc) == "auth"
        assert exc.retry_after is None

    def test_http_403_rate_limit_is_rate_limited_case_insensitively(self):
        exc = forge_poll.classify_gh_failure(1, "HTTP 403: API RATE LIMIT exceeded")

        assert str(exc) == "rate_limited"
        assert exc.retry_after is None

    def test_retry_after_header_becomes_seconds(self):
        exc = forge_poll.classify_gh_failure(
            1, "HTTP 403: rate limit exceeded\nRetry-After: 30\n"
        )

        assert str(exc) == "rate_limited"
        assert exc.retry_after == 30.0

    def test_http_429_is_rate_limited(self):
        exc = forge_poll.classify_gh_failure(1, "HTTP 429: Too Many Requests")

        assert str(exc) == "rate_limited"

    def test_http_404_is_not_found(self):
        exc = forge_poll.classify_gh_failure(1, "HTTP 404: Not Found")

        assert str(exc) == "not_found"

    @pytest.mark.parametrize("status", [500, 502, 503])
    def test_http_5xx_is_unavailable(self, status):
        exc = forge_poll.classify_gh_failure(1, f"HTTP {status}: server error")

        assert str(exc) == "unavailable"

    def test_unrecognised_stderr_is_unavailable(self):
        exc = forge_poll.classify_gh_failure(1, "something unexpected")

        assert str(exc) == "unavailable"

    def test_empty_stderr_is_unavailable(self):
        assert str(forge_poll.classify_gh_failure(1, "")) == "unavailable"

    def test_planted_secret_in_stderr_never_reaches_the_exception(self):
        exc = forge_poll.classify_gh_failure(
            1, f"HTTP 401: token {PLANTED_SECRET} is bad"
        )

        assert str(exc) == "auth"
        assert PLANTED_SECRET not in str(exc)
        assert PLANTED_SECRET not in repr(exc)


# --------------------------------------------------------------------------
# module surface
# --------------------------------------------------------------------------


class TestPublicNames:
    @pytest.mark.parametrize(
        "name",
        ["ForgeReadError", "RateBudget", "NOTE_KINDS", "READ_ERROR_KINDS"],
    )
    def test_new_read_names_are_exported_from_forge(self, name):
        assert name in forge.__all__

    def test_forge_poll_exposes_the_facade(self):
        assert callable(forge_poll.rate_budget)
        assert callable(forge_poll.classify_gh_failure)
