"""Build/test command detection and acceptance scoping.

Pure helpers - no module-level state, no env reads, no I/O beyond reading
build marker files (pom.xml, package.json, pyproject.toml, Cargo.toml, ...)
from a passed-in cwd. Tests exercise them via p.detect_test_command(...),
p._scope_test_cmd_to_acceptance(...), etc., which resolve through the
re-export in pipeline_mcp_server.py.
"""

import ast
import json
import os
import re
import shutil
import subprocess
import tempfile
import types
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from . import tenant_exec
from .branch_names import story_branch
from .ecosystem_detect import (  # noqa: F401 - re-exported
    _apply_pytest_collection_overrides,
    _build_command_for,
    _eslint_config_present,
    _is_pytest_cmd,
    _lint_command_for,
    _ruff_config_present,
    _ruff_declared_as_dependency,
    _test_command_for,
    _venv_python_for,
    detect_build_command,
    detect_lint_command,
    detect_test_command,
)
from .failure_parsers import jvm_failed_test_ids


def _provision_worktree_venv(worktree: Path) -> None:
    """Give a fresh worktree its own fully-provisioned venv, isolated from
    the shared main-repo venv other concurrently-dispatched stories may be
    using.

    Two problems this solves, both observed live 2026-07-24 on
    RUFF-016-ADOPTION: (1) `_venv_python_for` checks a worktree-local
    ``.venv`` BEFORE the shared main-repo one - a story that follows a
    completely reasonable instruction like "install the new version into
    .venv" (with none existing yet, since ``.venv`` is gitignored) creates a
    fresh, minimal venv containing only what it explicitly installed, which
    then silently shadows the fully-configured shared venv for every
    subsequent test run in that worktree - the story's own test gate false-
    fails on missing deps it never touched. (2) absent this, EVERY worktree
    without its own venv resolves to the SAME shared, mutable main-repo
    ``.venv`` - so a story that bumps or installs a dependency (again,
    entirely reasonable) mutates the interpreter every OTHER concurrently-
    dispatched story's test gate also depends on: a silent cross-story
    contamination risk bounded only by MAX_CONCURRENT_AGENTS.

    Best-effort and language-agnostic by the same static-marker convention
    `detect_test_command` uses: only fires for a Python project
    (``pyproject.toml`` or ``setup.py`` present) that declares its own
    dependencies file (``requirements-dev.txt``, falling back to
    ``requirements.txt``). No-ops for any other ecosystem, or a Python
    project with neither file - those are unaffected by this failure mode
    and keep falling back to the shared main-repo venv exactly as before.

    Raises on a real setup failure (network down, no python3, a broken
    requirements file) so the caller's dispatch attempt fails fast and
    retries on the next tick, rather than silently proceeding with a worktree
    that has no working test environment at all.
    """
    if not ((worktree / "pyproject.toml").exists() or (worktree / "setup.py").exists()):
        return
    req = next(
        (name for name in ("requirements-dev.txt", "requirements.txt")
         if (worktree / name).exists()),
        None,
    )
    if req is None:
        return
    subprocess.run(
        tenant_exec.wrap(
            ["python3", "-m", "venv", str(worktree / ".venv")],
            cwd=str(worktree), kind="setup",
        ),
        cwd=worktree, check=True, capture_output=True, text=True, timeout=120,
    )
    venv_python = worktree / ".venv" / "bin" / "python3"
    subprocess.run(
        tenant_exec.wrap(
            [str(venv_python), "-m", "pip", "install", "--quiet", "-r", req],
            cwd=str(worktree), kind="setup",
        ),
        cwd=worktree, check=True, capture_output=True, text=True, timeout=300,
    )
    # An overlay repository pins the core it runs against in .core-pin; the
    # core's own dependencies (mcp, httpx, ...) are not in the overlay's
    # requirements, and the tests import core modules, so install them too.
    core_req = worktree / ".core-pin" / "requirements.txt"
    if core_req.exists():
        subprocess.run(
            tenant_exec.wrap(
                [str(venv_python), "-m", "pip", "install", "--quiet", "-r",
                 str(core_req)],
                cwd=str(worktree), kind="setup",
            ),
            cwd=worktree, check=True, capture_output=True, text=True,
            timeout=300,
        )


