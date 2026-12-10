"""Every shipped persona must fit a one-shot headless dispatched run.

A persona body is sent as the system prompt on every backend
(pipeline/persona.py ``_persona_body``). A persona that tells the agent to
update a memory directory, or to ask the user a question, is unusable by a
sandboxed or non-Claude executor. These tests pin membership only: the
memory-section marker is absent, the headless pipeline section and its
SCOPE-CONFLICT reporting line are present, the new personas load, and the
product-analyst persona list names each dispatchable role.
"""

from pathlib import Path

import pytest

from pipeline import persona as pper

_REPO_ROOT = Path(__file__).resolve().parents[2]
_AGENTS_DIR = _REPO_ROOT / "agents"

# Personas that are not dispatched implementers/reviewers and so do not carry
# the story-run section: the pipeline reviewer, the orchestrator and the
# decomposer.
_NOT_DISPATCHED = {"code-reviewer.md", "overlord.md", "product-analyst.md"}

_PIPELINE_HEADING = "## Working in the pipeline"
_SCOPE_CONFLICT_LINE = "SCOPE-CONFLICT: <repo-relative path> ::"

_NEW_PERSONAS = ("frontend-engineer", "data-engineer", "ux-web-principal")

_PERSONAS_NAMED_IN_PRODUCT_ANALYST = (
    "software-engineer",
    "frontend-engineer",
    "data-engineer",
    "solution-architect",
    "mobile-engineer",
    "mobile-architect",
    "security-engineer",
    "qa-test-engineer",
    "tech-writer",
    "devops-release-engineer",
    "ux-mobile-principal",
    "ux-web-principal",
)

_MEMORY_MARKERS = ("Persistent Agent Memory", "agent-memory")


def _persona_files():
    return sorted(_AGENTS_DIR.glob("*.md"))


def _product_analyst_persona_bullet_lines():
    src = (_AGENTS_DIR / "product-analyst.md").read_text(encoding="utf-8")
    lines = src.splitlines()
    start = next(i for i, ln in enumerate(lines) if ln.lstrip().startswith("- `persona`"))
    bullet = [lines[start]]
    for ln in lines[start + 1 :]:
        if not ln.startswith("  "):
            break
        bullet.append(ln)
    return bullet


def test_no_persona_carries_the_memory_section():
    """NEGATIVE: a headless run cannot follow memory-directory instructions."""
    offenders = [
        p.name
        for p in _persona_files()
        for marker in _MEMORY_MARKERS
        if marker in p.read_text(encoding="utf-8")
    ]
    assert not offenders, f"personas still carry memory instructions: {offenders}"


@pytest.mark.parametrize(
    "persona_file",
    [p for p in _persona_files() if p.name not in _NOT_DISPATCHED],
    ids=lambda p: p.name,
)
def test_dispatched_persona_has_pipeline_section_and_scope_conflict_line(persona_file):
    """Every dispatched persona tells a headless agent how to report scope."""
    src = persona_file.read_text(encoding="utf-8")
    assert _PIPELINE_HEADING in src, f"{persona_file.name} lacks {_PIPELINE_HEADING!r}"
    assert _SCOPE_CONFLICT_LINE in src, (
        f"{persona_file.name} lacks the SCOPE-CONFLICT reporting line"
    )


@pytest.mark.parametrize("persona", _NEW_PERSONAS)
def test_new_persona_file_exists(persona):
    assert (_AGENTS_DIR / f"{persona}.md").is_file()


@pytest.mark.parametrize("persona", _NEW_PERSONAS)
def test_new_persona_body_loads_for_dispatch(persona, monkeypatch):
    monkeypatch.setattr(pper, "AGENTS_DIR", _AGENTS_DIR)
    body = pper._persona_body(persona)
    assert body.strip(), f"{persona} produced an empty system prompt"
    assert not body.startswith("---"), f"{persona} frontmatter was not stripped"


def test_missing_persona_still_raises_file_not_found(monkeypatch):
    """NEGATIVE: an unknown persona is refused, not silently given an empty body."""
    monkeypatch.setattr(pper, "AGENTS_DIR", _AGENTS_DIR)
    with pytest.raises(FileNotFoundError):
        pper._persona_body("backend-engineer")


@pytest.mark.parametrize("persona", _PERSONAS_NAMED_IN_PRODUCT_ANALYST)
def test_product_analyst_names_each_story_persona_in_backticks(persona):
    src = (_AGENTS_DIR / "product-analyst.md").read_text(encoding="utf-8")
    assert f"`{persona}`" in src, f"product-analyst.md does not name `{persona}`"


def test_product_analyst_closed_persona_list_does_not_offer_code_reviewer():
    """NEGATIVE: code-reviewer is a pipeline role, cannot write, never a story persona.

    The sentence that calls it a pipeline role sits after the closed list, so
    only the list itself (up to the "Default to" line) is checked.
    """
    bullet = "\n".join(_product_analyst_persona_bullet_lines())
    closed_list = bullet.split("Default to", 1)[0]
    assert "`code-reviewer`" not in closed_list, (
        "the closed persona list must not offer code-reviewer to a story"
    )
