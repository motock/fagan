"""The forge protocol: the seam between the pipeline and its code host.

A *forge* is the code host that owns pull requests: GitHub today, GitLab
later. Every PR verb the pipeline needs is declared here as a
:class:`typing.Protocol`, so the rest of the pipeline depends on the shape of
the seam rather than on ``gh``'s argv. :func:`get_forge` resolves the active
adapter from ``PIPELINE_FORGE`` (or, under ``auto``, the origin remote's
hostname) and caches one instance per repo root.

This module deliberately holds no adapter implementation: importing an
adapter here would be a cycle, because ``pipeline/pr.py`` imports this module
at import time. :func:`get_forge` therefore imports the adapter modules
function-locally.
"""

from __future__ import annotations

import math
import os
import re
import subprocess
import threading
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from logging import getLogger
from typing import Any, Protocol

from app.plugin_loader import load_plugin, require_methods

logger = getLogger(__name__)

# ---------------------------------------------------------------------------
# Canonical CI states
# ---------------------------------------------------------------------------
# One vocabulary for every CI reader. ``UNREADABLE`` and ``NONE`` are
# deliberately distinct members: "CI exists but its status could not be read"
# must never be mistaken for "this repo has no CI", because the merge gate
# treats ``none`` as permission to merge.
PASS = "pass"
FAIL = "fail"
PENDING = "pending"
CANCELLED = "cancelled"
UNREADABLE = "unreadable"
NONE = "none"
# A check the forge reports as failed whose job never started (no runner, no
# steps), e.g. blocked billing. Never a pass and not a test failure.
NOT_STARTED = "not_started"
NOT_STARTED_REASON = "job did not start"

CI_STATES = frozenset({PASS, FAIL, PENDING, CANCELLED, UNREADABLE, NONE, NOT_STARTED})


class CIStatusUnreadable(Exception):
    """CI is configured, but its status could not be read.

    Adapters raise this instead of returning a state: the caller maps it to
    :data:`UNREADABLE` (never :data:`NONE`), so "could not read" can never be
    mistaken for "no CI configured" - the latter permits merging without
    checks, the former refuses the merge.
    """


# ---------------------------------------------------------------------------
# Read verbs: test reports and merge-request notes
# ---------------------------------------------------------------------------
# Data only. Nothing in the dispatch path calls these yet; the CI-evidence and
# PR-comment-trigger features are the first callers. Every field is untrusted
# text from the forge, so every field is bounded by the limits below.
MAX_FAILING_CASES = 50
MAX_CASE_TEXT = 500
MAX_NOTES = 100
MAX_NOTE_BODY = 4000

# A GitLab ``glpat-`` access token. ``story_evidence.redact`` does not know this
# shape, so it is masked here as well.
GITLAB_TOKEN_RE = re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}")


@dataclass(frozen=True)
class TestCase:
    """One test case of a forge test report, text already sanitized."""

    suite: str
    name: str
    status: str
    message: str


@dataclass(frozen=True)
class TestReport:
    """The counts of one pipeline's test report, plus its failing cases.

    ``failing`` holds only failed and errored cases, capped at
    :data:`MAX_FAILING_CASES`; the counts are the forge's own totals.
    """

    total: int
    passed: int
    failed: int
    skipped: int
    errored: int
    failing: tuple[TestCase, ...]


@dataclass(frozen=True)
class PrNote:
    """One human comment on a pull or merge request, text already sanitized.

    The trailing fields are defaulted so the four original values still build
    one; ``pr_handle`` is the PR or MR URL the note belongs to.
    """

    author_forge_id: str
    author_username: str
    created_at: str
    body: str
    note_id: str = ""
    kind: str = "conversation"
    path: str | None = None
    line: int | None = None
    edited_by_other: bool = False
    pr_handle: str = ""


NOTE_KINDS = ("conversation", "review", "inline")

# The closed vocabulary of why a poll-side read failed. Only these tokens ever
# leave a read; the forge's own text is matched, never carried.
READ_ERROR_KINDS = (
    "auth",
    "rate_limited",
    "unavailable",
    "not_found",
    "malformed",
    "unsupported",
)


class ForgeReadError(Exception):
    """A poll-side forge read failed, with the reason as a bounded token.

    ``str(exc)`` is exactly ``kind``. ``retry_after`` is the seconds the forge
    asked the caller to wait (``Retry-After``), or ``None`` when it said nothing.
    """

    def __init__(self, kind: str, retry_after: float | None = None) -> None:
        if kind not in READ_ERROR_KINDS:
            raise ValueError(f"unknown forge read error kind {kind!r}")
        if retry_after is not None and not (
            math.isfinite(retry_after) and retry_after >= 0
        ):
            raise ValueError("retry_after must be a finite, non-negative number")
        super().__init__(kind)
        self.kind = kind
        self.retry_after = None if retry_after is None else float(retry_after)


