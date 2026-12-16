"""Tests for scripts/smoke_gitlab_forge.py, the hand-run live GitLab smoke.

The script drives every forge verb against a real GitLab project, so these
tests never reach a network: the adapter class is replaced by a fake forge
and the git helper by a fake that answers from a table. They pin the argument
and precondition handling (exit 2), the one-line-per-verb report, the exit
code on a failing verb, and that no token ever reaches stdout or stderr.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

from pipeline import forge as forge_mod
from pipeline.forge import FAIL, PASS, PENDING

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "scripts" / "smoke_gitlab_forge.py"

GITLAB_ORIGIN = "https://gitlab.example.com/group/smoke-project.git"
GITHUB_ORIGIN = "https://github.com/acme/smoke-project.git"
MR_URL = "https://gitlab.example.com/group/smoke-project/-/merge_requests/7"
TOKEN = "glpat-" + "A" * 20


def _load_script():
    mod_name = "smoke_gitlab_forge_under_test"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    spec = importlib.util.spec_from_file_location(mod_name, SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


smoke = _load_script()


class BoomError(Exception):
    """A verb failure whose message carries the token, to prove it is dropped."""


class FakeForge:
    """A GitLab adapter stand-in that answers every verb from a fixture.

    ``fail`` names one verb that raises ``BoomError``. ``ci`` is the snapshot
    ``checks_snapshot`` returns on every poll.
    """

    def __init__(self, *, fail: str | None = None, ci=None):
        self.fail = fail
        self.ci = {"pipeline": PASS} if ci is None else ci
        self.title = ""
        self.comment = ""
        self.calls: list[str] = []

    def _maybe_fail(self, verb: str) -> None:
        self.calls.append(verb)
        if self.fail == verb:
            raise BoomError(f"refused with {TOKEN}")

    def open_pr(self, worktree, branch, title, body):
        self._maybe_fail("open_pr")
        self.title = title
        return MR_URL

    def comment_pr(self, worktree, body):
        self._maybe_fail("comment_pr")
        self.comment = body

    def pr_title(self, worktree, branch):
        self._maybe_fail("pr_title")
        return self.title

    def merge_readiness(self, worktree, branch):
        self._maybe_fail("merge_readiness")
        return "ready"

    def checks_snapshot(self, branch, sha):
        self._maybe_fail("checks_snapshot")
        return self.ci

    def failure_excerpt(self, branch):
        self._maybe_fail("failure_excerpt")
        return "FAILED test_x"

    def rerun_failed(self, sha):
        self._maybe_fail("rerun_failed")
        return True

    def test_report(self, branch, sha):
        self._maybe_fail("test_report")
        return forge_mod.TestReport(
            total=1, passed=1, failed=0, skipped=0, errored=0, failing=()
        )

    def pr_notes(self, handle, since):
        self._maybe_fail("pr_notes")
        return [
            forge_mod.PrNote(
                author_forge_id="1",
                author_username="smoke",
                created_at="2026-12-16T00:00:00Z",
                body=self.comment,
            )
        ]

    def prepare_merge(self, worktree, branch):
        self._maybe_fail("prepare_merge")
        return {"ok": True, "error": "", "pushed_sha": "abc", "auto_resolved": False}

    def merge_pr(self, worktree, branch, subject):
        self._maybe_fail("merge_pr")
        return "merged"

    def pr_state(self, handle):
        self._maybe_fail("pr_state")
        return "MERGED"


class FakeGit:
    """Answers the script's git calls from a table; records every argv."""

    def __init__(self, *, origin=GITLAB_ORIGIN, dirty=""):
        self.origin = origin
        self.dirty = dirty
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, repo, *args):
        self.calls.append(args)
        if args == ("remote", "get-url", "origin"):
            return self.origin
        if args == ("status", "--porcelain"):
            return self.dirty
        if args == ("rev-parse", "--abbrev-ref", "HEAD"):
            return "main"
        if args == ("rev-parse", "HEAD"):
            return "abc123"
        return ""


@pytest.fixture
def git(monkeypatch):
    fake = FakeGit()
    monkeypatch.setattr(smoke, "_git", fake)
    monkeypatch.setenv("GITLAB_TOKEN", TOKEN)
    monkeypatch.delenv("GITLAB_HOST", raising=False)
    return fake


@pytest.fixture
def forge(monkeypatch):
    fake = FakeForge()
    monkeypatch.setattr(smoke, "GitLabForge", lambda: fake)
    return fake


def _verb_lines(out: str) -> dict[str, str]:
    lines = {}
    for line in out.splitlines():
        verb, sep, rest = line.partition("=")
        if sep and verb.isidentifier():
            lines[verb] = rest
    return lines


# ---------------------------------------------------------------------------
# Preconditions: every refusal exits 2 before any verb runs.
# ---------------------------------------------------------------------------


def test_missing_gitlab_token_exits_2_without_running_git(monkeypatch, git, forge, tmp_path):
    monkeypatch.delenv("GITLAB_TOKEN", raising=False)

    code = smoke.main(["--repo", str(tmp_path)])

    assert code == 2
    assert git.calls == []
    assert forge.calls == []


def test_empty_gitlab_token_exits_2(monkeypatch, git, forge, tmp_path):
    monkeypatch.setenv("GITLAB_TOKEN", "")

    assert smoke.main(["--repo", str(tmp_path)]) == 2
    assert forge.calls == []