# pytest's short summary reports both failures and collection/setup/teardown
# errors in the same shape, one line per node id.  pipeline/parsers.py's
# _PYTEST_FAILED_RE also scans pytest failure lines, but for a different
# target (it extracts the test FILE for gate-synthesized review feedback, not
# the node id), so the two are deliberately separate.
_PYTEST_SUMMARY_LINE_RE = re.compile(r"^(?:FAILED|ERROR) (.+)$")


def failed_node_ids(stdout: str | None) -> list[str]:
    """The test node ids a runner reported as failing, sorted and unique.

    pytest prints one short-summary line per failure in the shape
    ``FAILED tests/unit/test_x.py::test_y - assert False``, and reports
    collection, setup and teardown errors under an ``ERROR`` tag in the
    same shape; both are failures for the caller's purposes, so both tags
    are parsed. The node id runs from the tag to the `` - `` reason
    separator - a parametrized id can itself contain spaces, so splitting
    on whitespace would merge two distinct failures into one - and a line
    with nothing after the tag contributes no id rather than raising. A
    runner whose output we don't parse yields an empty list, which callers
    must treat as "no parseable failures" and never as "nothing failed".

    Maven Surefire/Failsafe and Gradle output are parsed too: the JVM ids
    (``Class.method``) are unioned in, so pre-existing baseline failures on
    a Maven/Gradle repo can be exempted like pytest ids. Any other runner
    still yields [] - callers treat that as "no parseable failures".
    """
    ids = set()
    for line in (stdout or "").splitlines():
        match = _PYTEST_SUMMARY_LINE_RE.match(line)
        if match is None:
            continue
        node_id = match.group(1).split(" - ")[0].strip()
        if node_id:
            ids.add(node_id)
    ids.update(jvm_failed_test_ids(stdout or ""))
    return sorted(ids)


def _acceptance_rel_paths(story: dict[str, Any]) -> list[str]:
    """Return the worktree-root-relative paths of a story's acceptance fixtures."""
    return [entry["path"] for entry in (story.get("acceptance") or [])]


# Integration-wiring signal in agent_instructions: phrases that mean the
# change touches a call site / registration / wiring point, not just a unit.
# Matched case-insensitively. "call site" covers "call-site"/"call site";
# "wire" covers wire/wiring/wired; "register the/it/that" and "registration
# path" cover decorator/registry wiring.
_WIRING_RE = re.compile(
    r"call[ -]?site|wire|registration path|register (?:the|it|that)|"
    r"decorator that registers|at the (?:call ?site|invocation site)",
    re.IGNORECASE,
)

# Evidence that an acceptance fixture grades the *integration* rather than
# just invoking the unit in isolation. If ANY marker appears in the fixture
# source, the isolation-only warning is suppressed (the fixture is doing
# real integration work). Kept broad on purpose: this is a non-blocking
# nudge, so over-suppression (missing a real isolation-only fixture) is
# cheaper than nagging an author whose fixture is fine.
_ACCEPTANCE_INTEGRATION_MARKERS = (
    "monkeypatch", "main(", "subprocess", "capsys", "capfd",
    "assert_called", "mock", "patch(", "@patch", "mocker",
    "read_text", "findall", "re.search", "re.match", "importlib",
    "exec_module", "reload(", "getattr", "setattr", "inspect",
    "traceback", "cli_runner", "test_client", "requests.",
)


def _isolation_only_acceptance_warning(story: dict[str, Any]) -> str | None:
    """Non-blocking heuristic: return a warning message when a story's
    ``agent_instructions`` require integration wiring (e.g. "update the call
    site") but its acceptance fixture appears to test only the unit in
    isolation.

    Why this exists: an acceptance fixture that calls a function directly
    creates a graded path that bypasses the integration wiring. A weak
    executor passes the oracle while skipping the ungraded wiring step, then
    ships dead code — observed live on the harness-targeted-done-nudge story
    (2026-07-28), where the fixture tested ``_no_tool_nudge`` in isolation
    while the brief told the agent to wire it at the call site. The full
    done-bar suite didn't catch it either, because it doesn't grade the call
    site either.

    Returns ``None`` when there is nothing to flag: no wiring signal in the
    instructions, no acceptance fixture, or the fixture carries integration-
    grading evidence (monkeypatch/main()/subprocess/mock/read_text/etc.).
    Purely advisory — never blocks ingest or dispatch.
    """
    instructions = story.get("agent_instructions") or ""
    acceptance = story.get("acceptance") or []
    if not instructions or not acceptance:
        return None
    if not _WIRING_RE.search(instructions):
        return None
    sources = "\n".join(entry.get("source", "") for entry in acceptance)
    if any(marker in sources for marker in _ACCEPTANCE_INTEGRATION_MARKERS):
        return None
    summary = story.get("summary", "?")
    return (
        f"acceptance fixture for {summary!r} looks isolation-only: "
        f"agent_instructions require integration wiring (e.g. a call-site "
        f"change) but the fixture source has no integration-grading evidence "
        f"(no monkeypatch/main()/subprocess/mock/read_text/etc.). A weak "
        f"executor can pass this fixture while skipping the wiring -- add a "
        f"test that exercises the real call path, not just the unit."
    )


