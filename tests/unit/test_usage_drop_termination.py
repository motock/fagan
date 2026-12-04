"""A usage drop is ingested when a run is interrupted, and is never committed.

The termination test stubs only the process kill, the journal append and the
WIP commit; the usage ingest itself runs for real against a drop file in the
worktree. The commit test runs real git in a throwaway repository.
"""

import subprocess

import pytest

from app import role_registry
from pipeline import checkpoint, checkpoint_drop, usage_drop, usage_record
from pipeline.git_ops import _commit_wip

PLAN = "usage-term-plan"
STORY = "S9"
REGISTRY = {
    "providers": {
        "ollama": {"models": {"m": {"tag": "gpt-oss:20b", "input_usd_per_mtok": 1.0, "output_usd_per_mtok": 1.0}}},
    }
}


class _FakeStore:
    def __init__(self):
        self.appended = []

    def append_usage(self, namespace, plan, record):
        self.appended.append((namespace, plan, record))


def _git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def store(monkeypatch):
    fake = _FakeStore()
    monkeypatch.setattr(usage_record, "_store", fake)
    monkeypatch.setattr(usage_record.telemetry_usage, "record", lambda record: None)
    return fake


def test_interrupted_run_ingests_its_usage_drop_before_the_wip_commit(
    tmp_path, monkeypatch, store
):
    monkeypatch.setenv(checkpoint_drop.MODE_ENV, "file")
    monkeypatch.setattr(role_registry, "load_registry", lambda *a, **k: REGISTRY)
    (tmp_path / usage_drop.DROP_NAME).write_text(
        '{"role": "dispatch", "provider": "ollama", "model": "gpt-oss:20b", '
        '"input_tokens": 300, "output_tokens": 40}\n'
    )
    monkeypatch.setattr(checkpoint, "_commit_wip", lambda *a, **k: "a" * 40)
    monkeypatch.setattr(checkpoint, "_append_journal", lambda *a, **k: None)
    monkeypatch.setattr(checkpoint, "_pid_started_after_dispatch", lambda *a, **k: True)
    monkeypatch.setattr(checkpoint.os, "kill", lambda *a, **k: None)
    story = {"worktree": str(tmp_path), "status": "in_progress"}

    checkpoint._terminate_and_checkpoint(
        {"stories": {STORY: story}}, PLAN, STORY, story,
        pid=1, step="interrupted", summary="stopped",
    )

    assert [(ns, plan, rec["story_key"], rec["input_tokens"]) for ns, plan, rec in store.appended] == [
        ("default", PLAN, STORY, 300),
    ]
    assert not (tmp_path / usage_drop.DROP_NAME).exists()


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "test")
    (path / "README.md").write_text("seed\n")
    _git(path, "add", "README.md")
    _git(path, "commit", "-q", "-m", "seed")
    return path


def test_commit_wip_never_commits_the_usage_drop_or_its_claimed_copy(repo):
    (repo / "work.txt").write_text("real work\n")
    (repo / usage_drop.DROP_NAME).write_text('{"role": "dispatch"}\n')
    (repo / (usage_drop.DROP_NAME + ".0123abcd.claimed")).write_text("{}\n")

    _commit_wip(str(repo), PLAN, "checkpoint")

    committed = _git(repo, "show", "--name-only", "--format=", "HEAD").split()
    assert "work.txt" in committed
    assert usage_drop.DROP_NAME not in committed
    assert not any(name.endswith(".claimed") for name in committed)

