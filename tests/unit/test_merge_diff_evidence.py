"""Diff evidence for the overlord's high-risk merge ruling (coa-06).

The overlord cannot catch what both reviewers missed without the change
itself, so the MERGE ADJUDICATION prompt carries a ``DIFF EVIDENCE:`` block:
the diff stat, the story's declared ``files``, the changed files outside them,
the existing tests modified or deleted, and a redacted production diff excerpt.

These tests pin:

* each line of the block for in-scope, out-of-scope, test-deletion and new-test
  changes;
* the production excerpt is redacted before it is cut at 24000 characters;
* any git failure, timeout, OSError or missing worktree renders exactly
  ``DIFF EVIDENCE: unavailable``;
* the block sits in the adjudication prompt before the response format;
* the overlord policy and REFERENCE.md document the block.

The worktree is a real git repository with a bare ``origin`` whose HEAD is
set; no network is used.
"""

import subprocess
from pathlib import Path

import pytest

# pre-existing import cycle: pipeline.server must be imported first
import pipeline.server  # noqa: F401
from pipeline import merge as merge_mod
from pipeline import merge_diff_evidence as evidence

REPO_ROOT = Path(__file__).resolve().parents[2]
TOKEN = "ghp_" + "aB3dE5fG7hI9jK1lM3nO5pQ7rS9tU1vW3xY5"
TRUNCATION_MARKER = "\n[truncated]"
EXCERPT_HEADER = (
    "production diff (redacted, decision-forming modules first, up to 24000 chars):\n"
)


def _git(cwd, *args):
    subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    )


def _commit(work, *paths_and_text):
    for rel, text in zip(paths_and_text[::2], paths_and_text[1::2]):
        target = work / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "change")


@pytest.fixture
def repo(tmp_path):
    """A work checkout on a branch, with ``origin/HEAD`` pointing at ``main``."""
    origin = tmp_path / "origin.git"
    work = tmp_path / "work"
    _git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    _git(tmp_path, "init", "-b", "main", str(work))
    _git(work, "config", "user.email", "test@example.com")
    _git(work, "config", "user.name", "test")
    _git(work, "remote", "add", "origin", str(origin))
    _commit(
        work,
        "pipeline/app.py", "x = 1\n",
        "tests/test_x.py", "def test_x():\n    assert True\n",
    )
    _git(work, "push", "-u", "origin", "main")
    _git(work, "remote", "set-head", "origin", "main")
    _git(work, "checkout", "-b", "agent/coa-06")
    return work


def _story(work, files=("pipeline/app.py",)):
    story = {"key": "coa-06", "summary": "diff evidence", "worktree": str(work)}
    if files is not None:
        story["files"] = list(files)
    return story


def _line(block, prefix):
    """The first line of *block* that starts with *prefix*."""
    return next(line for line in block.splitlines() if line.startswith(prefix))


# ---------------------------------------------------------------------------
# Scope lines
# ---------------------------------------------------------------------------


def test_in_scope_change_lists_no_outside_files_and_no_test_edits(repo):
    _commit(repo, "pipeline/app.py", "x = 2\n")

    block = evidence.render_diff_evidence(_story(repo))

    assert block.startswith("DIFF EVIDENCE:\n")
    assert "declared files: pipeline/app.py" in block
    assert "outside declared files: (none)" in block
    assert "existing tests modified or deleted: (none)" in block


def test_undeclared_file_change_is_listed_outside_declared_files(repo):
    _commit(repo, "pipeline/app.py", "x = 2\n", "pipeline/extra.py", "y = 1\n")

    block = evidence.render_diff_evidence(_story(repo))

    assert _line(block, "outside declared files:") == (
        "outside declared files: pipeline/extra.py"
    )


def test_missing_files_list_declares_nothing_so_every_change_is_outside(repo):
    _commit(repo, "pipeline/app.py", "x = 2\n")

    block = evidence.render_diff_evidence(_story(repo, files=None))

    assert "declared files: (none)" in block
    assert "outside declared files: pipeline/app.py" in block


def test_empty_files_list_renders_none_for_declared_files(repo):
    _commit(repo, "pipeline/app.py", "x = 2\n")

    block = evidence.render_diff_evidence(_story(repo, files=()))

    assert "declared files: (none)" in block
    assert "outside declared files: pipeline/app.py" in block


# ---------------------------------------------------------------------------
# Existing tests modified or deleted
# ---------------------------------------------------------------------------


def test_deleting_an_existing_test_is_listed(repo):
    _git(repo, "rm", "tests/test_x.py")
    _git(repo, "commit", "-m", "drop test")

    block = evidence.render_diff_evidence(_story(repo))

    assert _line(block, "existing tests modified or deleted:") == (
        "existing tests modified or deleted: tests/test_x.py"
    )