# macOS-only tooling an acceptance fixture might shell out to or hardcode a
# path for. Dispatch, the check_story_status done-bar, and the merge-gate
# reverify all run on macOS, but CI runs ubuntu-latest only - so a fixture
# depending on any of these passes every local gate and fails only after the
# PR is open (observed live 2026-07-30 via `plutil`).
_MACOS_ONLY_MARKERS = ("plutil", "sw_vers", "osascript", "/System/Library", "defaults read")


def _platform_locked_fixture_warning(story: dict[str, Any]) -> str | None:
    """Non-blocking heuristic: return a warning message when a story's
    acceptance fixture depends on macOS-only tooling.

    Returns ``None`` when the story has no acceptance fixtures or none of
    them reference a known macOS-only marker. Purely advisory — never blocks
    ingest.
    """
    acceptance = story.get("acceptance") or []
    if not acceptance:
        return None
    sources = "\n".join(entry.get("source", "") for entry in acceptance)
    matched = [marker for marker in _MACOS_ONLY_MARKERS if marker in sources]
    if not matched:
        return None
    summary = story.get("summary", "?")
    return (
        f"acceptance fixture for {summary!r} depends on macOS-only tooling "
        f"({', '.join(matched)}): dispatch grades on macOS but CI runs "
        f"ubuntu-latest, so this fixture cannot pass in CI"
    )


def _materialize_acceptance_fixtures(story: dict[str, Any], dest_dir: Path) -> list[Path]:
    """Write each of ``story``'s acceptance fixture sources under ``dest_dir``
    at its declared relative path, creating parent directories as needed.

    Returns the list of written paths. Entries missing a truthy ``path`` or
    ``source`` are silently skipped - malformed acceptance data should never
    raise here, since this helper is called from lint/materialization paths
    that must fail open rather than crash ingest. ``story`` is plan-authored
    data, i.e. a system boundary: an absolute ``path`` or one containing a
    ``..`` segment is also skipped rather than honored, so a malformed entry
    can never write (or create directories) outside ``dest_dir``.
    """
    written: list[Path] = []
    for entry in story.get("acceptance") or []:
        path = entry.get("path")
        source = entry.get("source")
        if not path or not source:
            continue
        candidate = Path(path)
        if candidate.is_absolute() or ".." in candidate.parts:
            continue
        dest = dest_dir / candidate
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(source)
        written.append(dest)
    return written


