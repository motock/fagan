"""GitHub adapter for the :class:`pipeline.forge.Forge` protocol.

Every ``gh``/``git`` invocation for the PR verbs goes through one runner seam,
:meth:`GitHubForge._run`, which calls ``subprocess.run``. Tests patch
``subprocess.run`` on the shared subprocess module, so they observe exactly
the argv this adapter issues.

The CI verbs are implemented here: ``checks_snapshot`` classifies one
snapshot of GitHub's two CI vocabularies into the canonical states, and
``has_ci_config`` / ``failure_log_excerpt`` / ``rerun_workflow`` own the
``gh`` argv. The poll loop and the state machine stay above the adapter in
``pipeline/ci.py``, which is host-neutral.

The CI verbs spawn ``gh`` directly rather than through :meth:`_run`: ``_run``
is the PR-verb seam, and the CI verbs need ``capture_output``/``text`` and
their own error handling, so they call ``subprocess.run`` themselves.

``prepare_merge`` is the one merge verb this adapter owns: it performs the
local rebase and the force-push that publish the rewritten branch, so
``merge_pr`` stays a pure "land it" verb.
"""

from __future__ import annotations

import json
import logging
import math
import os
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from . import forge_auth, forge_github_notes
from .check_findings import check_run_findings
from .ci_failing_tests import extract_failing_tests, format_failing_tests
from .forge import (
    CANCELLED,
    FAIL,
    NOT_STARTED,
    NOT_STARTED_REASON,
    PASS,
    PENDING,
    CISnapshot,
    CIStatusUnreadable,
    Forge,
    ForgeReadError,
    PrNote,
    TestReport,
)

if TYPE_CHECKING:
    from .ci import SettingsContext

# GitHub's legacy commit-status ``bucket`` vocabulary, grouped by the canonical
# state it maps to. ``skipping`` is a PASS: a skipped check is not a failure
# and must not block a merge. ``cancel`` is CANCELLED, not FAIL - the merge
# gate gives a cancellation exactly one automatic rerun.
_BUCKET_FAIL = frozenset({"fail", "error", "action_required"})
_BUCKET_CANCELLED = frozenset({"cancel", "cancelled"})
_BUCKET_PASS = frozenset({"pass", "skipping"})
_BUCKET_PENDING = frozenset({"pending"})

# The check-runs vocabulary. ``completed`` with no conclusion is deliberately
# absent from both sets: it is unreadable, never a vacuous PASS.
_CHECK_RUN_FAIL_CONCLUSIONS = frozenset(
    {"failure", "timed_out", "action_required"}
)
_CHECK_RUN_PASS_CONCLUSIONS = frozenset({"success", "neutral", "skipped"})

# The pseudo-check that carries "the forge has not indexed this sha yet".
_COMMIT_VISIBILITY_CHECK = "commit-visibility"


def _commit_not_visible_yet(stderr: str | None) -> bool:
    """True when ``gh api`` says the sha is unknown to GitHub (a fresh push).

    Matches the stable parts of the answer GitHub gives for a commit it has not
    indexed yet, ``No commit found for SHA ... (HTTP 422)``. Any other failure
    text stays unreadable.
    """
    text = stderr or ""
    return "No commit found for SHA" in text and "HTTP 422" in text


# ``gh pr view --json mergeable`` values that are a DEFINITIVE refusal: the
# branch cannot be merged as it stands. Everything not listed here (UNKNOWN,
# an unrecognised value) is "not computed yet", never "blocked".
_MERGEABLE_BLOCKED = frozenset({"CONFLICTING", "DIRTY"})

# ``gh pr view --json mergeStateStatus`` values that refuse the merge for a
# reason retrying cannot fix on its own: a conflict, a draft PR, branch
# protection. UNKNOWN/BEHIND/hashes are not refusals.
_MERGE_STATE_BLOCKED = frozenset({"DIRTY", "DRAFT", "BLOCKED"})

# What ``merge_readiness`` reads as landable. With the merge CI gate OFF, an
# uncomputed mergeability (``UNKNOWN``, or a null that reads as "") and failing
# checks (``UNSTABLE``) are landable too: the operator has said CI results do
# not gate a merge. Gate ON keeps the strict pair.
_MERGEABLE_LANDABLE = frozenset({"MERGEABLE"})
_MERGEABLE_LANDABLE_GATE_OFF = _MERGEABLE_LANDABLE | {"", "UNKNOWN"}
_MERGE_STATE_LANDABLE = frozenset({"CLEAN"})
_MERGE_STATE_LANDABLE_GATE_OFF = _MERGE_STATE_LANDABLE | {"UNSTABLE"}


