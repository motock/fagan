"""Tests for the ``test_report`` and ``pr_notes`` read verbs.

Both verbs are optional: the protocol documents them, but a plugin adapter
that lacks them still loads, and callers reach them through
``getattr(forge, "test_report", None)``. Every payload here is a replayed
GitLab JSON shape; nothing touches the network or a real ``glab``.

Untrusted text (test names, failure output, note bodies) must come back
stripped of control characters, redacted and bounded. The negative cases pin
the fail-closed answers: a malformed count voids the whole report, and a note
without an author id is dropped rather than attributed to nobody.
"""

from __future__ import annotations

import copy
import json
import subprocess

import pytest

from pipeline import forge as forge_mod
from pipeline import forge_gitlab_reads
from pipeline.forge_github import GitHubForge
from pipeline.forge_gitlab import GitLabForge

BRANCH = "feature/x"
SHA = "abc123"
URL = "https://gitlab.com/g/p/-/merge_requests/42"
PLUGIN_SPEC = f"{__name__}:make_forge"


# ---------------------------------------------------------------------------
# Fixtures and fakes
# ---------------------------------------------------------------------------


def _report_payload():
    """Two suites, six cases: 3 passed, 1 failed, 1 skipped, 1 error."""
    return {
        "total_count": 6,
        "success_count": 3,
        "failed_count": 1,
        "skipped_count": 1,
        "error_count": 1,
        "test_suites": [
            {
                "name": "suite-a",
                "test_cases": [
                    {"name": "adds", "status": "success", "system_output": ""},
                    {"name": "subtracts", "status": "success", "system_output": ""},
                    {"name": "divides", "status": "failed", "system_output": "ZeroDivisionError"},
                    {"name": "todo", "status": "skipped", "system_output": ""},
                ],
            },
            {
                "name": "suite-b",
                "test_cases": [
                    {"name": "loads", "status": "error", "system_output": "fixture missing"},
                    {"name": "saves", "status": "success", "system_output": ""},
                ],
            },
        ],
    }


def _note(
    note_id,
    created_at,
    *,
    body="looks good",
    system=False,
    author_id=7,
    username="reviewer",
):
    author = {"id": author_id, "username": username}
    return {
        "id": note_id,
        "author": author,
        "created_at": created_at,
        "body": body,
        "system": system,
    }


class FakeGlab:
    """Records argv; replays ``handler(argv)`` as JSON, or fails the way glab does."""

    def __init__(self, handler=None, *, mode="ok"):
        self.calls: list[list[str]] = []
        self.handler = handler
        self.mode = mode

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        if self.mode == "missing":
            raise FileNotFoundError("glab")
        if self.mode == "error":
            return subprocess.CompletedProcess(argv, 1, "", "boom")
        payload = self.handler(list(argv)) if self.handler else {}
        stdout = payload if isinstance(payload, str) else json.dumps(payload)
        return subprocess.CompletedProcess(argv, 0, stdout, "")


def _patch_glab(monkeypatch, handler=None, *, mode="ok"):
    fake = FakeGlab(handler, mode=mode)
    monkeypatch.setattr("pipeline.forge_gitlab.subprocess.run", fake)
    return fake


@pytest.fixture
def repo_cwd(monkeypatch):
    """Pin the directory the GitLab adapter queries, without importing server."""
    monkeypatch.setattr("pipeline.forge_gitlab._repo_cwd", lambda: "/repo")
    return "/repo"


# ---------------------------------------------------------------------------
# Protocol shape and the optional-verb contract
# ---------------------------------------------------------------------------


def test_forge_module_exports_read_verb_types():
    exported = set(forge_mod.__all__)
    assert {"TestCase", "TestReport", "PrNote", "sanitize_untrusted"} <= exported


def test_read_verbs_are_not_required_methods():
    # A plugin adapter without the optional verbs must keep loading.
    assert "test_report" not in forge_mod._FORGE_METHODS
    assert "pr_notes" not in forge_mod._FORGE_METHODS


class _StubForge:
    """A plugin adapter that provides the required verbs and nothing more."""

    def __init__(self, repo_root):
        self.repo_root = repo_root

    def open_pr(self, worktree, branch, title, body):
        return "handle"

    def update_pr_title(self, worktree, branch, title):
        return None

    def comment_pr(self, worktree, body):
        return None

    def merge_pr(self, worktree, branch, subject):
        return subject

    def pr_title(self, worktree, branch):
        return ""

    def pr_state(self, handle):
        return "UNKNOWN"

    def checks_status(self, branch, sha):
        return {}

    def has_ci_config(self, repo_root):
        return False

    def checks_snapshot(self, branch, sha):
        return forge_mod.CISnapshot()

    def failure_excerpt(self, branch):
        return None

    def rerun_failed(self, sha):
        return False

    def prepare_merge(self, worktree, branch):
        return {"ok": True, "error": "", "pushed_sha": "", "auto_resolved": False}