def test_modifying_an_existing_test_is_listed(repo):
    _commit(repo, "tests/test_x.py", "def test_x():\n    assert False\n")

    block = evidence.render_diff_evidence(_story(repo))

    assert _line(block, "existing tests modified or deleted:") == (
        "existing tests modified or deleted: tests/test_x.py"
    )


def test_adding_a_new_test_file_is_not_listed_as_modified(repo):
    _commit(repo, "tests/test_new.py", "def test_new():\n    assert True\n")

    block = evidence.render_diff_evidence(_story(repo))

    assert "existing tests modified or deleted: (none)" in block
    assert "outside declared files: tests/test_new.py" in block


@pytest.mark.parametrize(
    "path",
    [
        "tests/test_a.py",
        "test/helpers.py",
        "pipeline/test_b.py",
        "pkg/c_test.py",
        "web/app.test.ts",
        "web/app.spec.js",
    ],
)
def test_test_file_paths_are_recognised(path):
    assert evidence.is_test_file(path)


@pytest.mark.parametrize(
    "path",
    ["pipeline/app.py", "pipeline/testing_utils.py", "pipeline/contest.py"],
)
def test_production_paths_are_not_test_files(path):
    assert not evidence.is_test_file(path)


# ---------------------------------------------------------------------------
# Production diff excerpt
# ---------------------------------------------------------------------------


def test_oversized_production_diff_is_cut_within_budget_and_marked(repo):
    _commit(repo, "pipeline/app.py", "x = 'a'\n" * 8000)

    block = evidence.render_diff_evidence(_story(repo))

    assert block.endswith(TRUNCATION_MARKER)
    assert evidence.DIFF_EXCERPT_MAX_CHARS == 24000
    excerpt = block.split(EXCERPT_HEADER, 1)[1].split("\nnot fully shown:", 1)[0]
    assert len(excerpt.split("\n[pipeline/app.py:")[0]) <= 24000


def test_small_production_diff_is_not_marked_truncated(repo):
    _commit(repo, "pipeline/app.py", "x = 2\n")

    block = evidence.render_diff_evidence(_story(repo))

    assert "[truncated]" not in block
    assert "+x = 2" in block


def test_test_file_content_is_excluded_from_the_production_diff(repo):
    _commit(repo, "tests/test_x.py", "# TESTMARKER\ndef test_x():\n    assert True\n")

    block = evidence.render_diff_evidence(_story(repo))

    assert "TESTMARKER" not in block.split(EXCERPT_HEADER, 1)[1]


def test_secret_in_production_diff_is_redacted_before_the_excerpt(repo):
    _commit(repo, "pipeline/app.py", f'token = "{TOKEN}"\n')

    block = evidence.render_diff_evidence(_story(repo))

    assert "[redacted]" in block
    assert TOKEN not in block


# ---------------------------------------------------------------------------
# Test edits
# ---------------------------------------------------------------------------

TEST_DIFF_HEADER = "test diff for modified or deleted tests (redacted, first 6000 chars):"


def test_no_test_changes_prints_zeros_and_none(repo):
    _commit(repo, "pipeline/app.py", "x = 2\n")

    block = evidence.render_diff_evidence(_story(repo))

    assert _line(block, "test edits:") == (
        "test edits: 0 test files changed (0 added, 0 modified, 0 deleted)"
    )
    assert "assertions in existing tests: 0 removed, 0 added" in block
    assert "test functions removed: (none)" in block
    assert "skips or expected failures added: 0" in block
    assert f"{TEST_DIFF_HEADER}\n(none)" in block


def test_one_removed_and_two_added_assertions(repo):
    _commit(
        repo,
        "tests/test_x.py",
        "def test_x():\n    assert a\n    with pytest.raises(E):\n        f()\n",
    )

    block = evidence.render_diff_evidence(_story(repo))

    assert "assertions in existing tests: 1 removed, 2 added" in block


def test_renamed_test_is_listed_as_removed(repo):
    _commit(repo, "tests/test_x.py", "def test_y():\n    assert True\n")

    block = evidence.render_diff_evidence(_story(repo))

    assert "test functions removed: test_x" in block


def test_test_moved_between_files_under_same_name_is_not_listed(repo):
    _git(repo, "rm", "tests/test_x.py")
    _commit(repo, "tests/test_moved.py", "def test_x():\n    assert True\n")

    block = evidence.render_diff_evidence(_story(repo))

    assert "test functions removed: (none)" in block


