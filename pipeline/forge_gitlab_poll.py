"""GitLab poll-side reads: merge-request notes, the rate budget and the reply.

GitLab has no repository-wide notes endpoint, so the enterprise reads one merge
request at a time (:func:`mr_notes`) and the caller does the round robin. Every
call runs through :meth:`pipeline.forge_gitlab.GitLabForge._run`, the adapter's
one runner seam, so the team's ``glab`` environment (token, CA bundle) is the
same one the adapter uses. Nothing here builds its own credential path.

Failures are raised as :class:`ForgeReadError` whose ``str`` is a kind token.
``glab`` stderr is matched for the HTTP status and then dropped, so no forge
text reaches an exception, a log or a notification.
"""

from __future__ import annotations

import json
import re
import subprocess
from logging import getLogger
from typing import TypeGuard
from urllib.parse import quote

from .forge import CISnapshot, CIStatusUnreadable, ForgeReadError, PrNote, RateBudget
from .forge_gitlab import _PIPELINE_STATES, GitLabForge, _parse_mr_handle
from .forge_gitlab_reads import parse_notes
from .repo_clone import RepoUrlError, parse_repo_url

logger = getLogger(__name__)

_TIMEOUT_S = 30
_NOTES_PER_PAGE = 100
_MAX_MRS = 10
_MAX_COMMITS = 50

_BRANCH_RE = re.compile(r"[A-Za-z0-9._/-]{1,200}")
_SHA_RE = re.compile(r"[0-9a-f]{40}")

_HTTP_STATUS_RE = re.compile(r"HTTP (\d{3})")
_RETRY_AFTER_RE = re.compile(r"retry-after:\s*(\d+(?:\.\d+)?)", re.IGNORECASE)

# The last rate budget each host's response reported, keyed by host. Process
# state only: a poller reads it to decide whether to spend another call.
_budgets: dict[str, RateBudget] = {}


def rate_budget(repo_url: str) -> RateBudget | None:
    """The last recorded rate budget of ``repo_url``'s host, or None when none yet.

    The budget is taken from the headers of the most recent merge-request read
    on that host, so it is None until the first read has run in this process.
    """
    try:
        host, _owner, _repo = parse_repo_url(repo_url)
    except RepoUrlError as exc:
        raise ForgeReadError("malformed") from exc
    return _budgets.get(host)


def mr_notes(handle: str, since: str | None) -> list[PrNote]:
    """The notes of the merge request ``handle``, oldest updated first.

    ``since`` keeps notes whose ``updated_at`` is after it; see
    :func:`pipeline.forge_gitlab_reads.parse_notes`. The response's rate headers
    are recorded for :func:`rate_budget`.
    """
    host, project, iid = _mr_parts(handle)
    path = (
        f"projects/{quote(project, safe='')}/merge_requests/{iid}/notes"
        f"?order_by=updated_at&sort=asc&per_page={_NOTES_PER_PAGE}"
    )
    proc = _call(["glab", "api", "--hostname", host, "--include", path])
    if proc.returncode != 0:
        raise classify_glab_failure(proc.returncode, proc.stderr or "")
    headers, body = _split_response(proc.stdout or "")
    _record_budget(host, headers)
    try:
        payload = json.loads(body or "[]")
    except ValueError as exc:
        raise ForgeReadError("unavailable") from exc
    try:
        return parse_notes(payload, since, handle=handle)
    except ValueError as exc:
        raise ForgeReadError("malformed") from exc


def post_reply(handle: str, body: str) -> None:
    """Post ``body`` as a note on the merge request ``handle``.

    The JSON body travels on stdin (``--input -``), never in argv.
    """
    host, project, iid = _mr_parts(handle)
    if not isinstance(body, str) or not body:
        raise ForgeReadError("malformed")
    path = f"projects/{quote(project, safe='')}/merge_requests/{iid}/notes"
    argv = [
        "glab", "api", "--hostname", host, "--method", "POST", path, "--input", "-",
    ]
    proc = _call(argv, stdin=json.dumps({"body": body}))
    if proc.returncode != 0:
        raise classify_glab_failure(proc.returncode, proc.stderr or "")


