"""GitLab merge-request notes, rate budget and reply for the poll facade.

``subprocess.run`` is patched where the adapter spawns ``glab``; no test makes a
network call or runs a real ``glab``. The per-host budget is process state, so
an autouse fixture clears it around every test.
"""

from __future__ import annotations

import json
import subprocess
from unittest.mock import patch

import pytest

from pipeline import forge_gitlab_poll, forge_gitlab_reads
from pipeline.forge import ForgeReadError, PrNote, RateBudget

HANDLE = "https://gitlab.com/acme/widgets/-/merge_requests/42"
REPO_URL = "https://gitlab.com/acme/widgets"


@pytest.fixture(autouse=True)
def _clear_recorded_budgets(monkeypatch):
    monkeypatch.setenv("PIPELINE_REPO_URL_HOSTS", "gitlab.com")
    forge_gitlab_poll._budgets.clear()
    yield
    forge_gitlab_poll._budgets.clear()


def _note(note_id, created_at, *, updated_at=None, body="looks good", **extra):
    note = {
        "id": note_id,
        "author": {"id": 7, "username": "reviewer"},
        "created_at": created_at,
        "body": body,
        "system": False,
    }
    if updated_at is not None:
        note["updated_at"] = updated_at
    note.update(extra)
    return note


def _completed(*, stdout="", stderr="", returncode=0):
    return subprocess.CompletedProcess(["glab"], returncode, stdout, stderr)


def _with_headers(body, headers):
    lines = ["HTTP/2.0 200 OK"] + [f"{k}: {v}" for k, v in headers.items()]
    return "\r\n".join(lines) + "\r\n\r\n" + body


# ---------------------------------------------------------------------------
# parse_notes (the extension of gfc-08's parser)
# ---------------------------------------------------------------------------


def test_parse_notes_gives_each_note_an_n_prefixed_id_and_the_handle():
    payload = [_note(5, "2026-12-01T10:00:00.000Z")]

    notes = forge_gitlab_reads.parse_notes(payload, None, handle=HANDLE)

    assert notes[0].note_id == "n5"
    assert notes[0].pr_handle == HANDLE
    assert notes[0].kind == "conversation"
    assert notes[0].edited_by_other is False


def test_parse_notes_handle_defaults_to_empty_for_existing_callers():
    notes = forge_gitlab_reads.parse_notes(
        [_note(5, "2026-12-01T10:00:00.000Z")], None
    )

    assert notes[0].pr_handle == ""


def test_parse_notes_reads_an_inline_note_path_and_new_line():
    position = {"new_path": "src/app.py", "new_line": 12, "old_line": None}
    payload = [_note(6, "2026-12-01T10:00:00.000Z", position=position)]

    notes = forge_gitlab_reads.parse_notes(payload, None)

    assert notes[0].kind == "inline"
    assert notes[0].path == "src/app.py"
    assert notes[0].line == 12


def test_parse_notes_falls_back_to_old_line_for_an_inline_note():
    position = {"new_path": "src/app.py", "new_line": None, "old_line": 9}
    payload = [_note(6, "2026-12-01T10:00:00.000Z", position=position)]

    notes = forge_gitlab_reads.parse_notes(payload, None)

    assert notes[0].line == 9


def test_parse_notes_position_without_new_path_is_a_conversation_note():
    position = {"new_line": 4}
    payload = [_note(6, "2026-12-01T10:00:00.000Z", position=position)]

    notes = forge_gitlab_reads.parse_notes(payload, None)

    assert notes[0].kind == "conversation"
    assert notes[0].path is None
    assert notes[0].line is None


def test_parse_notes_flags_a_note_whose_updated_at_differs_as_edited():
    payload = [
        _note(
            8,
            "2026-12-01T10:00:00.000Z",
            updated_at="2026-12-01T11:00:00.000Z",
        )
    ]

    notes = forge_gitlab_reads.parse_notes(payload, None)

    assert notes[0].edited_by_other is True


def test_parse_notes_does_not_flag_a_note_whose_updated_at_equals_created_at():
    payload = [
        _note(
            8,
            "2026-12-01T10:00:00.000Z",
            updated_at="2026-12-01T10:00:00.000Z",
        )
    ]

    notes = forge_gitlab_reads.parse_notes(payload, None)

    assert notes[0].edited_by_other is False


def test_parse_notes_since_filters_on_updated_at_so_an_edit_is_seen():
    payload = [
        _note(
            1,
            "2026-12-01T10:00:00.000Z",
            updated_at="2026-12-03T10:00:00.000Z",
            body="edited later",
        ),
        _note(2, "2026-12-01T12:00:00.000Z", body="untouched old"),
    ]

    notes = forge_gitlab_reads.parse_notes(payload, "2026-12-02T10:00:00.000Z")

    assert [note.body for note in notes] == ["edited later"]
    assert notes[0].edited_by_other is True


