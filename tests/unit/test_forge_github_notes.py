"""TDD tests for the GitHub GraphQL PR-notes reads and the poll-side facade.

``pipeline/forge_github_notes.py`` reads every open agent PR's conversation
comments, review summaries and inline review comments of one repository in ONE
``gh api graphql`` call, and parses them into :class:`PrNote`. These tests drive
the real parser with ``subprocess.run`` patched on the module under test, so the
argv the module issues and the JSON it reads are both observable. No network
call and no real ``gh`` runs.
"""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

# pipeline.server is imported explicitly first: a pre-existing import cycle
# makes some pipeline modules unimportable cold in any other order.
import pipeline.server  # noqa: F401
from pipeline import forge, forge_github_notes, forge_poll
from pipeline.forge import MAX_NOTE_BODY, MAX_NOTES, ForgeReadError, PrNote
from pipeline.forge_github import GitHubForge
from pipeline.story_evidence import REDACTED

REPO_URL = "https://github.com/acme/widgets"
PR_URL = "https://github.com/acme/widgets/pull/7"
HANDLE = "https://github.com/acme/widgets/pull/7"
_EPOCH = datetime(2026, 12, 1, 10, 0, 0, tzinfo=UTC)
_DEFAULT_AUTHOR = object()


def _ts(seconds: int) -> str:
    """An ISO-8601 UTC timestamp ``seconds`` after the fixture epoch."""
    return (_EPOCH + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _author(login: str = "octocat", db_id: int = 1) -> dict:
    return {"login": login, "databaseId": db_id}


def _node(
    db_id: int,
    created: int,
    *,
    body: str = "looks good",
    updated: int | None = None,
    author: object = _DEFAULT_AUTHOR,
    editor: dict | None = None,
    **extra,
) -> dict:
    node = {
        "databaseId": db_id,
        "body": body,
        "createdAt": _ts(created),
        "updatedAt": _ts(created if updated is None else updated),
        "author": _author() if author is _DEFAULT_AUTHOR else author,
        "editor": editor,
    }
    node.update(extra)
    return node


def _thread(*comments: dict) -> dict:
    return {"comments": {"nodes": list(comments)}}


def _pr(
    *,
    head: str = "agent/PIPE-1",
    url: str = PR_URL,
    comments: tuple = (),
    reviews: tuple = (),
    threads: tuple = (),
) -> dict:
    return {
        "url": url,
        "headRefName": head,
        "comments": {"nodes": list(comments)},
        "reviews": {"nodes": list(reviews)},
        "reviewThreads": {"nodes": list(threads)},
    }


def _repo_payload(*prs: dict) -> dict:
    return {"data": {"repository": {"pullRequests": {"nodes": list(prs)}}}}


def _pr_payload(pr: dict | None) -> dict:
    return {"data": {"repository": {"pullRequest": pr}}}


def _completed(returncode: int = 0, stdout: str = "", stderr: str = ""):
    return subprocess.CompletedProcess(
        args=[], returncode=returncode, stdout=stdout, stderr=stderr
    )


def _ok(payload: dict):
    return _completed(0, json.dumps(payload))


def _kind_of(exc: pytest.ExceptionInfo) -> str:
    return exc.value.kind


# ---------------------------------------------------------------------------
# fetch_repo_notes: mapping, filtering and prefixes
# ---------------------------------------------------------------------------


def test_repo_notes_keeps_only_agent_prs_and_maps_all_three_kinds():
    agent = _pr(
        comments=(_node(11, 10, body="conversation"),),
        reviews=(_node(21, 20, body="changes requested"),),
        threads=(_thread(_node(31, 30, body="inline", path="pipeline/x.py", line=42)),),
    )
    human = _pr(
        head="feature/manual",
        url="https://github.com/acme/widgets/pull/8",
        comments=(_node(99, 5, body="not an agent PR"),),
    )

    with patch(
        "pipeline.forge_github_notes.subprocess.run",
        return_value=_ok(_repo_payload(agent, human)),
    ):
        notes = forge_github_notes.fetch_repo_notes(REPO_URL, None)

    assert [note.note_id for note in notes] == ["c11", "r21", "i31"]
    assert [note.kind for note in notes] == ["conversation", "review", "inline"]
    assert [note.pr_handle for note in notes] == [PR_URL] * 3
    assert notes[2].path == "pipeline/x.py"
    assert notes[2].line == 42
    assert notes[0].path is None and notes[0].line is None
    assert notes[1].path is None and notes[1].line is None


def test_repo_notes_maps_author_identity_and_body():
    pr = _pr(comments=(_node(11, 10, body="ship it", author=_author("ada", 555)),))

    with patch(
        "pipeline.forge_github_notes.subprocess.run",
        return_value=_ok(_repo_payload(pr)),
    ):
        (note,) = forge_github_notes.fetch_repo_notes(REPO_URL, None)

    assert note == PrNote(
        author_forge_id="555",
        author_username="ada",
        created_at=_ts(10),
        body="ship it",
        note_id="c11",
        kind="conversation",
        path=None,
        line=None,
        edited_by_other=False,
        pr_handle=PR_URL,
    )


def test_repo_notes_is_empty_when_no_pr_is_an_agent_pr():
    human = _pr(head="feature/manual", comments=(_node(1, 1),))

    with patch(
        "pipeline.forge_github_notes.subprocess.run",
        return_value=_ok(_repo_payload(human)),
    ):
        assert forge_github_notes.fetch_repo_notes(REPO_URL, None) == []


def test_repo_notes_drops_an_empty_review_but_keeps_a_non_empty_one():
    pr = _pr(
        reviews=(
            _node(21, 20, body="   \n\t "),
            _node(22, 21, body="approve with a note"),
        ),
    )

    with patch(
        "pipeline.forge_github_notes.subprocess.run",
        return_value=_ok(_repo_payload(pr)),
    ):
        notes = forge_github_notes.fetch_repo_notes(REPO_URL, None)

    assert [note.note_id for note in notes] == ["r22"]


def test_repo_notes_drops_a_node_whose_author_is_null_as_a_ghost():
    pr = _pr(
        comments=(
            _node(11, 10, author=None),
            _node(12, 11, body="kept"),
        ),
    )

    with patch(
        "pipeline.forge_github_notes.subprocess.run",
        return_value=_ok(_repo_payload(pr)),
    ):
        notes = forge_github_notes.fetch_repo_notes(REPO_URL, None)

    assert [note.note_id for note in notes] == ["c12"]


def test_repo_notes_drops_a_node_whose_author_has_no_database_id():
    pr = _pr(comments=(_node(11, 10, author={"login": "ghost"}),))

    with patch(
        "pipeline.forge_github_notes.subprocess.run",
        return_value=_ok(_repo_payload(pr)),
    ):
        assert forge_github_notes.fetch_repo_notes(REPO_URL, None) == []


def test_repo_notes_marks_edited_by_other_when_the_editor_is_someone_else():
    pr = _pr(
        comments=(
            _node(11, 10, editor=None),
            _node(12, 11, editor={"login": "octocat"}),
            _node(13, 12, editor={"login": "mallory"}),
        ),
    )

    with patch(
        "pipeline.forge_github_notes.subprocess.run",
        return_value=_ok(_repo_payload(pr)),
    ):
        notes = forge_github_notes.fetch_repo_notes(REPO_URL, None)

    assert [note.edited_by_other for note in notes] == [False, False, True]


def test_repo_notes_inline_line_is_none_when_github_has_no_line():
    pr = _pr(threads=(_thread(_node(31, 30, path="a.py", line=None)),))

    with patch(
        "pipeline.forge_github_notes.subprocess.run",
        return_value=_ok(_repo_payload(pr)),
    ):
        (note,) = forge_github_notes.fetch_repo_notes(REPO_URL, None)

    assert note.kind == "inline"
    assert note.path == "a.py"
    assert note.line is None


# ---------------------------------------------------------------------------
# since, ordering and the cap
# ---------------------------------------------------------------------------


def test_since_keeps_only_notes_updated_strictly_after_it():
    pr = _pr(
        comments=(
            _node(11, 10, updated=50),  # updated at the cursor: dropped
            _node(12, 20, updated=61),  # updated after the cursor: kept
            _node(13, 5, updated=70),  # created before, edited after: kept
        ),
    )

    with patch(
        "pipeline.forge_github_notes.subprocess.run",
        return_value=_ok(_repo_payload(pr)),
    ):
        notes = forge_github_notes.fetch_repo_notes(REPO_URL, _ts(50))

    assert [note.note_id for note in notes] == ["c13", "c12"]


def test_notes_are_returned_oldest_first_by_created_at_then_note_id():
    pr = _pr(
        comments=(_node(12, 30), _node(11, 10)),
        reviews=(_node(21, 20),),
    )

    with patch(
        "pipeline.forge_github_notes.subprocess.run",
        return_value=_ok(_repo_payload(pr)),
    ):
        notes = forge_github_notes.fetch_repo_notes(REPO_URL, None)

    assert [note.note_id for note in notes] == ["c11", "r21", "c12"]


def test_cap_keeps_the_oldest_max_notes_and_drops_the_newest():
    assert MAX_NOTES == 100
    comments = tuple(_node(index, index) for index in range(1, 151))
    pr = _pr(comments=comments)

    with patch(
        "pipeline.forge_github_notes.subprocess.run",
        return_value=_ok(_repo_payload(pr)),
    ):
        notes = forge_github_notes.fetch_repo_notes(REPO_URL, None)

    assert len(notes) == MAX_NOTES
    assert [note.note_id for note in notes] == [f"c{i}" for i in range(1, 101)]


def test_body_is_stripped_of_control_characters_and_secrets_then_bounded():
    token = "ghp_" + "a" * 36
    raw = "\x1b[31mhello " + token + " " + "x" * (MAX_NOTE_BODY + 50)
    pr = _pr(comments=(_node(11, 10, body=raw),))

    with patch(
        "pipeline.forge_github_notes.subprocess.run",
        return_value=_ok(_repo_payload(pr)),
    ):
        (note,) = forge_github_notes.fetch_repo_notes(REPO_URL, None)

    assert "\x1b" not in note.body
    assert note.body.startswith("[31mhello ")
    assert token not in note.body
    assert REDACTED in note.body
    assert len(note.body) <= MAX_NOTE_BODY


# ---------------------------------------------------------------------------
# argv and the query text
# ---------------------------------------------------------------------------


def test_repo_argv_passes_owner_and_name_as_graphql_variables():
    with patch(
        "pipeline.forge_github_notes.subprocess.run",
        return_value=_ok(_repo_payload()),
    ) as run:
        forge_github_notes.fetch_repo_notes(REPO_URL, None)

    argv = run.call_args.args[0]
    assert argv[:4] == ["gh", "api", "--hostname", "github.com"]
    assert argv[argv.index("owner=acme") - 1] == "-F"
    assert argv[argv.index("name=widgets") - 1] == "-F"
    query = next(arg for arg in argv if arg.startswith("query="))
    assert "acme" not in query
    assert "widgets" not in query
    assert "$owner" in query and "$name" in query
    assert run.call_args.kwargs["timeout"] == 30
    assert run.call_args.kwargs["capture_output"] is True


# ---------------------------------------------------------------------------
# since and repo_url validation: refused before any subprocess call
# ---------------------------------------------------------------------------


def test_unparseable_since_is_malformed_with_zero_subprocess_calls():
    with (
        patch("pipeline.forge_github_notes.subprocess.run") as run,
        pytest.raises(ForgeReadError) as exc,
    ):
        forge_github_notes.fetch_repo_notes(REPO_URL, "last tuesday")

    assert _kind_of(exc) == "malformed"
    assert str(exc.value) == "malformed"
    run.assert_not_called()


def test_naive_since_without_a_timezone_is_malformed():
    with (
        patch("pipeline.forge_github_notes.subprocess.run") as run,
        pytest.raises(ForgeReadError) as exc,
    ):
        forge_github_notes.fetch_repo_notes(REPO_URL, "2026-12-01T10:00:00")

    assert _kind_of(exc) == "malformed"
    run.assert_not_called()


@pytest.mark.parametrize(
    "repo_url",
    [
        "https://github.com/acme",
        "http://github.com/acme/widgets",
        "https://evil.example/acme/widgets",
        "",
    ],
)
def test_repo_url_outside_the_allow_list_is_malformed_with_zero_calls(repo_url):
    with (
        patch("pipeline.forge_github_notes.subprocess.run") as run,
        pytest.raises(ForgeReadError) as exc,
    ):
        forge_github_notes.fetch_repo_notes(repo_url, None)

    assert _kind_of(exc) == "malformed"
    run.assert_not_called()


# ---------------------------------------------------------------------------
# failures
# ---------------------------------------------------------------------------


def test_http_401_is_auth():
    failed = _completed(1, "", "gh: Bad credentials (HTTP 401)")

    with (
        patch("pipeline.forge_github_notes.subprocess.run", return_value=failed),
        pytest.raises(ForgeReadError) as exc,
    ):
        forge_github_notes.fetch_repo_notes(REPO_URL, None)

    assert _kind_of(exc) == "auth"


def test_graphql_rate_limited_error_is_rate_limited():
    body = {
        "data": None,
        "errors": [{"type": "RATE_LIMITED", "message": "API rate limit exceeded"}],
    }

    with (
        patch(
            "pipeline.forge_github_notes.subprocess.run",
            return_value=_completed(0, json.dumps(body)),
        ),
        pytest.raises(ForgeReadError) as exc,
    ):
        forge_github_notes.fetch_repo_notes(REPO_URL, None)

    assert _kind_of(exc) == "rate_limited"


def test_other_graphql_errors_are_malformed():
    body = {"data": None, "errors": [{"type": "NOT_FOUND", "message": "gone"}]}

    with (
        patch(
            "pipeline.forge_github_notes.subprocess.run",
            return_value=_completed(0, json.dumps(body)),
        ),
        pytest.raises(ForgeReadError) as exc,
    ):
        forge_github_notes.fetch_repo_notes(REPO_URL, None)

    assert _kind_of(exc) == "malformed"


def test_invalid_json_is_malformed():
    with (
        patch(
            "pipeline.forge_github_notes.subprocess.run",
            return_value=_completed(0, "<html>not json</html>"),
        ),
        pytest.raises(ForgeReadError) as exc,
    ):
        forge_github_notes.fetch_repo_notes(REPO_URL, None)

    assert _kind_of(exc) == "malformed"


def test_null_repository_is_malformed():
    with (
        patch(
            "pipeline.forge_github_notes.subprocess.run",
            return_value=_ok({"data": {"repository": None}}),
        ),
        pytest.raises(ForgeReadError) as exc,
    ):
        forge_github_notes.fetch_repo_notes(REPO_URL, None)

    assert _kind_of(exc) == "malformed"


def test_timeout_is_unavailable():
    with (
        patch(
            "pipeline.forge_github_notes.subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd="gh", timeout=30),
        ),
        pytest.raises(ForgeReadError) as exc,
    ):
        forge_github_notes.fetch_repo_notes(REPO_URL, None)

    assert _kind_of(exc) == "unavailable"


def test_missing_gh_binary_is_unavailable():
    with (
        patch(
            "pipeline.forge_github_notes.subprocess.run",
            side_effect=FileNotFoundError("gh"),
        ),
        pytest.raises(ForgeReadError) as exc,
    ):
        forge_github_notes.fetch_repo_notes(REPO_URL, None)

    assert _kind_of(exc) == "unavailable"


# ---------------------------------------------------------------------------
# fetch_pr_notes: one PR beyond the 50-PR window
# ---------------------------------------------------------------------------


def test_pr_notes_reads_one_pull_request_by_number_and_host():
    pr = _pr(comments=(_node(11, 10, body="one PR"),))

    with patch(
        "pipeline.forge_github_notes.subprocess.run",
        return_value=_ok(_pr_payload(pr)),
    ) as run:
        notes = forge_github_notes.fetch_pr_notes(HANDLE, None)

    assert [note.body for note in notes] == ["one PR"]
    argv = run.call_args.args[0]
    assert argv[:4] == ["gh", "api", "--hostname", "github.com"]
    assert argv[argv.index("number=7") - 1] == "-F"


@pytest.mark.parametrize(
    "handle",
    [
        "https://github.com/o/r/issues/3",
        "http://github.com/o/r/pull/3",
        "https://github.com/o/r/pull/3?x=1",
        "https://github.com/o/r/pull/abc",
        "https://github.com/o/r/pull/0",
        "https://github.com:8443/o/r/pull/3",
        "https://user@github.com/o/r/pull/3",
        "https://github.com/o/r/pull/3/files",
        "",
    ],
)
def test_pr_notes_refuses_a_malformed_handle_with_zero_calls(handle):
    with (
        patch("pipeline.forge_github_notes.subprocess.run") as run,
        pytest.raises(ForgeReadError) as exc,
    ):
        forge_github_notes.fetch_pr_notes(handle, None)

    assert _kind_of(exc) == "malformed"
    run.assert_not_called()


def test_pr_notes_with_a_missing_pull_request_is_not_found():
    with (
        patch(
            "pipeline.forge_github_notes.subprocess.run",
            return_value=_ok(_pr_payload(None)),
        ),
        pytest.raises(ForgeReadError) as exc,
    ):
        forge_github_notes.fetch_pr_notes(HANDLE, None)

    assert _kind_of(exc) == "not_found"


def test_pr_notes_applies_since_like_the_repo_read():
    pr = _pr(comments=(_node(11, 10, updated=10), _node(12, 20, updated=30)))

    with patch(
        "pipeline.forge_github_notes.subprocess.run",
        return_value=_ok(_pr_payload(pr)),
    ):
        notes = forge_github_notes.fetch_pr_notes(HANDLE, _ts(20))

    assert [note.note_id for note in notes] == ["c12"]


# ---------------------------------------------------------------------------
# post_reply
# ---------------------------------------------------------------------------


def test_post_reply_sends_the_body_on_stdin_and_never_in_argv():
    body = "Fagan: reply text\nwith a second line"

    with patch(
        "pipeline.forge_github_notes.subprocess.run",
        return_value=_completed(0),
    ) as run:
        forge_github_notes.post_reply(HANDLE, body)

    argv = run.call_args.args[0]
    assert argv == ["gh", "pr", "comment", HANDLE, "--body-file", "-"]
    assert run.call_args.kwargs["input"] == body
    assert all(body not in arg for arg in argv)


def test_post_reply_refuses_a_malformed_handle_with_zero_calls():
    with (
        patch("pipeline.forge_github_notes.subprocess.run") as run,
        pytest.raises(ForgeReadError) as exc,
    ):
        forge_github_notes.post_reply("https://github.com/o/r/issues/3", "hi")

    assert _kind_of(exc) == "malformed"
    run.assert_not_called()


def test_post_reply_failure_is_classified_and_carries_no_stderr():
    failed = _completed(1, "", "HTTP 401 secret-stderr-text")

    with (
        patch("pipeline.forge_github_notes.subprocess.run", return_value=failed),
        pytest.raises(ForgeReadError) as exc,
    ):
        forge_github_notes.post_reply(HANDLE, "hi")

    assert _kind_of(exc) == "auth"
    assert "secret-stderr-text" not in str(exc.value)


def test_post_reply_timeout_is_unavailable():
    with (
        patch(
            "pipeline.forge_github_notes.subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd="gh", timeout=30),
        ),
        pytest.raises(ForgeReadError) as exc,
    ):
        forge_github_notes.post_reply(HANDLE, "hi")

    assert _kind_of(exc) == "unavailable"


# ---------------------------------------------------------------------------
# GitHubForge.pr_notes: the Protocol verb never raises
# ---------------------------------------------------------------------------


def test_github_forge_pr_notes_is_empty_when_the_read_fails():
    failed = _completed(1, "", "gh: server error (HTTP 500)")

    with patch("pipeline.forge_github_notes.subprocess.run", return_value=failed):
        assert GitHubForge().pr_notes(HANDLE, None) == []


def test_github_forge_pr_notes_returns_the_parsed_notes_when_the_read_succeeds():
    pr = _pr(comments=(_node(11, 10, body="from the forge"),))

    with patch(
        "pipeline.forge_github_notes.subprocess.run",
        return_value=_ok(_pr_payload(pr)),
    ):
        notes = GitHubForge().pr_notes(HANDLE, None)

    assert [note.body for note in notes] == ["from the forge"]
    assert all(isinstance(note, forge.PrNote) for note in notes)


def test_github_forge_pr_notes_is_empty_for_a_malformed_handle_without_a_call():
    with patch("pipeline.forge_github_notes.subprocess.run") as run:
        assert GitHubForge().pr_notes("https://github.com/o/r/issues/3", None) == []

    run.assert_not_called()


# ---------------------------------------------------------------------------
# forge_poll facade: github delegates, gitlab is unsupported until ftc-09
# ---------------------------------------------------------------------------


def test_poll_repo_notes_delegates_for_github():
    pr = _pr(comments=(_node(11, 10, body="via poll"),))

    with patch(
        "pipeline.forge_github_notes.subprocess.run",
        return_value=_ok(_repo_payload(pr)),
    ):
        notes = forge_poll.repo_notes("github", REPO_URL, None)

    assert [note.body for note in notes] == ["via poll"]


def test_poll_pr_notes_delegates_for_github():
    pr = _pr(comments=(_node(11, 10, body="one"),))

    with patch(
        "pipeline.forge_github_notes.subprocess.run",
        return_value=_ok(_pr_payload(pr)),
    ):
        notes = forge_poll.pr_notes("github", HANDLE, None)

    assert [note.body for note in notes] == ["one"]


def test_poll_post_reply_delegates_for_github():
    with patch(
        "pipeline.forge_github_notes.subprocess.run",
        return_value=_completed(0),
    ) as run:
        forge_poll.post_reply("github", HANDLE, "reply")

    assert run.call_args.args[0][:3] == ["gh", "pr", "comment"]


@pytest.mark.parametrize("verb", ["repo_notes", "pr_notes", "post_reply"])
def test_poll_notes_verbs_are_unsupported_for_gitlab_without_a_call(verb):
    args = {
        "repo_notes": (REPO_URL, None),
        "pr_notes": (HANDLE, None),
        "post_reply": (HANDLE, "reply"),
    }[verb]

    with (
        patch("pipeline.forge_github_notes.subprocess.run") as run,
        pytest.raises(ForgeReadError) as exc,
    ):
        getattr(forge_poll, verb)("gitlab", *args)

    assert _kind_of(exc) == "unsupported"
    run.assert_not_called()


@pytest.mark.parametrize("verb", ["repo_notes", "pr_notes", "post_reply"])
def test_poll_notes_verbs_refuse_an_unknown_forge(verb):
    args = {
        "repo_notes": (REPO_URL, None),
        "pr_notes": (HANDLE, None),
        "post_reply": (HANDLE, "reply"),
    }[verb]

    with (
        patch("pipeline.forge_github_notes.subprocess.run") as run,
        pytest.raises(ForgeReadError) as exc,
    ):
        getattr(forge_poll, verb)("bitbucket", *args)

    assert _kind_of(exc) == "unsupported"
    run.assert_not_called()


def test_new_names_are_exported_by_membership():
    assert {"fetch_repo_notes", "fetch_pr_notes", "post_reply"} <= set(
        forge_github_notes.__all__
    )
    assert {"repo_notes", "pr_notes", "post_reply"} <= set(forge_poll.__all__)
