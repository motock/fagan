"""The decision, review, merge and plan-control MCP tools, moved verbatim
from pipeline/server.py (line-count target).

They are plain functions here: pipeline.server registers each one on its own
FastMCP instance (``mcp.tool()(fn)``, which returns ``fn`` itself) and
re-exports every tool name, so p.request_decision is still the registered
object. Keeping the registration in pipeline.server means this module never
imports the server at import time and can be imported cold. _service resolves
through pipeline.server at call time, so tests patching pipeline.server._service
keep landing.
"""

import os
import re
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from . import audit, audit_anchor, security_audit
from . import unpark as unpark_module
from .decision_record_tool import record_decision
from .manifest_revision import StaleManifestError
from .module_ref import _ModuleRef
from .plan_guidance_tool import resolve_plan_guidance
from .unpark import (
    _VALID_STATUSES,
    UNPARKABLE_FIELDS,
    AgentRunningError,
    _derive_human_action,
    _validate_added_files,
    refuse_if_agent_running,
    reset_triage_for_fix,
)

_service = _ModuleRef("pipeline.server", "_service")
_store = _ModuleRef("pipeline.server", "_store")


def approve_plan(plan_name: str):
    """Approve a plan.

    Fail-closed: when plan approval is disabled the request is skipped and
    nothing is approved. Self-approval is permitted and recorded.
    """
    return _service.approve_plan(plan_name)


def reject_plan(plan_name: str, reason: str = ""):
    """Reject a plan.

    Fail-closed: when plan approval is disabled the request is skipped and
    nothing is rejected. Self-approval is permitted and recorded.
    """
    return _service.reject_plan(plan_name, reason)


def request_decision(
    plan_name: str,
    story_key: str,
    question: str,
    options: list[str],
    context: str = "",
) -> dict[str, Any] | str:
    """
    Escalate a blocking decision to the overlord, which rules on the user's
    behalf per the decision policy. The ruling is appended to the plan's
    decisions log (audit trail, readable via list_decisions) and returned.

    plan_name: the plan's name this story belongs to.
    story_key: the story's key within that plan's manifest — the story
        that's actually blocked.
    question: the specific question you need answered, stated so a ruling
        of "pick one of these options" fully resolves it.
    options: the mutually exclusive choices the overlord may rule between,
        as plain strings (e.g. ["hand-roll a parser", "add a dependency"]).
        Not free text — the ruling should select one of these verbatim.
    context: optional — anything the overlord needs to rule correctly that
        isn't in `question` itself (constraints, tradeoffs you've already
        found, why the choice matters). Defaults to empty; provide it
        whenever the bare question is ambiguous without it.

    On success returns a dict with at least "ruling" (the chosen option's
    text), "rationale", "risk", "tier", "action", and "notify_user" — act on
    "ruling", not on your own preference. Call this from a story agent when
    you are blocked on a choice the user would normally make; do not guess.

    Fails open: if the overlord backend errors, the story is parked for a
    human and a single-line escalation message (a plain string, not the
    dict above) is returned instead of raising — check whether the return
    value is a str before reading dict keys off it.
    """
    return _service.request_decision(
        plan_name,
        story_key,
        question,
        options,
        context,
    )


def export_plan(plan_name: str) -> dict[str, Any]:
    """
    Export a plan's document, rendered from its ingested manifest.

    Returns the plan document in the same shape `save_plan` accepts -
    `{"repo_root", "role_config", "team", ["repo_url", "preflight_override",]
    "epics": [{"summary", "stories": [...]}]}` - with each story's key,
    summary, description, agent_instructions, dependencies, persona, model,
    acceptance, risk, backend, tdd_split and (when set) files and
    blocked_by. Dependencies are the plan's own story keys, not the
    ticketing provider's issue ids, so the export can be edited and
    re-ingested as a plan.

    This is a render, not a stored copy (ADR 0012 decision 5: the document
    is rendered from the manifest when an export is wanted). Runtime state -
    status, attempts, pr_url, worktree, review verdicts and scores, logs,
    approvals, owner, delegates, ingest provenance - is never exported; it
    is not part of the plan. A plan that was never ingested answers
    `{"ok": false, "error": "Plan not found"}`, and a plan the caller may
    not see gets that same reply from the transport's plan-scoped check, so
    the tool is no existence oracle.

    plan_name: the plan's name, as passed to `save_plan`/`ingest_plan` and as
        returned by `list_plans`.

    Use this to review what a plan actually says, to hand it to another
    tool or person, or as the starting point for a revised plan.
    """
    return _service.export_plan(plan_name)