class ForgeMergeRefused(subprocess.CalledProcessError):
    """A ``merge_pr`` refusal that reports gh's own stderr as its message.

    Subclasses :class:`subprocess.CalledProcessError` so every existing
    ``except``/``pytest.raises`` that names that type keeps working, but
    ``str()`` returns the formatted cause instead of Python's "returned
    non-zero exit status" line. ``cmd``/``returncode``/``stderr`` keep their
    original values.
    """

    def __str__(self) -> str:
        return self.output if isinstance(self.output, str) else super().__str__()


class GitHubForge(Forge):
    """The GitHub code host, driven by the ``gh`` CLI."""

    validates_pre_merge = True
    supports_comments = True

    # -- runner seam ------------------------------------------------------
    def _run(self, argv: list[str], cwd: str | Path | None = None, **kw: Any):
        """The single place this adapter spawns a process."""
        check = kw.pop("check", False)
        return subprocess.run(
            argv, check=check, cwd=cwd, **forge_auth.env_kw(kw.pop("env", None)), **kw
        )

    # -- PR verbs ---------------------------------------------------------
    def open_pr(self, worktree: str, branch: str, title: str, body: str) -> str:
        """Push ``branch`` and open a PR for it via the gh CLI.

        ``--force-with-lease``: this branch is rebased onto the default branch
        before every resumed dispatch, which rewrites its commit SHAs. If a
        prior round already pushed, a plain push is rejected as
        non-fast-forward on every retry - the branch is exclusively owned by
        this pipeline's own dispatched agent, so there is no external pusher
        to race and a force-with-lease push is safe.
        """
        self._run(
            ["git", "push", "--force-with-lease", "-u", "origin", branch],
            cwd=worktree, check=True, capture_output=True, text=True,
        )
        try:
            proc = self._run(
                ["gh", "pr", "create", "--title", title, "--body", body,
                 "--head", branch],
                cwd=worktree, check=True, capture_output=True, text=True,
            )
            return proc.stdout.strip()
        except subprocess.CalledProcessError as e:
            # A dispatched agent's own Bash access can include `gh pr create`,
            # so a PR may already exist by the time review_story gets here.
            # Recover its URL instead of failing the whole pipeline tick.
            if "already exists" not in (e.stderr or ""):
                raise
            proc = self._run(
                ["gh", "pr", "view", branch, "--json", "url", "-q", ".url"],
                cwd=worktree, check=True, capture_output=True, text=True,
            )
            self.update_pr_title(worktree, branch, title)
            return proc.stdout.strip()

    def update_pr_title(self, worktree: str, branch: str, title: str) -> None:
        """Refresh the PR title; a failure must never fail the tick."""
        try:
            self._run(
                ["gh", "pr", "edit", branch, "--title", title],
                cwd=worktree, check=True, capture_output=True, text=True,
            )
        except (subprocess.CalledProcessError, OSError):
            pass

    def comment_pr(self, worktree: str, body: str) -> None:
        """Post ``body`` as a comment on the current branch's PR."""
        self._run(
            ["gh", "pr", "comment", "--body", body],
            cwd=worktree, check=True, capture_output=True, text=True,
        )

    def merge_readiness(
        self, worktree: str, branch: str, *, ci_gate_on: bool = True
    ) -> Literal["ready", "pending", "blocked"]:
        """Has GitHub FINISHED deciding whether this PR can land?

        ``ready``: computed and landable (MERGEABLE + CLEAN).
        ``blocked``: a definitive refusal - a conflict, a draft PR, or branch
        protection.
        ``pending``: everything else, including ``UNKNOWN``. With
        ``ci_gate_on=False`` the operator has said CI results do not gate a
        merge, so an uncomputed mergeability (``UNKNOWN``) and failing checks
        (``UNSTABLE``) also read ``ready``; a conflict, a draft, or branch
        protection still block. Right after a
        push GitHub still *computes* mergeability and reports ``UNKNOWN``
        while ``gh pr merge`` refuses instead of waiting. That refusal is not
        a failed merge: on 2026-11-08 it burned four merge attempts on PR
        #1618 (c1bfcfbf) and three on PR #1621 (e0163dbc) - both CLEAN /
        MERGEABLE with all four required checks SUCCESS, both merged first try
        by hand. So the caller retries instead of spending an attempt.

        Fails CLOSED on the read: an unreadable answer (non-zero exit, empty
        or malformed output, missing keys, a raised OSError/timeout) is
        ``pending``, never ``ready``. This mirrors the CI gate's UNREADABLE
        state - an answer GitHub has not given is not a green light, and it is
        not a definitive refusal either.
        """
        try:
            proc = self._run(
                ["gh", "pr", "view", branch, "--json",
                 "mergeable,mergeStateStatus"],
                cwd=worktree, check=False, capture_output=True, text=True,
                timeout=30,
            )
            if proc is None or proc.returncode != 0:
                return "pending"
            payload = json.loads(proc.stdout or "")
        except Exception as exc:  # noqa: BLE001 - this read must never raise
            _LOGGER.warning(
                "merge readiness unreadable; reporting pending (%s)",
                type(exc).__name__,
            )
            return "pending"
        if not isinstance(payload, dict):
            return "pending"
        mergeable = str(payload.get("mergeable") or "").strip().upper()
        state = str(payload.get("mergeStateStatus") or "").strip().upper()
        # Precedence: a definitive refusal wins over everything (including a
        # contradictory pair), then "ready" needs BOTH fields to agree.
        if mergeable in _MERGEABLE_BLOCKED or state in _MERGE_STATE_BLOCKED:
            return "blocked"
        landable_mergeable = _MERGEABLE_LANDABLE
        landable_state = _MERGE_STATE_LANDABLE
        if not ci_gate_on:
            landable_mergeable = _MERGEABLE_LANDABLE_GATE_OFF
            landable_state = _MERGE_STATE_LANDABLE_GATE_OFF
        if mergeable in landable_mergeable and state in landable_state:
            return "ready"
        return "pending"

    def merge_pr(self, worktree: str, branch: str, subject: str) -> str:
        """Squash-merge the PR, passing ``subject`` as the commit subject.

        Without ``--subject``, ``gh pr merge --squash`` can fall back to the
        branch's own last commit message instead of the PR title - observed
        live 2026-09-17 (PR #821), where a step-cap checkpoint's own
        "WIP (step cap reached)" message became the permanent subject on the
        default branch.

        Deliberately does not pass ``--delete-branch``: that asks gh to switch
        the local checkout away from the branch being deleted, which fails
        here because the branch is checked out in its own worktree.

        A refusal is re-raised as :class:`ForgeMergeRefused` so the caller's
        ``merge_error`` names the CAUSE gh printed on stderr, not just the
        argv. Both 2026-11-08 incidents (PR #1618 / c1bfcfbf, PR #1621 /
        e0163dbc) recorded only ``Command '[...]' returned non-zero exit
        status 1.`` and each needed a manual investigation to diagnose, while
        the identical command merged both first try by hand.
        """
        merge_cmd = ["gh", "pr", "merge", branch, "--squash"]
        if subject:
            merge_cmd += ["--subject", subject]
        try:
            proc = self._run(
                merge_cmd, cwd=worktree, check=True, capture_output=True,
                text=True,
            )
        except subprocess.CalledProcessError as e:
            stderr = e.stderr
            if isinstance(stderr, bytes):
                stderr = stderr.decode("utf-8", "replace")
            stderr_tail = (stderr or "").strip()[-500:]
            message = (
                f"gh pr merge failed (exit {e.returncode}): "
                f"{stderr_tail or '<no stderr>'}\n"
                f"cmd: {' '.join(str(part) for part in (e.cmd or merge_cmd))}"
            )
            raise ForgeMergeRefused(
                e.returncode, e.cmd or merge_cmd, output=message, stderr=e.stderr
            ) from e
        return proc.stdout.strip()

    def pr_title(self, worktree: str, branch: str) -> str:
        """The PR's current title, or "" when it cannot be read.

        The title *formatter* (``pipeline.pr._pr_title``) stays in
        ``pipeline/pr.py``: it is a pure string helper, not a forge verb.
        """
        try:
            proc = self._run(
                ["gh", "pr", "view", branch, "--json", "title", "-q", ".title"],
                cwd=worktree, check=False, capture_output=True, text=True,
            )
        except OSError:
            return ""
        if proc is None or proc.returncode != 0:
            return ""
        return (proc.stdout or "").strip()

    def pr_state(self, handle: str) -> str:
        """One of MERGED | OPEN | CLOSED | UNKNOWN for the PR ``handle``."""
        try:
            proc = self._run(
                ["gh", "pr", "view", handle, "--json", "state", "--jq", ".state"],
                check=False, capture_output=True, text=True, timeout=30,
            )
        except (OSError, subprocess.TimeoutExpired):
            return "UNKNOWN"
        if proc is None or proc.returncode != 0:
            return "UNKNOWN"
        state = (proc.stdout or "").strip().upper()
        return state if state in {"MERGED", "OPEN", "CLOSED"} else "UNKNOWN"

    # -- CI verbs ---------------------------------------------------------
    # The real implementations live here. The S1-era names
    # (``checks_status``/``failure_excerpt``/``rerun_failed``/``has_ci_config``)
    # stay thin delegations to ``pipeline.ci``'s public shims, which in turn
    # delegate back to the ``*_impl`` methods below - so the seam is inverted
    # without a delegation cycle and the S1 contract tests keep passing.
    def checks_status(  # type: ignore[override]  # extra required kw-only ``settings``; callers go through pipeline.ci
        self, branch: str, sha: str, *, settings: SettingsContext
    ) -> dict[str, str]:
        """ONE CI status for ``branch``/``sha``; never polls (S1-era name)."""
        from .ci import _ci_status_once

        return _ci_status_once(branch, sha=sha, settings=settings)

    def failure_excerpt(self, branch: str) -> str | None:
        """A bounded failing-test excerpt, or None (S1-era name)."""
        from .ci import _fetch_ci_failure_excerpt

        return _fetch_ci_failure_excerpt(branch)

    def rerun_failed(self, sha: str) -> bool:
        """Rerun the failed jobs for ``sha``; False on failure (S1-era name)."""
        from .ci import _ci_rerun

        return _ci_rerun(sha)

    # -- read verbs (optional; see the Forge protocol) ---------------------
    # Not answered yet: the CI-evidence work fills in test_report. Until then
    # "not available".
    def test_report(self, branch: str, sha: str) -> TestReport | None:
        """No test report yet; the CI-evidence work implements this verb."""
        return None

    def pr_notes(self, handle: str, since: str | None) -> list[PrNote]:
        try:
            return forge_github_notes.fetch_pr_notes(handle, since)
        except ForgeReadError:
            return []

    # -- CI verbs: the implementations ------------------------------------
    @staticmethod
    def _declares_workflows(repo_root: str) -> bool:
        """True when ``repo_root`` has a ``.github/workflows/`` directory.

        ``is_dir()`` rather than "contains a workflow file": an empty
        ``.github/workflows/`` still means CI is configured, so an unreadable
        status must refuse the merge instead of reading as "no CI".
        """
        from pathlib import Path

        return (Path(repo_root) / ".github" / "workflows").is_dir()

    def has_ci_config(self, repo_root: str) -> bool:
        """True when ``repo_root`` declares GitHub Actions workflows.

        ``repo_root`` is the primary source, so a worktree or a scoped plan
        repo is answered from its own ``.github/workflows/`` rather than from
        the process-global ``server.REPO_ROOT``. When that root declares no
        workflows we defer to ``pipeline.ci``'s process-repo shim: worktrees
        are views of the same repo, so the repo as a whole is authoritative
        for a root that declares nothing. The union is fail-safe - "CI is
        configured" is the strict direction, yielding UNREADABLE/PENDING and
        never NONE, which would permit merging without checks.

        Asking about the process repo itself short-circuits: the shim would
        only re-enter this method with the same root.
        """
        if self._declares_workflows(repo_root):
            return True
        from .ci import _repo_has_ci_configured
        from .server import REPO_ROOT

        if str(repo_root) == str(REPO_ROOT):
            return False
        return _repo_has_ci_configured()

    def checks_snapshot(self, branch: str, sha: str) -> CISnapshot:
        """ONE CI snapshot for ``branch``/``sha``, with never-started jobs marked.

        A snapshot that would read FAIL gets one extra look at its failing
        checks (see :func:`_mark_not_started`); everything else is the
        classification of :meth:`_read_snapshot` unchanged.
        """
        snapshot = self._read_snapshot(branch, sha)
        if FAIL in snapshot.values():
            from .ci import _scoped_repo_cwd

            _mark_not_started(snapshot, sha or branch, _scoped_repo_cwd())
        return snapshot

    def _read_snapshot(self, branch: str, sha: str) -> CISnapshot:
        """ONE CI snapshot for ``branch``/``sha``; never polls.

        Classifies both GitHub vocabularies - the legacy commit-status
        ``bucket`` values and the check-runs ``status``/``conclusion`` pair -
        into the canonical states. Raises :class:`CIStatusUnreadable` when the
        status cannot be read or a value is outside the known vocabulary.

        With a non-empty ``sha`` and a positive ``PIPELINE_CI_ROLLUP_MAX_AGE_SECONDS``
        (default 90, ``0`` disables) a fresh entry of the per-repository rollup
        cache answers instead of the REST call. The cache only ever holds what
        GitHub reported for that exact sha and an aged entry is ignored, so a
        cache hit can never report a failing sha as passing; a miss simply
        runs the REST call unchanged.
        """
        from .ci import _scoped_repo_cwd

        cwd = _scoped_repo_cwd()
        if sha:
            from . import ci_rollup

            max_age = ci_rollup_max_age_seconds()
            if max_age > 0:
                cached = ci_rollup.cached_snapshot(
                    cwd, sha, ci_rollup_state_root(), max_age
                )
                if cached is not None:
                    return CISnapshot(cached, detail=_cached_detail(cached))
        try:
            if sha:
                proc = subprocess.run(
                    [
                        "gh",
                        "api",
                        f"repos/{{owner}}/{{repo}}/commits/{sha}/check-runs",
                        "--jq",
                        ".check_runs[] | {name, status, conclusion}",
                    ],
                    check=False, capture_output=True, cwd=cwd, text=True,
                    **forge_auth.env_kw(),
                )
            else:
                proc = subprocess.run(
                    ["gh", "pr", "checks", branch, "--json", "name,bucket"],
                    check=False, capture_output=True, cwd=cwd, text=True,
                    **forge_auth.env_kw(),
                )
        except OSError as e:
            raise CIStatusUnreadable(f"gh unavailable: {e}") from e

        if proc.returncode != 0:
            if sha and _commit_not_visible_yet(proc.stderr):
                # A commit pushed a moment ago is not indexed yet: that is
                # pending CI, never a pass, and the gate's CI budget bounds it.
                return CISnapshot({_COMMIT_VISIBILITY_CHECK: PENDING})
            raise CIStatusUnreadable((proc.stderr or "").strip()[:200])

        if sha:
            return self._classify_check_runs(proc.stdout)
        return self._classify_buckets(proc.stdout)

    @staticmethod
    def _classify_check_runs(stdout: str) -> CISnapshot:
        """Map ``gh api .../check-runs`` output to canonical states."""
        import json

        try:
            runs = [
                json.loads(line) for line in (stdout or "").splitlines() if line.strip()
            ]
        except ValueError as e:
            raise CIStatusUnreadable("unparseable gh api check-runs output") from e

        snapshot = CISnapshot()
        failing: list[str] = []
        cancelled: list[str] = []
        for index, run in enumerate(runs):
            # A check with no name still counts: key it positionally so two
            # unnamed checks cannot collapse into one and hide a state.
            name = run.get("name") or f"check-{index}"
            status = run.get("status")
            conclusion = run.get("conclusion")
            if conclusion in _CHECK_RUN_FAIL_CONCLUSIONS:
                state = FAIL
                failing.append(f"{name}: {conclusion}")
            elif conclusion == "cancelled":
                state = CANCELLED
                cancelled.append(f"{name}: {conclusion}")
            elif status != "completed":
                state = PENDING
            elif conclusion in _CHECK_RUN_PASS_CONCLUSIONS:
                state = PASS
            else:
                # ``completed`` with no (or an unknown) conclusion: the status
                # was read but cannot be classified. Never guess PASS.
                raise CIStatusUnreadable(
                    f"unrecognised check-run conclusion {conclusion!r} for {name!r}"
                )
            snapshot[name] = state

        if failing:
            snapshot.detail = "; ".join(failing)
        elif cancelled:
            snapshot.detail = "; ".join(cancelled)
        return snapshot

    @staticmethod
    def _classify_buckets(stdout: str) -> CISnapshot:
        """Map ``gh pr checks --json name,bucket`` output to canonical states."""
        import json

        try:
            entries = json.loads(stdout or "[]")
        except ValueError as e:
            raise CIStatusUnreadable("unparseable gh pr checks output") from e

        snapshot = CISnapshot()
        failing: list[str] = []
        cancelled: list[str] = []
        for index, entry in enumerate(entries):
            # A check with no name still counts: key it positionally so two
            # unnamed checks cannot collapse into one and hide a state.
            name = entry.get("name") or f"check-{index}"
            bucket = entry.get("bucket")
            if bucket in _BUCKET_FAIL:
                state = FAIL
                failing.append(f"{name}: {bucket}")
            elif bucket in _BUCKET_CANCELLED:
                state = CANCELLED
                cancelled.append(f"{name}: {bucket}")
            elif bucket in _BUCKET_PASS:
                state = PASS
            elif bucket in _BUCKET_PENDING:
                state = PENDING
            else:
                raise CIStatusUnreadable(
                    f"unrecognised check bucket {bucket!r} for {name!r}"
                )
            snapshot[name] = state

        if failing:
            snapshot.detail = "; ".join(failing)
        elif cancelled:
            snapshot.detail = "; ".join(cancelled)
        return snapshot

    def failure_log_excerpt(self, branch: str) -> str | None:
        """Capture a bounded failing-test excerpt from the failed CI job(s).

        Reads the log of each failing check run on the branch head (at most
        three, in id order), so the excerpt comes from the job that failed and
        not from whichever workflow run is newest. A check run with no job log
        (an app's check, such as CodeQL) contributes its annotations instead,
        as findings led by a ``Check findings`` block that is not cut. The
        log tail (~800 chars, led by a ``Failing tests:`` block when the log
        names failing node ids) follows the findings.

        When no failing check run is listed, or the listing fails, falls back
        to the most recent workflow run's log via ``gh run list`` and ``gh run
        view``. When a listed failing check gives neither a log nor findings,
        returns ``None``: the newest run's log belongs to another run. Returns
        ``None`` on any failure so callers can fall back to the
        classification-only ``error``. Never raises.
        """
        from .ci import _scoped_repo_cwd

        cwd = _scoped_repo_cwd()
        check_ids = self._failing_check_run_ids(branch, cwd)
        if not check_ids:
            return self._latest_run_log_excerpt(branch, cwd)
        logs, blocks = [], []
        for check_id in check_ids:
            log = _check_job_log(check_id, cwd)
            if log:
                logs.append(log)
                continue
            block = check_run_findings(check_id, lambda endpoint: _gh_json([endpoint], cwd))
            if block:
                blocks.append(block)
        if not logs and not blocks:
            return None
        findings = "\n\n".join(blocks)
        if not logs:
            return findings
        excerpt = _log_excerpt("\n".join(logs))
        return f"{findings}\n\n{excerpt}" if findings else excerpt

    @staticmethod
    def _failing_check_run_ids(branch: str, cwd: str) -> list[int] | None:
        """Up to three failing check run ids of ``branch``'s head, in id order.

        Returns ``None`` when the listing fails, and ``[]`` when none failed.
        Never raises.
        """
        from urllib.parse import quote

        ref = quote(branch, safe="")
        try:
            listing = subprocess.run(
                [
                    "gh", "api", f"repos/{{owner}}/{{repo}}/commits/{ref}/check-runs",
                    "--jq", _FAILING_CHECK_RUN_IDS_JQ,
                ],
                check=False, capture_output=True, text=True, timeout=20, cwd=cwd,
                **forge_auth.env_kw(),
            )
        except (subprocess.SubprocessError, OSError) as e:
            _LOGGER.debug(
                "failing check runs unavailable",
                extra={"error_type": type(e).__name__},
            )
            return None
        if listing.returncode != 0:
            return None
        return sorted(int(t) for t in listing.stdout.split() if t.isdigit())[:3]

    @staticmethod
    def _latest_run_log_excerpt(branch: str, cwd: str) -> str | None:
        """The log of the newest workflow run for ``branch``, or ``None``."""
        import json

        try:
            run_list = subprocess.run(
                [
                    "gh", "run", "list", "--branch", branch, "--limit", "1",
                    "--json", "databaseId", "--jq", ".[0].databaseId",
                ],
                check=False, capture_output=True, text=True, timeout=20, cwd=cwd,
                **forge_auth.env_kw(),
            )
            if run_list.returncode != 0:
                _LOGGER.debug("CI run lookup failed; no failing-test ids")
                return None
            try:
                data = json.loads(run_list.stdout or "[]")
            except ValueError:
                return None
            if isinstance(data, list):
                if not data:
                    return None
                run_id = data[0].get("databaseId")
            else:
                run_id = data
            if not run_id:
                return None
            run_id = str(run_id)
            for flag in ("--log-failed", "--log"):
                view = subprocess.run(
                    ["gh", "run", "view", run_id, flag],
                    check=False, capture_output=True, text=True, timeout=20, cwd=cwd,
                    **forge_auth.env_kw(),
                )
                if view.returncode == 0 and view.stdout.strip():
                    return _log_excerpt(view.stdout)
            _LOGGER.debug("CI failure log empty; no failing-test ids")
            return None
        except (subprocess.SubprocessError, OSError, ValueError) as e:
            _LOGGER.debug(
                "CI failure log unavailable; no failing-test ids",
                extra={"error_type": type(e).__name__},
            )
            return None

    def rerun_workflow(self, sha: str) -> bool:
        """Rerun the failed/cancelled jobs of the workflow run for ``sha``.

        Never raises; on any failure it returns ``False`` so callers can fall
        back to the ordinary retry logic.
        """
        from .ci import _scoped_repo_cwd

        cwd = _scoped_repo_cwd()
        try:
            proc = subprocess.run(
                [
                    "gh",
                    "api",
                    f"repos/{{owner}}/{{repo}}/actions/runs?head_sha={sha}",
                    "--jq",
                    ".workflow_runs[0].id",
                ],
                check=False, capture_output=True,
                text=True, cwd=cwd, **forge_auth.env_kw(),
            )
        except OSError:
            return False
        if proc.returncode != 0:
            return False
        run_id = proc.stdout.strip()
        if not run_id:
            return False
        try:
            rerun = subprocess.run(
                ["gh", "run", "rerun", run_id, "--failed"],
                check=False, capture_output=True,
                text=True, cwd=cwd, **forge_auth.env_kw(),
            )
        except OSError:
            return False
        return rerun.returncode == 0


    # -- merge preparation ------------------------------------------------
    def prepare_merge(self, worktree: str, branch: str) -> dict[str, Any]:
        """Rebase ``branch`` onto the default branch, then force-push it.

        This is the whole "make it landable" half of a merge - the local
        rebase plus the force-push that publishes the rewritten history - so
        :meth:`merge_pr` can stay a pure "land it" verb. Returns::

            {"ok": bool, "error": str, "pushed_sha": str, "auto_resolved": bool}

        ``error`` is the bare ``rebase: <git stderr>`` / ``push: <stderr>``
        text, never wrapped: the merge gate's conflict-rework route matches
        ``gate_error.startswith("rebase:")`` and ``"conflict" in gate_error``,
        so a prefix like ``prepare_merge failed: rebase: ...`` would silently
        disable that route.

        A conflicted rebase short-circuits before the push, so a rework
        round's follow-up call re-runs the rebase first instead of
        force-pushing stale history. No "already prepared" flag is kept for
        the same reason: state across calls would let call 2 skip the rebase.
        """
        from . import rebase as _rebase
        from .server import REPO_ROOT

        rb = _rebase._rebase_onto_master(worktree, branch)
        auto_resolved = bool(rb.get("auto_resolved"))
        if not rb["ok"]:
            return {
                "ok": False,
                "error": f"rebase: {rb['error']}",
                "pushed_sha": "",
                "auto_resolved": auto_resolved,
            }
        pushed_sha = ""
        if Path(worktree).is_dir():
            push = self._run(
                ["git", "push", "--force-with-lease", "origin", branch],
                cwd=REPO_ROOT, check=False, capture_output=True, text=True,
            )
            if push.returncode != 0:
                return {
                    "ok": False,
                    "error": f"push: {(push.stderr or push.stdout).strip()[:200]}",
                    "pushed_sha": "",
                    "auto_resolved": auto_resolved,
                }
            rev = self._run(
                ["git", "rev-parse", "HEAD"],
                cwd=worktree, check=False, capture_output=True, text=True,
            )
            pushed_sha = rev.stdout.strip()
        return {
            "ok": True,
            "error": "",
            "pushed_sha": pushed_sha,
            "auto_resolved": auto_resolved,
        }