def _lint_acceptance_fixtures(
    story: dict[str, Any], repo_root: str | None = None
) -> tuple[str, str | None]:
    """Run ruff against a story's Python acceptance fixtures before they
    become a read-only oracle.

    Why this exists: an acceptance fixture with a lint violation is a
    read-only oracle the dispatched agent is forbidden from touching (see
    CLAUDE.md's "never modify existing tests" default), so CI's repo-wide
    lint gate fails every rework attempt with no way for the agent to ever
    fix it. This happened live 2026-08-05 on the mode31-off-task-drift-guard
    story (PR #235): the plan author's own fixture carried an unused import
    (ruff F401), and 4 of 7 CI lint failures traced back to it, burning a
    full local rework cycle that could never converge.

    Wired into production: ``pipeline.ingest._ingest_plan_impl`` calls this for
    every story while validating a plan, before any Plane side effect, and
    ``pipeline.server`` re-exports it alongside its build_detect siblings. A
    story whose ``.py`` acceptance fixture produces a finding is rejected at
    ingest time.

    Returns exactly one of three kinds - callers (including a later opt-in
    blocking mode) must only ever gate on ``"finding"``, never on
    ``"skipped"``, so a broken or absent lint tool can never block a
    known-good plan:

      - ``("clean", None)``: no acceptance entries, no ``.py`` fixture path,
        or ruff ran and found nothing.
      - ``("finding", message)``: the story's ``acceptance`` value is
        malformed - not a list, or containing a non-dict entry - or ruff ran
        and found a violation; ``message``

        names the story summary, the declared fixture path(s), and the tail

        of ruff's output.
      - ``("skipped", message)``: ruff isn't on PATH, or anything else went
        wrong (timeout, exception) - validation could not run at all.

    ``repo_root`` is accepted for call-site symmetry with the sibling
    pytest-fixture validator, so a future caller can invoke both the same
    way; it is passed through as ``cwd`` to the ruff subprocess when given.
    """
    acceptance = story.get("acceptance") or []
    if not isinstance(acceptance, list):
        return (
            "finding",
            (
                f"story {story.get('summary')!r}: malformed acceptance: acceptance "
                f"must be a list of {{'path': ..., 'source': ...}} dicts, got "
                f"{type(acceptance).__name__} ({acceptance!r})"
            ),
        )
    for _i, _entry in enumerate(acceptance):
        if not isinstance(_entry, dict):
            return (
                "finding",
                (
                    f"story {story.get('summary')!r}: malformed acceptance: "
                    f"acceptance[{_i}] must be a {{'path': ..., 'source': ...}} "
                    f"dict, got {type(_entry).__name__} ({_entry!r})"
                ),
            )
    py_paths = [e.get("path") for e in acceptance if (e.get("path") or "").endswith(".py")]
    if not py_paths:
        return ("clean", None)

    ruff_path = shutil.which("ruff")
    if ruff_path is None:
        return ("skipped", "acceptance-fixture lint validation skipped: ruff not found on PATH")

    try:
        with tempfile.TemporaryDirectory() as tmp_dir:
            _materialize_acceptance_fixtures(story, Path(tmp_dir))
            result = subprocess.run(
                # ruff's DEFAULT rule set, so F401 (unused import - the PR #235
                # failure class), F841, E9 and F821 (undefined name) all fire.
                # No rule is excluded: an undefined name in a fixture is a
                # plan-author mistake the gate exists to catch, and silently
                # ignoring a rule re-opens the exact failure class this gate
                # was built to prevent.
                [ruff_path, "check", "--no-cache", str(tmp_dir)],
                check=False,
                capture_output=True,
                text=True,
                timeout=30,
                cwd=repo_root,
            )
    except subprocess.TimeoutExpired:
        return ("skipped", "acceptance-fixture lint validation skipped: ruff timed out")
    except Exception as exc:  # noqa: BLE001 - surfaced: returned as the "skipped" detail; must never crash ingest
        return ("skipped", f"acceptance-fixture lint validation skipped: {exc}")

    if result.returncode == 0:
        return ("clean", None)

    summary = story.get("summary", "?")
    output = f"{result.stdout or ''}{result.stderr or ''}"[-1500:]
    message = (
        f"acceptance fixture lint failed for {summary!r} "
        f"(fixture path(s): {', '.join(py_paths)}) - ruff reported:\n{output}"
    )
    return ("finding", message)


