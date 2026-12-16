"""Hand-run live smoke for the GitLab forge adapter.

Point it at a local clone of a throwaway GitLab project whose ``.gitlab-ci.yml``
publishes a JUnit report. It creates a branch with one commit, then drives every
forge verb against the live project and prints one line per verb::

    python scripts/smoke_gitlab_forge.py --repo <clone> [--merge] [--rerun]

``GITLAB_TOKEN`` is read from the environment and never from the command line.
``GITLAB_HOST`` is optional; when set it must name the clone's origin host.
Without ``--merge`` the merge request is left open; with it the request is
prepared, merged and its remote branch deleted. Exit 0 only when every
attempted verb printed ``ok``; exit 2 when a precondition refuses the run.

Output carries outcome tokens and exception type names only. Neither the token,
nor an API body, nor a URL with credentials is ever printed.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pipeline.forge import (
    CANCELLED,
    FAIL,
    NOT_STARTED,
    PENDING,
    UNREADABLE,
    _hostname,
    is_gitlab_host,
)
from pipeline.forge_gitlab import GitLabForge

_CI_POLL_SECONDS = 15
_SMOKE_FILE = "fagan-smoke.txt"
_MERGED = "MERGED"
_READY_OR_PENDING = frozenset({"ready", "pending"})
_CI_FAILING = frozenset({FAIL, CANCELLED, UNREADABLE, NOT_STARTED})


@dataclass
class _LocalBranch:
    """The local smoke branch and the branch to return to afterwards."""

    repo: str
    branch: str
    original: str = ""
    created: bool = False


class _Report:
    """Prints one ``<verb>=ok|FAILED|skipped <reason>`` line per verb."""

    def __init__(self) -> None:
        self.failed = False

    def step(
        self,
        verb: str,
        call: Callable[[], Any],
        judge: Callable[[Any], str] | None = None,
    ) -> tuple[bool, Any]:
        """Run one verb; return ``(passed, result)``.

        A raised exception is reported by its type name. ``judge`` maps a
        returned value to a refusal reason, or ``""`` when the value is ok.
        """
        try:
            result = call()
            reason = judge(result) if judge else ""
        except Exception as exc:  # noqa: BLE001 - a verb or its judge failing is reported by type
            self._record(verb, False, type(exc).__name__)
            return False, None
        self._record(verb, not reason, reason)
        return not reason, result

    def skip(self, verb: str, reason: str) -> None:
        print(f"{verb}=skipped {reason}")

    def _record(self, verb: str, passed: bool, reason: str) -> None:
        if passed:
            print(f"{verb}=ok")
            return
        self.failed = True
        print(f"{verb}=FAILED {reason}")


def _git(repo: str, *args: str) -> str:
    """Run ``git`` in ``repo`` and return its stripped stdout; raises on failure."""
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True, capture_output=True, text=True,
    )
    return proc.stdout.strip()


def _refusal(repo: str) -> str:
    """Why this clone cannot be smoke-tested, or ``""`` when it can.

    Only the origin's host is read: the raw URL may carry credentials.
    """
    try:
        origin_host = _hostname(_git(repo, "remote", "get-url", "origin"))
    except (OSError, subprocess.CalledProcessError) as exc:
        return f"origin unreadable ({type(exc).__name__})"
    try:
        gitlab = origin_host is not None and is_gitlab_host(origin_host)
    except ValueError:
        return "PIPELINE_GITLAB_HOSTS is malformed"
    if not gitlab:
        return "origin host is not a GitLab host"
    declared = os.environ.get("GITLAB_HOST", "").strip()
    if declared and _hostname(declared) != origin_host:
        return "GITLAB_HOST does not match the origin host"
    if _git(repo, "status", "--porcelain"):
        return "working tree is dirty"
    return ""


def _start_branch(local: _LocalBranch, stamp: str) -> str:
    """Create the smoke branch with one commit; return the commit's sha."""
    local.original = _git(local.repo, "rev-parse", "--abbrev-ref", "HEAD")
    if local.original == "HEAD":
        local.original = _git(local.repo, "rev-parse", "HEAD")
    _git(local.repo, "checkout", "-b", local.branch)
    local.created = True
    Path(local.repo, _SMOKE_FILE).write_text(f"fagan-smoke {stamp}\n", encoding="utf-8")
    _git(local.repo, "add", _SMOKE_FILE)
    _git(
        local.repo,
        "-c", "user.name=fagan-smoke",
        "-c", "user.email=fagan-smoke@localhost",
        "commit", "-q", "-m", f"chore(smoke): add {_SMOKE_FILE}",
    )
    return _git(local.repo, "rev-parse", "HEAD")