def classify_glab_failure(returncode: int, stderr: str) -> ForgeReadError:
    """Map a failed ``glab`` call to the :class:`ForgeReadError` it means.

    The HTTP status is read from ``stderr`` and the text is then dropped. A
    ``429`` keeps the ``Retry-After`` seconds when the text carries them. Any
    status not named here, including 5xx, is ``unavailable``. ``returncode`` is
    part of the failure's shape but does not decide the kind.
    """
    match = _HTTP_STATUS_RE.search(stderr)
    status = int(match.group(1)) if match else None
    if status in (401, 403):
        return ForgeReadError("auth")
    if status == 429:
        return ForgeReadError("rate_limited", retry_after=_retry_after(stderr))
    if status == 404:
        return ForgeReadError("not_found")
    return ForgeReadError("unavailable")


def _mr_parts(handle: str) -> tuple[str, str, str]:
    """``(host, project, iid)`` of ``handle``; refuses a malformed one, with no call."""
    parsed = _parse_mr_handle(handle)
    if parsed is None:
        raise ForgeReadError("malformed")
    return parsed


def _call(argv: list[str], stdin: str | None = None) -> subprocess.CompletedProcess:
    """Run ``argv`` through the adapter's runner; any spawn failure is ``unavailable``."""
    try:
        return GitLabForge()._run(argv, timeout=_TIMEOUT_S, input=stdin)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        logger.debug("gitlab poll read failed: %s", type(exc).__name__)
        raise ForgeReadError("unavailable") from exc


def _split_response(stdout: str) -> tuple[dict[str, str], str]:
    """The last header block of ``glab api --include`` output, and the body after it.

    Output without a leading ``HTTP/`` status line has no headers and is all body.
    """
    text = stdout.replace("\r\n", "\n")
    headers: dict[str, str] = {}
    while text.startswith("HTTP/"):
        block, separator, text = text.partition("\n\n")
        if not separator:
            return {}, ""
        headers = _header_map(block)
    return headers, text


def _header_map(block: str) -> dict[str, str]:
    """The headers of one block, keyed by lower-cased name; the status line is skipped."""
    headers: dict[str, str] = {}
    for line in block.split("\n")[1:]:
        name, separator, value = line.partition(":")
        if separator:
            headers[name.strip().lower()] = value.strip()
    return headers


def _record_budget(host: str, headers: dict[str, str]) -> None:
    """Remember ``host``'s budget when the response carries a usable limit and remainder."""
    remaining = _int_header(headers.get("ratelimit-remaining"))
    limit = _int_header(headers.get("ratelimit-limit"))
    if remaining is None or limit is None:
        return
    reset = _float_header(headers.get("ratelimit-reset"))
    _budgets[host] = RateBudget(remaining=remaining, limit=limit, reset_at=reset)


def _int_header(value: str | None) -> int | None:
    try:
        return None if value is None else int(value)
    except ValueError:
        return None


def _float_header(value: str | None) -> float | None:
    try:
        return None if value is None else float(value)
    except ValueError:
        return None


def _retry_after(stderr: str) -> float | None:
    match = _RETRY_AFTER_RE.search(stderr)
    return float(match.group(1)) if match else None


def branch_head(
    repo_url: str, branch: str, etag: str | None
) -> tuple[str | None, str | None]:
    """``(sha, None)`` of ``branch``'s head.

    GitLab's ETag is not relied on, so ``etag`` is ignored and no etag is
    returned: every call reads the head.
    """
    _check_branch(branch)
    host, project = _project(repo_url)
    payload = _object(
        _read(host, f"projects/{project}/repository/branches/{quote(branch, safe='')}")
    )
    commit = payload.get("commit")
    sha = commit.get("id") if isinstance(commit, dict) else None
    if not _is_sha(sha):
        raise ForgeReadError("malformed")
    return sha, None


def commit_prs(repo_url: str, sha: str) -> list[str]:
    """The ``web_url`` of up to ten merge requests that contain commit ``sha``."""
    _check_sha(sha)
    host, project = _project(repo_url)
    items = _list(
        _read(host, f"projects/{project}/repository/commits/{sha}/merge_requests")
    )
    urls: list[str] = []
    for item in items[:_MAX_MRS]:
        url = item.get("web_url") if isinstance(item, dict) else None
        if not isinstance(url, str):
            raise ForgeReadError("malformed")
        urls.append(url)
    return urls


