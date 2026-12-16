"""Poll-side forge reads for the enterprise trigger runner.

The trigger runner polls a (team, repository) slot from the scheduler tick,
outside any plan. The existing read verbs take their repository from the
scoped plan checkout, so a poller cannot use them. Every function here:

* names the repository explicitly through ``repo_url``, validated with
  :func:`pipeline.repo_clone.parse_repo_url`, and never reads a plan's cwd;
* runs under the bound namespace's token (``forge_auth.env_kw``); the caller
  binds the namespace, this module never does;
* returns bounded, sanitised data, and raises only :class:`ForgeReadError`,
  whose ``str`` is a kind token, so no host output reaches a log, an audit
  record or a notification (``branch_checks`` raises
  :class:`CIStatusUnreadable` with a fixed message instead).

This module is read-only and holds no state.
"""

from __future__ import annotations

import json
import re
import subprocess
from logging import getLogger

from . import forge_auth, forge_github_notes, forge_github_refs
from .forge import CISnapshot, ForgeReadError, PrNote, RateBudget
from .repo_clone import RepoUrlError, parse_repo_url

logger = getLogger(__name__)

_FORGES = ("github", "gitlab")
_TIMEOUT_S = 30

_HTTP_STATUS_RE = re.compile(r"HTTP (\d{3})")
_RETRY_AFTER_RE = re.compile(r"retry-after:\s*(\d+(?:\.\d+)?)", re.IGNORECASE)


def rate_budget(forge: str, repo_url: str) -> RateBudget | None:
    """Return the repository's tighter API budget, or ``None`` when unknown.

    GitHub's ``rate_limit`` endpoint does not count against the limit, so
    polling it is free. An unknown budget is ``None``, which never blocks the
    caller. GitLab's budget is the last one a merge-request read recorded, so
    it is ``None`` until such a read has run in this process.
    """
    _check_forge(forge)
    host = _host(repo_url)
    if forge == "gitlab":
        return _gitlab_poll().rate_budget(repo_url)
    return _github_budget(host)


def classify_gh_failure(returncode: int, stderr: str) -> ForgeReadError:
    """Map a failed ``gh`` call to the :class:`ForgeReadError` it means.

    This is the one place ``gh`` stderr is read. The text is matched and then
    dropped: the exception carries only its kind token and, for a rate limit,
    the ``Retry-After`` seconds. ``returncode`` is not needed to classify, so
    the mapping is by the HTTP status the stderr names.
    """
    match = _HTTP_STATUS_RE.search(stderr)
    status = int(match.group(1)) if match else None
    if status == 401:
        return ForgeReadError("auth")
    if status == 403 and "rate limit" in stderr.lower():
        return ForgeReadError("rate_limited", retry_after=_retry_after(stderr))
    if status == 429:
        return ForgeReadError("rate_limited", retry_after=_retry_after(stderr))
    if status == 403:
        return ForgeReadError("auth")
    if status == 404:
        return ForgeReadError("not_found")
    return ForgeReadError("unavailable")


def repo_notes(forge: str, repo_url: str, since: str | None) -> list[PrNote]:
    """The agent PR notes of ``repo_url`` since ``since``; GitHub only.

    GitLab has no repository-wide notes endpoint, so its caller reads each
    merge request with :func:`pr_notes` instead.
    """
    _github_only(forge)
    return forge_github_notes.fetch_repo_notes(repo_url, since)


def pr_notes(forge: str, handle: str, since: str | None) -> list[PrNote]:
    """The notes of the one PR or merge request ``handle`` since ``since``.

    GitLab reads one merge request at a time, so the caller round-robins them.
    """
    _check_forge(forge)
    if forge == "gitlab":
        return _gitlab_poll().mr_notes(handle, since)
    _github_only(forge)
    return forge_github_notes.fetch_pr_notes(handle, since)


def post_reply(forge: str, handle: str, body: str) -> None:
    """Post the fixed Fagan reply ``body`` on the PR or merge request ``handle``."""
    _check_forge(forge)
    if forge == "gitlab":
        _gitlab_poll().post_reply(handle, body)
        return
    _github_only(forge)
    forge_github_notes.post_reply(handle, body)


def branch_head(
    forge: str, repo_url: str, branch: str, etag: str | None
) -> tuple[str | None, str | None]:
    """``(sha, etag)`` of ``branch``'s head, or ``(None, etag)`` when unchanged.

    GitLab always reads the head and returns ``etag`` as ``None``.
    """
    _check_forge(forge)
    if forge == "gitlab":
        return _gitlab_poll().branch_head(repo_url, branch, etag)
    _github_only(forge)
    return forge_github_refs.branch_head(repo_url, branch, etag)