def _restore_local(run: _Report, local: _LocalBranch) -> None:
    """Return to the original branch and delete the smoke branch."""
    if not local.created:
        return

    def restore() -> None:
        _git(local.repo, "checkout", local.original)
        _git(local.repo, "branch", "-D", local.branch)

    run.step("local_branch", restore)


def _ci_verdict(snapshot: dict[str, str]) -> str:
    """``""`` when CI is green, else the refusal reason."""
    if not snapshot:
        return "no-ci-config"
    states = set(snapshot.values())
    if PENDING in states:
        return "timeout"
    if states & _CI_FAILING:
        return "ci-failed"
    return ""


def _await_ci(forge: GitLabForge, branch: str, sha: str, timeout: float) -> dict[str, str]:
    """Poll the CI snapshot until it settles or ``timeout`` seconds pass."""
    deadline = time.monotonic() + timeout
    while True:
        snapshot = forge.checks_snapshot(branch, sha)
        if PENDING not in set(snapshot.values()):
            return snapshot
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return snapshot
        time.sleep(min(_CI_POLL_SECONDS, remaining))


def _plain_url(handle: str) -> bool:
    """True for an https URL with no userinfo, safe to print."""
    parts = urlsplit(handle)
    return parts.scheme == "https" and parts.username is None and parts.password is None


@contextlib.contextmanager
def _bound_repo(repo: str) -> Iterator[None]:
    """Point the adapter's repo root at ``repo`` for the duration of the run.

    The adapter reads ``pipeline.server.REPO_ROOT`` for the CI verbs and the
    merge push, never the process cwd, so the smoke binds it explicitly.
    """
    from pipeline import server

    previous = server.REPO_ROOT
    server.REPO_ROOT = Path(repo)
    try:
        yield
    finally:
        server.REPO_ROOT = previous


def _run_verbs(
    run: _Report,
    forge: GitLabForge,
    local: _LocalBranch,
    *,
    stamp: str,
    sha: str,
    merge: bool,
    ci_timeout: float,
    rerun: bool,
) -> None:
    branch, repo = local.branch, local.repo
    title = f"fagan-smoke {stamp}"
    comment = f"fagan-smoke {stamp}: comment verb check"
    _, handle = run.step(
        "open_pr",
        lambda: forge.open_pr(repo, branch, title, "Automated smoke test. Safe to close."),
        lambda url: "" if url else "no-url",
    )
    run.step("comment_pr", lambda: forge.comment_pr(repo, comment))
    run.step(
        "pr_title",
        lambda: forge.pr_title(repo, branch),
        lambda got: "" if got == title else "title-mismatch",
    )
    run.step(
        "merge_readiness",
        lambda: forge.merge_readiness(repo, branch),
        lambda answer: "" if answer in _READY_OR_PENDING else "blocked",
    )
    _, snapshot = run.step(
        "checks_snapshot",
        lambda: _await_ci(forge, branch, sha, ci_timeout),
        lambda snap: _ci_verdict(snap),
    )
    ci_red = bool(snapshot) and _ci_verdict(snapshot) == "ci-failed"
    ci_green = bool(snapshot) and _ci_verdict(snapshot) == ""
    if ci_red:
        run.step(
            "failure_excerpt",
            lambda: forge.failure_excerpt(branch),
            lambda text: "" if text else "no-excerpt",
        )
        if rerun:
            run.step(
                "rerun_failed",
                lambda: forge.rerun_failed(sha),
                lambda ok: "" if ok is True else "refused",
            )
    run.step(
        "test_report",
        lambda: forge.test_report(branch, sha),
        lambda report: "" if report is not None else "no-report",
    )
    if handle:
        run.step(
            "pr_notes",
            lambda: forge.pr_notes(handle, None),
            lambda notes: "" if any(comment in n.body for n in notes) else "no-comment",
        )
    else:
        run.skip("pr_notes", "no-mr")
    if not merge:
        if handle and _plain_url(handle):
            print(f"merge request left open: {handle}")
        return
    if not (handle and ci_green):
        run.skip("prepare_merge", "ci-not-green" if handle else "no-mr")
        run.skip("merge_pr", "ci-not-green" if handle else "no-mr")
        run.skip("pr_state", "ci-not-green" if handle else "no-mr")
        return
    _merge_and_clean(run, forge, local, handle=handle, title=title)


