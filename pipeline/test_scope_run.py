import json
import logging
import re
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

from .build_detect import (
    _acceptance_rel_paths,
    _is_hidden_by_pytest_ignores,
    _is_pytest_cmd,
    _pytest_ignored_paths,
    _scope_test_cmd_to_acceptance,
    failed_node_ids,
)
from .config import _LOCAL_AGENT_LOOP_BACKEND_NAMES
from .test_scope_related import related_test_paths

NO_TESTS_CMD = [sys.executable, "-c", "print('test_scope=scoped: no tests in scope on the pipeline host; the full suite runs in remote CI')"]
MAX_CI_FAILURE_TARGETS = 200
MAX_RELATED_TEST_BYTES = 1_000_000
logger = logging.getLogger("pipeline.test_scope_run")
_NODE_ID_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_./-]*\.py(::\S+)?$")


def is_scoped(story: dict) -> bool:
    resolution = story.get("test_scope_resolution")
    return isinstance(resolution, dict) and resolution.get("test_scope") == "scoped"


def host_tests_skipped(story: dict) -> bool:
    """True when a CI-gated scoped story runs no test command on the host."""
    return is_scoped(story) and story["test_scope_resolution"].get("host_tests") == "skipped"


def _is_safe_node_id(node_id: str) -> bool:
    if not _NODE_ID_RE.match(node_id):
        return False
    path = node_id.split("::", 1)[0]
    return ".." not in path.split("/") and not path.startswith(("/", "-"))


def ci_failure_targets(review_feedback: str | None) -> list[str]:
    targets: list[str] = []
    for node_id in failed_node_ids(review_feedback or ""):
        if not _is_safe_node_id(node_id):
            continue
        targets.append(node_id)
        if len(targets) == MAX_CI_FAILURE_TARGETS:
            break
    return targets


def usable_always_entries(worktree, entries) -> list[str]:
    """The configured always-run entries that are safe and exist in *worktree*.

    An unsafe entry is dropped and counted in one warning (never its value); an
    entry whose file is missing is dropped silently.
    """
    if not isinstance(entries, list):
        return []
    unique = list(dict.fromkeys(entries))
    safe = [e for e in unique if isinstance(e, str) and _is_safe_node_id(e)]
    if len(safe) != len(unique):
        logger.warning("test_scope_always: dropped unsafe entries", extra={"dropped": len(unique) - len(safe)})
    return [e for e in safe if (Path(worktree) / e.split("::", 1)[0]).is_file()]


def scoped_test_cmd(test_cmd: list[str], *, acceptance: list[str], own: list[str], ci_failures: list[str], test_dir,
                    always: list[str] | tuple[str, ...] = (), related: list[str] | tuple[str, ...] = ()) -> list[str]:
    if _is_pytest_cmd(test_cmd):
        targets = list(dict.fromkeys([*acceptance, *own, *ci_failures, *always, *related]))
        if not targets:
            return list(NO_TESTS_CMD)
        return [*test_cmd, *targets]
    if acceptance:
        scoped = _scope_test_cmd_to_acceptance(test_cmd, acceptance, test_dir)
        if scoped is not None:
            return list(scoped)
    return list(NO_TESTS_CMD)


def is_no_tests_cmd(cmd: list[str]) -> bool:
    return cmd == NO_TESTS_CMD


def _is_test_file_path(path: str) -> bool:
    p = Path(path)
    return (bool(p.parts) and p.parts[0] == "tests" and p.suffix == ".py"
            and (p.name.startswith("test_") or p.name.endswith("_test.py")))


def _git_lines(worktree, *args: str) -> list[str] | None:
    try:
        r = subprocess.run(
            ["git", *args], check=False, cwd=str(worktree), capture_output=True, text=True,
        )
    except OSError:
        return None
    if r.returncode != 0:
        return None
    return [line.strip() for line in r.stdout.splitlines() if line.strip()]


def changed_test_paths(worktree, base_branch: str) -> list[str]:
    """Repo-relative python test files the story changed, committed or not.

    Committed work is diffed against base_branch; staged, unstaged-new and
    untracked files are included so the agent-side gate sees uncommitted
    work. A failing base diff fails open to no own tests.
    """
    committed = _git_lines(worktree, "diff", "--name-only", "--diff-filter=ACM", f"{base_branch}...HEAD")
    if committed is None:
        return []
    uncommitted = _git_lines(worktree, "diff", "--name-only", "--diff-filter=ACM", "HEAD") or []
    untracked = _git_lines(worktree, "ls-files", "--others", "--exclude-standard") or []
    return sorted({p for p in [*committed, *uncommitted, *untracked] if _is_test_file_path(p)})


def _is_production_path(path: str) -> bool:
    return path.endswith(".py") and not _is_test_file_path(path)


def changed_production_paths(worktree, base_branch: str) -> list[str]:
    """Repo-relative python production files changed, committed or not; raises when git fails."""
    committed = _git_lines(worktree, "diff", "--name-only", "--diff-filter=ACM", f"{base_branch}...HEAD")
    if committed is None:
        raise OSError("git diff failed")
    uncommitted = _git_lines(worktree, "diff", "--name-only", "--diff-filter=ACM", "HEAD") or []
    untracked = _git_lines(worktree, "ls-files", "--others", "--exclude-standard") or []
    return sorted({p for p in [*committed, *uncommitted, *untracked] if _is_production_path(p)})


def _read_test_texts(worktree) -> dict[str, str]:
    root = Path(worktree)
    texts: dict[str, str] = {}
    for pattern in ("test_*.py", "*_test.py"):
        for path in (root / "tests").rglob(pattern):
            if path.is_file() and path.stat().st_size <= MAX_RELATED_TEST_BYTES:
                texts[path.relative_to(root).as_posix()] = path.read_text(errors="replace")
    return texts


