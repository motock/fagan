import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

# Clear PIPELINE_*/LOCAL_AGENT_*/OTEL_EXPORTER_OTLP_* env vars at conftest import
# time, before any test module is collected. Several pipeline modules read these via
# os.environ.get(...) ONCE at their own import time (e.g. pipeline.ci's
# PIPELINE_MERGE_CI_GATE, pipeline.config's SESSION_PAUSE_THRESHOLD). When the
# suite runs inside a dispatched agent's own bash tool, the scheduler plist
# sets these (e.g. PIPELINE_MERGE_CI_GATE=0, PIPELINE_PAUSE_THRESHOLD=101),
# which leaks into the pytest subprocess. If a test module outside tests/unit
# (e.g. tests/benchmark) imports such a pipeline module while the var is set,
# the module-level constant binds to the leaked value and pollutes the shared
# module for the rest of the session, making unrelated tests fail on a correct
# codebase. The OTEL_EXPORTER_OTLP_ prefix is scrubbed for the same reason: a
# developer's or CI shell's standard OpenTelemetry endpoint must not switch
# telemetry on under the suite. Clearing here, at the suite root, covers every
# test directory.
_ISOLATED_ENV_PREFIXES = ("PIPELINE_", "LOCAL_AGENT_", "OTEL_EXPORTER_OTLP_")
#: CI-only gates that are not runtime configuration, so the scrub below keeps
#: them: no pipeline module reads them, and the broker suites must see the
#: value CI exported -- a broker suite that silently skipped cannot catch a
#: broken publish path.
_KEPT_ENV = ("PIPELINE_REQUIRE_NATS_TESTS",)

for _key in list(os.environ):
    if _key.startswith(_ISOLATED_ENV_PREFIXES) and _key not in _KEPT_ENV:
        del os.environ[_key]

# CI sets AGENTS_DIR to the repo's checked-in personas (.github/workflows/ci.yml);
# default it to the same value here so a bare `pytest -q` resolves them too.
# setdefault, so an explicit AGENTS_DIR (e.g. a user's ~/.claude/agents) still wins.
os.environ.setdefault("AGENTS_DIR", str(Path(__file__).resolve().parents[1] / "agents"))

# REPO_ROOT is scrubbed by exact name (it carries no PIPELINE_ prefix). The
# scheduler plist exports REPO_ROOT=/nonexistent-repo-root-set-per-plan-only
# (the "set per plan only" sentinel) into every dispatched agent's bash tool,
# and pipeline/server.py binds REPO_ROOT from the env ONCE at import time.
# Plans whose manifest records no repo_root then resolve to that sentinel via
# _repo_root_for, so any test that dispatches without stubbing repo_root fails
# with "refusing to set up a worktree for a missing repository". The suite must
# be hermetic against an ambient REPO_ROOT: tests that need one set it
# themselves (monkeypatch.setenv) or record it in the plan manifest.
if "REPO_ROOT" in os.environ:
    del os.environ["REPO_ROOT"]

# CFG env bootstrap: pipeline/__init__.py reads <repo_root>/.pipeline.env at import time; this opt-out makes that loader inert for the whole pytest run so a developer's repo-root file (e.g. PLAN_DIR written by CFG-D2's standalone-setup.sh) never leaks into the suite. Set AFTER the scrub loop above (it deletes every PIPELINE_* key) and before any pipeline import can occur.
os.environ["PIPELINE_SKIP_ENV_FILE"] = "1"

# Notification config isolation: the config path defaults to
# PLAN_DIR/notifications.json, and the instance-queue spooler is gated only by
# that file's presence. With a developer's real config in ~/.claude/plans, fixture
# events were spooled into the live per-instance queues and delivered to real
# e-mail/Slack. Point the whole session at a path that never exists; tests that
# need a config pass an explicit path or set the variable themselves.
_NOTIFY_CONFIG_DIR = tempfile.TemporaryDirectory(prefix="pytest-notify-config-")
_NO_NOTIFY_CONFIG = str(Path(_NOTIFY_CONFIG_DIR.name) / "no-such-notifications.json")
os.environ["PIPELINE_NOTIFY_CONFIG_PATH"] = _NO_NOTIFY_CONFIG


