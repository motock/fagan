"""Guards against a hardcoded author home directory leaking into the
persona prompt files under agents/ (PP-07)."""
from pathlib import Path

import pytest

_AGENTS_DIR = Path(__file__).resolve().parents[2] / "agents"

_PERSONA_FILES = sorted(_AGENTS_DIR.glob("*.md"))


@pytest.mark.parametrize("path", _PERSONA_FILES, ids=lambda p: p.name)
def test_no_persona_file_contains_a_users_path(path):
    text = path.read_text(encoding="utf-8")
    assert "/Users/" not in text, (
        f"{path.name} contains a hardcoded absolute home directory path"
    )


@pytest.mark.parametrize("path", _PERSONA_FILES, ids=lambda p: p.name)
def test_no_persona_file_asserts_directory_already_exists(path):
    text = path.read_text(encoding="utf-8")
    assert "This directory already exists" not in text, (
        f"{path.name} asserts its memory directory already exists, which is "
        "false on a fresh install"
    )


@pytest.mark.parametrize("path", _PERSONA_FILES, ids=lambda p: p.name)
def test_no_persona_file_points_at_an_agent_memory_directory(path):
    text = path.read_text(encoding="utf-8")
    assert "agent-memory" not in text, (
        f"{path.name} points at an agent-memory directory, which a headless "
        "dispatched run cannot write to"
    )