def list_decisions(plan_name: str) -> list[dict]:
    """
    Return the overlord's decision log for a plan: every ruling ever made
    by request_decision on this plan, oldest first, as an audit trail.
    Read-only — makes no changes to the plan or any story.

    plan_name: the plan's name, as returned by list_plans or passed to
        save_plan/ingest_plan.

    Each entry corresponds one-to-one with a prior request_decision call
    and carries at least the story_key, question, the ruling made, and a
    timestamp. Returns an empty list if the plan has no decisions logged
    yet — this is normal for a plan with no blocked stories, not an error.

    Call this to check for precedent before escalating a similar decision
    with request_decision, or when a human wants to review what the
    overlord has ruled on so far for a plan.
    """
    return _service.list_decisions(plan_name)


def review_story(
    plan_name: str, story_key: str, force: bool = False
) -> dict[str, Any]:
    """
    Run the code-reviewer persona over a dispatched story's branch. On APPROVE,
    open a PR via gh and set status to pr_open; otherwise set status to
    changes_requested. Does not merge — merge is the overlord's decision.

    Only reviewable when story["status"] == "tests_passed" - any other status
    (a stale/duplicate call, e.g. a second tick racing an already-merged
    story) is a no-op skip; see README.md's "Review & merge" section.

    force (default false) is the explicit, audited way to re-run a review the
    unchanged-since-last-review skip would otherwise decline: it clears the
    story's last-reviewed markers (last_reviewed_sha, the reviewing-logic
    fingerprint and skip_notified_sha) so the review actually runs, and records
    one story:force_review audit entry. The first review after a force has no
    last_reviewed_sha and is therefore a first-style full-branch review of HEAD,
    not a since_sha rework diff. It refuses (changing nothing) while a detached
    review job holds the story, and for any status but tests_passed; it never
    merges anything, and it leaves review_verdict, review_feedback and the
    rework budget alone, so a forced review counts against that budget like any
    other.
    """
    return _service.review_story(plan_name, story_key, force=force)


def advance_pipeline(plan_name: str) -> dict[str, Any]:
    """
    Run one orchestration tick: dispatch every ready story (deps satisfied),
    advance finished stories through test -> review -> PR, and adjudicate merges
    against the risk threshold. Idempotent; designed to be called repeatedly by
    a scheduler (/loop or cron). In PIPELINE_AUTONOMY=dry-run it plans and logs
    only, taking no actions.

    Honors a per-backend resource gate: dispatch and review are gated
    independently by their own backend's resource_status() (see
    _role_resource_ok). If the dispatch backend is gated, in-progress stories
    are interrupted (checkpointed, resumable) and no new dispatch starts; if
    the review backend is gated, review is deferred. Each is independent, so a
    Claude usage pause no longer freezes local-backed dispatch. Merge
    adjudication always runs (no model usage). "interrupted" stories are
    dispatch-eligible like "todo" ones, so they resume automatically once the
    dispatch backend frees up.

    Also honors MAX_CONCURRENT_AGENTS: dispatch is capped to the number of
    free slots remaining (limit minus agents already in_progress across all
    plans), so a tick never starts more agents than the configured ceiling.
    Stories left undispatched this tick stay "todo"/"interrupted" and are
    picked up on a later tick as slots free up.

    Skips entirely (returns {"ok": True, "skipped": "locked"}) if another
    tick for this same plan is already running - see _plan_lock.
    """
    return _service.advance_pipeline(plan_name)