# ---------------------------------------------------------------------------
# CI rollup cache settings: how old an entry may be and where it lives.
# ---------------------------------------------------------------------------

_LOGGER = logging.getLogger(__name__)


#: jq filter selecting the ids of check runs that failed or timed out.
_FAILING_CHECK_RUN_IDS_JQ = (
    '.check_runs[] | select(.conclusion == "failure" or .conclusion == "timed_out") | .id'
)


#: Most failing checks inspected for a never-started job per poll.
_NOT_STARTED_MAX_CHECKS = 20
#: Longest not-started reason kept (the redacted first annotation message).
_NOT_STARTED_REASON_MAX = 200


def _gh_json(args: list[str], cwd: str) -> Any:
    """The parsed JSON of one ``gh api`` call, or ``None`` on any failure."""
    try:
        proc = subprocess.run(
            ["gh", "api", *args],
            check=False, capture_output=True, text=True, timeout=20, cwd=cwd,
            **forge_auth.env_kw(),
        )
        if proc.returncode != 0:
            return None
        return json.loads(proc.stdout or "null")
    except (subprocess.SubprocessError, OSError, ValueError):
        return None


def _job_never_started(job: Any) -> bool:
    """True only when the job data positively shows no runner and no steps."""
    if not isinstance(job, dict):
        return False
    steps, runner = job.get("steps"), job.get("runner_name")
    return isinstance(steps, list) and not steps and isinstance(runner, str) and not runner


