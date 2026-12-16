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
from urllib.parse import quote

from .forge import ForgeReadError, PrNote, RateBudget
from .forge_gitlab import GitLabForge, _parse_mr_handle
from .forge_gitlab_reads import parse_notes
from .repo_clone import RepoUrlError, parse_repo_url

logger = getLogger(__name__)

_TIMEOUT_S = 30
_NOTES_PER_PAGE = 100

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


__all__ = [
    "classify_glab_failure",
    "mr_notes",
    "post_reply",
    "rate_budget",
]