@dataclass(frozen=True)
class RateBudget:
    """How much of a forge's API rate limit is left in its current window."""

    remaining: int
    limit: int
    reset_at: float | None

    @property
    def fraction(self) -> float:
        """The share of the window left; ``0.0`` when there is no limit to share."""
        if self.limit <= 0:
            return 0.0
        return self.remaining / self.limit


def sanitize_untrusted(text: str, limit: int) -> str:
    """Make forge-supplied text safe to log, store or show, then bound it.

    Control characters (the terminal escapes among them) are stripped except
    newline and tab. Secrets are redacted before truncation, so a token is
    never cut in half and left readable at the end of the slice.
    """
    # Function-local: story_evidence reaches this module through the service
    # import chain, so a module-level import here is a cycle.
    from .story_evidence import REDACTED, redact

    kept = "".join(
        ch for ch in text if ch in "\n\t" or unicodedata.category(ch) != "Cc"
    )
    masked = redact(GITLAB_TOKEN_RE.sub(REDACTED, kept))
    return masked[:limit]


class CISnapshot(dict):
    """One CI snapshot: ``{check_name: canonical_state}`` plus raw detail.

    A plain ``dict`` subclass, so an adapter's snapshot is consumed as the
    ``dict[str, str]`` the protocol promises. ``detail`` carries the host's
    own vocabulary (``"Lint: failure"``) for the rework feedback the merge
    gate surfaces; ``excerpt`` carries an optional bounded log tail. Both are
    presentation only - the state machine reads the mapping.
    """

    detail: str = ""
    excerpt: str | None = None
    not_started_reason: str = ""

    def __init__(self, mapping=None, *, detail: str = "", excerpt=None):
        super().__init__(mapping or {})
        self.detail = detail
        self.excerpt = excerpt

_FORGE_ENV = "PIPELINE_FORGE"
_DEFAULT_FORGE = "github"
_KNOWN_FORGES = ("github", "gitlab")

# ``scheme://`` (optional) then ``user@`` (optional) then the host.
_HOST_RE = re.compile(r"^(?:[A-Za-z][A-Za-z0-9+.-]*://)?(?:[^@/]+@)?([^/:]+)")


class Forge(Protocol):
    """The PR verbs the pipeline needs from a code host.

    ``checks_status`` returns ONE snapshot and never polls: the caller owns
    the retry loop. ``pr_state`` takes the opaque handle ``open_pr`` returned,
    so no caller outside the adapter parses a PR URL.
    """

    validates_pre_merge: bool
    supports_comments: bool

    def open_pr(self, worktree: str, branch: str, title: str, body: str) -> str:
        """Push ``branch`` and open a PR; return an opaque handle."""
        ...

    def update_pr_title(self, worktree: str, branch: str, title: str) -> None:
        """Set the PR title; best-effort, never raises."""
        ...

    def comment_pr(self, worktree: str, body: str) -> None:
        """Post ``body`` as a comment on the branch's PR."""
        ...

    def merge_pr(self, worktree: str, branch: str, subject: str) -> str:
        """Squash-merge the PR using ``subject`` as the commit subject."""
        ...

    def pr_title(self, worktree: str, branch: str) -> str:
        """The PR's current title, or "" when it cannot be read."""
        ...

    def pr_state(self, handle: str) -> str:
        """One of MERGED | OPEN | CLOSED | UNKNOWN for ``handle``."""
        ...

    # -- read verbs (optional) --------------------------------------------
    # Not in ``_FORGE_METHODS``: a plugin adapter without them still loads.
    # Callers reach them as ``getattr(forge, "test_report", None)`` and treat
    # a missing verb exactly like a failed read. Both return data the forge
    # wrote, never commands: the text is untrusted and bounded.
    def test_report(self, branch: str, sha: str) -> TestReport | None:
        """The test report of the latest pipeline for ``sha``, or None.

        None means "not available": no pipeline, no report, an unreadable
        read, or a malformed count. It never means "zero tests".
        """
        ...

    def pr_notes(self, handle: str, since: str | None) -> list[PrNote]:
        """Human notes on the PR ``handle``, oldest first; [] when unreadable.

        ``since`` (an ISO-8601 timestamp) keeps only notes created strictly
        after it. System notes are never returned. At most
        :data:`MAX_NOTES` notes are returned.
        """
        ...

    # -- CI verbs ---------------------------------------------------------
    # The poll loop and the state machine live above the adapter (in
    # ``pipeline/ci.py``); an adapter answers exactly one question per call.
    def checks_status(self, branch: str, sha: str) -> dict[str, str]:
        """ONE CI snapshot for ``branch``/``sha``; never polls.

        Kept as the S1-era name; it delegates to :meth:`checks_snapshot` and
        returns the bare ``{check_name: canonical_state}`` mapping.
        """
        ...

    def has_ci_config(self, repo_root: str) -> bool:
        """True when the repo declares CI configuration.

        This is what keeps :data:`UNREADABLE` from collapsing into
        :data:`NONE`: a repo that declares CI but whose status cannot be read
        must refuse the merge, while a repo with no CI may merge without
        checks.
        """
        ...

    def checks_snapshot(self, branch: str, sha: str) -> CISnapshot:
        """ONE CI snapshot for ``branch``/``sha``; never polls.

        Returns ``{check_name: canonical_state}``. Raises
        :class:`CIStatusUnreadable` when the status cannot be read or its
        vocabulary is unrecognised. An empty snapshot means "CI is configured
        but no checks have registered yet" - the caller treats that as
        :data:`PENDING`, never :data:`NONE`.
        """
        ...

    def failure_excerpt(self, branch: str) -> str | None:
        """A bounded failing-test log excerpt, or None."""
        ...

    def rerun_failed(self, sha: str) -> bool:
        """Rerun the failed jobs for ``sha``; False on any failure."""
        ...

    def prepare_merge(self, worktree: str, branch: str) -> dict[str, Any]:
        """Rebase ``branch`` onto the default branch and force-push it.

        Returns ``{"ok", "error", "pushed_sha", "auto_resolved"}``; ``error``
        is the bare ``rebase: ...`` / ``push: ...`` text, never wrapped.
        """
        ...