def _not_started_reason(run_id: int, cwd: str) -> str:
    """The redacted first annotation message of a check run, or the default."""
    from .story_evidence import redact

    annotations = _gh_json(
        [f"repos/{{owner}}/{{repo}}/check-runs/{run_id}/annotations"], cwd
    )
    if isinstance(annotations, list) and annotations and isinstance(annotations[0], dict):
        message = annotations[0].get("message")
        if isinstance(message, str) and message.strip():
            return redact(message.strip())[:_NOT_STARTED_REASON_MAX]
    return NOT_STARTED_REASON


def _mark_not_started(snapshot: CISnapshot, ref: str, cwd: str) -> None:
    """Re-label FAIL checks whose job never started as NOT_STARTED, in place.

    Inspects up to 20 failing checks (one job read each, ids from one listing
    of ``ref``'s check runs). Reading stops at the first check not positively
    never-started (read failed, id missing, or the job ran): that check stays
    FAIL, so the snapshot is FAIL and further reads would be wasted. Checks
    beyond 20 stay FAIL, so the snapshot only reads not-started when every
    failure was verified. Never raises.
    """
    from urllib.parse import quote

    listing = _gh_json(
        [f"repos/{{owner}}/{{repo}}/commits/{quote(ref, safe='')}/check-runs?per_page=100",
         "--jq", "[.check_runs[] | {id, name}]"],
        cwd,
    )
    if not isinstance(listing, list):
        return
    ids = {
        run.get("name"): run.get("id")
        for run in listing
        if isinstance(run, dict) and isinstance(run.get("id"), int)
    }
    failing = [name for name, state in snapshot.items() if state == FAIL]
    started: list[int] = []
    for name in failing[:_NOT_STARTED_MAX_CHECKS]:
        run_id = ids.get(name)
        if run_id is None:
            break
        if not _job_never_started(_gh_json([f"repos/{{owner}}/{{repo}}/actions/jobs/{run_id}"], cwd)):
            break
        snapshot[name] = NOT_STARTED
        started.append(run_id)
    if started and NOT_STARTED in snapshot.values() and FAIL not in snapshot.values():
        snapshot.not_started_reason = _not_started_reason(started[0], cwd)