def branch_checks(repo_url: str, sha: str) -> CISnapshot:
    """The canonical state of the latest pipeline of commit ``sha``.

    No pipeline is an empty snapshot. A failed read, or a status outside the
    canonical table, raises :class:`CIStatusUnreadable` with a fixed message.
    """
    _check_sha(sha)
    host, project = _project(repo_url)
    try:
        pipelines = _list(
            _read(host, f"projects/{project}/pipelines?sha={sha}&per_page=1")
        )
    except ForgeReadError:
        raise CIStatusUnreadable("GitLab pipelines unavailable") from None
    if not pipelines:
        return CISnapshot()
    first = pipelines[0]
    status = str(first.get("status") or "").lower() if isinstance(first, dict) else ""
    state = _PIPELINE_STATES.get(status)
    if state is None:
        raise CIStatusUnreadable("GitLab pipeline status unreadable")
    return CISnapshot({"pipeline": state}, detail=f"pipeline: {state}")


def compare_commits(repo_url: str, base_sha: str, head_sha: str) -> list[str]:
    """The commit shas from ``base_sha`` to ``head_sha``, oldest first.

    At most the newest fifty are returned when the range holds more.
    """
    _check_sha(base_sha)
    _check_sha(head_sha)
    host, project = _project(repo_url)
    payload = _object(
        _read(
            host,
            f"projects/{project}/repository/compare"
            f"?from={base_sha}&to={head_sha}&straight=true",
        )
    )
    commits = payload.get("commits")
    if not isinstance(commits, list):
        raise ForgeReadError("malformed")
    shas: list[str] = []
    for commit in commits:
        sha = commit.get("id") if isinstance(commit, dict) else None
        if not _is_sha(sha):
            raise ForgeReadError("malformed")
        shas.append(sha)
    return shas[-_MAX_COMMITS:]


def default_branch(repo_url: str) -> str:
    """The project's default branch name, validated as a branch name."""
    host, project = _project(repo_url)
    payload = _object(_read(host, f"projects/{project}"))
    branch = payload.get("default_branch")
    if not isinstance(branch, str) or not _is_branch(branch):
        raise ForgeReadError("malformed")
    return branch


def merge_commit(handle: str) -> str | None:
    """The merge commit sha of the merged merge request ``handle``, or ``None``.

    ``squash_commit_sha`` is preferred, then ``merge_commit_sha``. An unmerged
    request, a malformed handle and every failure give ``None``: the merge has
    already landed, so a failed read must never raise.
    """
    if not isinstance(handle, str):
        return None
    try:
        host, project, iid = _mr_parts(handle)
        payload = _object(
            _read(host, f"projects/{quote(project, safe='')}/merge_requests/{iid}")
        )
    except ForgeReadError:
        return None
    if payload.get("state") != "merged":
        return None
    for key in ("squash_commit_sha", "merge_commit_sha"):
        sha = payload.get(key)
        if _is_sha(sha):
            return sha
    return None


def _project(repo_url: str) -> tuple[str, str]:
    """``(host, URL-encoded project path)`` of ``repo_url``; a refused URL is ``malformed``."""
    try:
        host, owner, name = parse_repo_url(repo_url)
    except RepoUrlError as exc:
        raise ForgeReadError("malformed") from exc
    return host, quote(f"{owner}/{name}", safe="")


def _read(host: str, path: str) -> object:
    """``glab api`` of ``path`` on ``host``, decoded as JSON; a failed call maps to its kind."""
    proc = _call(["glab", "api", "--hostname", host, path])
    if proc.returncode != 0:
        raise classify_glab_failure(proc.returncode, proc.stderr or "")
    try:
        return json.loads(proc.stdout or "")
    except ValueError as exc:
        raise ForgeReadError("malformed") from exc


def _object(payload: object) -> dict[str, object]:
    if not isinstance(payload, dict):
        raise ForgeReadError("malformed")
    return payload


def _list(payload: object) -> list[object]:
    if not isinstance(payload, list):
        raise ForgeReadError("malformed")
    return payload


def _is_branch(name: object) -> TypeGuard[str]:
    # The same rule as pipeline.forge_github_refs: a branch name the poller reads.
    return (
        isinstance(name, str)
        and _BRANCH_RE.fullmatch(name) is not None
        and ".." not in name
    )


def _is_sha(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and _SHA_RE.fullmatch(value) is not None


def _check_branch(branch: str) -> None:
    if not _is_branch(branch):
        raise ValueError("branch must be 1-200 characters of [A-Za-z0-9._/-], no '..'")


def _check_sha(sha: str) -> None:
    if not _is_sha(sha):
        raise ValueError("sha must be 40 lowercase hex characters")


__all__ = [
    "branch_checks",
    "branch_head",
    "classify_glab_failure",
    "commit_prs",
    "compare_commits",
    "default_branch",
    "merge_commit",
    "mr_notes",
    "post_reply",
    "rate_budget",
]
