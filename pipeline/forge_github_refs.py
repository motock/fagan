"""GitHub ref reads for the enterprise trigger runner.

ADR 0017 (decisions 5, 6, 13 and 14): the CI trigger reads the default
branch's head sha cheaply, with ``If-None-Match`` so an unchanged head costs
a ``304``; reads the checks of a sha only when the head moved; maps a commit
to its PRs; and lists the commits between the last green and the first red
sha. Every function names the repository through ``repo_url`` and runs under
the bound namespace's token.

Failures raise :class:`ForgeReadError` (whose ``str`` is a kind token) or,
for checks, :class:`CIStatusUnreadable` with a fixed message. Forge text is
never put in an exception, a log line or an audit record.
"""

from __future__ import annotations

import json
import re
import subprocess

from . import forge_auth, forge_github, forge_poll
from .forge import CISnapshot, CIStatusUnreadable, ForgeReadError
from .repo_clone import RepoUrlError, parse_repo_url

_TIMEOUT_S = 30
_MAX_PRS = 10
_MAX_COMMITS = 50
_SHA_ACCEPT = "Accept: application/vnd.github.sha"
_CHECK_RUN_FILTER = ".check_runs[] | {name, status, conclusion}"

_BRANCH_RE = re.compile(r"[A-Za-z0-9._/-]{1,200}")
_ETAG_RE = re.compile(r"[ -~]{1,200}")
_SHA_RE = re.compile(r"[0-9a-f]{40}")
_PR_URL_RE = re.compile(
    r"https://[A-Za-z0-9.-]{1,253}/[A-Za-z0-9_-][A-Za-z0-9_.-]{0,99}"
    r"/[A-Za-z0-9_-][A-Za-z0-9_.-]{0,99}/pull/[0-9]{1,10}"
)
_STATUS_LINE_RE = re.compile(r"HTTP/\S+ (\d{3})")
_HEADER_SPLIT_RE = re.compile(r"\r?\n\r?\n")
_ETAG_HEADER_RE = re.compile(
    r"^etag:[ \t]*([^\r\n]*?)[ \t]*\r?$", re.IGNORECASE | re.MULTILINE
)


def branch_head(
    repo_url: str, branch: str, etag: str | None
) -> tuple[str | None, str | None]:
    """Return ``(sha, etag)`` of ``branch``'s head, or ``(None, etag)`` when unchanged.

    A ``304`` answer to ``If-None-Match`` means the head has not moved since
    ``etag``; it is returned as ``(None, etag)`` whatever ``gh`` exits with.
    """
    _check_branch(branch)
    if etag is not None:
        _check_etag(etag)
    host, owner, name = _coords(repo_url)
    conditional = [] if etag is None else ["-H", f"If-None-Match: {etag}"]
    proc = _api(
        host,
        "--include",
        "-H",
        _SHA_ACCEPT,
        *conditional,
        f"repos/{owner}/{name}/commits/{branch}",
    )
    status = _status(proc.stdout)
    if status == 304:
        return None, etag
    _raise_for_failure(proc)
    if status != 200:
        raise ForgeReadError("malformed")
    headers, body = _split_response(proc.stdout)
    sha = body.strip()
    if not _SHA_RE.fullmatch(sha):
        raise ForgeReadError("malformed")
    return sha, _etag_header(headers)


def commit_prs(repo_url: str, sha: str) -> list[str]:
    """The ``html_url`` of up to ten pull requests that contain commit ``sha``."""
    _check_sha(sha)
    host, owner, name = _coords(repo_url)
    proc = _api(host, f"repos/{owner}/{name}/commits/{sha}/pulls")
    _raise_for_failure(proc)
    items = _payload(proc.stdout)
    if not isinstance(items, list):
        raise ForgeReadError("malformed")
    urls: list[str] = []
    for item in items[:_MAX_PRS]:
        url = item.get("html_url") if isinstance(item, dict) else None
        if not isinstance(url, str):
            raise ForgeReadError("malformed")
        urls.append(url)
    return urls


def branch_checks(repo_url: str, sha: str) -> CISnapshot:
    """The classified check runs of commit ``sha``; an empty run list is empty."""
    _check_sha(sha)
    host, owner, name = _coords(repo_url)
    try:
        proc = _api(
            host,
            f"repos/{owner}/{name}/commits/{sha}/check-runs",
            "--jq",
            _CHECK_RUN_FILTER,
        )
    except ForgeReadError:
        raise CIStatusUnreadable("gh api check-runs unavailable") from None
    if proc.returncode != 0:
        raise CIStatusUnreadable("gh api check-runs failed")
    return forge_github.GitHubForge._classify_check_runs(proc.stdout)