def commit_prs(forge: str, repo_url: str, sha: str) -> list[str]:
    """The URLs of up to ten PRs or merge requests that contain commit ``sha``."""
    _check_forge(forge)
    if forge == "gitlab":
        return _gitlab_poll().commit_prs(repo_url, sha)
    _github_only(forge)
    return forge_github_refs.commit_prs(repo_url, sha)


def branch_checks(forge: str, repo_url: str, sha: str) -> CISnapshot:
    """The classified CI checks of commit ``sha``."""
    _check_forge(forge)
    if forge == "gitlab":
        return _gitlab_poll().branch_checks(repo_url, sha)
    _github_only(forge)
    return forge_github_refs.branch_checks(repo_url, sha)


def compare_commits(
    forge: str, repo_url: str, base_sha: str, head_sha: str
) -> list[str]:
    """The commit shas from ``base_sha`` to ``head_sha``, oldest first."""
    _check_forge(forge)
    if forge == "gitlab":
        return _gitlab_poll().compare_commits(repo_url, base_sha, head_sha)
    _github_only(forge)
    return forge_github_refs.compare_commits(repo_url, base_sha, head_sha)


def default_branch(forge: str, repo_url: str) -> str:
    """The repository's default branch name."""
    _check_forge(forge)
    if forge == "gitlab":
        return _gitlab_poll().default_branch(repo_url)
    _github_only(forge)
    return forge_github_refs.default_branch(repo_url)


def merge_commit(forge: str, handle: str) -> str | None:
    """The merge commit sha of the merged pull request or merge request ``handle``.

    Every failure, on either forge, is ``None``.
    """
    _check_forge(forge)
    if forge == "gitlab":
        return _gitlab_poll().merge_commit(handle)
    return forge_github_refs.merge_commit(handle)


def _gitlab_poll():
    """The GitLab poll module, imported on first use.

    Imported lazily because it loads :mod:`pipeline.forge_gitlab`, which imports
    :mod:`pipeline.forge_github`; that module imports this one while it is
    still loading, so a module-level import here is a circular import.
    """
    from . import forge_gitlab_poll

    return forge_gitlab_poll


def _github_only(forge: str) -> None:
    """Refuse any forge but GitHub, for the verbs that have no GitLab read.

    Every verb with a GitLab read routes before this check; repository-wide
    notes (``repo_notes``) stay GitHub-only.
    """
    _check_forge(forge)
    if forge != "github":
        raise ForgeReadError("unsupported")


def _check_forge(forge: str) -> None:
    if forge not in _FORGES:
        raise ForgeReadError("unsupported")


def _host(repo_url: str) -> str:
    try:
        host, _owner, _repo = parse_repo_url(repo_url)
    except RepoUrlError as exc:
        raise ForgeReadError("malformed") from exc
    return host


def _retry_after(stderr: str) -> float | None:
    match = _RETRY_AFTER_RE.search(stderr)
    return float(match.group(1)) if match else None


def _github_budget(host: str) -> RateBudget | None:
    try:
        proc = subprocess.run(
            ["gh", "api", "--hostname", host, "rate_limit"],
            check=False,
            capture_output=True,
            text=True,
            timeout=_TIMEOUT_S,
            **forge_auth.env_kw(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("forge rate budget unknown: %s", type(exc).__name__)
        return None
    if proc.returncode != 0:
        logger.debug("forge rate budget unknown: gh exit %d", proc.returncode)
        return None
    return _budget_from_payload(proc.stdout)


def _budget_from_payload(stdout: str) -> RateBudget | None:
    try:
        resources = json.loads(stdout)["resources"]
        budgets = [_budget(resources[name]) for name in ("core", "graphql")]
    except (ValueError, KeyError, TypeError, AttributeError):
        logger.debug("forge rate budget unknown: unreadable payload")
        return None
    return min(budgets, key=lambda budget: budget.fraction)


def _budget(entry: dict) -> RateBudget:
    reset = entry.get("reset")
    return RateBudget(
        remaining=int(entry["remaining"]),
        limit=int(entry["limit"]),
        reset_at=None if reset is None else float(reset),
    )


__all__ = [
    "branch_checks",
    "branch_head",
    "classify_gh_failure",
    "commit_prs",
    "compare_commits",
    "default_branch",
    "post_reply",
    "pr_notes",
    "rate_budget",
    "repo_notes",
]
