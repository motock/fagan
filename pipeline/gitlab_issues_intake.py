"""Plan the GitLab issues labelled for Fagan.

Called once per scheduler tick. Off unless ``PIPELINE_GITLAB_ISSUES_ENABLED``
is exactly ``1``, read on every call. Intake also requires the plan-approval
gate (``PIPELINE_PLAN_APPROVAL``) to be on and refuses to run otherwise, for
the reasons the GitHub intake gives. For each team whose ``gitlab_issues`` is
enabled, and whose ``jira_board`` and ``github_issues`` are not (a team has one
ticketing provider), up to 5 open issues carrying the team's label and neither
Fagan label are decomposed, saved and ingested as the plan
``gl-<project name>-<iid>``. Issue text reaches the decomposer only and is never
logged. The planning helpers are the GitHub intake's; this module only wires
the GitLab client, the origin check and the ``iid`` into them.
"""

from __future__ import annotations

import logging
import os
from typing import Any
from urllib.parse import urlsplit

from pipeline.actor import bind_namespace, current_namespace
from pipeline.github_issues_intake import (
    DEFAULT_POLL_SECONDS,
    FAILED_COMMENT,
    FAILED_LABEL,
    GUIDANCE_COMMENT,
    MAX_ISSUES_PER_RUN,
    NEEDS_GUIDANCE_LABEL,
    PLANNED_COMMENT,
    PLANNED_LABEL,
    _label_names,
    plan_link,
    plan_story,
    raise_issue_guidance,
    request_text,
)
from pipeline.gitlab_issues_client import (
    MAX_LIST_RESULTS,
    GitLabIssuesClient,
    GitLabIssuesError,
    origin_for,
    token_source_for,
)
from pipeline.live_ref import LiveRef
from pipeline.plan_approval import approval_enabled
from pipeline.store_namespaces import namespaces_with_plans, namespaces_with_settings

logger = logging.getLogger("pipeline.gitlab_issues_intake")

ENABLE_ENV = "PIPELINE_GITLAB_ISSUES_ENABLED"
ENABLED_VALUE = "1"
PLAN_PREFIX = "gl-"
# Kinds that end a team's run: the credential, the quota, or the service is the
# problem for every issue of that team, so the rest of the run would fail too.
_STOP_KINDS = frozenset({"auth", "rate_limited", "unavailable"})

# The store is resolved per access, through the same ``pipeline.server`` binding
# the settings resolver reads, so the intake sees what the rest of the pipeline sees.
_store = LiveRef("_store")

# Last run per (namespace, team), in memory: a restart polls once immediately.
_LAST_RUN: dict[tuple[str, str], float] = {}


def run_gitlab_issues_intake(now: float) -> dict[str, int]:
    """Plan the labelled GitLab issues for every enabled team. Returns outcome counts.

    Returns ``{}`` without reading settings or opening a connection unless
    ``PIPELINE_GITLAB_ISSUES_ENABLED`` is exactly ``1``.
    """
    if os.environ.get(ENABLE_ENV) != ENABLED_VALUE:
        return {}
    if not _approval_gate_on():
        logger.warning("gitlab issues intake skipped: plan approval gate is off")
        return {}
    counts = {"planned": 0, "existing": 0, "failed": 0}
    records = _store.records()
    namespaces = {
        current_namespace(),
        *namespaces_with_plans(records),
        *namespaces_with_settings(records),
    }
    for namespace in sorted(namespaces):
        try:
            with bind_namespace(namespace):
                _run_namespace(namespace, now, counts)
        except Exception as exc:  # noqa: BLE001 - one namespace never stops the others
            logger.warning(
                "gitlab issues intake failed for namespace",
                extra={"namespace": namespace, "error_type": type(exc).__name__},
            )
    return counts


def _approval_gate_on() -> bool:
    """Fail closed: an unrecognised approval setting counts as off."""
    try:
        return approval_enabled()
    except ValueError:
        return False


def _run_namespace(namespace: str, now: float, counts: dict[str, int]) -> None:
    records = _store.records()
    for record in records.list_settings(namespace):
        if record.get("scope") != "team" or record.get("repo") != "":
            continue
        values = record.get("values") or {}
        setting = values.get("gitlab_issues")
        if not isinstance(setting, dict) or setting.get("enabled") is not True:
            continue
        team = record["scope_id"]
        if _enabled(values, "jira_board") or _enabled(values, "github_issues"):
            _skip_team(namespace, team, "both_configured")
            continue
        try:
            _run_team(
                namespace, team, setting, now, counts, setting.get("configured_by")
            )
        except Exception as exc:  # noqa: BLE001 - one team never stops the others
            logger.warning(
                "gitlab issues intake failed for team",
                extra={
                    "namespace": namespace,
                    "team": team,
                    "error_type": type(exc).__name__,
                },
            )


def _enabled(values: dict[str, Any], name: str) -> bool:
    setting = values.get(name)
    return isinstance(setting, dict) and setting.get("enabled") is True


