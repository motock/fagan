"""An openai dispatch runs the local agent loop (OllamaDriver), so it must be
handed the same acceptance, rework and verify-command kwargs as the local
backends. It must NOT join _LOCAL_BACKEND_NAMES, which also drives weak-model
escalation, fallback and the planner checklist.
"""
from pathlib import Path

from pipeline import config
from pipeline import dispatch_prompt_build as dpb

_ACCEPTANCE_PATHS = ["tests/acceptance_fixture.py"]
_SPEC = {"prompt": "p", "system": "s", "model": "m", "allowed_tools": []}
_HANDOFF_KEYS = ("acceptance", "story_summary", "rework_full_suite",
                 "review_feedback_rework", "verify_commands")


def _kwargs(dispatch_backend, story, acceptance_paths=None):
    return dpb._driver_kwargs(
        story, _SPEC, dispatch_backend, Path("/wt"), Path("/log"),
        acceptance_paths or [], False,
    )


def test_openai_dispatch_passes_acceptance_and_story_summary():
    kwargs = _kwargs("openai", {"summary": "Do thing"}, _ACCEPTANCE_PATHS)
    assert kwargs["acceptance"] == _ACCEPTANCE_PATHS
    assert kwargs["story_summary"] == "Do thing"


def test_openai_dispatch_without_acceptance_paths_omits_acceptance_key():
    kwargs = _kwargs("openai", {"summary": "Do thing"}, [])
    assert "acceptance" not in kwargs


def test_openai_review_feedback_rework_sets_both_rework_signals():
    kwargs = _kwargs("openai", {"summary": "Do thing", "review_feedback": "REQUEST_CHANGES: x"})
    assert kwargs["rework_full_suite"] is True
    assert kwargs["review_feedback_rework"] is True


def test_openai_dispatch_passes_verify_commands():
    kwargs = _kwargs("openai", {"summary": "Do thing", "verify_commands": ["make lint"]})
    assert kwargs["verify_commands"] == ["make lint"]


def test_claude_dispatch_of_same_stories_gets_none_of_the_handoff_keys():
    story = {
        "summary": "Do thing", "review_feedback": "REQUEST_CHANGES: x",
        "verify_commands": ["make lint"],
    }
    kwargs = _kwargs("claude", story, _ACCEPTANCE_PATHS)
    assert not set(_HANDOFF_KEYS) & set(kwargs)


def test_openai_is_not_in_the_local_escalation_set():
    assert "openai" not in config._LOCAL_BACKEND_NAMES


def test_local_backend_names_are_a_subset_of_the_agent_loop_set():
    assert config._LOCAL_BACKEND_NAMES <= config._LOCAL_AGENT_LOOP_BACKEND_NAMES


def test_litellm_is_not_in_the_agent_loop_set():
    assert "litellm" not in config._LOCAL_AGENT_LOOP_BACKEND_NAMES


def test_gateway_is_not_in_the_agent_loop_set():
    assert "gateway" not in config._LOCAL_AGENT_LOOP_BACKEND_NAMES