def _pytest_acceptance_fixtures(story: dict, repo_root: str | None = None) -> tuple[str, str | None]:
    """Run pytest collection on a story's acceptance fixtures.

    This validator performs a dry‑run collection of the story's materialized acceptance
    fixtures so a fixture that is lint-clean yet fails to *collect* (a module-level
    crash, an undefined import outside the repo package) is caught before it
    becomes a live, read-only oracle.

    Like the lint validator, it returns a tuple of
    ("clean", None), ("finding", message), or ("skipped", message).

    The `repo_root` argument is optional; if provided, the fixtures are
    materialised with that directory on `PYTHONPATH` so imports of the repo's
    own package (e.g. `from pipeline.ingest import …`) resolve.

    This function is intentionally conservative: it never raises; any exception
    results in a `"skipped"` outcome, mirroring the lint validator's behaviour.
    """
    acceptance = story.get("acceptance") or []
    py_paths = [e.get("path") for e in acceptance if (e.get("path") or "").endswith(".py")]
    if not py_paths:
        return ("clean", None)

    pytest_path = shutil.which("pytest")
    if pytest_path is None:
        return ("skipped", "acceptance-fixture pytest dry-run skipped: pytest not found on PATH")

    try:
        # Inside the repo when there is one: a sandboxed collect sees only the
        # story's worktree, so a path under the system temp dir does not exist there.
        tmp_dir_kwargs: dict[str, Any] = {"dir": repo_root, "prefix": ".pipeline-fixtures-"} if repo_root else {}
        with tempfile.TemporaryDirectory(**tmp_dir_kwargs) as tmp_dir:
            tmp_path = Path(tmp_dir)
            _materialize_acceptance_fixtures(story, tmp_path)
            env = os.environ.copy()
            if repo_root:
                key = "PYTHONPATH"
                existing = env.get(key)
                repo_root_str = str(repo_root)
                env[key] = f"{repo_root_str}:{existing}" if existing else repo_root_str
            cmd = [
                pytest_path,
                "--collect-only",
                "-q",
                "-p",
                "no:cacheprovider",
                str(tmp_path),
            ]
            result = subprocess.run(
                tenant_exec.wrap(cmd, cwd=str(repo_root or tmp_path), kind="validate"),
                capture_output=True,
                text=True,
                timeout=120,
                cwd=repo_root or str(tmp_path),
                env=env,
                check=False,
            )
    except subprocess.TimeoutExpired:
        return ("skipped", "acceptance-fixture pytest dry-run skipped: pytest timed out")
    except Exception as exc:  # noqa: BLE001 - surfaced: returned as the "skipped" detail; never crash ingest
        return ("skipped", f"acceptance-fixture pytest dry-run skipped: {exc}")

    if result.returncode == 0:
        return ("clean", None)

    combined = (result.stdout or "") + (result.stderr or "")
    if ("ModuleNotFoundError" in combined or "ImportError" in combined) and "pipeline" in combined:
        return (
            "skipped",
            "acceptance-fixture pytest dry-run skipped: fixture imports repo code that does not exist until the story is implemented - cannot validate collection at ingest time",
        )

    summary = story.get("summary", "?")
    output = combined[-1500:]
    message = (
        f"acceptance fixture pytest dry-run failed for {summary!r} "
        f"(fixture path(s): {', '.join(py_paths)}) - pytest reported:\n{output}"
    )
    return ("finding", message)


def _jvm_acceptance_classes(acceptance_paths: list[str]) -> list[str] | None:
    """Map acceptance fixture paths to fully-qualified JVM test classes.

    ``src/test/java/com/x/FooTest.java`` -> ``com.x.FooTest``; the
    ``src/test/java/`` or ``src/test/kotlin/`` marker may appear anywhere in
    the path (multi-module builds). Returns None if ANY path does not map -
    the caller falls back to the full suite rather than silently dropping a
    fixture from grading.
    """
    classes: list[str] = []
    for path in acceptance_paths:
        norm = path.replace("\\", "/")
        rel = None
        for marker in ("src/test/java/", "src/test/kotlin/"):
            idx = norm.find(marker)
            if idx != -1:
                rel = norm[idx + len(marker):]
                break
        if rel is None:
            return None
        for ext in (".java", ".kt"):
            if rel.endswith(ext):
                rel = rel[: -len(ext)]
                break
        fqcn = rel.replace("/", ".")
        if not fqcn:
            return None
        classes.append(fqcn)
    if not classes:
        return None
    return classes


