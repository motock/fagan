"""A scope-gate finding is withdrawn once its path is in the story's ``files``.

The scope gate (``pipeline/scope_gate.py``) records an out-of-scope path as a
Blocking finding and asks for a revert. When the plan author then puts that
path in scope, the finding no longer applies, so an APPROVE must not be
downgraded for it. A finding from a real reviewer is never withdrawn, whether
or not its path is in ``files``.

These tests drive ``downgrade_unaddressed_approve`` against a real temporary
git repo, following the arrangement in ``tests/unit/test_review_moot_finding.py``.
"""
import subprocess

from pipeline.review_approve_path import downgrade_unaddressed_approve
from pipeline.scope_gate import SCOPE_GATE_HEADER

STORY_KEY = "S1"
SCOPE_FEEDBACK = SCOPE_GATE_HEADER + "\n- Blocking: src/foo.py: outside the story's files"


def _run(args, cwd):
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True)


def _commit(repo, message):
    _run(["git", "add", "-A"], repo)
    _run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-qm", message],
        repo,
    )


def _head(repo):
    return _run(["git", "rev-parse", "HEAD"], repo).stdout.strip()


def _repo_with_unaddressed_finding(tmp_path):
    """A repo where src/foo.py differs from base and the last review flagged it.

    The last review ran at the commit that changed src/foo.py. A later commit
    touches only other.txt, so src/foo.py is untouched since that review.
    """
    repo = tmp_path / "repo"
    _run(["git", "init", "-q", "-b", "main", str(repo)], tmp_path)
    (repo / "README.md").write_text("seed\n")
    _commit(repo, "init")
    origin = tmp_path / "origin.git"
    _run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], tmp_path)
    _run(["git", "remote", "add", "origin", str(origin)], repo)
    _run(["git", "push", "-q", "-u", "origin", "main"], repo)
    _run(["git", "remote", "set-head", "origin", "main"], repo)
    (repo / "src").mkdir()
    (repo / "src" / "foo.py").write_text("base\n")
    _commit(repo, "add foo")
    _run(["git", "push", "-q", "origin", "main"], repo)
    (repo / "src" / "foo.py").write_text("changed\n")
    _commit(repo, "change foo")
    reviewed_sha = _head(repo)
    (repo / "other.txt").write_text("unrelated\n")
    _commit(repo, "unrelated change")
    return repo, reviewed_sha


def _story(reviewed_sha, findings, **extra):
    return {
        "last_reviewed_sha": reviewed_sha,
        "last_review_findings": findings,
        **extra,
    }


def test_scope_gate_finding_in_files_does_not_downgrade_approve(tmp_path):
    repo, reviewed_sha = _repo_with_unaddressed_finding(tmp_path)
    story = _story(
        reviewed_sha,
        ["src/foo.py"],
        files=["src/foo.py"],
        review_feedback=SCOPE_FEEDBACK,
    )

    verdict, _ = downgrade_unaddressed_approve(
        "APPROVE", "VERDICT: APPROVE", story_key=STORY_KEY, story=story,
        worktree=str(repo),
    )

    assert verdict == "APPROVE"


def test_scope_gate_finding_not_in_files_still_downgrades_approve(tmp_path):
    repo, reviewed_sha = _repo_with_unaddressed_finding(tmp_path)
    story = _story(
        reviewed_sha,
        ["src/foo.py"],
        files=["src/other.py"],
        review_feedback=SCOPE_FEEDBACK,
    )

    verdict, reviewer_output = downgrade_unaddressed_approve(
        "APPROVE", "VERDICT: APPROVE", story_key=STORY_KEY, story=story,
        worktree=str(repo),
    )

    assert verdict == "REQUEST_CHANGES"
    assert "- Blocking: src/foo.py: not addressed since the last review" in reviewer_output


def test_reviewer_finding_in_files_still_downgrades_approve(tmp_path):
    repo, reviewed_sha = _repo_with_unaddressed_finding(tmp_path)
    story = _story(
        reviewed_sha,
        ["src/foo.py"],
        files=["src/foo.py"],
        review_feedback="VERDICT: REQUEST_CHANGES\n- Blocking: src/foo.py: needs a guard",
    )

    verdict, _ = downgrade_unaddressed_approve(
        "APPROVE", "VERDICT: APPROVE", story_key=STORY_KEY, story=story,
        worktree=str(repo),
    )

    assert verdict == "REQUEST_CHANGES"


def test_scope_gate_downgrade_names_only_the_out_of_scope_finding(tmp_path):
    repo, _ = _repo_with_unaddressed_finding(tmp_path)
    (repo / "src" / "bar.py").write_text("bar\n")
    _commit(repo, "add bar")
    reviewed_sha = _head(repo)
    (repo / "other.txt").write_text("more\n")
    _commit(repo, "another unrelated change")
    story = _story(
        reviewed_sha,
        ["src/foo.py", "src/bar.py"],
        files=["src/foo.py"],
        review_feedback=SCOPE_FEEDBACK,
    )

    verdict, reviewer_output = downgrade_unaddressed_approve(
        "APPROVE", "VERDICT: APPROVE", story_key=STORY_KEY, story=story,
        worktree=str(repo),
    )

    assert verdict == "REQUEST_CHANGES"
    assert "src/bar.py" in reviewer_output
    assert "src/foo.py" not in reviewer_output


def test_scope_gate_finding_downgrades_approve_when_story_has_no_files(tmp_path):
    repo, reviewed_sha = _repo_with_unaddressed_finding(tmp_path)
    story = _story(
        reviewed_sha,
        ["src/foo.py"],
        review_feedback=SCOPE_FEEDBACK,
    )

    verdict, _ = downgrade_unaddressed_approve(
        "APPROVE", "VERDICT: APPROVE", story_key=STORY_KEY, story=story,
        worktree=str(repo),
    )

    assert verdict == "REQUEST_CHANGES"


def test_scope_gate_finding_downgrades_approve_when_feedback_is_absent(tmp_path):
    repo, reviewed_sha = _repo_with_unaddressed_finding(tmp_path)
    story = _story(
        reviewed_sha,
        ["src/foo.py"],
        files=["src/foo.py"],
    )

    verdict, _ = downgrade_unaddressed_approve(
        "APPROVE", "VERDICT: APPROVE", story_key=STORY_KEY, story=story,
        worktree=str(repo),
    )

    assert verdict == "REQUEST_CHANGES"