def approve_merge(plan_name: str, story_key: str, wait: bool = False) -> dict[str, Any]:
    """
    Approve a reviewed story's merge and return. This records the human's
    approval; the scheduler then lands the story (rebase, push, CI, re-verify,
    merge) on a later tick. The call does not wait for the merge.

    plan_name: the plan's name, as returned by list_plans or passed to
        save_plan/ingest_plan.
    story_key: the story's key within that plan's manifest. Must currently
        be "parked" or "pr_open" with review_verdict == "APPROVE". Any other
        state answers {"ok": False, "error": ...} and stamps nothing. A story
        already done answers {"ok": True, "status": "done"}.
    wait: default False. With True the call polls, with no lock held, until
        the story lands, the approval is voided, or the CI budget runs out.
        Landed: {"ok": True, "story_key", "status": "done"}. Voided:
        {"ok": False, "error", "reason"}. Timed out: {"ok": True,
        "status": "merging", "timed_out": True}.

    Success without wait: {"ok": True, "status": "merging", "story_key",
    "approved_sha"}. A paused plan also answers "paused": True, and nothing
    lands until the plan is resumed.

    To see the outcome, read the story's status, call get_story_events for the
    story, or watch for a merge_approval_voided event. A voided approval means
    a gate failed (CI, rebase, push, re-verify or the merge itself); the story
    keeps the status that gate left it with, and a new approve_merge call
    stamps a fresh approval.

    The approval covers the head the review graded. A commit pushed to the
    branch after the approval voids it.
    """
    return _service.approve_merge(plan_name, story_key, wait=wait)




def pause_plan(plan_name: str) -> dict[str, Any]:
    """
    Stop advance_pipeline/advance_all_plans from touching this one plan -
    no new dispatch, review, or merge - while leaving every other ingested
    plan's scheduler ticks unaffected. Any story currently in_progress is
    interrupted (checkpointed and left resumable) so a paused plan isn't
    quietly burning usage in the background. Resume with resume_plan.
    """
    return _service.pause_plan(plan_name)


def resume_plan(plan_name: str) -> dict[str, Any]:
    """Clear a pause set by pause_plan so this plan's stories are eligible
    for dispatch/review/merge on the next advance_pipeline tick again."""
    return _service.resume_plan(plan_name)


def advance_all_plans() -> dict[str, Any]:
    """
    Run advance_pipeline on every plan that has been ingested (has a
    manifest), keyed by plan name. Plans saved but not yet ingested (no
    manifest) are skipped. Intended for a recurring scheduler (cron/launchd
    or /loop) so newly ingested plans are picked up automatically with no
    hardcoded plan name to maintain.

    NOTE on zombie reaping: the per-plan advance_pipeline polling phase
    already handles dead-pid in_progress stories via check_story_status
    (which falls through to test-running on dead pids). Running an external
    reap pass BEFORE the polling would clobber that and silently leave
    stories re-dispatching forever without ever running the test
    (manifest observation 2026-06-28: 3 e2e stories hit dispatch_attempts=
    MISSING because the reap ate the polling opportunity). The reap helper
    _reap_zombie_in_progress_stories is kept for callers that need a
    one-shot cleanup (e.g. tests, ops CLI) but is NOT wired in here.
    """
    return _service.advance_all_plans()