def make_forge(repo_root):
    """Plugin factory under test: builds an adapter without the read verbs."""
    return _StubForge(repo_root)


def test_plugin_adapter_without_read_verbs_still_loads(monkeypatch, tmp_path):
    forge_mod._CACHE.clear()
    monkeypatch.setenv("PIPELINE_FORGE_PLUGIN", PLUGIN_SPEC)
    monkeypatch.delenv("PIPELINE_FORGE", raising=False)
    try:
        adapter = forge_mod.get_forge(str(tmp_path))
    finally:
        forge_mod._CACHE.clear()
    assert isinstance(adapter, _StubForge)
    assert getattr(adapter, "test_report", None) is None
    assert getattr(adapter, "pr_notes", None) is None


# ---------------------------------------------------------------------------
# sanitize_untrusted
# ---------------------------------------------------------------------------


def test_sanitize_strips_control_characters_but_keeps_newline_and_tab():
    raw = "a\x1b[31mred\x00\x07\nnext\tline\x7f"
    assert forge_mod.sanitize_untrusted(raw, 500) == "a[31mred\nnext\tline"


def test_sanitize_redacts_gitlab_token_and_github_token():
    gitlab = "glpat-" + "A" * 24
    github = "ghp_" + "B" * 36
    cleaned = forge_mod.sanitize_untrusted(f"{gitlab} and {github}", 500)
    assert "glpat-" not in cleaned
    assert "ghp_" not in cleaned
    assert "[redacted]" in cleaned


def test_sanitize_truncates_to_limit_after_redaction():
    assert forge_mod.sanitize_untrusted("x" * 2000, 500) == "x" * 500


def test_sanitize_leaves_short_clean_text_unchanged():
    assert forge_mod.sanitize_untrusted("plain text", 500) == "plain text"


# ---------------------------------------------------------------------------
# parse_test_report: the positive shape
# ---------------------------------------------------------------------------


def test_parse_test_report_counts_and_failing_cases_from_realistic_payload():
    report = forge_gitlab_reads.parse_test_report(_report_payload())

    assert report is not None
    assert (report.total, report.passed, report.failed, report.skipped, report.errored) == (
        6, 3, 1, 1, 1,
    )
    assert report.failing == (
        forge_mod.TestCase(
            suite="suite-a", name="divides", status="failed",
            message="ZeroDivisionError",
        ),
        forge_mod.TestCase(
            suite="suite-b", name="loads", status="error",
            message="fixture missing",
        ),
    )


def test_parse_test_report_keeps_only_failed_and_error_cases():
    report = forge_gitlab_reads.parse_test_report(_report_payload())

    assert report is not None
    assert {case.status for case in report.failing} <= {"failed", "error"}
    assert "todo" not in {case.name for case in report.failing}


def test_parse_test_report_caps_failing_cases_at_fifty():
    payload = {
        "total_count": 60,
        "success_count": 0,
        "failed_count": 60,
        "skipped_count": 0,
        "error_count": 0,
        "test_suites": [
            {
                "name": "bulk",
                "test_cases": [
                    {"name": f"case-{i}", "status": "failed", "system_output": ""}
                    for i in range(60)
                ],
            }
        ],
    }

    report = forge_gitlab_reads.parse_test_report(payload)

    assert report is not None
    assert len(report.failing) == 50
    assert report.failing[0].name == "case-0"
    assert report.failing[-1].name == "case-49"


def test_parse_test_report_truncates_system_output_to_500_characters():
    payload = _report_payload()
    payload["test_suites"][0]["test_cases"][2]["system_output"] = "x" * 2000

    report = forge_gitlab_reads.parse_test_report(payload)

    assert report is not None
    assert len(report.failing[0].message) == 500


def test_parse_test_report_strips_ansi_escape_and_redacts_token_in_case_name():
    token = "glpat-" + "C" * 24
    payload = _report_payload()
    payload["test_suites"][0]["test_cases"][2]["name"] = f"\x1b[31mdivides {token}\x1b[0m"

    report = forge_gitlab_reads.parse_test_report(payload)

    assert report is not None
    name = report.failing[0].name
    assert "\x1b" not in name
    assert token not in name
    assert name == "[31mdivides [redacted][0m"


# ---------------------------------------------------------------------------
# parse_test_report: negative cases
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_count",
    [None, -1, "3", True, 2.0],
    ids=["none", "negative", "string", "bool", "float"],
)
def test_parse_test_report_rejects_malformed_failed_count(bad_count):
    payload = _report_payload()
    payload["failed_count"] = bad_count

    assert forge_gitlab_reads.parse_test_report(payload) is None


