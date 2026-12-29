"""A run stopped by its wall-clock limit is resumed, parked on the third in a row,
and cloud-served dispatches get a longer limit than on-device ones."""

import json

import pytest

from app import backend as b
from pipeline import server as p
from pipeline import story_status_failures as failures
from pipeline.config import TIME_LIMIT_MARKER, TIME_LIMIT_PARK_THRESHOLD
from pipeline.story_status_records import _clear_failure_streaks
from scripts import local_agent_loop, local_agent_oracle_loop
from tests.unit._backend_helpers import _FakePopenResult

MARKER = "[ended without done — time limit reached]"
PARK_REASON = "agent hit its time limit 3 times in a row"


# ---------- the loops print the marker last ----------

def _origin(dirty: bool, out: list):
    class _Clock:
        @staticmethod
        def monotonic():
            return 1000.0

    def wip(reason):
        print("[wip commit] " + reason, flush=True)

    return {
        "TIMEOUT": 1.0,
        "time": _Clock,
        "worktree_dirty": lambda: dirty,
        "auto_wip_commit": wip,
        "auto_commit": wip,
    }


class _State:
    start_time = 0.0


@pytest.mark.parametrize("loop", [local_agent_loop, local_agent_oracle_loop])
@pytest.mark.parametrize("dirty", [True, False])
def test_loop_prints_the_time_limit_marker_last(loop, dirty, capsys):
    result = loop.step_guards_impl(_origin(dirty, []), _State(), 7)

    lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    assert result == 2
    assert "wall-clock timeout" in lines[0]
    assert lines[-1] == MARKER


def test_marker_constants():
    assert TIME_LIMIT_MARKER == MARKER
    assert TIME_LIMIT_PARK_THRESHOLD == 3


# ---------- check_story_status ----------

def _setup(plan_dir, tmp_path, monkeypatch, log_text, **story_extra):
    worktree = tmp_path / "wt"
    worktree.mkdir(exist_ok=True)
    (worktree / "agent.log").write_text(log_text)
    story = {"summary": "thing", "status": "in_progress", "pid": 4242,
             "worktree": str(worktree), "rework_attempts": 1,
             "review_feedback": "fix x", "ci_rework": 2}
    story.update(story_extra)
    (plan_dir / "tl.manifest.json").write_text(
        json.dumps({"epics": {}, "stories": {"S1": story}}))
    monkeypatch.setattr(
        p.os, "kill", lambda pid, sig: (_ for _ in ()).throw(ProcessLookupError()))

    class _Git:
        returncode = 0
        stdout = "deadbeef\n"
        stderr = ""
    monkeypatch.setattr(p.subprocess, "run", lambda cmd, **kw: _Git())
    events = []
    monkeypatch.setattr(
        failures.persistence, "_notify_user",
        lambda plan, msg, **kw: events.append(kw.get("event")))
    return worktree, events


def _story(plan_dir):
    return json.loads((plan_dir / "tl.manifest.json").read_text())["stories"]["S1"]


def test_time_limit_log_is_interrupted_not_graded(plan_dir, tmp_path, monkeypatch):
    _setup(plan_dir, tmp_path, monkeypatch, f"[step 3] bash: ls\n{MARKER}\n")

    result = p.check_story_status("tl", "S1")

    assert result["status"] == "interrupted"
    assert result["reason"] == "time_limit_reached"
    story = _story(plan_dir)
    assert story["status"] == "interrupted"
    assert story["time_limit_streak"] == 1
    assert "last_test_check" not in story and "grading_pid" not in story
    assert (story["rework_attempts"], story["review_feedback"], story["ci_rework"]) == (
        1, "fix x", 2)


def test_old_marker_followed_by_done_does_not_count(tmp_path):
    (tmp_path / "agent.log").write_text(f"{MARKER}\nDONE: finished\n")

    result = failures.check_step_cap(
        "tl", "S1", {}, {}, 1, tmp_path, "DONE: finished")

    assert result is None


def test_second_limit_resumes_and_third_parks(plan_dir, tmp_path, monkeypatch):
    _, events = _setup(plan_dir, tmp_path, monkeypatch, f"{MARKER}\n",
                       time_limit_streak=1)

    assert p.check_story_status("tl", "S1")["status"] == "interrupted"
    assert _story(plan_dir)["time_limit_streak"] == 2
    assert "story_parked" not in events

    # the story is resumed: back in progress with another time-limit exit
    story_path = plan_dir / "tl.manifest.json"
    manifest = json.loads(story_path.read_text())
    manifest["stories"]["S1"]["status"] = "in_progress"
    story_path.write_text(json.dumps(manifest))

    result = p.check_story_status("tl", "S1")

    assert result["status"] == "parked"
    story = _story(plan_dir)
    assert story["status"] == "parked"
    assert story["parked_reason"] == PARK_REASON
    assert "time_limit_streak" not in story
    assert "story_parked" in events


def test_completed_grade_clears_the_streak():
    story = {"time_limit_streak": 2, "step_cap_streak": 1}

    _clear_failure_streaks(story)

    assert "time_limit_streak" not in story
    assert "step_cap_streak" not in story


def test_time_limit_is_not_a_step_cap_marker():
    from pipeline.config import STEP_CAP_MARKERS
    assert MARKER not in STEP_CAP_MARKERS


# ---------- dispatch timeout ----------

def _dispatch_env(tmp_path, monkeypatch, model):
    monkeypatch.setenv("PIPELINE_LOCAL_ENDPOINT", "http://localhost:11434")
    monkeypatch.delenv("PIPELINE_LOCAL_DISPATCH_TIMEOUT_SECONDS", raising=False)
    captured = {}
    monkeypatch.setattr(
        b.subprocess, "Popen",
        lambda argv, cwd, env, stdout, stderr:
            captured.update(env=env) or _FakePopenResult(340),
    )
    b.OllamaDriver().dispatch(
        "do it", system=None, model=model, allowed_tools="Bash,Edit,Write,Read",
        cwd=tmp_path, log_path=tmp_path / "agent.log", append=False,
    )
    return captured["env"]


def test_cloud_dispatch_gets_2700_seconds_by_default(tmp_path, monkeypatch):
    monkeypatch.delenv("PIPELINE_CLOUD_DISPATCH_TIMEOUT_SECONDS", raising=False)
    env = _dispatch_env(tmp_path, monkeypatch, "deepseek-v4-flash:cloud")
    assert float(env["LOCAL_AGENT_TIMEOUT"]) == 2700


def test_cloud_dispatch_uses_the_override(tmp_path, monkeypatch):
    monkeypatch.setenv("PIPELINE_CLOUD_DISPATCH_TIMEOUT_SECONDS", "1800")
    env = _dispatch_env(tmp_path, monkeypatch, "deepseek-v4-flash:cloud")
    assert float(env["LOCAL_AGENT_TIMEOUT"]) == 1800


def test_on_device_dispatch_keeps_900_seconds(tmp_path, monkeypatch):
    monkeypatch.setenv("PIPELINE_CLOUD_DISPATCH_TIMEOUT_SECONDS", "1800")
    env = _dispatch_env(tmp_path, monkeypatch, "opus")
    assert float(env["LOCAL_AGENT_TIMEOUT"]) == 900


