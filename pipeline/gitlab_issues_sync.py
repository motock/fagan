"""Mirror a GitLab-issue plan's progress back to its issue.

A plan named ``gl-<project name>-<iid>`` was planned from GitLab issue ``<iid>``
(see ``pipeline.gitlab_issues_intake``). The issue carries one checklist note,
marked by a first line of ``<!-- fagan-stories -->``, with one task-list line
per story. Every lifecycle event rewrites that note from the manifest, so the
handler is idempotent and independent of event order. When a parked story or
the last finished story needs attention, one note is added, and the last
finished story also adds the ``fagan-done`` label. The issue is never closed.
Subscribed to the bus only when ``PIPELINE_GITLAB_ISSUES_ENABLED`` is exactly
``1`` (see ``pipeline.event_wiring._subscribe_handlers``).

The checklist text and its cleaning are the GitHub mirror's
(``pipeline.github_issues_sync``). Token-shaped text is also replaced with
``[redacted]`` before anything is written. Only a plan named for a project
whose team has ``gitlab_issues`` enabled is mirrored, and only to that project.
A handler never raises into the bus: a failure is logged once per plan and
kind, with the kind only.

The client's error type and list limit are imported here, as the GitHub mirror
does. Everything that touches settings, credentials or HTTP is imported inside
the handler, so the event wiring can import this module without a cycle.
"""

from __future__ import annotations

import logging
import os
import re
from contextlib import nullcontext

from pipeline import github_issues_sync
from pipeline.github_issues_sync import (
    DONE_COMMENT,
    DONE_LABEL,
    GUIDANCE_RESOLVED_COMMENT,
    GUIDANCE_RESOLVED_EVENT,
    MARKER,
    PARKED_COMMENT,
    all_done,
    checklist_body,
    clean_text,
    has_comment,
)
from pipeline.gitlab_issues_client import (
    MAX_LIST_RESULTS,
    GitLabIssuesClient,
    GitLabIssuesError,
    origin_for,
    token_source_for,
)

logger = logging.getLogger("pipeline.gitlab_issues_sync")

ENABLE_ENV = "PIPELINE_GITLAB_ISSUES_ENABLED"
ENABLED_VALUE = "1"
PLAN_APPROVED = "plan_approved"
PLAN_PREFIX = "gl-"
# The same lifecycle events as the GitHub mirror.
SUBSCRIBED_EVENT_TYPES = github_issues_sync.SUBSCRIBED_EVENT_TYPES
REDACTED = "[redacted]"
_PLAN_RE = re.compile(r"gl-(?P<repo>.+)-(?P<number>[1-9][0-9]*)")
# GitLab and GitHub token shapes: a prefix, then a run long enough to be a secret.
_TOKEN_RE = re.compile(
    r"(?:glpat|gldt|glptt|glrt|glft|glimt|gloas|glcbt)-[A-Za-z0-9_-]{20,}"
    r"|(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
)

# (plan, kind) pairs already logged, so a repeating failure logs once.
_LOGGED: set[tuple[str, str]] = set()


def enabled() -> bool:
    """True only when ``PIPELINE_GITLAB_ISSUES_ENABLED`` is exactly ``1``. Read on every call."""
    return os.environ.get(ENABLE_ENV) == ENABLED_VALUE


def sync_event(event: dict) -> None:
    """Bus handler: mirror one Fagan event to the plan's GitLab issue. Never raises."""
    plan = event.get("plan")
    if not isinstance(plan, str) or not plan.startswith(PLAN_PREFIX):
        return
    event_type = event.get("type")
    if event_type == "notification":
        payload = event.get("payload")
        if not isinstance(payload, dict) or payload.get("event") != PLAN_APPROVED:
            return
    try:
        _sync(event, plan, event_type, event.get("story_key"))
    except GitLabIssuesError as exc:
        _log_failure(plan, exc.kind)
    except Exception as exc:  # noqa: BLE001 - a GitLab failure must never reach the bus
        _log_failure(plan, type(exc).__name__)


def _log_failure(plan: str, kind: str) -> None:
    if (plan, kind) in _LOGGED:
        return
    _LOGGED.add((plan, kind))
    logger.warning("gitlab issues sync failed", extra={"error_kind": kind})