def test_parse_test_report_rejects_missing_count():
    payload = _report_payload()
    del payload["success_count"]

    assert forge_gitlab_reads.parse_test_report(payload) is None


@pytest.mark.parametrize("payload", [None, [], "report", 3], ids=["none", "list", "str", "int"])
def test_parse_test_report_rejects_payload_that_is_not_a_mapping(payload):
    assert forge_gitlab_reads.parse_test_report(payload) is None


@pytest.mark.parametrize(
    "suites", [{"name": "x"}, None, "suite"], ids=["dict", "none", "str"]
)
def test_parse_test_report_rejects_test_suites_that_is_not_a_list(suites):
    payload = _report_payload()
    payload["test_suites"] = suites

    assert forge_gitlab_reads.parse_test_report(payload) is None


def test_parse_test_report_rejects_missing_test_suites():
    payload = _report_payload()
    del payload["test_suites"]

    assert forge_gitlab_reads.parse_test_report(payload) is None


def test_parse_test_report_rejects_suite_that_is_not_a_mapping():
    payload = _report_payload()
    payload["test_suites"][0] = "suite-a"

    assert forge_gitlab_reads.parse_test_report(payload) is None


# ---------------------------------------------------------------------------
# parse_notes
# ---------------------------------------------------------------------------


def test_parse_notes_drops_system_notes_and_sorts_oldest_first():
    payload = [
        _note(3, "2026-12-03T10:00:00.000Z", body="third"),
        _note(1, "2026-12-01T10:00:00.000Z", body="first"),
        _note(9, "2026-12-02T09:00:00.000Z", body="assigned", system=True),
        _note(2, "2026-12-02T10:00:00.000Z", body="second"),
    ]

    notes = forge_gitlab_reads.parse_notes(payload, None)

    assert [note.body for note in notes] == ["first", "second", "third"]
    assert notes[0] == forge_mod.PrNote(
        author_forge_id="7",
        author_username="reviewer",
        created_at="2026-12-01T10:00:00.000Z",
        body="first",
    )


def test_parse_notes_filters_to_created_strictly_after_since():
    payload = [
        _note(1, "2026-12-01T10:00:00.000Z", body="old"),
        _note(2, "2026-12-02T10:00:00.000Z", body="boundary"),
        _note(3, "2026-12-03T10:00:00.000Z", body="new"),
    ]

    notes = forge_gitlab_reads.parse_notes(payload, "2026-12-02T10:00:00.000Z")

    assert [note.body for note in notes] == ["new"]


def test_parse_notes_caps_at_one_hundred_oldest():
    payload = [
        _note(i, f"2026-12-01T00:{i // 60:02d}:{i % 60:02d}.000Z", body=f"n{i}")
        for i in range(150)
    ]

    notes = forge_gitlab_reads.parse_notes(payload, None)

    assert len(notes) == 100
    assert notes[0].body == "n0"
    assert notes[-1].body == "n99"


def test_parse_notes_redacts_and_truncates_body():
    token = "ghp_" + "D" * 36
    payload = [
        _note(1, "2026-12-01T10:00:00.000Z", body=f"use {token}"),
        _note(2, "2026-12-01T11:00:00.000Z", body="y" * 5000),
    ]

    notes = forge_gitlab_reads.parse_notes(payload, None)

    assert "ghp_" not in notes[0].body
    assert "[redacted]" in notes[0].body
    assert len(notes[1].body) == 4000


def test_parse_notes_drops_note_missing_author_id():
    no_id = _note(1, "2026-12-01T10:00:00.000Z", body="orphan")
    del no_id["author"]["id"]
    no_author = _note(2, "2026-12-01T11:00:00.000Z", body="anonymous")
    del no_author["author"]
    kept = _note(3, "2026-12-01T12:00:00.000Z", body="kept")

    notes = forge_gitlab_reads.parse_notes([no_id, no_author, kept], None)

    assert [note.body for note in notes] == ["kept"]


def test_parse_notes_returns_empty_for_payload_that_is_not_a_list():
    assert forge_gitlab_reads.parse_notes({"body": "x"}, None) == []
    assert forge_gitlab_reads.parse_notes(None, None) == []


def test_parse_notes_rejects_unparseable_since():
    with pytest.raises(ValueError):
        forge_gitlab_reads.parse_notes([], "last tuesday")


# ---------------------------------------------------------------------------
# GitLabForge.test_report
# ---------------------------------------------------------------------------