def test_more_than_twenty_removed_names_are_capped(repo):
    body = "".join(f"def test_n{i:02d}():\n    pass\n" for i in range(23))
    _commit(repo, "tests/test_many.py", body)
    _git(repo, "push", "origin", "HEAD:main")
    _git(repo, "fetch", "origin")
    _git(repo, "rm", "tests/test_many.py")
    _git(repo, "commit", "-m", "drop")

    block = evidence.render_diff_evidence(_story(repo))

    removed = _line(block, "test functions removed:")
    assert "test_n19" in removed and "test_n20" not in removed
    assert removed.endswith("... and 3 more")


def test_added_skip_is_counted_and_existing_skip_is_not(repo):
    _commit(
        repo,
        "tests/test_x.py",
        "@pytest.mark.skip\ndef test_x():\n    assert True\n",
    )
    _git(repo, "push", "origin", "HEAD:main")
    _git(repo, "fetch", "origin")
    _commit(
        repo,
        "tests/test_x.py",
        "@pytest.mark.skip\ndef test_x():\n    assert True\n"
        "@pytest.mark.xfail\ndef test_z():\n    pytest.skip('no')\n",
    )

    block = evidence.render_diff_evidence(_story(repo))

    assert "skips or expected failures added: 2" in block


def test_deleted_test_file_counts_its_assertions_as_removed(repo):
    _git(repo, "rm", "tests/test_x.py")
    _git(repo, "commit", "-m", "drop test")

    block = evidence.render_diff_evidence(_story(repo))

    assert "test edits: 1 test files changed (0 added, 0 modified, 1 deleted)" in block
    assert "assertions in existing tests: 1 removed, 0 added" in block
    assert "-    assert True" in block


def test_new_test_file_assertions_are_not_counted(repo):
    _commit(repo, "tests/test_new.py", "def test_new():\n    assert True\n")

    block = evidence.render_diff_evidence(_story(repo))

    assert "test edits: 1 test files changed (1 added, 0 modified, 0 deleted)" in block
    assert "assertions in existing tests: 0 removed, 0 added" in block
    assert "+def test_new" not in block


def _test_diff_text(block):
    return block.split(TEST_DIFF_HEADER + "\n", 1)[1].split(
        "\n" + EXCERPT_HEADER, 1
    )[0]


def _padded_test_commit(repo, extra):
    # The diff of this file is a fixed-size header plus the added lines;
    # grow ``extra`` to land the diff on an exact length.
    _commit(repo, "tests/test_x.py", "def test_x():\n    assert True\n" + extra)


def test_test_diff_cap_and_marker_at_6000_and_6001(repo):
    _padded_test_commit(repo, "# " + "a" * 100 + "\n")
    probe = _test_diff_text(evidence.render_diff_evidence(_story(repo)))
    overhead = len(probe) - 100
    # Reset the branch so the commit below is the only change.
    _git(repo, "reset", "--hard", "origin/main")

    _padded_test_commit(repo, "# " + "a" * (6000 - overhead) + "\n")
    exact = evidence.render_diff_evidence(_story(repo))
    _git(repo, "reset", "--hard", "origin/main")
    _padded_test_commit(repo, "# " + "a" * (6001 - overhead) + "\n")
    over = evidence.render_diff_evidence(_story(repo))

    assert len(_test_diff_text(exact)) == 6000
    assert "[truncated]" not in exact
    assert len(_test_diff_text(over).removesuffix("\n[truncated]")) == 6000
    assert "[truncated]" in over


def test_secret_in_test_diff_is_redacted(repo):
    _commit(repo, "tests/test_x.py", f'def test_x():\n    t = "{TOKEN}"\n')

    block = evidence.render_diff_evidence(_story(repo))

    assert "[redacted]" in block
    assert TOKEN not in block


# ---------------------------------------------------------------------------
# Failure: fail closed to a single unavailable line
# ---------------------------------------------------------------------------


def test_missing_worktree_renders_exactly_unavailable(tmp_path):
    story = _story(tmp_path / "does-not-exist")

    assert evidence.render_diff_evidence(story) == "DIFF EVIDENCE: unavailable"


def test_story_without_worktree_renders_exactly_unavailable():
    story = {"key": "coa-06", "files": ["pipeline/app.py"]}

    assert evidence.render_diff_evidence(story) == "DIFF EVIDENCE: unavailable"


def test_git_failure_renders_exactly_unavailable(tmp_path):
    # A repo with no origin remote: ``origin/HEAD`` does not resolve, so git
    # exits non-zero.
    work = tmp_path / "no-origin"
    _git(tmp_path, "init", "-b", "main", str(work))
    _git(work, "config", "user.email", "test@example.com")
    _git(work, "config", "user.name", "test")
    _commit(work, "pipeline/app.py", "x = 1\n")

    assert evidence.render_diff_evidence(_story(work)) == (
        "DIFF EVIDENCE: unavailable"
    )