# ---------------------------------------------------------------------------
# Remote probe
# ---------------------------------------------------------------------------
# Bound at import time on purpose. The probe is a real ``git`` call about the
# repository, not part of the PR-verb seam: tests that patch
# ``subprocess.run`` to observe the gh/git argv of the PR verbs must not see
# (or count) this probe.
_RUN = subprocess.run


def _remote_url(repo_root: str) -> str | None:
    """The origin remote URL for ``repo_root``, or None when unreadable."""
    try:
        proc = _RUN(
            ["git", "-C", str(repo_root), "remote", "get-url", "origin"],
            check=False, capture_output=True, text=True,
        )
    except OSError:
        return None
    if proc is None or proc.returncode != 0:
        return None
    url = (proc.stdout or "").strip()
    return url or None


def _hostname(url: str) -> str | None:
    """The hostname of a git remote URL (ssh, scp-like or https)."""
    match = _HOST_RE.match(url.strip())
    return match.group(1).lower() if match else None


# ---------------------------------------------------------------------------
# Operator GitLab host list
# ---------------------------------------------------------------------------
# Self-managed GitLab hosts that do not contain "gitlab" in their name. Read on
# every call, never cached, so a changed environment is seen at once.
_GITLAB_HOSTS_ENV = "PIPELINE_GITLAB_HOSTS"
_BARE_HOST_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789.-")
_BARE_HOST_EDGES = frozenset("abcdefghijklmnopqrstuvwxyz0123456789")
_BARE_HOST_MAX_LENGTH = 253


def _is_bare_host(entry: str) -> bool:
    """True for a lowercase host name: letters, digits, dots and hyphens,
    starting and ending with a letter or digit, at most 253 characters.

    Written as a character check rather than a regular expression: the
    equivalent pattern has an overlapping repetition that static analysis
    flags as a possible ReDoS, and this check needs no backtracking.
    """
    return (
        0 < len(entry) <= _BARE_HOST_MAX_LENGTH
        and set(entry) <= _BARE_HOST_CHARS
        and entry[0] in _BARE_HOST_EDGES
        and entry[-1] in _BARE_HOST_EDGES
    )


def gitlab_hosts(environ: Mapping[str, str] | None = None) -> frozenset[str]:
    """The hosts ``PIPELINE_GITLAB_HOSTS`` lists as GitLab, lowercased.

    Entries are comma-separated bare host names. A scheme, port, path,
    userinfo, wildcard or inner space is refused with a ``ValueError`` that
    names the variable but never the entry, so a mistyped value cannot leak
    into a log or traceback.
    """
    raw = (os.environ if environ is None else environ).get(_GITLAB_HOSTS_ENV, "")
    hosts: set[str] = set()
    for item in raw.split(","):
        entry = item.strip().lower()
        if not entry:
            continue
        if not _is_bare_host(entry):
            raise ValueError(f"{_GITLAB_HOSTS_ENV} lists a value that is not a host name")
        hosts.add(entry)
    return frozenset(hosts)


