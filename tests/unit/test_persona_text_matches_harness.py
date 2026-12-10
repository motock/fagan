"""Guards the dispatched personas' instructions against drifting from what the
harness allows. A dispatched agent runs headless with --allowedTools
"Bash,Edit,Write,Read" and no MCP configuration, so the `request_decision`
pipeline tool is not available to it; the marker line in its final message is
the channel the pipeline reads. These tests assert membership only.
"""
from pathlib import Path

_AGENTS_DIR = Path(__file__).parent.parent.parent / "agents"

_IMPLEMENTER_PERSONAS = [
    "software-engineer.md",
    "solution-architect.md",
    "security-engineer.md",
    "devops-release-engineer.md",
]


def _read(name: str) -> str:
    return (_AGENTS_DIR / name).read_text(encoding="utf-8")


def test_implementer_personas_do_not_tell_the_agent_to_call_request_decision():
    for name in _IMPLEMENTER_PERSONAS:
        text = _read(name)
        assert "call the `request_decision`" not in text, name
        assert "via `request_decision`" not in text, name


def test_implementer_personas_name_the_scope_conflict_marker_form():
    for name in _IMPLEMENTER_PERSONAS:
        text = _read(name)
        assert "SCOPE-CONFLICT: <repo-relative path> ::" in text, name


def test_code_reviewer_does_not_tell_the_reviewer_to_run_the_suite_or_open_a_pr():
    text = _read("code-reviewer.md")
    assert "gh pr create" not in text
    assert "Run the tests yourself" not in text


def test_code_reviewer_keeps_the_verdict_and_blocking_contract():
    text = _read("code-reviewer.md")
    assert "VERDICT: APPROVE" in text
    assert "VERDICT: REQUEST_CHANGES" in text
    assert "- Blocking: <relative/file/path>: <one-line description>" in text


def test_software_engineer_allows_committed_tests_to_be_run_not_rewritten():
    assert "already written and committed" in _read("software-engineer.md")
