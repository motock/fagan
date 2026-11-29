"""A link at a fixed worktree name reads as a missing file at every read site."""

import logging
import os
import subprocess

import pytest

from pipeline import (
    build_detect,
    checkpoint,
    ci,
    git_ops,
    no_progress,
    rebase,
    rebrief,
    stall_scan,
    watchers,
    wedge_io,
    worktree_diff,
)

SECRET = "SECRET-OUTSIDE [step 1] DONE: leaked"


@pytest.fixture
def linked(tmp_path):
    """A worktree whose agent.log, .agent_done and fixture names are links to an outside file."""
    wt = tmp_path / "wt"
    wt.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text(SECRET + "\n")
    for name in ("agent.log", ".agent_done", ".agent_done.consumed", "fixture.py"):
        os.symlink(outside, wt / name)
    return wt


def _clean(value, caplog):
    assert "SECRET-OUTSIDE" not in repr(value)
    assert "SECRET-OUTSIDE" not in caplog.text


def test_checkpoint_last_log_line_ignores_link(linked, caplog):
    assert checkpoint._last_log_line(linked) is None
    _clean(None, caplog)


def test_checkpoint_agent_done_marker_ignores_link(linked):
    assert checkpoint._agent_done_marker(linked) is False


def test_checkpoint_agent_done_marker_still_true_for_regular_file(tmp_path):
    (tmp_path / ".agent_done").write_text("{}")
    assert checkpoint._agent_done_marker(tmp_path) is True


def test_checkpoint_snapshot_agent_log_ignores_link(linked, caplog):
    assert checkpoint._snapshot_agent_log("plan", "wfh-01", linked) is None
    _clean(None, caplog)


def test_no_progress_read_log_ignores_link(linked, caplog):
    assert no_progress._read_log(str(linked)) == ""
    _clean("", caplog)


def test_last_done_summary_ignores_link(linked, caplog):
    assert build_detect._last_done_summary(linked / "agent.log") == ""
    _clean("", caplog)


def test_last_done_summary_reads_regular_file(tmp_path):
    (tmp_path / "agent.log").write_text("[step 1] DONE: ok\n")
    assert build_detect._last_done_summary(tmp_path / "agent.log") == "ok"


def test_rebrief_failure_evidence_omits_linked_log(linked, caplog):
    out = rebrief.collect_failure_evidence(linked, {"summary": "s"})
    assert "AGENT LOG TAIL" not in out
    _clean(out, caplog)


def test_rebrief_current_attempt_log_ignores_link(linked, caplog):
    assert rebrief._current_attempt_log(linked) is None
    _clean(None, caplog)


def test_wedge_log_ends_with_done_ignores_link(linked):
    assert wedge_io._log_ends_with_done(linked) is False


def test_stall_scan_does_not_stat_through_link(linked, monkeypatch):
    class _Records:
        def get_journal_updated_at(self, *_a):
            return None

    class _Store:
        @staticmethod
        def records():
            return _Records()

    monkeypatch.setattr(stall_scan, "_store", _Store())
    assert stall_scan._newest_activity_mtime("p", "k", {"worktree": str(linked)}) is None


def test_git_ops_last_nonempty_line_refuses_link(linked):
    with pytest.raises(OSError):
        git_ops._last_nonempty_line(linked / "agent.log")


def test_worktree_diff_counts_link_as_zero_lines(linked, caplog):
    assert worktree_diff._count_untracked(linked, "agent.log") == (0, False)
    _clean(None, caplog)


def test_acceptance_link_counts_as_tampered(linked):
    story = {"acceptance_digests": {"fixture.py": "0" * 64}, "acceptance": []}
    assert ci._acceptance_tampered(story, str(linked)) == ["fixture.py"]


def test_acceptance_link_is_tampered_even_when_digest_matches_target(linked):
    import hashlib

    digest = hashlib.sha256((linked / "fixture.py").read_bytes()).hexdigest()
    story = {"acceptance_digests": {"fixture.py": digest}, "acceptance": []}
    assert ci._acceptance_tampered(story, str(linked)) == ["fixture.py"]


def test_acceptance_regular_file_with_matching_digest_is_clean(tmp_path):
    import hashlib

    (tmp_path / "f.py").write_bytes(b"x")
    story = {"acceptance_digests": {"f.py": hashlib.sha256(b"x").hexdigest()}, "acceptance": []}
    assert ci._acceptance_tampered(story, str(tmp_path)) == []


def test_rebase_conflicted_link_disqualifies_step(tmp_path, monkeypatch, caplog):
    wt = tmp_path / "wt"
    wt.mkdir()
    outside = tmp_path / "outside.py"
    outside.write_text("<<<<<<< a\nimport os\n=======\nimport sys\n>>>>>>> b\n" + SECRET)
    os.symlink(outside, wt / "mod.py")

    def fake_run(argv, **_kw):
        return subprocess.CompletedProcess(argv, 0, "mod.py\n", "")

    monkeypatch.setattr(rebase.subprocess, "run", fake_run)
    assert rebase._try_auto_resolve_conflict(str(wt)) == []
    assert outside.read_text().endswith(SECRET)
    _clean(None, caplog)


class _Bus:
    def __init__(self):
        self.events = []

    def publish(self, event):
        self.events.append(event)


def test_done_marker_link_is_not_read_or_consumed(linked, caplog):
    (linked / ".agent_done.consumed").unlink()
    manifest = {"stories": {"k": {"status": "in_progress", "worktree": str(linked)}}}
    bus = _Bus()
    with caplog.at_level(logging.WARNING):
        assert watchers.scan_done_markers(manifest, "plan", bus) == []
    assert bus.events == []
    assert os.path.islink(linked / ".agent_done")
    _clean(None, caplog)


def test_done_marker_regular_file_is_published(tmp_path):
    (tmp_path / ".agent_done").write_text("{}")
    manifest = {"stories": {"k": {"status": "in_progress", "worktree": str(tmp_path)}}}
    bus = _Bus()
    assert len(watchers.scan_done_markers(manifest, "plan", bus)) == 1
    assert (tmp_path / ".agent_done.consumed").exists()