def _merge_and_clean(
    run: _Report, forge: GitLabForge, local: _LocalBranch, *, handle: str, title: str
) -> None:
    branch, repo = local.branch, local.repo
    _, prepared = run.step(
        "prepare_merge",
        lambda: forge.prepare_merge(repo, branch),
        lambda result: "" if result.get("ok") else _refusal_kind(result.get("error")),
    )
    if not prepared:
        run.skip("merge_pr", "prepare-failed")
        run.skip("pr_state", "prepare-failed")
        return
    run.step("merge_pr", lambda: forge.merge_pr(repo, branch, title))
    merged, _ = run.step(
        "pr_state",
        lambda: forge.pr_state(handle),
        lambda state: "" if state == _MERGED else str(state),
    )
    if merged:
        run.step("remote_branch", lambda: _git(repo, "push", "origin", "--delete", branch))


def _refusal_kind(error: object) -> str:
    """The ``rebase`` or ``push`` prefix of a prepare-merge error, never its text."""
    if isinstance(error, str) and error:
        return error.split(":", 1)[0]
    return "refused"


def _run_smoke(repo: str, *, merge: bool, rerun: bool, ci_timeout: float) -> int:
    run = _Report()
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    local = _LocalBranch(repo=repo, branch=f"fagan-smoke-{stamp}")
    try:
        with _bound_repo(repo):
            passed, sha = run.step("branch", lambda: _start_branch(local, stamp))
            if passed:
                _run_verbs(
                    run,
                    GitLabForge(),
                    local,
                    stamp=stamp,
                    sha=sha,
                    merge=merge,
                    ci_timeout=ci_timeout,
                    rerun=rerun,
                )
    finally:
        _restore_local(run, local)
    return 1 if run.failed else 0


def _non_negative(text: str) -> int:
    value = int(text)
    if value < 0:
        raise argparse.ArgumentTypeError("must be zero or more seconds")
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Drive every GitLab forge verb against a throwaway project."
    )
    parser.add_argument("--repo", required=True, help="local clone of the throwaway project")
    parser.add_argument("--merge", action="store_true", help="merge the MR and delete its branch")
    parser.add_argument("--rerun", action="store_true", help="retry failed CI jobs")
    parser.add_argument(
        "--ci-timeout", type=_non_negative, default=600,
        help="seconds to wait for CI (default 600)",
    )
    args = parser.parse_args(argv)

    if not os.environ.get("GITLAB_TOKEN"):
        print("refused: GITLAB_TOKEN is not set", file=sys.stderr)
        return 2
    try:
        refusal = _refusal(args.repo)
    except (OSError, subprocess.CalledProcessError) as exc:
        refusal = f"repository unreadable ({type(exc).__name__})"
    if refusal:
        print(f"refused: {refusal}", file=sys.stderr)
        return 2
    return _run_smoke(
        args.repo, merge=args.merge, rerun=args.rerun, ci_timeout=args.ci_timeout
    )


if __name__ == "__main__":
    sys.exit(main())