@pytest.mark.parametrize(
    "error",
    [subprocess.TimeoutExpired(cmd="git", timeout=30), OSError("gone")],
)
def test_git_timeout_or_oserror_renders_exactly_unavailable(monkeypatch, repo, error):
    def _raise(*args, **kwargs):
        raise error

    monkeypatch.setattr(evidence.subprocess, "run", _raise)

    assert evidence.render_diff_evidence(_story(repo)) == (
        "DIFF EVIDENCE: unavailable"
    )


# ---------------------------------------------------------------------------
# The adjudication prompt
# ---------------------------------------------------------------------------


def _adjudicate(monkeypatch, story):
    """Run the high-risk adjudication once and return the prompt it sent."""
    # A concluded CI read, so the ruling is made rather than deferred.
    story = {"pr_checks": {"state": "pass", "error": ""}, **story}
    sent = []

    def _overlord(prompt, plan_role_config=None):
        sent.append(prompt)
        return "RULING: park\nRATIONALE: held"

    import pipeline.overlord as overlord_mod

    monkeypatch.setattr(overlord_mod, "_invoke_overlord", _overlord)
    monkeypatch.setattr(merge_mod, "_invoke_pr_checks_gather", lambda *a: None)
    monkeypatch.setattr(merge_mod, "_append_adjudication_decision", lambda *a: None)
    merge_mod._adjudicate_high_risk_merge(story, plan_name="go")
    assert len(sent) == 1
    return sent[0]


def test_prompt_carries_diff_evidence_after_local_checks_and_before_format(
    monkeypatch, repo
):
    _commit(repo, "pipeline/app.py", "x = 2\n")

    prompt = _adjudicate(monkeypatch, _story(repo))

    assert "DIFF EVIDENCE:" in prompt
    assert prompt.index("LOCAL CHECKS:") < prompt.index("DIFF EVIDENCE:")
    assert prompt.index("DIFF EVIDENCE:") < prompt.index(
        "Respond in this exact format"
    )


def test_prompt_renders_unavailable_evidence_and_still_adjudicates(monkeypatch):
    prompt = _adjudicate(monkeypatch, {"key": "coa-06", "files": []})

    assert "DIFF EVIDENCE: unavailable" in prompt
    assert prompt.index("DIFF EVIDENCE: unavailable") < prompt.index(
        "Respond in this exact format"
    )


# ---------------------------------------------------------------------------
# Documentation
# ---------------------------------------------------------------------------


def test_overlord_policy_documents_diff_evidence():
    assert "DIFF EVIDENCE" in (REPO_ROOT / "overlord-policy.md").read_text()


def test_reference_documents_diff_evidence():
    assert "DIFF EVIDENCE" in (REPO_ROOT / "REFERENCE.md").read_text()


# ---------------------------------------------------------------------------
# Per-file budget, ordering and the cut report (oes-01)
# ---------------------------------------------------------------------------


def _excerpt(block):
    return block.split(EXCERPT_HEADER, 1)[1]


def test_small_diff_is_shown_whole_with_no_not_fully_shown_line(repo):
    _commit(repo, "pipeline/app.py", "x = 2\n")

    block = evidence.render_diff_evidence(_story(repo))

    assert "not fully shown" not in block
    assert not evidence.diff_was_truncated(block)


def test_large_reference_change_does_not_hide_small_merge_approve_change(repo):
    big = "".join(f"| row {i} | " + "w" * 80 + " |\n" for i in range(1000))
    _commit(repo, "REFERENCE.md", big, "pipeline/merge_approve.py", "def approve():\n    return 1\n")

    block = evidence.render_diff_evidence(_story(repo))

    assert "+def approve():\n+    return 1\n" in _excerpt(block)
    cut = _line(block, "not fully shown:")
    assert cut.startswith("not fully shown: REFERENCE.md (")
    assert "merge_approve" not in cut
    assert "of 1006 lines shown]" in block
    assert block.endswith(TRUNCATION_MARKER)


def test_cut_file_footer_and_counts_agree(repo):
    _commit(repo, "REFERENCE.md", "".join(f"row {i} " + "w" * 90 + "\n" for i in range(1000)))

    block = evidence.render_diff_evidence(_story(repo))

    footer = next(l for l in block.splitlines() if l.startswith("[REFERENCE.md:"))
    shown, total = footer.split(": ")[1].split(" of ")[0], footer.split(" of ")[1].split(" ")[0]
    assert f"REFERENCE.md ({shown}/{total} lines)" in block