def _scope_test_cmd_to_acceptance(
    test_cmd: list[str], acceptance_paths: list[str], test_dir: Path
) -> list[str] | None:
    """Return ``test_cmd`` scoped to run ONLY the acceptance fixtures, or
    ``None`` when the runner can't be safely scoped to specific files (caller
    falls back to the full suite — the MBW safety net).

    This closes the FM-A family for non-pytest runners. A story carrying a
    harness-owned ``acceptance`` block must be graded on those oracle files
    alone, not on the implementer's own test file, whose assertions may be
    wrong (observed live: interval_merge_js wrote a correct src/merge.js —
    gt=True — but a buggy merge.test.js; unscoped ``npm test`` ran both and
    rejected correct work). Previously only pytest was scoped (``pytest
    <files>`` accepts path args); cargo/npm fell back to the full suite, so
    every non-pytest benchmark cell was graded on the implementer's own tests.

    Scoping is applied only where it is well-defined and safe; anything we
    can't scope correctly falls back to the full suite (no regression vs. the
    prior behavior for real-project stories using jest/mocha/etc.):

      - pytest: ``[pytest, *paths]`` (path args; unchanged).
      - Maven (mvn/mvnw): ``-Dtest=<classes>`` / ``-Dit.test=<classes>`` per
        acceptance fixture under ``src/test/java/`` or ``src/test/kotlin/``
        (``src/test/java/com/x/FooTest.java`` -> ``com.x.FooTest``), with
        failIfNoSpecifiedTests disabled so an empty match doesn't fail the
        build. Gradle (gradle/gradlew): ``--tests <class>`` per fixture.
        If ANY acceptance path does not map to a test class, return None -
        the caller falls back to the full suite rather than silently
        dropping a fixture from grading.
      - cargo:  ``cargo test --test <stem>`` per acceptance fixture under
        ``tests/``. cargo names integration tests by file stem
        (``tests/test_acceptance.rs`` -> ``--test test_acceptance``), so this
        runs ONLY the oracle, excluding the implementer's own
        ``tests/test_<name>.rs``. Only applied when every acceptance path is
        a ``tests/*.rs`` integration test.
      - npm/yarn whose package.json ``test`` script IS ``node --test``:
        ``node --test <paths>``. Node's test runner accepts explicit paths.
        Only applied when the script starts with ``node --test`` (jest/mocha
        can't be safely scoped without knowing their filter flags).
    """
    if not test_cmd or not acceptance_paths:
        return None
    if _is_pytest_cmd(test_cmd):
        return [*test_cmd, *acceptance_paths]
    # mvn/mvnw/gradle/gradlew: scope to the acceptance fixture classes.
    if os.path.basename(test_cmd[0]) in {
        "mvn", "mvnw", "gradle", "gradlew",
    }:
        classes = _jvm_acceptance_classes(acceptance_paths)
        if classes is None:
            return None
        if os.path.basename(test_cmd[0]) in {"mvn", "mvnw"}:
            joined = ",".join(classes)
            return [
                *test_cmd,
                "-Dtest=" + joined,
                "-Dit.test=" + joined,
                "-Dsurefire.failIfNoSpecifiedTests=false",
                "-Dfailsafe.failIfNoSpecifiedTests=false",
            ]
        args: list[str] = []
        for c in classes:
            args += ["--tests", c]
        return [*test_cmd, *args]
    # cargo test --test <stem> ...
    if test_cmd[:2] == ["cargo", "test"]:
        stems: list[str] = []
        for p in acceptance_paths:
            pp = Path(p)
            if pp.suffix == ".rs" and pp.parent.name == "tests":
                stems.append(pp.stem)
            else:
                return None
        cargo_args: list[str] = []
        for s in stems:
            cargo_args += ["--test", s]
        return ["cargo", "test", *cargo_args]
    # npm test / yarn test whose script is `node --test ...`
    if test_cmd[:2] in (["npm", "test"], ["yarn", "test"]):
        pkg = Path(test_dir) / "package.json"
        try:
            scripts = json.loads(pkg.read_text()).get("scripts", {})
            test_script = str(scripts.get("test") or "").strip()
        except (OSError, json.JSONDecodeError):
            return None
        if test_script.startswith("node --test"):
            return ["node", "--test", *acceptance_paths]
        # Arguments after `--` land on the script's last command, so any setup
        # step before `vitest run` still runs.
        if re.fullmatch(r"(?:[^;|]*&&\s*)?vitest run(?:\s[^;|&]*)?", test_script):
            separator = ["--"] if test_cmd[0] == "npm" else []
            return [*test_cmd, *separator, *acceptance_paths]
        return None
    return None