def _run_team(
    namespace: str,
    team: str,
    setting: dict[str, Any],
    now: float,
    counts: dict[str, int],
    configured_by: object,
) -> None:
    slot = (namespace, team)
    last = _LAST_RUN.get(slot)
    poll = setting.get("poll_seconds", DEFAULT_POLL_SECONDS)
    if last is not None and now - last < poll:
        return
    _LAST_RUN[slot] = now

    repo_url = setting["repo_url"]
    project = _project_path(repo_url)
    if project is None:
        _skip_team(namespace, team, "invalid_repo_url")
        return
    origin = origin_for(namespace)
    if _netloc(repo_url) != _netloc(origin):
        _skip_team(namespace, team, "host_mismatch")
        return
    try:
        token_source = token_source_for(namespace, setting.get("token_ref", ""))
    except ValueError:
        _skip_team(namespace, team, "invalid_token_ref")
        return
    try:
        client = _make_client(origin, project, token_source)
    except ValueError:
        # The client refuses an origin off the allow-list or a malformed project.
        _skip_team(namespace, team, "host_not_allowed")
        return

    try:
        issues = client.list_open_issues(setting["label"], MAX_LIST_RESULTS)
    except GitLabIssuesError as exc:
        _stop_team(team, exc)
        return
    # GitLab's query already leaves out the Fagan labels; the same check here
    # keeps the rule with the query, and only the first MAX_ISSUES_PER_RUN
    # unmarked issues are planned.
    pending = [issue for issue in issues if not _is_marked(issue)]
    repo = project.rsplit("/", 1)[-1]
    for issue in pending[:MAX_ISSUES_PER_RUN]:
        try:
            _intake_issue(
                client, issue, team, repo_url, project, repo, counts, configured_by
            )
        except GitLabIssuesError as exc:
            if exc.kind in _STOP_KINDS:
                _stop_team(team, exc)
                return
            logger.warning(
                "gitlab write failed",
                extra={"team": team, "error_kind": exc.kind},
            )


def _project_path(repo_url: str) -> str | None:
    """The ``<group>/<project>`` path of a ``https://<host>/<group>/<project>`` URL."""
    parts = urlsplit(repo_url).path.strip("/").split("/")
    if len(parts) != 2 or not all(parts):
        return None
    return "/".join(parts)


def _netloc(url: str) -> str:
    """The host and port of ``url``, lower-cased. Userinfo stays in it, so it never matches."""
    return urlsplit(url).netloc.lower()


def _make_client(origin: str, project: str, token_source: Any) -> GitLabIssuesClient:
    return GitLabIssuesClient(origin, project, token_source)


def _is_marked(issue: dict[str, Any]) -> bool:
    return bool(_label_names(issue) & {PLANNED_LABEL, FAILED_LABEL})


def _skip_team(namespace: str, team: str, reason: str) -> None:
    """Identifiers and the reason only: never the repository, token or issue text."""
    logger.warning(
        "gitlab issues team skipped",
        extra={"namespace": namespace, "team": team, "reason": reason},
    )


def _stop_team(team: str, exc: GitLabIssuesError) -> None:
    logger.warning(
        "gitlab issues team run stopped",
        extra={"team": team, "error_kind": exc.kind},
    )


def _intake_issue(
    client: GitLabIssuesClient,
    issue: dict[str, Any],
    team: str,
    repo_url: str,
    project: str,
    repo: str,
    counts: dict[str, int],
    configured_by: object,
) -> None:
    iid = issue.get("iid")
    if isinstance(iid, bool) or not isinstance(iid, int) or iid < 1:
        logger.warning("gitlab issue skipped: malformed iid", extra={"team": team})
        return
    plan_name = f"{PLAN_PREFIX}{repo}-{iid}"
    if _store.records().get_manifest(current_namespace(), plan_name) is not None:
        client.add_labels(iid, [PLANNED_LABEL])
        counts["existing"] += 1
        return

    text = request_text(issue, body_key="description")
    try:
        story_count, questions = plan_story(
            plan_name, text, team, repo_url, configured_by
        )
    except Exception as exc:  # noqa: BLE001 - any decompose/save/ingest failure parks the issue
        logger.warning(
            "gitlab issue could not be planned",
            extra={"issue": iid, "team": team, "error_type": type(exc).__name__},
        )
        client.add_labels(iid, [FAILED_LABEL])
        client.add_note(iid, FAILED_COMMENT)
        counts["failed"] += 1
        return

    needs_guidance = bool(questions) and raise_issue_guidance(
        plan_name, "gitlab", f"{project}#{iid}", iid, questions, text
    )
    if needs_guidance:
        client.add_labels(iid, [PLANNED_LABEL, NEEDS_GUIDANCE_LABEL])
        note = GUIDANCE_COMMENT.format(count=story_count, questions=len(questions))
    else:
        client.add_labels(iid, [PLANNED_LABEL])
        note = PLANNED_COMMENT.format(count=story_count)
    client.add_note(iid, note, link=plan_link(plan_name))
    counts["planned"] += 1