def _cached_detail(states: dict[str, str]) -> str:
    """The ``detail`` a cache-answered snapshot would carry, as the REST path builds it.

    The cache stores only canonical states, so the names come from the states
    themselves: every FAIL check when any failed, else every CANCELLED check.
    """
    for wanted in (FAIL, CANCELLED):
        named = sorted(name for name, state in states.items() if state == wanted)
        if named:
            return "; ".join(f"{name}: {wanted}" for name in named)
    return ""


def _log_excerpt(log: str) -> str:
    """The bounded log tail, led by the failing node ids when the log names any.

    The ids come from the whole log, not the tail, so a long matrix run still
    names every failure. Only node ids and short summaries are added; the raw
    tail keeps its existing shape.
    """
    block = format_failing_tests(extract_failing_tests(log))
    tail = log[-800:]
    return f"{block}\n\n{tail}" if block else tail


def _check_job_log(check_id: int, cwd: str) -> str:
    """The job log of one failing check run, or ``""`` when it cannot be read.

    A check run with no GitHub Actions job answers 404 here. Never raises.
    """
    try:
        job = subprocess.run(
            ["gh", "api", f"repos/{{owner}}/{{repo}}/actions/jobs/{check_id}/logs"],
            check=False, capture_output=True, text=True, timeout=20, cwd=cwd,
            **forge_auth.env_kw(),
        )
    except (subprocess.SubprocessError, OSError) as e:
        _LOGGER.debug(
            "failing job log unavailable",
            extra={"error_type": type(e).__name__},
        )
        return ""
    if job.returncode == 0 and job.stdout.strip():
        return job.stdout
    return ""