def _added_pytest_test_paths(
    worktree: Path, story_key: str, base_branch: str
) -> list[str]:
    """Return worktree-relative paths of python test files the story's
    branch added or modified under ``tests/``, diffed against base_branch.

    detect_test_command's ``--ignore=tests`` (see
    _apply_pytest_collection_overrides) excludes tests/ from the gated
    pytest run so the benchmark harness's own non-graded fixtures (red by
    design, or needing fixtures CI doesn't set up) don't run in every
    story's gate. But that same exclusion hides a story's own new
    ``tests/test_*.py`` file from the done-bar when the story's deliverable
    lives under tests/ - the model's tests for its own code become
    invisible to both itself and the gate, so a broken implementation can
    still land ``tests_passed`` (Mode 42, REAL-REPO-HARNESS-TASK-AND-DRIVER:
    the model's own test suite for its tests/benchmark/run_real_repo_task.py
    deliverable never ran against the gate, hiding a broken
    run_groundtruth_in_place delegation from the local done-bar).

    Passing these paths explicitly closes the gap without touching the
    exclusion for the rest of tests/: pytest's ``--ignore`` only filters
    paths it discovers on its own during collection, not ones given
    explicitly as positional arguments (verified empirically - ``pytest
    --ignore=tests tests/foo.py`` still collects and runs foo.py).

    Only meant to be called for stories WITHOUT an acceptance block - a
    story with one is intentionally graded on the harness-owned oracle only
    (FM-A, _scope_test_cmd_to_acceptance), and adding the model's own tests
    back in would undermine that.
    """
    branch = story_branch(story_key)
    try:
        r = subprocess.run(
            ["git", "diff", "--name-only", "--diff-filter=ACM",
             f"{base_branch}...{branch}"],
            check=False, cwd=str(worktree), capture_output=True, text=True,
        )
    except OSError:
        # Worktree path doesn't exist (or `git` isn't runnable) - fail open,
        # same contract as detect_lint_command/detect_build_command.
        return []
    if r.returncode != 0:
        return []
    paths = []
    for line in r.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        p = Path(line)
        if (p.parts and p.parts[0] == "tests" and p.suffix == ".py"
                and (p.name.startswith("test_") or p.name.endswith("_test.py"))):
            paths.append(line)
    return paths



def _pytest_ignored_paths(cmd: list[str]) -> list[str]:
    """Return the paths a pytest command excludes via ``--ignore``.

    Handles both spellings pytest accepts: ``--ignore=tests/benchmark`` and
    ``--ignore tests/benchmark``. A trailing bare ``--ignore`` with no value
    is skipped rather than raising.
    """
    out: list[str] = []
    i = 0
    while i < len(cmd):
        tok = cmd[i]
        if tok.startswith("--ignore="):
            value = tok.split("=", 1)[1]
            if value:
                out.append(value)
        elif tok == "--ignore" and i + 1 < len(cmd):
            out.append(cmd[i + 1])
            i += 1
        i += 1
    return out


def _is_hidden_by_pytest_ignores(rel_path: str, ignores: list[str]) -> bool:
    """True when `rel_path` sits under one of `ignores` (so pytest's own
    collection would never reach it).

    Compared segment-wise, not as a string prefix: ``tests/benchmarking/``
    is NOT hidden by ``--ignore=tests/benchmark``.
    """
    candidate = PurePosixPath(rel_path.strip("/"))
    for raw in ignores:
        ignored = PurePosixPath(raw.strip("/"))
        if not ignored.parts:
            continue
        if candidate == ignored or ignored in candidate.parents:
            return True
    return False


def missing_build_tool_answer(tool: str, *, ci_gate_on: bool) -> dict[str, str]:
    """Build re-verify answer when the build command's program is not installed here.

    This host cannot build the repository, so the build is left to remote CI:
    the answer is ``none`` with a reason, which the merge gate records as a
    skipped build. With the CI gate off nothing else would verify the build,
    so the answer is ``fail`` and the merge is refused.
    """
    if not ci_gate_on:
        return {
            "state": "fail",
            "error": (
                f"build tool {tool!r} is not installed on the pipeline host and the CI "
                "gate is off, so nothing would verify the build"
            ),
        }
    return {
        "state": "none",
        "error": (
            f"build tool {tool!r} is not installed on the pipeline host; "
            "the build is left to remote CI"
        ),
    }