def record_security_audit(repo_root: str, sha: str | None = None) -> dict[str, Any]:
    """Record that a repository was security-audited at a given commit.

    Parameters:
        repo_root: Absolute path to an existing directory containing the git repo.
        sha: Optional 4-64 hex-character commit id. Defaults to HEAD.

    Returns:
        On success, ``{"ok": True, "repo_root": ..., "last_audited_sha": ...,
        "last_audited_at": ...}``. On failure, ``{"ok": False, "error": ...}``.
    """
    if not isinstance(repo_root, str) or not os.path.isabs(repo_root) or not os.path.isdir(repo_root):
        return {"ok": False, "error": f"repo_root must be an absolute path to an existing directory: {repo_root!r}"}
    if sha is not None and (not isinstance(sha, str) or not re.fullmatch(r"[0-9a-fA-F]{4,64}", sha)):
        return {"ok": False, "error": f"sha must be 4-64 hex characters: {sha!r}"}
    from .authorization import refusal_for_host_config
    # The audit record silences the periodic security-audit reminder for this
    # repository, so writing one is a host-scoped config write: decided before
    # any state is touched or any caller-supplied path reaches a subprocess.
    refusal = refusal_for_host_config("config:write", "the security-audit record")
    if refusal is not None:
        return refusal
    target = sha if sha is not None else "HEAD"
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", f"{target}^{{commit}}"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "error": f"could not resolve sha {target!r}: {exc}"}
    if proc.returncode != 0:
        return {"ok": False, "error": f"could not resolve sha {target!r}"}
    full_sha = proc.stdout.strip()
    state = security_audit.record_audit(_store.records(), repo_root, full_sha, datetime.now(UTC))
    return {"ok": True, **state}


def verify_audit() -> dict[str, Any]:
    """Verify every audit chain and report where each one first breaks.

    Read-only: nothing is appended, rewritten or repaired. The answer is
    ``{"ok": True, "plans": {<plan>: None | <bad seq>}, "host": None | <bad
    seq>}``. A plan appears only when the audit log knows the chain; the value
    is the ``seq`` of its first altered record, or ``None`` when it is intact.
    The host-scoped chain — events with no plan to belong to, such as a host
    config write — is verified the same way and reported under ``host``.

    A chain with no externally recorded head cannot prove that trailing records
    were not removed, so truncation of the tail verifies intact. When
    ``PIPELINE_AUDIT_ANCHOR`` names a sink, the answer gains an ``anchor``
    mapping from the same chain names to this tool's tamper verdict for each
    one, which is what catches a cut tail. If the anchor log itself cannot be
    read, that mapping holds a single ``*`` entry with an ``anchor log
    unreadable`` verdict: the anchors are unknown, so no chain is reported
    clean.
    """
    plans, host = audit.verify_audit_log()
    result: dict[str, Any] = {"ok": True, "plans": plans, "host": host}
    if os.environ.get(audit_anchor.PIPELINE_AUDIT_ANCHOR, "").strip():
        result["anchor"] = audit_anchor.anchor_report()
    return result


#: Longest note ``unblock_story`` appends to a story's brief.
UNBLOCK_NOTE_MAX_CHARS = 8000

#: Result code for an unblock that leaves ``review_story`` nothing to review.
UNCHANGED_REVIEW_HINT = "unchanged_since_last_review"


def _has_note(note: str | None) -> bool:
    """True when ``note`` carries text: a blank note changes no brief."""
    return note is not None and note.strip() != ""


def _unblock_refusal(reason: str) -> dict[str, Any]:
    """A refusal that names the problem class, never the refused value."""
    return {"ok": False, "error": reason}


def _agent_running_refusal(plan_name: str, story_key: str) -> dict[str, Any]:
    """The ``agent_running`` refusal, with a retry hint when another instance recorded the agent.

    A pid recorded by another instance counts as running until that instance is
    judged gone, which takes the watch's grace; the hint tells the caller how
    long to wait before calling again. Any failure to read the story keeps the
    plain refusal.
    """
    from . import instance_heartbeat, process_liveness
    from .checkpoint import OWNED_BY_ANOTHER_INSTANCE

    refusal: dict[str, Any] = {"ok": False, "error": "agent_running"}
    try:
        story = ((_store.get_manifest(plan_name) or {}).get("stories") or {}).get(story_key) or {}
        if process_liveness.may_signal(story.get("pid_instance")):
            return refusal
    except Exception:  # noqa: BLE001 - the hint is optional; the refusal itself must still be returned
        return refusal
    return {
        **refusal,
        "reason": OWNED_BY_ANOTHER_INSTANCE,
        "retry_after_seconds": instance_heartbeat.grace_seconds(),
    }


