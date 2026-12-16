"""The agent is never told to push the branch; the pipeline pushes it.

WHY: the agent's shell has no git credential (pipeline/clean_env.py), so a
``git push`` instruction makes the agent fail and report it. Nothing depends
on that push: the forge pushes the branch on approval and on a request for
changes, and the merge gate pushes after its rebase.
"""

from pathlib import Path

import pytest

from pipeline import server as p
from tests.unit import _pipeline_mcp_server_test_helpers as _helpers
from tests.unit._pipeline_mcp_server_test_helpers import _story

agents_dir = _helpers.agents_dir

PUSH_INSTRUCTION = "push the branch, and exit"
NEVER_PUSH = "never run git push"
AGENTS_DIR = Path(__file__).resolve().parents[2] / "agents"
JOURNAL = [
    {"step": "step-1", "summary": "Wrote the parser", "next_hint": "add validation"},
]


def _fresh_prompt():
    return p._build_dispatch_command(_story(), "PIPE-1")["prompt"]


def _resumed_prompt():
    spec = p._build_dispatch_command(_story(), "PIPE-1", resume_journal=JOURNAL)
    return spec["prompt"]


@pytest.mark.usefixtures("agents_dir")
def test_fresh_prompt_does_not_tell_the_agent_to_push():
    assert PUSH_INSTRUCTION not in _fresh_prompt()


@pytest.mark.usefixtures("agents_dir")
def test_fresh_prompt_forbids_git_push():
    assert NEVER_PUSH in _fresh_prompt()


@pytest.mark.usefixtures("agents_dir")
def test_resumed_prompt_does_not_tell_the_agent_to_push():
    assert PUSH_INSTRUCTION not in _resumed_prompt()


@pytest.mark.usefixtures("agents_dir")
def test_resumed_prompt_forbids_git_push():
    assert NEVER_PUSH in _resumed_prompt()


def test_no_persona_file_tells_the_agent_to_push():
    persona_files = sorted(AGENTS_DIR.glob("*.md"))

    assert persona_files, f"no persona files found under {AGENTS_DIR}"
    offenders = [
        path.name
        for path in persona_files
        if PUSH_INSTRUCTION in path.read_text(encoding="utf-8")
    ]
    assert offenders == []