def _run_lint_gate(worktree: Path, test_env: dict) -> dict | None:
    lint = detect_lint_command(worktree)
    if lint is None:
        return None
    lint_dir, cmd = lint
    try:
        result = subprocess.run(
            tenant_exec.wrap(cmd, cwd=str(lint_dir), kind="lint"),
            check=False, cwd=lint_dir, capture_output=True, text=True, env=test_env
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return {
        "cmd": cmd,
        "returncode": result.returncode,
        "stdout_tail": (result.stdout or "")[-2000:],
        "stderr_tail": (result.stderr or "")[-2000:],
        "ts": datetime.now(UTC).isoformat(),
    }


def _module_level_function_names(source: str) -> set[str]:
    """Top-level (module-scope) function names defined in `source`. Ignores
    nested defs, closures, and class methods - only a bare module-level
    `def` is a candidate for _find_dead_new_functions, since that's the
    shape of an independently-callable production symbol a call site is
    expected to reference by name."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set()
    return {
        node.name
        for node in ast.iter_child_nodes(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def _last_done_summary(agent_log: Path) -> str:
    """Return the summary text from the LAST "] DONE:" line in agent.log, or
    "" if the agent never reached done. Only the final DONE line reflects
    the current run - a resumed agent appends to the same log across ticks
    (mirrors _last_nonempty_line's resumed-log caution for STEP_CAP_MARKERS).
    local_agent.py's `done` tool prints its summary argument verbatim as
    "[step N] DONE: <summary>"; this is that real signal, not a fictitious
    exit protocol."""
    from . import worktree_files

    marker = "] DONE:"
    last = ""
    try:
        fh = worktree_files.open_read(Path(agent_log).parent, Path(agent_log).name)
    except (FileNotFoundError, worktree_files.WorktreeFileRefused):
        return ""
    with fh:
        for raw in fh:
            line = raw.decode("utf-8", errors="replace").strip()
            idx = line.find(marker)
            if idx != -1:
                last = line[idx + len(marker) :].strip()
    return last


# Rebind _run_lint_gate's globals to pipeline.server's namespace so that
# bare-name reads inside the body (e.g. `detect_lint_command`) resolve
# against pipeline.server at call time. This preserves the original
# behavior where the function lived in pipeline.server and saw
# monkeypatched module globals (LOAD_GLOBAL does not consult a
# module-level __getattr__, so a plain re-export would not).
#
# The rebind is done LAZILY (on first call, not at import time) because
# eagerly importing pipeline.server here forces a full import of it as a
# side effect of merely importing pipeline.build_detect -- and
# pipeline.ci imports pipeline.build_detect at ITS OWN module level
# before ci.py has defined names (e.g. _PATCHABLE_STORY_FIELDS) that
# pipeline.server itself imports back from pipeline.ci. Importing
# pipeline.ci directly (as tests/unit/test_acceptance_oracle_tamper_detect.py
# does) then crashes with "ImportError: cannot import name
# '_PATCHABLE_STORY_FIELDS' from partially initialized module
# 'pipeline.ci' (most likely due to a circular import)" -- reproduced live
# on a clean master checkout. Deferring the import/rebind until the
# function is actually invoked sidesteps the cycle entirely, since by
# runtime every module involved has finished importing.
_run_lint_gate_unbound = _run_lint_gate
_run_lint_gate_bound = None


def _run_lint_gate_lazy(*args, **kwargs):
    global _run_lint_gate_bound
    if _run_lint_gate_bound is None:
        from . import server as _server
        _run_lint_gate_bound = types.FunctionType(
            _run_lint_gate_unbound.__code__,
            _server.__dict__,
            _run_lint_gate_unbound.__name__,
            _run_lint_gate_unbound.__defaults__,
            _run_lint_gate_unbound.__closure__,
        )
    return _run_lint_gate_bound(*args, **kwargs)


# `_run_lint_gate` is now this lazy wrapper (not the eagerly rebound function
# it used to be); callers only ever call it, never inspect its identity.
_run_lint_gate = _run_lint_gate_lazy

__all__ = [
    "_acceptance_rel_paths",
    "_added_pytest_test_paths",
    "_build_command_for",
    "_is_pytest_cmd",
    "_last_done_summary",
    "_module_level_function_names",
    "_provision_worktree_venv",
    "_run_lint_gate",
    "_scope_test_cmd_to_acceptance",
    "_test_command_for",
    "_venv_python_for",
    "detect_build_command",
    "detect_lint_command",
    "detect_test_command",
]