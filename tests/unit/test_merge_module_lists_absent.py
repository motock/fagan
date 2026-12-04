"""Module-list evidence for an absent list file (mec-02).

A repository that has neither ``PROTECTED_MODULES``'s file nor
``_VERDICT_FORMING_MODULES``'s file reported ``module lists: unavailable``.
These tests pin the corrected line and the cases that must stay unavailable:

* a list whose file is absent at the base and at HEAD renders
  ``not applicable``, and that line yields no MISSING entry;
* a list present at the base and absent at HEAD, or unreadable at HEAD, stays
  ``unavailable``.

The repositories are real git repositories with a bare ``origin``; no network
is used.
"""

import subprocess

# pre-existing import cycle: pipeline.server must be imported first
import pipeline.server  # noqa: F401
from pipeline import merge_diff_evidence as evidence
from pipeline.merge_module_lists import MISSING_MARKER, missing_entries

PROTECTED_SRC = 'PROTECTED_MODULES = frozenset({"pipeline/triage_scope_actions.py"})\n'
VERDICT_SRC = '_VERDICT_FORMING_MODULES = ("review_logic.py",)\n'


# ---------------------------------------------------------------------------
# Module lists: a list whose file the repository does not have
# ---------------------------------------------------------------------------


def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def _make_repo(tmp_path, files):
    """A work checkout on ``agent/mec-02`` whose base commit holds *files*."""
    origin = tmp_path / "origin.git"
    work = tmp_path / "work"
    _git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    _git(tmp_path, "init", "-b", "main", str(work))
    _git(work, "config", "user.email", "test@example.com")
    _git(work, "config", "user.name", "test")
    _git(work, "remote", "add", "origin", str(origin))
    for rel, text in files.items():
        target = work / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "base")
    _git(work, "push", "-u", "origin", "main")
    _git(work, "remote", "set-head", "origin", "main")
    _git(work, "checkout", "-b", "agent/mec-02")
    return work


def _story(work):
    return {"key": "mec-02", "summary": "module lists", "worktree": str(work), "files": []}


def _render_module_lists(work):
    return evidence.render_diff_evidence_with_module_lists(_story(work))[1]


def _fail_head_show_reads(monkeypatch):
    """Make ``git show HEAD:<path>`` fail, as a timed-out or unreadable read does."""
    real = evidence._git_output

    def _flaky(story, *command):
        if command[:1] == ("show",) and command[1].startswith("HEAD:"):
            return None
        return real(story, *command)

    monkeypatch.setattr(evidence, "_git_output", _flaky)


def test_lists_absent_at_base_and_head_render_not_applicable(tmp_path):
    work = _make_repo(tmp_path, {"pipeline/app.py": "x = 1\n"})
    _git(work, "commit", "--allow-empty", "-m", "change")

    lines = _render_module_lists(work)

    assert (
        "module lists: not applicable (PROTECTED_MODULES: this repository has no "
        "pipeline/triage_scope_actions.py)"
    ) in lines
    assert (
        "module lists: not applicable (_VERDICT_FORMING_MODULES: this repository has no "
        "pipeline/review_logic.py)"
    ) in lines
    assert "module lists: unavailable" not in "\n".join(lines)


def test_a_not_applicable_list_is_not_a_missing_entry(tmp_path):
    work = _make_repo(tmp_path, {"pipeline/app.py": "x = 1\n"})
    _git(work, "commit", "--allow-empty", "-m", "change")

    lines = _render_module_lists(work)

    assert all(MISSING_MARKER not in line for line in lines)
    assert missing_entries(lines) == []


def test_list_present_at_base_and_absent_at_head_renders_unavailable(tmp_path):
    work = _make_repo(
        tmp_path,
        {
            "pipeline/triage_scope_actions.py": PROTECTED_SRC,
            "pipeline/review_logic.py": VERDICT_SRC,
            "pipeline/app.py": "x = 1\n",
        },
    )
    _git(work, "rm", "pipeline/triage_scope_actions.py")
    _git(work, "commit", "-m", "remove the list")

    lines = _render_module_lists(work)

    assert "module lists: unavailable (PROTECTED_MODULES)" in lines
    assert not any("not applicable" in line for line in lines)


def test_list_present_at_head_but_unreadable_renders_unavailable(tmp_path, monkeypatch):
    work = _make_repo(
        tmp_path,
        {
            "pipeline/triage_scope_actions.py": PROTECTED_SRC,
            "pipeline/review_logic.py": VERDICT_SRC,
            "pipeline/app.py": "x = 1\n",
        },
    )
    _git(work, "commit", "--allow-empty", "-m", "change")
    _fail_head_show_reads(monkeypatch)

    lines = _render_module_lists(work)

    assert "module lists: unavailable (PROTECTED_MODULES)" in lines
    assert not any("not applicable" in line for line in lines)