def is_gitlab_host(host: str, environ: Mapping[str, str] | None = None) -> bool:
    """True when ``host`` is GitLab: ``gitlab.com``, a name containing
    ``gitlab``, or a host the operator listed in ``PIPELINE_GITLAB_HOSTS``.
    """
    name = host.lower().split(":", 1)[0]
    # Read the list first so a malformed value is an error for every host,
    # not only for the hosts the list would have decided.
    listed = gitlab_hosts(environ)
    if not name:
        return False
    return name == "gitlab.com" or "gitlab" in name or name in listed


def resolve_forge_name(repo_root: str) -> str:
    """Resolve the active forge name from ``PIPELINE_FORGE``.

    An explicit ``github``/``gitlab`` wins and never pays for a remote probe.
    ``auto`` (the default) maps the origin remote's hostname; an unrecognised
    host, or a missing/unreadable remote, falls back to ``github`` with
    exactly one WARNING naming the host.
    """
    choice = os.environ.get(_FORGE_ENV, "auto").strip().lower()
    if choice in _KNOWN_FORGES:
        return choice
    if choice != "auto":
        raise ValueError(
            f"Unknown {_FORGE_ENV}={choice!r}; expected one of "
            f"'auto', {sorted(_KNOWN_FORGES)}."
        )

    url = _remote_url(repo_root)
    host = _hostname(url) if url else None
    if host and is_gitlab_host(host):
        return "gitlab"
    if host and "github" in host:
        return "github"

    # Log the host only: the raw origin URL may carry userinfo (a token).
    logger.warning(
        "Unrecognised forge remote host %r; defaulting to %s.",
        host, _DEFAULT_FORGE,
        extra={"repo_root": str(repo_root), "remote_host": host or ""},
    )
    return _DEFAULT_FORGE


# ---------------------------------------------------------------------------
# Adapter registry + per-repo_root cache
# ---------------------------------------------------------------------------
# Registering an adapter is one dict entry. The dict is filled lazily, inside
# get_forge, because importing an adapter at module scope would be a cycle.
_ADAPTERS: dict[str, type] = {}

_CACHE: dict[str, Forge] = {}
_CACHE_LOCK = threading.Lock()


def _register_adapters() -> None:
    """Populate ``_ADAPTERS`` on first use (function-local import: no cycle)."""
    if _ADAPTERS:
        return
    from .forge_github import GitHubForge
    from .forge_gitlab import GitLabForge

    _ADAPTERS.setdefault("github", GitHubForge)
    _ADAPTERS.setdefault("gitlab", GitLabForge)


# The PR verbs a plugin adapter must provide. Validated by require_methods so a
# half-implemented adapter fails at load time, not mid-merge.
_FORGE_METHODS = (
    "open_pr",
    "update_pr_title",
    "comment_pr",
    "merge_pr",
    "pr_title",
    "pr_state",
    "checks_status",
    "has_ci_config",
    "checks_snapshot",
    "failure_excerpt",
    "rerun_failed",
    "prepare_merge",
)


def get_forge(repo_root: str) -> Forge:
    """The forge adapter for ``repo_root``, cached per repo root.

    The same ``repo_root`` returns the identical instance and the remote is
    read at most once per repo root per process; distinct roots get distinct
    instances. When ``PIPELINE_FORGE_PLUGIN`` is set, the plugin factory
    receives the repository root and its adapter is cached per key.
    """
    key = str(repo_root)
    with _CACHE_LOCK:
        cached = _CACHE.get(key)
        if cached is not None:
            return cached

        factory = load_plugin("forge", selector=_FORGE_ENV, selector_default="auto")
        if factory is not None:
            adapter = factory(key)
            require_methods(adapter, _FORGE_METHODS, "forge")
            _CACHE[key] = adapter
            return adapter

        name = resolve_forge_name(key)
        _register_adapters()
        adapter_cls = _ADAPTERS.get(name)
        if adapter_cls is None:
            raise ValueError(
                f"No forge adapter registered for {name!r}; expected one of "
                f"{sorted(_ADAPTERS)}."
            )
        adapter = adapter_cls()
        _CACHE[key] = adapter
        return adapter


__all__ = [
    "CANCELLED",
    "CI_STATES",
    "FAIL",
    "MAX_CASE_TEXT",
    "MAX_FAILING_CASES",
    "MAX_NOTES",
    "MAX_NOTE_BODY",
    "NONE",
    "NOTE_KINDS",
    "NOT_STARTED",
    "NOT_STARTED_REASON",
    "PASS",
    "PENDING",
    "READ_ERROR_KINDS",
    "UNREADABLE",
    "CISnapshot",
    "CIStatusUnreadable",
    "Forge",
    "ForgeReadError",
    "PrNote",
    "RateBudget",
    "TestCase",
    "TestReport",
    "get_forge",
    "gitlab_hosts",
    "is_gitlab_host",
    "resolve_forge_name",
    "sanitize_untrusted",
]