def related_targets(worktree, base_branch: str, cap, ignored: list[str] | tuple[str, ...] = ()) -> tuple[list[str], int]:
    """Existing tests that read a changed production file, up to *cap*, and the count left out.

    A test under an *ignored* pytest path is never pytest-collected, so it is dropped
    before the cap: it neither takes a place nor counts as left out. Any failure reading
    git or files fails open to no related tests.
    """
    if not isinstance(cap, int) or isinstance(cap, bool) or cap <= 0:
        return [], 0
    try:
        changed = changed_production_paths(worktree, base_branch)
        if not changed:
            return [], 0
        ignores = list(ignored)
        texts = {path: text for path, text in _read_test_texts(worktree).items()
                 if not _is_hidden_by_pytest_ignores(path, ignores)}
        return related_test_paths(changed, texts, cap)
    except Exception as exc:  # noqa: BLE001 - a scope widening never breaks the run
        logger.warning("test_scope_related: selection failed", extra={"error_type": type(exc).__name__})
        return [], 0


def _absolute(worktree, rel_paths: list[str]) -> list[str]:
    return [str(Path(worktree) / p) for p in rel_paths]


def grade_test_cmd(story: dict, story_key: str, worktree, test_dir, base_test_cmd: list[str], test_cmd: list[str]) -> list[str]:
    if not is_scoped(story):
        return test_cmd
    if host_tests_skipped(story):
        story["test_scope_grade"] = {
            "targets": [],
            "no_tests": True,
            "host_tests": "skipped",
            "ts": datetime.now(UTC).isoformat(),
        }
        return list(NO_TESTS_CMD)
    from .server import _default_branch

    acceptance = _acceptance_rel_paths(story)
    own = changed_test_paths(worktree, _default_branch())
    ci = ci_failure_targets(story.get("review_feedback")) if story.get("ci_rework") else []
    always = usable_always_entries(worktree, story.get("test_scope_always")) if _is_pytest_cmd(base_test_cmd) else []
    related, capped = (
        related_targets(worktree, _default_branch(), story.get("test_scope_related_max", 0),
                        _pytest_ignored_paths(base_test_cmd))
        if _is_pytest_cmd(base_test_cmd) else ([], 0)
    )
    targets = [*acceptance, *own, *ci, *always, *related]
    cmd = scoped_test_cmd(
        base_test_cmd,
        acceptance=_absolute(worktree, acceptance),
        own=_absolute(worktree, own),
        ci_failures=_absolute(worktree, ci),
        always=_absolute(worktree, always),
        related=_absolute(worktree, related),
        test_dir=test_dir,
    )
    if capped:
        logger.info("test_scope_related: cap left tests out", extra={"related": len(related), "related_capped": capped})
    story["test_scope_grade"] = {
        "targets": list(dict.fromkeys(targets)),
        "always": always,
        "related": len(related),
        "related_capped": capped,
        "no_tests": is_no_tests_cmd(cmd),
        "ts": datetime.now(UTC).isoformat(),
    }
    return cmd


def local_scope_kwargs(story: dict, dispatch_backend: str, worktree) -> dict:
    if dispatch_backend not in _LOCAL_AGENT_LOOP_BACKEND_NAMES or not is_scoped(story):
        return {}
    from .server import _default_branch

    return {
        "test_scope_spec": {
            "acceptance": _acceptance_rel_paths(story),
            "ci_failures": ci_failure_targets(story.get("review_feedback")) if story.get("ci_rework") else [],
            "base_branch": _default_branch(),
            "always": list(story.get("test_scope_always") or []),
            "related_max": story.get("test_scope_related_max", 0),
        }
    }


def _malformed_spec(spec) -> bool:
    if not isinstance(spec, dict):
        return True
    acceptance, ci_failures = spec.get("acceptance"), spec.get("ci_failures")
    if not isinstance(acceptance, list) or not all(isinstance(p, str) for p in acceptance):
        return True
    if not isinstance(ci_failures, list) or not all(isinstance(p, str) for p in ci_failures):
        return True
    always = spec.get("always", [])
    if not isinstance(always, list) or not all(isinstance(p, str) for p in always):
        return True
    related_max = spec.get("related_max", 0)
    if not isinstance(related_max, int) or isinstance(related_max, bool):
        return True
    return not isinstance(spec.get("base_branch"), str)


def agent_scoped_test_argv(cwd, test_dir, test_cmd: list[str], raw_spec: str | None) -> list[str] | None:
    if not raw_spec:
        return None
    try:
        spec = json.loads(raw_spec)
    except json.JSONDecodeError:
        spec = None
    if _malformed_spec(spec):
        print("test_scope: ignoring malformed LOCAL_AGENT_TEST_SCOPE", file=sys.stderr)
        return None
    acceptance = spec["acceptance"]
    ci = [node_id for node_id in spec["ci_failures"] if _is_safe_node_id(node_id)]
    own = changed_test_paths(cwd, spec["base_branch"])
    always = usable_always_entries(cwd, spec.get("always", [])) if _is_pytest_cmd(test_cmd) else []
    related, _ = (
        related_targets(cwd, spec["base_branch"], spec.get("related_max", 0), _pytest_ignored_paths(test_cmd))
        if _is_pytest_cmd(test_cmd) else ([], 0)
    )
    return scoped_test_cmd(
        test_cmd,
        related=_absolute(cwd, related),
        acceptance=_absolute(cwd, acceptance),
        own=_absolute(cwd, own),
        ci_failures=_absolute(cwd, ci),
        always=_absolute(cwd, always),
        test_dir=test_dir,
    )