def test_parse_notes_drops_a_note_without_an_integer_id():
    no_id = _note(1, "2026-12-01T10:00:00.000Z")
    del no_id["id"]
    string_id = _note("9", "2026-12-01T11:00:00.000Z", body="string id")
    kept = _note(3, "2026-12-01T12:00:00.000Z", body="kept")

    notes = forge_gitlab_reads.parse_notes([no_id, string_id, kept], None)

    assert [note.body for note in notes] == ["kept"]


def test_parse_notes_still_drops_system_notes_with_the_new_fields():
    payload = [
        _note(1, "2026-12-01T10:00:00.000Z", body="assigned", system=True),
        _note(2, "2026-12-01T11:00:00.000Z", body="kept"),
    ]

    notes = forge_gitlab_reads.parse_notes(payload, None)

    assert [note.body for note in notes] == ["kept"]


# ---------------------------------------------------------------------------
# mr_notes
# ---------------------------------------------------------------------------


def test_mr_notes_argv_reads_the_mr_notes_sorted_by_updated_at_with_no_body():
    with patch.object(
        forge_gitlab_poll.subprocess,
        "run",
        return_value=_completed(stdout=_with_headers("[]", {})),
    ) as run:
        forge_gitlab_poll.mr_notes(HANDLE, None)

    argv = run.call_args.args[0]
    assert argv[:5] == ["glab", "api", "--hostname", "gitlab.com", "--include"]
    path = argv[5]
    assert path == (
        "projects/acme%2Fwidgets/merge_requests/42/notes"
        "?order_by=updated_at&sort=asc&per_page=100"
    )
    assert "--input" not in argv
    assert run.call_args.kwargs.get("timeout") == 30


def test_mr_notes_returns_parsed_notes_for_the_handle():
    payload = json.dumps([_note(5, "2026-12-01T10:00:00.000Z", body="ship it")])
    with patch.object(
        forge_gitlab_poll.subprocess,
        "run",
        return_value=_completed(stdout=_with_headers(payload, {})),
    ):
        notes = forge_gitlab_poll.mr_notes(HANDLE, None)

    assert [(note.note_id, note.body, note.pr_handle) for note in notes] == [
        ("n5", "ship it", HANDLE)
    ]
    assert isinstance(notes[0], PrNote)


def test_mr_notes_records_rate_headers_and_rate_budget_returns_them():
    headers = {
        "RateLimit-Limit": "2000",
        "RateLimit-Remaining": "1500",
        "RateLimit-Reset": "1800000000",
    }
    with patch.object(
        forge_gitlab_poll.subprocess,
        "run",
        return_value=_completed(stdout=_with_headers("[]", headers)),
    ):
        forge_gitlab_poll.mr_notes(HANDLE, None)

    assert forge_gitlab_poll.rate_budget(REPO_URL) == RateBudget(
        remaining=1500, limit=2000, reset_at=1800000000.0
    )


def test_rate_budget_is_none_before_any_call():
    assert forge_gitlab_poll.rate_budget(REPO_URL) is None


def test_rate_budget_is_none_when_the_response_has_no_rate_headers():
    with patch.object(
        forge_gitlab_poll.subprocess,
        "run",
        return_value=_completed(stdout=_with_headers("[]", {})),
    ):
        forge_gitlab_poll.mr_notes(HANDLE, None)

    assert forge_gitlab_poll.rate_budget(REPO_URL) is None


def test_mr_notes_malformed_handle_raises_and_makes_no_call():
    with (
        patch.object(forge_gitlab_poll.subprocess, "run") as run,
        pytest.raises(ForgeReadError) as exc,
    ):
        forge_gitlab_poll.mr_notes("https://gitlab.com/acme/widgets/-/issues/4", None)

    assert str(exc.value) == "malformed"
    run.assert_not_called()


def test_mr_notes_rejects_an_unparseable_since_as_malformed():
    with (
        patch.object(
            forge_gitlab_poll.subprocess,
            "run",
            return_value=_completed(stdout=_with_headers("[]", {})),
        ),
        pytest.raises(ForgeReadError) as exc,
    ):
        forge_gitlab_poll.mr_notes(HANDLE, "last tuesday")

    assert str(exc.value) == "malformed"


def test_mr_notes_unauthorised_is_auth():
    with (
        patch.object(
            forge_gitlab_poll.subprocess,
            "run",
            return_value=_completed(returncode=1, stderr="HTTP 401 secret-text"),
        ),
        pytest.raises(ForgeReadError) as exc,
    ):
        forge_gitlab_poll.mr_notes(HANDLE, None)

    assert str(exc.value) == "auth"
    assert "secret-text" not in str(exc.value)