def _list_protected_on_base(work, *modules):
    _git(work, "checkout", "main")
    listed = ", ".join(f'"{m}"' for m in modules)
    _commit(work, "pipeline/triage_scope_actions.py", f"PROTECTED_MODULES = frozenset({{{listed}}})\n")
    _git(work, "push", "origin", "main")
    _git(work, "checkout", "agent/coa-06")
    _git(work, "reset", "--hard", "main")


def test_protected_module_sorts_before_pipeline_module_before_docs(repo):
    _list_protected_on_base(repo, "pipeline/merge_approve.py")
    _commit(
        repo,
        "CHANGELOG.md", "- doc\n",
        "pipeline/aaa_other.py", "o = 1\n",
        "pipeline/merge_approve.py", "m = 1\n",
    )
    story = _story(repo)
    forming = evidence._decision_forming(story)
    assert "pipeline/merge_approve.py" in forming

    text = _excerpt(evidence.render_diff_evidence(story))

    order = [text.index(f"+++ b/{p}") for p in
             ("pipeline/merge_approve.py", "pipeline/aaa_other.py", "CHANGELOG.md")]
    assert order == sorted(order)


def test_unreadable_lists_keep_path_order_inside_the_pipeline_group(repo, monkeypatch):
    monkeypatch.setattr(evidence, "decision_forming_paths", lambda sources: None)
    _commit(repo, "pipeline/zzz.py", "z = 1\n", "pipeline/merge_approve.py", "m = 1\n", "CHANGELOG.md", "d\n")

    text = _excerpt(evidence.render_diff_evidence(_story(repo)))

    order = [text.index(f"+++ b/{p}") for p in
             ("pipeline/merge_approve.py", "pipeline/zzz.py", "CHANGELOG.md")]
    assert order == sorted(order)


def test_unused_share_is_redistributed():
    sizes = [20000, 100, 100, 100]

    allowed = evidence._shares(sizes, 24000)

    assert allowed[1:] == [100, 100, 100]
    assert allowed[0] == 20000
    assert evidence._shares([30000, 100, 100, 100], 24000)[0] == 24000 - 300


def test_shares_never_exceed_budget():
    allowed = evidence._shares([50000, 40000, 100], 24000)

    assert allowed == [11950, 11950, 100]
    assert sum(allowed) <= 24000


def test_more_than_twenty_cut_files_end_with_and_n_more(repo):
    files = []
    for i in range(23):
        files += [f"docs/f{i:02d}.md", "".join(f"l{j} " + "w" * 90 + "\n" for j in range(60))]
    _commit(repo, *files)

    block = evidence.render_diff_evidence(_story(repo))

    cut = _line(block, "not fully shown:")
    assert cut.endswith("... and 3 more")
    assert cut.count("(") == 20
    assert block.endswith(TRUNCATION_MARKER)


def test_excerpt_stays_within_budget_plus_marker_lines(repo):
    _commit(repo, "pipeline/a.py", "a = 1\n" * 9000, "docs/b.md", "b\n" * 20000)

    body = _excerpt(evidence.render_diff_evidence(_story(repo)))
    body = body.split("\nnot fully shown:", 1)[0]

    footers = sum(len(l) + 1 for l in body.splitlines() if l.startswith("[") and "lines shown]" in l)
    assert len(body) <= evidence.DIFF_EXCERPT_MAX_CHARS + footers


def test_secret_in_first_hunk_is_redacted_before_cutting(repo):
    _commit(repo, "pipeline/app.py", f"token = '{TOKEN}'\n" + "x = 1\n" * 9000)

    block = evidence.render_diff_evidence(_story(repo))

    assert TOKEN not in block


def test_ruling_record_carries_diff_truncated_flag():
    kwargs = {
        "story_key": "k", "parsed": None, "prompt": "p", "sent_prompt": "p",
        "ctx_digests": [], "plan_name": "plan", "prior_status": "s",
        "prior_parked_reason": "r", "evidence_ok": True, "mode": "live",
        "head_sha": "abc",
    }
    cut = merge_mod._adjudication_record(**kwargs, diff_truncated=True)
    whole = merge_mod._adjudication_record(**kwargs, diff_truncated=False)

    assert cut["diff_truncated"] is True
    assert whole["diff_truncated"] is False
    assert whole["evidence_complete"] is True


def test_diff_was_truncated_reads_the_not_fully_shown_line():
    assert evidence.diff_was_truncated("a\nnot fully shown: x (1/2 lines)\n[truncated]")
    assert not evidence.diff_was_truncated("a\nb")