def _validate_unblock_arguments(
    clear_fields: list[str],
    status: str | None,
    add_files: list[str] | None,
    note: str | None,
) -> dict[str, Any] | None:
    """Return a value-free refusal for a malformed request, or ``None``."""
    if not isinstance(clear_fields, list) or not all(
        isinstance(name, str) for name in clear_fields
    ):
        return _unblock_refusal("clear_fields must be a list of field names")
    if any(name not in UNPARKABLE_FIELDS for name in clear_fields):
        return _unblock_refusal(
            f"a clear_fields entry is not clearable: only {sorted(UNPARKABLE_FIELDS)} may be cleared"
        )
    if status is not None and not isinstance(status, str):
        return _unblock_refusal(
            f"invalid status: must be one of {sorted(_VALID_STATUSES)}"
        )
    if status is not None and status not in _VALID_STATUSES:
        return _unblock_refusal(
            f"invalid status: must be one of {sorted(_VALID_STATUSES)}"
        )
    if add_files is not None:
        if not isinstance(add_files, list):
            return _unblock_refusal("add_files must be a list of paths")
        try:
            _validate_added_files(add_files)
        except ValueError as exc:
            return _unblock_refusal(str(exc).replace("--add-files", "add_files"))
    if note is not None and (
        not isinstance(note, str) or len(note) > UNBLOCK_NOTE_MAX_CHARS
    ):
        return _unblock_refusal(
            f"note must be a string of at most {UNBLOCK_NOTE_MAX_CHARS} characters"
        )
    return None


def unpark_story(
    plan_name: str,
    story_key: str,
    fields: list[str],
    status: str | None = None,
    *,
    add_files: list[str] | tuple[str, ...] = (),
    note: str | None = None,
) -> dict[str, Any]:
    """Apply an unblock to the manifest while the caller holds the plan lock.

    The in-transaction half of :func:`pipeline.unpark.unpark_story`: the same
    edits, made through the store the caller already has a transaction open on.
    Nothing here builds a store or enters a transaction, because
    :func:`unblock_story` holds the plan lock around this call -- on a store
    whose lock is per session (the configured Postgres store) a second
    transaction would be a second session whose lock attempt fails while the
    first still holds it, and every unblock would fail.

    ``note`` is appended to the story's brief in the same save as the cleared
    fields, so the brief and the clear are written together or not at all.

    It is the name :func:`unblock_story` resolves its manifest edit through, so
    the tool and the unblock keep one seam; ``pipeline.unpark.unpark_story`` -- the
    locked entry point the CLI uses -- is never called from here.

    Returns the resolution record :func:`pipeline.unpark.unpark_story` returns,
    without ``human_action`` overrides: the caller is always a person here.
    """
    manifest = _store.get_manifest(plan_name)
    story = manifest["stories"].get(story_key)
    if story is None:
        raise KeyError("no such story")
    refuse_if_agent_running(story, status)
    prior_status = story.get("status")
    # Dedupe while preserving order: a repeated name would otherwise be deleted
    # twice and raise KeyError on the second `del`.
    cleared = list(dict.fromkeys(field for field in fields if field in story))
    for field in cleared:
        del story[field]
    declared = story.get("files") or []
    files_added = [
        path for path in _validate_added_files(list(add_files)) if path not in declared
    ]
    if files_added:
        story["files"] = [*declared, *files_added]
    reset_triage_for_fix(
        story, cleared, has_note=_has_note(note), files_added=files_added
    )
    # A story unblocked to pr_open re-enters the merge gate, which counts from the
    # stored attempts; a stale cap would fail its next try at once.
    if status == "pr_open" and "merge_attempts" in story:
        del story["merge_attempts"]
        cleared.append("merge_attempts")
    if status is not None:
        story["status"] = status
    if _has_note(note):
        story["agent_instructions"] = (
            f"{story.get('agent_instructions') or ''}\n\n{note}".lstrip("\n")
        )
    _store.save_manifest(plan_name, manifest)
    return {
        "plan": plan_name,
        "story": story_key,
        "cleared": sorted(cleared),
        "status": status,
        "new_status": story.get("status"),
        "files_added": files_added,
        "human_action": _derive_human_action(files_added, prior_status, status),
    }