@pytest.fixture(autouse=True)
def _isolate_environ():
    snapshot = dict(os.environ)
    for key in list(os.environ):
        if key.startswith(_ISOLATED_ENV_PREFIXES):
            del os.environ[key]
    # The scrub above would drop the session-wide notification isolation.
    os.environ["PIPELINE_NOTIFY_CONFIG_PATH"] = _NO_NOTIFY_CONFIG
    yield
    os.environ.clear()
    os.environ.update(snapshot)


_REPO_ROOT = Path(__file__).resolve().parents[1]


def _untracked_root_entries():
    """Untracked top-level entries in the repo root, per git.

    Returns the ``?? `` porcelain lines whose path has no ``/`` except an
    optional trailing one (a top-level file or directory). Nested untracked
    paths and tracked/modified files are ignored. An empty set when git cannot
    be run at all (e.g. a nested pytest with PATH scrubbed).
    """
    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain", "--untracked-files=normal"],
            cwd=str(_REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return set()
    entries = set()
    for line in proc.stdout.splitlines():
        if not line.startswith("?? "):
            continue
        path = line[3:].strip()
        if "/" in path.rstrip("/"):
            continue
        entries.add(path)
    return entries


_root_entries_at_start = None


def pytest_sessionstart(session):
    """Record the repo root's untracked entries before the run (controller only)."""
    global _root_entries_at_start
    if hasattr(session.config, "workerinput"):
        return
    _root_entries_at_start = _untracked_root_entries()


def pytest_sessionfinish(session, exitstatus):
    """Fail the run if it created NEW untracked entries in the repo root."""
    if hasattr(session.config, "workerinput"):
        return
    if _root_entries_at_start is None:
        return
    new_entries = _untracked_root_entries() - _root_entries_at_start
    if new_entries:
        print(
            "ERROR: the test run created untracked files in the repo root: "
            f"{sorted(new_entries)}"
        )
        session.exitstatus = 1


@pytest.fixture(autouse=True)
def _reset_notification_breakers():
    from pipeline import notification_channels

    notification_channels.reset_breakers()
    yield
    notification_channels.reset_breakers()


@pytest.fixture(autouse=True)
def _forget_precedent_reads():
    """Clear the overlord precedent cache around every test.

    The precedent read is cached per process for a minute and keyed on the
    store object. The file store is one object shared by a whole xdist worker,
    so a read taken while one test's plan directory was live would otherwise
    be served to the next test. Only touches the module when it is loaded.
    """

    def _clear():
        precedent = sys.modules.get("pipeline.overlord_precedent")
        if precedent is not None:
            precedent.clear_cache()

    _clear()
    yield
    _clear()


@pytest.fixture
def seed_merge_gate(tmp_path, monkeypatch):
    """Seed deployment-level settings in an isolated settings Store.

    Returns ``seed(**values)``, e.g. ``seed(merge_ci_gate=False)``. Repeated
    calls merge into the one deployment record. The record goes to the plan
    directory the test already isolates under ``tmp_path``; only when none is
    set does it redirect the Store to its own directory, so no test writes to
    a real plan directory and the records land where the test's own manifests
    are read.
    """
    from pipeline import persistence, server

    def seed(**values):
        plans = Path(server.PLAN_DIR)
        if not plans.resolve().is_relative_to(tmp_path.resolve()):
            plans = tmp_path / "gate-plans"
            plans.mkdir(exist_ok=True)
            monkeypatch.setattr(server, "PLAN_DIR", plans)
            monkeypatch.setattr(persistence, "PLAN_DIR", plans)
        records = server._store.records()
        current = records.get_settings("default", "deployment", "", "")
        old_values = current["values"] if current else {}
        old_loosen = current["allow_loosen"] if current else []
        # A ceiling key set OFF is looser than its safe default, so the
        # deployment layer must list it in allow_loosen for the value to stand.
        records.put_settings(
            "default",
            "deployment",
            "",
            "",
            {**old_values, **values},
            sorted({*old_loosen, *values}),
            "ops",
            current["version"] if current else None,
        )

    return seed


@pytest.fixture(autouse=True)
def _reset_plugin_load_log_memory(monkeypatch):
    """Each test sees a first plugin load: the loader reports a pair at INFO once per process."""
    from app import plugin_loader

    monkeypatch.setattr(plugin_loader, "_LOGGED_LOADS", set())