def compare_commits(repo_url: str, base_sha: str, head_sha: str) -> list[str]:
    """The commit shas from ``base_sha`` to ``head_sha``, oldest first.

    At most the newest fifty are returned when the range holds more.
    """
    _check_sha(base_sha)
    _check_sha(head_sha)
    host, owner, name = _coords(repo_url)
    proc = _api(host, f"repos/{owner}/{name}/compare/{base_sha}...{head_sha}")
    _raise_for_failure(proc)
    payload = _payload(proc.stdout)
    commits = payload.get("commits") if isinstance(payload, dict) else None
    if not isinstance(commits, list):
        raise ForgeReadError("malformed")
    shas: list[str] = []
    for commit in commits:
        sha = commit.get("sha") if isinstance(commit, dict) else None
        if not isinstance(sha, str) or not _SHA_RE.fullmatch(sha):
            raise ForgeReadError("malformed")
        shas.append(sha)
    return shas[-_MAX_COMMITS:]


def merge_commit(handle: str) -> str | None:
    """The merge commit sha of the merged pull request ``handle``, or ``None``.

    ``handle`` must be the pull request's own URL. Anything else, an open or
    closed-unmerged pull request, a malformed sha and every failure give
    ``None``; the failure is never raised, since the merge has already landed.
    """
    match = _PR_URL_RE.fullmatch(handle) if isinstance(handle, str) else None
    if match is None:
        return None
    try:
        proc = subprocess.run(
            ["gh", "pr", "view", handle, "--json", "mergeCommit,state"],
            check=False,
            capture_output=True,
            text=True,
            timeout=_TIMEOUT_S,
            **forge_auth.env_kw(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return _merged_oid(proc.stdout)


def _merged_oid(stdout: str) -> str | None:
    try:
        view = json.loads(stdout or "")
    except ValueError:
        return None
    if not isinstance(view, dict) or view.get("state") != "MERGED":
        return None
    commit = view.get("mergeCommit")
    oid = commit.get("oid") if isinstance(commit, dict) else None
    if not isinstance(oid, str) or not _SHA_RE.fullmatch(oid):
        return None
    return oid


def default_branch(repo_url: str) -> str:
    """The repository's default branch name, validated as a branch name."""
    host, owner, name = _coords(repo_url)
    proc = _api(host, f"repos/{owner}/{name}")
    _raise_for_failure(proc)
    payload = _payload(proc.stdout)
    if not isinstance(payload, dict):
        raise ForgeReadError("malformed")
    branch = payload.get("default_branch")
    if not isinstance(branch, str) or not _is_branch(branch):
        raise ForgeReadError("malformed")
    return branch


def _api(host: str, *args: str) -> subprocess.CompletedProcess[str]:
    """Run ``gh api --hostname <host> *args``; a launch failure is ``unavailable``."""
    try:
        return subprocess.run(
            ["gh", "api", "--hostname", host, *args],
            check=False,
            capture_output=True,
            text=True,
            timeout=_TIMEOUT_S,
            **forge_auth.env_kw(),
        )
    except (OSError, subprocess.SubprocessError):
        raise ForgeReadError("unavailable") from None


def _raise_for_failure(proc: subprocess.CompletedProcess[str]) -> None:
    if proc.returncode != 0:
        raise forge_poll.classify_gh_failure(proc.returncode, proc.stderr)


def _status(stdout: str) -> int | None:
    match = _STATUS_LINE_RE.match(stdout or "")
    return int(match.group(1)) if match else None


def _split_response(stdout: str) -> tuple[str, str]:
    parts = _HEADER_SPLIT_RE.split(stdout, maxsplit=1)
    return (parts[0], parts[1]) if len(parts) == 2 else (parts[0], "")


def _etag_header(headers: str) -> str | None:
    match = _ETAG_HEADER_RE.search(headers)
    if match is None or not match.group(1):
        return None
    return match.group(1)


def _payload(stdout: str) -> object:
    try:
        return json.loads(stdout or "")
    except ValueError:
        raise ForgeReadError("malformed") from None


def _is_branch(name: str) -> bool:
    return _BRANCH_RE.fullmatch(name) is not None and ".." not in name


def _check_branch(branch: str) -> None:
    if not isinstance(branch, str) or not _is_branch(branch):
        raise ValueError("branch must be 1-200 characters of [A-Za-z0-9._/-], no '..'")


def _check_etag(etag: str) -> None:
    if not _ETAG_RE.fullmatch(etag):
        raise ValueError("etag must be 1-200 printable ASCII characters")


def _check_sha(sha: str) -> None:
    if not isinstance(sha, str) or not _SHA_RE.fullmatch(sha):
        raise ValueError("sha must be 40 lowercase hex characters")


def _coords(repo_url: str) -> tuple[str, str, str]:
    try:
        return parse_repo_url(repo_url)
    except RepoUrlError as exc:
        raise ForgeReadError("malformed") from exc


__all__ = [
    "branch_checks",
    "branch_head",
    "commit_prs",
    "compare_commits",
    "default_branch",
    "merge_commit",
]