def _review_hint(plan_name: str, story_key: str) -> dict[str, str]:
    """``review_hint`` when the story is waiting on a branch that has not moved.

    A ``tests_passed`` story that keeps its ``last_reviewed_sha`` is declined by
    ``review_story`` until HEAD moves. The hint is a fixed code only: nothing
    about the sha or the brief is returned, and it is never recorded.
    """
    story = _store.get_manifest(plan_name)["stories"].get(story_key) or {}
    if story.get("status") == "tests_passed" and story.get("last_reviewed_sha"):
        return {"review_hint": UNCHANGED_REVIEW_HINT}
    return {}


def unblock_story(
    plan_name: str,
    story_key: str,
    clear_fields: list[str],
    status: str | None = None,
    add_files: list[str] | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    """Unblock a parked story, recording the manual intervention.

    Authorized like set_story_status (``story:patch``: the plan's owner, a
    delegate or a team approver). Clears the named retry/review fields, optionally sets
    ``status`` and appends ``add_files`` to the story's ``files``, exactly as
    ``python -m pipeline.unpark`` does, and records the caller as the human
    action. All of it happens under the plan lock.

    plan_name / story_key: the parked story.
    clear_fields: names to delete; only the retry counters and review records
        in pipeline.unpark.UNPARKABLE_FIELDS are accepted.
    status: one of the statuses the pipeline assigns (default: unchanged).
    add_files: repo-relative production paths (no leading '/', no backslash,
        no NUL, no '..') appended to the story's files.
    note: up to 8000 characters appended to the story's agent_instructions.
        It is written together with the unblock notice, or not at all.

    A non-empty note or a newly added file also deletes triage_attempts and
    triage_actions, so the triage loop-breaker starts again. Setting ``status``
    to ``pr_open`` also clears the merge attempt counter (``merge_attempts``).

    Changing the brief or files resets the plan's approval exactly as
    patch_story does; the result says so with ``approval_reset``. A refused
    value is never echoed. If the plan lock is busy the result carries
    ``skipped: "locked"`` and ``retry_after_seconds``: call again.

    A story sent to ``tests_passed`` whose ``last_reviewed_sha`` is kept will
    not be re-reviewed until its branch moves; clear ``last_reviewed_sha`` in
    the same call or use ``review_story(force=True)``.

    Setting ``status`` to ``todo``, ``interrupted``, ``changes_requested`` or
    ``tests_passed`` while the story's recorded agent still runs in its
    worktree is refused with ``agent_running`` and nothing is written: call
    interrupt_story first. A note or added files are accepted regardless.
    A reply with ``retry_after_seconds`` means the agent was recorded by another
    instance that is not yet judged gone; call again after that many seconds.
    """
    from .authorization import authorize
    from .parsers import _validate_key

    try:
        _validate_key(plan_name)
        _validate_key(story_key)
    except ValueError:
        return _unblock_refusal("invalid plan_name or story_key")
    refusal = authorize("story:patch", plan_name=plan_name, story_key=story_key)
    if refusal is not None:
        return refusal
    refusal = _validate_unblock_arguments(clear_fields, status, add_files, note)
    if refusal is not None:
        return refusal

    return _retry_once_on_stale(
        lambda: _unblock_under_lock(
            plan_name, story_key, clear_fields, status, add_files, note
        )
    )


def retry_parked_story(plan_name: str, story_key: str) -> dict[str, Any]:
    """Send a parked story back to the scheduler: clear its park records, set it interrupted.

    Authorized as ``story:patch``. A story that is not parked is refused with
    ``not_parked`` and nothing is written. The brief is not touched, so the
    plan's approval is kept. While the story's recorded agent still runs it is
    refused with ``agent_running``: call interrupt_story first.
    """
    from .authorization import authorize
    from .parsers import _validate_key

    try:
        _validate_key(plan_name)
        _validate_key(story_key)
    except ValueError:
        return _unblock_refusal("invalid plan_name or story_key")
    refusal = authorize("story:patch", plan_name=plan_name, story_key=story_key)
    if refusal is not None:
        return refusal
    manifest = _store.get_manifest_or_none(plan_name)
    story = ((manifest or {}).get("stories") or {}).get(story_key)
    if not isinstance(story, dict):
        return _unblock_refusal("no such story")
    if story.get("status") != "parked":
        return {"ok": False, "error": "not_parked"}
    return _retry_once_on_stale(
        lambda: _unblock_under_lock(
            plan_name, story_key, sorted(UNPARKABLE_FIELDS), "interrupted", None, None
        )
    )


def _retry_once_on_stale(operation: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """Run an operator write; if the plan changed under it, re-read and run it once more.

    A second refusal is reported as ``plan_changed`` so the caller re-reads the
    plan itself. Nothing is written by a refused attempt, so the retry starts
    from the stored copy.
    """
    try:
        return operation()
    except StaleManifestError:
        pass
    try:
        return operation()
    except StaleManifestError:
        return {"ok": False, "error": "plan_changed"}


def _unblock_under_lock(
    plan_name: str,
    story_key: str,
    clear_fields: list[str],
    status: str | None,
    add_files: list[str] | None,
    note: str | None,
) -> dict[str, Any]:
    """The locked part of unblock_story: edit, reset approval, notify. Runs once per attempt."""
    from .actor import actor_id
    from .concurrency import command_lock_wait_seconds
    from .plan_approval import approval_enabled, reset_if_changed

    wait_seconds = command_lock_wait_seconds()
    with _store.transaction(plan_name, wait_seconds) as acquired:
        if not acquired:
            return {
                "ok": True,
                "skipped": "locked",
                "retry_after_seconds": wait_seconds,
                "reason": "another dispatch/ingest/interrupt is in progress for this plan",
            }
        try:
            # The lock is open here, so the edits happen in this transaction:
            # nothing below builds a store or enters another one.
            result = unpark_story(
                plan_name,
                story_key,
                clear_fields,
                status=status,
                add_files=add_files or (),
                note=note,
            )
        except KeyError:
            return _unblock_refusal("no such story")
        except AgentRunningError:
            return _agent_running_refusal(plan_name, story_key)
        except (ValueError, RuntimeError, OSError) as exc:
            return _unblock_refusal(f"unblock failed: {type(exc).__name__}")
        approval_reset = False
        if approval_enabled():
            manifest = _store.get_manifest(plan_name)
            if reset_if_changed(manifest):
                _store.save_manifest(plan_name, manifest)
                from .plan_approval_notice import notify_approval_event

                notify_approval_event(plan_name, manifest, "plan_pending_approval")
                approval_reset = True
    # Only after the save returns: a failed write must never claim the unblock
    # happened. Resolved through the module so the notice and the resolution
    # record keep the seam pipeline.unpark exposes.
    unpark_module._notify_user(
        plan_name,
        f"manual unblock: cleared {', '.join(result['cleared']) or 'nothing'}"
        + (f"; status -> {status}" if status else ""),
        story_key=story_key,
        severity="warning",
        event="story_unparked_manually",
    )
    unpark_module._record_resolution(
        result, principal=actor_id(), brief_changed=_has_note(note)
    )
    return {
        "ok": True,
        **result,
        "approval_reset": approval_reset,
        **_review_hint(plan_name, story_key),
    }


# The tools this module provides, in registration order. pipeline.server
# iterates this tuple to register each one on its FastMCP instance and to
# re-export it under the same name, so adding a tool here is the only edit
# needed on the server side.
TOOLS = (
    request_decision,
    list_decisions,
    review_story,
    advance_pipeline,
    approve_merge,
    pause_plan,
    resume_plan,
    advance_all_plans,
    record_security_audit,
    approve_plan,
    reject_plan,
    verify_audit,
    record_decision,
    export_plan,
    unblock_story,
    resolve_plan_guidance,
)
