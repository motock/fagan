"""The repository identity a correction signal is filed under (ADR 0018).

``host/owner/name`` for a clone URL, so the enterprise can compare it with its
own ``tenancy_repositories.repo`` values. Unlike :func:`pipeline.repo_clone.parse_repo_url`
this never audits a denial: an unrecognised URL is simply ``None``.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

_HOST_RE = re.compile(r"[A-Za-z0-9.-]+")
_SEGMENT_RE = re.compile(r"[A-Za-z0-9._-]+")
_SCP_RE = re.compile(r"git@([A-Za-z0-9.-]+):(.+)")


def _identity(host: str, path: str) -> str | None:
    if _HOST_RE.fullmatch(host) is None:
        return None
    path = path.removesuffix("/").removesuffix(".git")
    segments = path.split("/")
    if len(segments) != 2:
        return None
    for segment in segments:
        if segment in (".", "..") or _SEGMENT_RE.fullmatch(segment) is None:
            return None
    return f"{host.lower()}/{segments[0]}/{segments[1]}"


def _from_scp(url: str) -> str | None:
    match = _SCP_RE.fullmatch(url)
    if match is None:
        return None
    return _identity(match.group(1), match.group(2))


def _from_url(url: str) -> str | None:
    if "?" in url or "#" in url:
        return None
    parts = urlsplit(url)
    netloc = parts.netloc
    if url.startswith("ssh://"):
        # The only userinfo an ssh URL may carry is the bare ``git`` login.
        if not netloc.startswith("git@"):
            return None
        netloc = netloc[len("git@") :]
    if "@" in netloc or not parts.path.startswith("/"):
        return None
    return _identity(netloc, parts.path[1:])


def repo_identity_from_url(url: object) -> str | None:
    """Return ``host/owner/name`` for a supported clone URL, else ``None``. Never raises."""
    if not isinstance(url, str):
        return None
    try:
        if url.startswith(("https://", "ssh://")):
            return _from_url(url)
        return _from_scp(url)
    except ValueError:
        return None


def repo_identity(plan: dict, repo_root: Path) -> str | None:
    """Return the repository a plan belongs to as ``host/owner/name``, else ``None``.

    The plan's ``repo_url`` wins; without a usable one the checkout's ``origin``
    remote is read. Never raises, and never logs the URL it reads.
    """
    identity = repo_identity_from_url(plan.get("repo_url"))
    if identity is not None:
        return identity
    return _origin_identity(repo_root)


def _origin_identity(repo_root: Path) -> str | None:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo_root), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return repo_identity_from_url(result.stdout.strip())
