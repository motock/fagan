"""Primitives that open a fixed name inside a story worktree without following links."""

import logging
import os
from pathlib import Path

import pytest

from pipeline import worktree_files as wf


@pytest.fixture
def tree(tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("SECRET-OUTSIDE")
    return wt, outside


def _read(wt, name):
    with wf.open_read(wt, name) as fh:
        return fh.read()


def test_regular_file_is_read(tree):
    wt, _ = tree
    (wt / "agent.log").write_bytes(b"hello\n")
    assert _read(wt, "agent.log") == b"hello\n"


def test_nested_regular_file_is_read(tree):
    wt, _ = tree
    (wt / "sub").mkdir()
    (wt / "sub" / "f").write_bytes(b"x")
    assert _read(wt, "sub/f") == b"x"


def test_missing_file_is_file_not_found(tree):
    wt, _ = tree
    with pytest.raises(FileNotFoundError):
        _read(wt, "agent.log")


def test_link_to_outside_file_is_refused(tree):
    wt, outside = tree
    os.symlink(outside, wt / "agent.log")
    with pytest.raises(wf.WorktreeFileRefused):
        _read(wt, "agent.log")


def test_link_to_inside_file_is_refused(tree):
    wt, _ = tree
    (wt / "real").write_text("inside")
    os.symlink(wt / "real", wt / "agent.log")
    with pytest.raises(wf.WorktreeFileRefused):
        _read(wt, "agent.log")


def test_link_in_parent_directory_is_refused(tree, tmp_path):
    wt, _ = tree
    other = tmp_path / "otherdir"
    other.mkdir()
    (other / "agent.log").write_text("SECRET-OUTSIDE")
    os.symlink(other, wt / "sub")
    with pytest.raises(wf.WorktreeFileRefused):
        _read(wt, "sub/agent.log")


@pytest.mark.parametrize("name", ["../outside.txt", "a/../../outside.txt", "/etc/passwd", "", "a\0b"])
def test_traversal_absolute_and_malformed_names_are_refused(tree, name):
    wt, _ = tree
    with pytest.raises(wf.WorktreeFileRefused):
        _read(wt, name)


def test_directory_is_refused(tree):
    wt, _ = tree
    (wt / "agent.log").mkdir()
    with pytest.raises(wf.WorktreeFileRefused):
        _read(wt, "agent.log")


def test_refusal_is_an_oserror():
    assert issubclass(wf.WorktreeFileRefused, OSError)


def test_append_writes_regular_file(tree):
    wt, _ = tree
    with wf.open_write(wt, "agent.log", append=True) as fh:
        fh.write("a\n")
    with wf.open_write(wt, "agent.log", append=True) as fh:
        fh.write("b\n")
    assert (wt / "agent.log").read_text() == "a\nb\n"


def test_write_without_append_truncates(tree):
    wt, _ = tree
    (wt / "agent.log").write_text("old old old")
    with wf.open_write(wt, "agent.log", append=False) as fh:
        fh.write("new")
    assert (wt / "agent.log").read_text() == "new"


@pytest.mark.parametrize("append", [True, False])
def test_write_refuses_link_and_leaves_target_untouched(tree, append):
    wt, outside = tree
    os.symlink(outside, wt / "agent.log")
    with pytest.raises(wf.WorktreeFileRefused):
        wf.open_write(wt, "agent.log", append=append)
    assert outside.read_bytes() == b"SECRET-OUTSIDE"


def test_write_through_dangling_link_does_not_create_target(tree, tmp_path):
    wt, _ = tree
    target = tmp_path / "created.txt"
    os.symlink(target, wt / "agent.log")
    with pytest.raises(wf.WorktreeFileRefused):
        wf.open_write(wt, "agent.log", append=True)
    assert not target.exists()


def test_is_regular_file(tree):
    wt, outside = tree
    (wt / "ok").write_text("x")
    os.symlink(outside, wt / "ln")
    (wt / "d").mkdir()
    assert wf.is_regular_file(wt, "ok") is True
    assert wf.is_regular_file(wt, "ln") is False
    assert wf.is_regular_file(wt, "d") is False
    assert wf.is_regular_file(wt, "missing") is False
    assert wf.is_regular_file(wt, "../outside.txt") is False


def test_mtime_of_regular_file_and_refused_link(tree):
    wt, outside = tree
    (wt / "ok").write_text("x")
    os.utime(wt / "ok", (1000, 1000))
    assert wf.mtime(wt, "ok") == 1000
    os.symlink(outside, wt / "ln")
    with pytest.raises(OSError):
        wf.mtime(wt, "ln")
    with pytest.raises(FileNotFoundError):
        wf.mtime(wt, "missing")


def test_refusal_logs_one_warning_without_target_or_content(tree, caplog):
    wt, outside = tree
    os.symlink(outside, wt / "agent.log")
    with caplog.at_level(logging.WARNING), pytest.raises(wf.WorktreeFileRefused):
        _read(wt, "agent.log")
    records = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(records) == 1
    text = caplog.text
    assert "SECRET-OUTSIDE" not in text
    assert str(outside) not in text
    assert records[0].worktree_dir == Path(wt).name
    assert records[0].relative_name == "agent.log"