def _sync(event: dict, plan: str, event_type: object, story_key: object) -> None:
    from pipeline import manifest_source
    from pipeline.actor import bind_namespace
    from pipeline.ci import context_from_manifest
    from pipeline.settings_store import effective_setting

    binding = (
        bind_namespace(event["namespace"]) if "namespace" in event else nullcontext()
    )
    with binding:
        manifest = manifest_source.read_plan_manifest(plan, fallback_on_error=True)
        if manifest is None:
            return
        stories = manifest.get("stories")
        if not isinstance(stories, dict):
            return
        context = context_from_manifest(manifest)
        setting = effective_setting(
            "gitlab_issues",
            namespace=context.namespace,
            team=context.team,
            repo=context.repo,
        )["value"]
        if not isinstance(setting, dict) or setting.get("enabled") is not True:
            return
        iid = _issue_iid(plan, setting)
        if iid is None:
            return
        client = _client_for(context.namespace, setting)
        if client is None:
            return
        _run(client, iid, event_type, story_key, _redacted_stories(stories))


def _issue_iid(plan: str, setting: dict) -> int | None:
    """The issue iid named by ``plan``, when its project is this team's project."""
    from pipeline.gitlab_issues_intake import _project_path

    match = _PLAN_RE.fullmatch(plan)
    repo_url = setting.get("repo_url")
    if match is None or not isinstance(repo_url, str):
        return None
    project = _project_path(repo_url)
    if project is None or project.rsplit("/", 1)[-1] != match["repo"]:
        return None
    return int(match["number"])


def _client_for(namespace: str, setting: dict) -> GitLabIssuesClient | None:
    """The client for the team's project, or None when its origin is not the project's host."""
    from pipeline.gitlab_issues_intake import _netloc, _project_path

    repo_url = setting["repo_url"]
    origin = origin_for(namespace)
    project = _project_path(repo_url)
    if project is None or _netloc(repo_url) != _netloc(origin):
        return None
    token_source = token_source_for(namespace, setting.get("token_ref", ""))
    return GitLabIssuesClient(origin, project, token_source)


def _redact(value: object) -> object:
    """Replace token-shaped text. A value that is not text passes through unchanged."""
    if not isinstance(value, str):
        return value
    return _TOKEN_RE.sub(REDACTED, value)


def _redacted_stories(stories: dict) -> dict:
    """The stories with token-shaped text in their keys and summaries replaced."""
    redacted = {}
    for key, story in stories.items():
        if isinstance(story, dict):
            story = {**story, "summary": _redact(story.get("summary"))}
        redacted[_redact(key)] = story
    return redacted


def _run(
    client, iid: int, event_type: object, story_key: object, stories: dict
) -> None:
    if event_type == GUIDANCE_RESOLVED_EVENT:
        _answer_guidance(client, iid)
        return
    notes = client.list_notes(iid, MAX_LIST_RESULTS)
    _write_checklist(client, iid, notes, stories)
    if event_type == "parked":
        text = PARKED_COMMENT.format(story=clean_text(_redact(story_key)))
        _add_once(client, iid, notes, text)
    elif event_type == "story_done" and all_done(stories):
        _finish_once(client, iid, notes)


def _answer_guidance(client, iid: int) -> None:
    """Take the guidance label off and say the plan awaits approval, once.

    The note is the marker: a replay finds it and changes nothing. The label
    is checked first, so a label already removed by a person is not a failure.
    """
    from pipeline.github_issues_intake import NEEDS_GUIDANCE_LABEL, _label_names

    notes = client.list_notes(iid, MAX_LIST_RESULTS)
    if has_comment(notes, GUIDANCE_RESOLVED_COMMENT):
        return
    if NEEDS_GUIDANCE_LABEL in _label_names(client.get_issue(iid)):
        client.remove_label(iid, NEEDS_GUIDANCE_LABEL)
    client.add_note(iid, GUIDANCE_RESOLVED_COMMENT)


def _write_checklist(client, iid: int, notes: list[dict], stories: dict) -> None:
    body = checklist_body(stories)
    for note in notes:
        if isinstance(note.get("body"), str) and note["body"].startswith(MARKER):
            if note["body"] != body:
                client.update_note(iid, note["id"], body)
            return
    client.add_note(iid, body)


def _add_once(client, iid: int, notes: list[dict], text: str) -> None:
    if not has_comment(notes, text):
        client.add_note(iid, text)


def _finish_once(client, iid: int, notes: list[dict]) -> None:
    if not has_comment(notes, DONE_COMMENT):
        client.add_labels(iid, [DONE_LABEL])
        client.add_note(iid, DONE_COMMENT)
