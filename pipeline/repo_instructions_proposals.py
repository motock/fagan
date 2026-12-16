"""Consider a completed plan for an agent-instructions proposal, from the scheduler tick.

``plan_completion`` calls :func:`offer` when a plan completes. It runs with the
plan lock held and git must not run under that lock, so ``offer`` only appends
to an in-memory queue. :func:`run` drains up to ``MAX_PER_TICK`` entries from
the scheduler tick, decides one outcome per entry and, when the plan changed
the repository's structure, files a proposal through
``pipeline.repo_instructions_plan``. Every entry is decided inside
``bind_namespace`` for the namespace it was offered under.

Known limits, by design: the queue lives in process memory. A restart between
a plan's completion and the next tick drops that proposal, and a plan completed
in a process that runs no scheduler tick (an MCP server closing the last story
with ``mark_story_done``) is never considered. Dropping is safe: the next plan
with a structural change proposes again.
"""

from __future__ import annotations

import collections
import logging
import os
import threading
from datetime import UTC, datetime
from typing import Any, cast

from pipeline import server as _server
from pipeline.actor import bind_namespace
from pipeline.ci import _repo_identity
from pipeline.intake_guidance import configured_delegate
from pipeline.repo_instructions import present_names, read_instruction_files
from pipeline.repo_instructions_plan import (
    PROPOSAL_PREFIX,
    build_first_draft_plan,
    build_update_plan,
    proposals_enabled,
    propose,
)
from pipeline.repo_read_access import (
    RepoReadRefused,
    RepoUrlNotAllowed,
    read_root_kwargs,
)
from pipeline.repo_structure import MAX_PATHS, REASONS

MAX_QUEUED = 200
MAX_PER_TICK = 5

logger = logging.getLogger(__name__)

_QUEUE: collections.deque[tuple[str, str]] = collections.deque(maxlen=MAX_QUEUED)
_LOCK = threading.Lock()


def offer(namespace: str, plan_name: str) -> None:
    """Queue a completed plan for consideration. Never raises.

    A plan whose name starts with ``PROPOSAL_PREFIX`` is a proposal itself and
    is never queued. When the queue is full the oldest entry is dropped.
    """
    if plan_name.startswith(PROPOSAL_PREFIX):
        return
    with _LOCK:
        full = len(_QUEUE) == _QUEUE.maxlen
        _QUEUE.append((namespace, plan_name))
    if full:
        logger.warning("repo instructions queue full")


def _take(limit: int) -> list[tuple[str, str]]:
    with _LOCK:
        return [_QUEUE.popleft() for _ in range(min(limit, len(_QUEUE)))]


def _structure(manifest: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Reasons (in ``REASONS`` order) and unique paths across every story."""
    seen: set[str] = set()
    paths: list[str] = []
    for story in (manifest.get("stories") or {}).values():
        change = story.get("structure_changes") if isinstance(story, dict) else None
        if not isinstance(change, dict):
            continue
        seen.update(r for r in change.get("reasons") or [] if isinstance(r, str))
        for path in change.get("paths") or []:
            if isinstance(path, str) and path not in paths:
                paths.append(path)
    reasons = [reason for reason in REASONS if reason in seen]
    return reasons, paths[:MAX_PATHS]


def _root_for(repo: dict[str, str]) -> str | None:
    """The checkout root to read, or None when the repository is refused."""
    if "repo_url" in repo:
        return read_root_kwargs(repo["repo_url"])["root"]
    return repo["repo_root"]


def _decide(namespace: str, plan_name: str, now: datetime) -> str:
    records = cast(Any, _server._store).records()  # cast: Protocol omits records()
    manifest = records.get_manifest(namespace, plan_name)
    if manifest is None:
        return "plan_missing"
    if not proposals_enabled(manifest):
        return "disabled"
    reasons, paths = _structure(manifest)
    if not reasons:
        return "no_structure_change"
    repo = _repository(manifest)
    if repo is None:
        return "no_repository"
    try:
        root = _root_for(repo)
    except (RepoReadRefused, RepoUrlNotAllowed):
        return "access_refused"
    if not root or not os.path.isdir(root):
        return "not_available"
    team = manifest.get("team") or ""
    owner = configured_delegate(manifest.get("owner"))
    identity = _repo_identity(manifest)
    files = read_instruction_files(root)
    if not present_names(files):
        plan = build_first_draft_plan(team=team, repo=repo, owner=owner)
    else:
        ok = tuple(item.name for item in files if item.status == "ok")
        if not ok:
            return "instructions_unreadable"
        plan = build_update_plan(
            files=ok,
            source_plan=plan_name,
            reasons=reasons,
            paths=paths,
            team=team,
            repo=repo,
            owner=owner,
        )
    return propose(plan, identity, records=records, now=now)["outcome"]


def _repository(manifest: dict[str, Any]) -> dict[str, str] | None:
    if manifest.get("repo_url"):
        return {"repo_url": manifest["repo_url"]}
    if manifest.get("repo_root"):
        return {"repo_root": manifest["repo_root"]}
    return None


def _consider(namespace: str, plan_name: str, now: datetime) -> str:
    with bind_namespace(namespace):
        try:
            outcome = _decide(namespace, plan_name, now)
        except Exception as exc:  # noqa: BLE001 - one entry never stops the others
            logger.warning(
                "repo instructions proposal failed",
                extra={"error_type": type(exc).__name__},
            )
            outcome = "failed"
        logger.info(
            "repo instructions proposal considered",
            extra={"namespace": namespace, "plan": plan_name, "outcome": outcome},
        )
    return outcome


def run(now: float) -> dict[str, int]:
    """Consider up to ``MAX_PER_TICK`` queued plans; return outcome counts."""
    when = datetime.fromtimestamp(now, UTC)
    counts: dict[str, int] = collections.Counter()
    for namespace, plan_name in _take(MAX_PER_TICK):
        counts[_consider(namespace, plan_name, when)] += 1
    return dict(counts)