#: Env var holding the cache max age in seconds. ``0`` disables the read.
CI_ROLLUP_MAX_AGE_ENV = "PIPELINE_CI_ROLLUP_MAX_AGE_SECONDS"
#: Max age of a cache entry when the operator sets nothing.
DEFAULT_CI_ROLLUP_MAX_AGE_SECONDS = 90.0


def ci_rollup_max_age_seconds() -> float:
    """The configured CI rollup cache max age, in seconds.

    Read at call time so an operator override needs no restart. A malformed,
    non-finite or negative value is an operator mistake, not a reason to stop
    reading CI: it logs a WARNING and falls back to
    :data:`DEFAULT_CI_ROLLUP_MAX_AGE_SECONDS`. ``0`` is legal and disables the
    cache read, so every call falls back to the REST path.
    """
    raw = os.environ.get(CI_ROLLUP_MAX_AGE_ENV)
    if raw is None:
        return DEFAULT_CI_ROLLUP_MAX_AGE_SECONDS
    try:
        value: float | None = float(raw)
    except (TypeError, ValueError):
        value = None
    if value is None or not math.isfinite(value) or value < 0:
        _LOGGER.warning(
            "invalid CI rollup cache max age setting; using the default",
            extra={
                "setting": CI_ROLLUP_MAX_AGE_ENV,
                "default_seconds": DEFAULT_CI_ROLLUP_MAX_AGE_SECONDS,
            },
        )
        return DEFAULT_CI_ROLLUP_MAX_AGE_SECONDS
    return value


def ci_rollup_state_root(manifest_root: Path | str | None = None) -> Path:
    """The pipeline-owned state root the rollup cache lives under.

    The detached grading channel's rule: an absolute ``PIPELINE_STATE_DIR``
    wins, a relative one resolves against the manifests base (never the
    process CWD, which differs between tick kinds), and with no override the
    manifests base itself. ``manifest_root`` defaults to the host cache root
    (``HostState.cache_root()``), read at call time so a scoped plan or a test
    that relocates the plans directory is honoured.
    """
    from .host_state import build_host_state

    base = Path(build_host_state().cache_root() if manifest_root is None else manifest_root)
    override = os.environ.get("PIPELINE_STATE_DIR")
    if not override:
        return base
    root = Path(override)
    return root if root.is_absolute() else base / root


__all__ = ["GitHubForge"]
