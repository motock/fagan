"""Writers that open a fixed worktree name refuse a link and leave its target alone."""

import os
import time

import pytest

from app import ollama_prompt_utils
from pipeline import execution, worktree_files


@pytest.fixture
def linked_log(tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"SECRET-OUTSIDE")
    os.symlink(outside, wt / "agent.log")
    return wt, outside


@pytest.mark.parametrize("append", [True, False])
def test_spawn_local_refuses_linked_agent_log(linked_log, append):
    wt, outside = linked_log
    with pytest.raises(worktree_files.WorktreeFileRefused):
        execution.spawn_local(["true"], cwd=wt, log_path=wt / "agent.log", append=append)
    assert outside.read_bytes() == b"SECRET-OUTSIDE"


def test_spawn_local_writes_regular_agent_log(tmp_path):
    execution.spawn_local(["echo", "hi"], cwd=tmp_path, log_path=tmp_path / "agent.log", append=False)
    deadline = time.monotonic() + 10
    while (tmp_path / "agent.log").read_text() != "hi\n" and time.monotonic() < deadline:
        time.sleep(0.02)
    assert (tmp_path / "agent.log").read_text() == "hi\n"


def test_review_log_append_refuses_link_silently(tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"SECRET-OUTSIDE")
    os.symlink(outside, tmp_path / "review.log")
    ollama_prompt_utils._append_review_log(str(tmp_path), "more")
    assert outside.read_bytes() == b"SECRET-OUTSIDE"


def test_review_log_append_writes_regular_file(tmp_path):
    ollama_prompt_utils._append_review_log(str(tmp_path), "one\n")
    assert (tmp_path / "review.log").read_text() == "one\n"