def test_mr_notes_os_error_is_unavailable():
    with (
        patch.object(forge_gitlab_poll.subprocess, "run", side_effect=OSError("gone")),
        pytest.raises(ForgeReadError) as exc,
    ):
        forge_gitlab_poll.mr_notes(HANDLE, None)

    assert str(exc.value) == "unavailable"


def test_mr_notes_timeout_is_unavailable():
    timeout = subprocess.TimeoutExpired(["glab"], 30)
    with (
        patch.object(forge_gitlab_poll.subprocess, "run", side_effect=timeout),
        pytest.raises(ForgeReadError) as exc,
    ):
        forge_gitlab_poll.mr_notes(HANDLE, None)

    assert str(exc.value) == "unavailable"


# ---------------------------------------------------------------------------
# post_reply
# ---------------------------------------------------------------------------


def test_post_reply_sends_the_body_on_stdin_and_never_in_argv():
    with patch.object(
        forge_gitlab_poll.subprocess, "run", return_value=_completed()
    ) as run:
        forge_gitlab_poll.post_reply(HANDLE, "reply with text")

    argv = run.call_args.args[0]
    assert argv[:2] == ["glab", "api"]
    assert "--method" in argv and argv[argv.index("--method") + 1] == "POST"
    assert argv[-2:] == ["--input", "-"]
    assert "reply with text" not in " ".join(argv)
    assert json.loads(run.call_args.kwargs["input"]) == {"body": "reply with text"}


def test_post_reply_targets_the_mr_notes_path_on_the_handle_host():
    with patch.object(
        forge_gitlab_poll.subprocess, "run", return_value=_completed()
    ) as run:
        forge_gitlab_poll.post_reply(HANDLE, "hi")

    argv = run.call_args.args[0]
    assert "--hostname" in argv and argv[argv.index("--hostname") + 1] == "gitlab.com"
    assert "projects/acme%2Fwidgets/merge_requests/42/notes" in argv


def test_post_reply_401_is_auth():
    with (
        patch.object(
            forge_gitlab_poll.subprocess,
            "run",
            return_value=_completed(returncode=1, stderr="HTTP 401"),
        ),
        pytest.raises(ForgeReadError) as exc,
    ):
        forge_gitlab_poll.post_reply(HANDLE, "hi")

    assert str(exc.value) == "auth"


def test_post_reply_429_with_retry_after_is_rate_limited_with_seconds():
    stderr = "HTTP 429\nRetry-After: 10"
    with (
        patch.object(
            forge_gitlab_poll.subprocess,
            "run",
            return_value=_completed(returncode=1, stderr=stderr),
        ),
        pytest.raises(ForgeReadError) as exc,
    ):
        forge_gitlab_poll.post_reply(HANDLE, "hi")

    assert str(exc.value) == "rate_limited"
    assert exc.value.retry_after == 10.0


def test_post_reply_malformed_handle_makes_no_call():
    with (
        patch.object(forge_gitlab_poll.subprocess, "run") as run,
        pytest.raises(ForgeReadError) as exc,
    ):
        forge_gitlab_poll.post_reply("https://gitlab.com/acme/widgets", "hi")

    assert str(exc.value) == "malformed"
    run.assert_not_called()


def test_post_reply_empty_body_is_malformed_and_makes_no_call():
    with (
        patch.object(forge_gitlab_poll.subprocess, "run") as run,
        pytest.raises(ForgeReadError) as exc,
    ):
        forge_gitlab_poll.post_reply(HANDLE, "")

    assert str(exc.value) == "malformed"
    run.assert_not_called()


# ---------------------------------------------------------------------------
# classify_glab_failure
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("stderr", "kind"),
    [
        ("HTTP 401", "auth"),
        ("HTTP 403", "auth"),
        ("HTTP 404", "not_found"),
        ("HTTP 500", "unavailable"),
        ("HTTP 503", "unavailable"),
        ("something unexpected", "unavailable"),
    ],
)
def test_classify_glab_failure_maps_status_to_kind(stderr, kind):
    assert str(forge_gitlab_poll.classify_glab_failure(1, stderr)) == kind


def test_classify_glab_failure_429_without_retry_after_has_no_delay():
    error = forge_gitlab_poll.classify_glab_failure(1, "HTTP 429")

    assert str(error) == "rate_limited"
    assert error.retry_after is None


def test_classify_glab_failure_keeps_no_stderr_text():
    error = forge_gitlab_poll.classify_glab_failure(1, "HTTP 401 glpat-xyz")

    assert "glpat" not in str(error)
    assert "glpat" not in repr(error.args)