def test_token_on_command_line_is_refused(git, forge, tmp_path):
    with pytest.raises(SystemExit) as refused:
        smoke.main(["--repo", str(tmp_path), "--token", TOKEN])

    assert refused.value.code == 2
    assert forge.calls == []


def test_github_origin_exits_2(git, forge, tmp_path):
    git.origin = GITHUB_ORIGIN

    assert smoke.main(["--repo", str(tmp_path)]) == 2
    assert forge.calls == []


def test_dirty_working_tree_exits_2(git, forge, tmp_path):
    git.dirty = " M pipeline/service.py\n"

    assert smoke.main(["--repo", str(tmp_path)]) == 2
    assert forge.calls == []


def test_gitlab_host_variable_must_match_origin(monkeypatch, git, forge, tmp_path):
    monkeypatch.setenv("GITLAB_HOST", "other.example.com")

    assert smoke.main(["--repo", str(tmp_path)]) == 2
    assert forge.calls == []


def test_negative_ci_timeout_is_refused(git, forge, tmp_path):
    with pytest.raises(SystemExit) as refused:
        smoke.main(["--repo", str(tmp_path), "--ci-timeout", "-1"])

    assert refused.value.code == 2


# ---------------------------------------------------------------------------
# Happy path: one ok line per attempted verb, exit 0.
# ---------------------------------------------------------------------------


def test_all_verbs_ok_without_merge_exits_0_and_leaves_mr_open(
    git, forge, tmp_path, capsys
):
    code = smoke.main(["--repo", str(tmp_path)])
    out = capsys.readouterr().out
    lines = _verb_lines(out)

    assert code == 0
    for verb in (
        "branch",
        "open_pr",
        "comment_pr",
        "pr_title",
        "merge_readiness",
        "checks_snapshot",
        "test_report",
        "pr_notes",
    ):
        assert lines.get(verb, "").startswith("ok"), (verb, out)
    assert "merge_pr" not in lines
    assert "prepare_merge" not in lines
    assert MR_URL in out


def test_no_merge_run_keeps_remote_branch(git, forge, tmp_path):
    smoke.main(["--repo", str(tmp_path)])

    assert not any(args[:3] == ("push", "origin", "--delete") for args in git.calls)


def test_merge_run_lands_then_deletes_remote_branch(git, forge, tmp_path, capsys):
    code = smoke.main(["--repo", str(tmp_path), "--merge"])
    lines = _verb_lines(capsys.readouterr().out)

    assert code == 0
    for verb in ("prepare_merge", "merge_pr", "pr_state"):
        assert lines.get(verb, "").startswith("ok"), (verb, lines)
    assert any(args[:3] == ("push", "origin", "--delete") for args in git.calls)


def test_ci_failure_reads_excerpt_and_skips_merge(git, forge, tmp_path, capsys):
    forge.ci = {"pipeline": FAIL}

    code = smoke.main(["--repo", str(tmp_path), "--merge"])
    lines = _verb_lines(capsys.readouterr().out)

    assert code == 1
    assert lines["checks_snapshot"].startswith("FAILED")
    assert lines["failure_excerpt"].startswith("ok")
    assert "rerun_failed" not in lines
    assert "merge_pr" not in forge.calls


def test_ci_failure_with_rerun_calls_rerun_failed(git, forge, tmp_path, capsys):
    forge.ci = {"pipeline": FAIL}

    smoke.main(["--repo", str(tmp_path), "--rerun"])
    lines = _verb_lines(capsys.readouterr().out)

    assert lines["rerun_failed"].startswith("ok")


def test_pending_ci_past_budget_reports_timeout(git, forge, tmp_path, capsys):
    forge.ci = {"pipeline": PENDING}

    code = smoke.main(["--repo", str(tmp_path), "--ci-timeout", "0"])
    lines = _verb_lines(capsys.readouterr().out)

    assert code == 1
    assert lines["checks_snapshot"] == "FAILED timeout"


# ---------------------------------------------------------------------------
# A failing verb: reported by exception type, the rest still reported, exit 1.
# ---------------------------------------------------------------------------


def test_one_raising_verb_exits_1_and_remaining_verbs_still_report(
    git, forge, tmp_path, capsys
):
    forge.fail = "pr_title"

    code = smoke.main(["--repo", str(tmp_path)])
    lines = _verb_lines(capsys.readouterr().out)

    assert code == 1
    assert lines["pr_title"] == "FAILED BoomError"
    for verb in ("merge_readiness", "checks_snapshot", "test_report", "pr_notes"):
        assert lines[verb].startswith("ok"), (verb, lines)


def test_judge_that_raises_is_reported_by_type_and_remaining_verbs_still_run(
    monkeypatch, git, forge, tmp_path, capsys
):
    # An unhashable answer makes the readiness judge raise TypeError. That
    # must be one FAILED line, not a crash that skips the verbs after it.
    monkeypatch.setattr(forge, "merge_readiness", lambda *a, **k: ["ready"])

    code = smoke.main(["--repo", str(tmp_path)])
    lines = _verb_lines(capsys.readouterr().out)

    assert code == 1
    assert lines["merge_readiness"] == "FAILED TypeError"
    for verb in ("checks_snapshot", "test_report", "pr_notes"):
        assert lines[verb].startswith("ok"), (verb, lines)


def test_token_never_reaches_stdout_or_stderr(git, forge, tmp_path, capsys):
    forge.fail = "open_pr"

    smoke.main(["--repo", str(tmp_path)])
    captured = capsys.readouterr()

    assert TOKEN not in captured.out
    assert TOKEN not in captured.err