def _pipeline_then_report(pipeline_id=77, report=None, report_text=None):
    def handler(argv):
        if argv[-1].endswith("/test_report"):
            return report_text if report_text is not None else (report or _report_payload())
        return [{"id": pipeline_id, "status": "failed"}]

    return handler


def test_gitlab_test_report_looks_up_latest_pipeline_then_reads_its_report(
    monkeypatch, repo_cwd
):
    fake = _patch_glab(monkeypatch, _pipeline_then_report())

    report = GitLabForge().test_report(BRANCH, SHA)

    assert report is not None
    assert report.failed == 1
    assert fake.calls == [
        ["glab", "api", f"projects/:id/pipelines?sha={SHA}"],
        ["glab", "api", "projects/:id/pipelines/77/test_report"],
    ]


def test_gitlab_test_report_is_none_when_glab_exits_non_zero(monkeypatch, repo_cwd):
    _patch_glab(monkeypatch, mode="error")

    assert GitLabForge().test_report(BRANCH, SHA) is None


def test_gitlab_test_report_is_none_when_glab_is_missing(monkeypatch, repo_cwd):
    _patch_glab(monkeypatch, mode="missing")

    assert GitLabForge().test_report(BRANCH, SHA) is None


def test_gitlab_test_report_is_none_when_no_pipeline_exists(monkeypatch, repo_cwd):
    fake = _patch_glab(monkeypatch, lambda argv: [])

    assert GitLabForge().test_report(BRANCH, SHA) is None
    assert len(fake.calls) == 1


def test_gitlab_test_report_is_none_on_unparseable_report(monkeypatch, repo_cwd):
    _patch_glab(monkeypatch, _pipeline_then_report(report_text="<html>502</html>"))

    assert GitLabForge().test_report(BRANCH, SHA) is None


def test_gitlab_test_report_is_none_on_malformed_report(monkeypatch, repo_cwd):
    bad = copy.deepcopy(_report_payload())
    bad["failed_count"] = -1
    _patch_glab(monkeypatch, _pipeline_then_report(report=bad))

    assert GitLabForge().test_report(BRANCH, SHA) is None


# ---------------------------------------------------------------------------
# GitLabForge.pr_notes
# ---------------------------------------------------------------------------


def test_gitlab_pr_notes_reads_notes_for_the_handle_project_and_iid(monkeypatch):
    notes = [_note(1, "2026-12-01T10:00:00.000Z", body="ship it")]
    fake = _patch_glab(monkeypatch, lambda argv: notes)

    result = GitLabForge().pr_notes(URL, None)

    assert [note.body for note in result] == ["ship it"]
    assert fake.calls == [
        [
            "glab", "api", "--hostname", "gitlab.com",
            (
                "projects/g%2Fp/merge_requests/42/notes"
                "?sort=asc&order_by=created_at&per_page=100"
            ),
        ]
    ]


@pytest.mark.parametrize(
    "handle",
    [
        "",
        "not a url",
        "https://github.com/g/p/pull/42",
        "https://gitlab.com/g/p/-/merge_requests/0",
        "https://user:secret@gitlab.com/g/p/-/merge_requests/42",
        "https://gitlab.com/g/../p/-/merge_requests/42",
    ],
    ids=["empty", "plain", "github", "zero-iid", "userinfo", "dot-segment"],
)
def test_gitlab_pr_notes_refuses_malformed_handle_without_calling_glab(monkeypatch, handle):
    fake = _patch_glab(monkeypatch, lambda argv: [])

    assert GitLabForge().pr_notes(handle, None) == []
    assert fake.calls == []


def test_gitlab_pr_notes_is_empty_when_glab_exits_non_zero(monkeypatch):
    _patch_glab(monkeypatch, mode="error")

    assert GitLabForge().pr_notes(URL, None) == []


def test_gitlab_pr_notes_is_empty_on_unparseable_output(monkeypatch):
    _patch_glab(monkeypatch, lambda argv: "<html>oops</html>")

    assert GitLabForge().pr_notes(URL, None) == []


# ---------------------------------------------------------------------------
# GitHubForge: the verbs are answered by the CI-evidence work, not here
# ---------------------------------------------------------------------------


def test_github_test_report_is_none_without_calling_gh(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("GitHubForge.test_report must not call a subprocess")

    monkeypatch.setattr("pipeline.forge_github.subprocess.run", refuse)

    assert GitHubForge().test_report(BRANCH, SHA) is None


def test_github_pr_notes_is_empty_without_calling_gh(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("GitHubForge.pr_notes must not call a subprocess")

    monkeypatch.setattr("pipeline.forge_github.subprocess.run", refuse)

    assert GitHubForge().pr_notes("https://github.com/g/p/pull/42", None) == []
