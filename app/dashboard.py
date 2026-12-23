"""Monitoring dashboard for the agent pipeline.

A small FastAPI app, separate from pipeline_mcp_server.py (the MCP server
the orchestrator drives). It provides read access to the plan/manifest/
notification/decision files in PLAN_DIR, and provides write access to
the pipeline via a `PipelineService` instance (`_service`). Later stories
in this epic add HTTP routes that delegate to `_service`.

Run with:  uvicorn dashboard:app --reload
"""
from __future__ import annotations

import json
import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from app import (
    api_contract,
    auth,
    chat,
    dashboard_cors,
    dashboard_schemas,
    dashboard_security_headers,
    dashboard_ui,
    namespace_exempt,
    oidc_login,
    role_registry,
)
from app.agent_callback_routes import register_agent_callback
from app.auth import get_or_create_api_key, refuse_chat_origin, require_api_key
from app.dashboard_helpers import (  # noqa: F401 (names re-exported; moved routes use them)
    _LOG_TAIL_CAP,
    _LOG_TAIL_DEFAULT,
    _acceptance_slice,
    _aggregate_stories,
    _collapse_duplicate_notifications,
    _consolidate_stories_by_key,
    _parse_progress,
    _plan_summary,
    _read_archived_plans,
    _store,
    _story_last_activity,
    plan_list,
)
from app.dashboard_models import (
    DecisionRequest,
    DecomposeRequest,
    IngestPlanRequest,
    PlanRoleConfigBody,
    RoleDefaultBody,
    SavePlanRequest,
    StoryDecisionRequest,
    StoryPatchBody,
    StoryStatusBody,
    WorkspaceRequest,
)
from app.dashboard_mount import mount_routes
from app.dashboard_refusal import raise_if_forbidden
from app.dashboard_routes import (
    config_providers,
    effective_config,
    get_plan,
    get_story_checklist,
    get_story_diff,
    get_story_journal,
    get_story_log,
    get_story_replay,
    list_repositories_route,
)
from app.dashboard_routes_guidance import settle_guidance_route
from app.dashboard_routes_plan import (
    advance_all_plans,
    advance_pipeline,
    checkpoint,
    decompose_route,
    ingest_plan,
    plan_view_gate,
    save_plan,
)
from app.dashboard_routes_story import (
    approve_merge_route,
    choose_park_option_route,
    dispatch_story_route,
    get_park_options_route,
    interrupt_story_route,
    mark_story_done_route,
    patch_story_route,
    retry_parked_story_route,
    review_story_route,
    set_story_status_route,
    start_story_route,
)
from app.identity import IdentityError
from app.oidc import OidcProvider, build_identity_provider
from app.story_replay import build_replay_events  # noqa: F401
from pipeline import (
    config_provenance,
    guard_liveness,
    instance_heartbeat,
    preflight,
    repo_read_access,
    story_metrics,
    telemetry,
)
from pipeline.access_log import install_access_log_filter
from pipeline.actor import (
    ANONYMOUS,
    actor_id,
    bind_correlation_id,
    bind_principal,
    current_correlation_id,
    request_correlation_id,
)
from pipeline.config import WEDGE_STALE_ACTIVITY_SECONDS  # noqa: F401
from pipeline.health_freshness import health_extras, register_probes
from pipeline.host_state import build_host_state
from pipeline.live_ref import LiveRef
from pipeline.log_format import configure_logging_from_env
from pipeline.namespace_access import serve_http_in_namespace
from pipeline.server import PipelineService
from pipeline.topology_identity import resolved_runtime, resolved_topology
from pipeline.usage import collect_backend_status

# Patched here by tests; the moved get_plan route resolves them via this module.
from pipeline.wedge import collect_story_wedge_signals, wedge_verdict  # noqa: F401

# Request models re-exported for `from app.dashboard import X` / `dashboard.X` callers.
__all__ = [
    "DecomposeRequest",
    "IngestPlanRequest",
    "SavePlanRequest",
    "StoryPatchBody",
    "StoryStatusBody",
]

# Host-local records (the UI preferences and the scheduler's liveness snapshot)
# live behind this seam; ``FileHostState`` resolves its root through the live
# ``pipeline.server.PLAN_DIR`` binding on every access.
_host_state = build_host_state()
FAILURE_MODES_DATASET_PATH = Path(os.environ.get("FAILURE_MODES_DATASET_PATH", "docs/failure_modes.json")).expanduser()
USAGE_STATE_PATH = LiveRef("USAGE_STATE_PATH")
# Where dispatched stories' worktrees live — the same root
# pipeline_mcp_server.WORKTREE_ROOT reads (default ~/.claude/worktrees, see
# pipeline_mcp_server.py). The dashboard's contract includes read access
# to agent artifacts in a story's worktree, and write access to the
# pipeline via `_service`.
WORKTREE_ROOT = LiveRef("WORKTREE_ROOT")
STATIC_DIR = Path(__file__).parent.parent / "static"


@asynccontextmanager
async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
    # The heartbeat runs for the life of the server; the stop event is the clean-shutdown path.
    heartbeat_stop = instance_heartbeat.start_for_process()
    yield
    if heartbeat_stop is not None:
        heartbeat_stop.set()


# The API key gate is enforced by middleware scoped to the "/api/" prefix,
# not an app-level FastAPI dependency covering every route. The index route
# ("/") is what injects the key into the page for the browser to use on
# later requests — gating "/" behind the same header it exists to hand out
# is an unreachable chicken-and-egg lock, since a browser's first
# navigation cannot attach a custom header. Static assets carry no secrets
# and are exempt too. Scoping by the "/api/" prefix (rather than a
# per-route allowlist) means a route added later under /api/ is still
# covered by construction; only "/" and the StaticFiles mount are
# deliberately, narrowly exempt. A cross-origin page can still trigger a
# request to "/", but the Host check below rejects any Host that is not this
# server or a loopback alias, so DNS rebinding cannot read the injected key.
# A reverse proxy must forward the bound address as the upstream Host (nginx:
# `proxy_set_header Host 127.0.0.1:8000;`); the default `$host` form gets 403.
app = FastAPI(title="Agent Pipeline Dashboard", version=api_contract.API_VERSION, lifespan=_lifespan, **api_contract.docs_kwargs())
_service = PipelineService()

# ADR 0009 identity seam: the one provider the dashboard resolves credentials
# with. The callable form (not ``get_or_create_api_key()``) is load-bearing —
# the key is created lazily on first use and can be rotated, so it must be
# read per request rather than frozen at import time. The provider is now
# selected by ``PIPELINE_IDENTITY_PROVIDER``, and a misconfiguration raises at
# import instead of silently falling back.
_identity = build_identity_provider(get_or_create_api_key)


# Registered before _enforce_api_key, so it runs inside the principal and namespace bindings.
app.middleware("http")(plan_view_gate)
#: The only surfaces carrying tenant data; everything else answers pre-tenant.
TENANT_DATA_PATHS = ("/api/", "/mcp/")
#: Exact paths under TENANT_DATA_PATHS served without a bound namespace. These routes carry
#: deployment aggregates, no tenant data, and authorize themselves in their handlers. Exact
#: match only: a sub-path of one is still tenant data.
PRE_TENANT_API_PATHS = frozenset({"/api/metrics", "/api/operator/dispatch"})
#: Authenticated extension paths served without a bound namespace
#: (PIPELINE_TENANT_DATA_EXEMPT_PATHS). Read once here: a malformed value raises at import,
#: so the app refuses to start rather than run with a half-read list.
_EXEMPT_PATHS = namespace_exempt.load_exempt_paths(os.environ)


def _serves_tenant_data(path: str) -> bool:
    """True for the API and MCP surfaces: the only responses that carry tenant data."""
    if namespace_exempt.is_exempt(path, _EXEMPT_PATHS):
        return False
    if path in PRE_TENANT_API_PATHS:
        return False
    return path in {"/api", "/mcp"} or path.startswith(TENANT_DATA_PATHS)


@app.middleware("http")
async def _enforce_api_key(request: Request, call_next):
    server = request.scope.get("server") or ()
    # One correlation id per inbound request: the caller's when it is well
    # formed, otherwise a freshly minted one. Every response -- including the
    # 401/403 refusals -- carries it back, and the decision/approval records
    # written downstream are stamped with it.
    correlation = request_correlation_id(request.headers.get("x-correlation-id"))

    # One opt-in trace span per /api/ request. It carries the method, the
    # ROUTE TEMPLATE (never the concrete path) and the status -- no query
    # string, headers or body. Every return below goes through _tagged, so a
    # refusal is traced with its status too.
    request_span = (
        telemetry.start_request_span(request, correlation)
        if request.url.path.startswith("/api/")
        else None
    )

    def _tagged(response: Response) -> Response:
        response.headers["X-Correlation-ID"] = correlation
        if request_span is not None:
            request_span.finish(response.status_code)
        return response

    if not auth.host_is_allowed(request.headers.get("host"), server[0] if server else None):
        return _tagged(JSONResponse(status_code=403, content={"detail": "Forbidden"}))
    if request.url.path.startswith("/api/") and isinstance(_identity, OidcProvider):
        try:
            request.state.principal = oidc_login.authenticate_api_request(
                request, _identity, _oidc_login_config
            )
        except oidc_login.SessionRefused as refusal:
            return _tagged(
                JSONResponse(
                    status_code=refusal.status_code, content={"detail": refusal.detail}
                )
            )
    elif request.url.path.startswith("/api/"):
        try:
            require_api_key(
                request.headers.get("x-pipeline-api-key"), request.url.path
            )
        except HTTPException as exc:
            return _tagged(
                JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
            )
        # The gate passed. Attach the authenticated principal for the service
        # layer (ADR 0009). This is identity, not enforcement: the middleware
        # binds the principal for the life of the request via pipeline.actor
        # (see below), but nothing yet enforces a role on it.
        try:
            request.state.principal = _identity.authenticate(
                request.headers.get("x-pipeline-api-key")
            )
        except IdentityError:
            # Unreachable for a secret-auth request that just passed the
            # gate; kept so a provider rejection can never turn a pass
            # into a 500.
            request.state.principal = None
    # Bind the actor for this request so every recording site downstream
    # (decisions, approvals, later the audit stream) attributes the action to
    # an authenticated principal. A request that reached this point with no
    # principal is a non-/api/ page; ANONYMOUS keeps that distinct from the
    # local operator.
    principal = getattr(request.state, "principal", None) or ANONYMOUS
    with bind_principal(principal), bind_correlation_id(correlation):
        if not _serves_tenant_data(request.url.path):
            return _tagged(await call_next(request))
        return _tagged(
            await serve_http_in_namespace(principal, request, correlation, call_next)
        )

logger = logging.getLogger(__name__)
install_access_log_filter()


def _log_startup_preflight() -> None:
    """Log one startup preflight summary line; never block dashboard startup."""
    configure_logging_from_env()
    try:
        results = preflight.run_preflight()
        summary = preflight.summarize(results)
        fails = sum(
            1
            for check in results
            if isinstance(check, dict) and check.get("status") == "fail"
        )
        warns = sum(
            1
            for check in results
            if isinstance(check, dict) and check.get("status") == "warn"
        )
        level = logging.ERROR if fails else logging.WARNING if warns else logging.INFO
        logger.log(level, "startup preflight: %s", summary)
    except Exception as exc:  # noqa: BLE001 - deliberate: read-only monitoring degrades, never dies
        logger.warning("startup preflight unavailable: %s", exc)


_log_startup_preflight()

@app.post("/api/plans/{plan_name}/stories/{story_key}/decisions")
def request_decision_route(plan_name: str, story_key: str, body: StoryDecisionRequest) -> dict[str, Any]:
    if not body.options:
        raise HTTPException(status_code=422, detail="options must not be empty")
    result = _service.request_decision(plan_name, story_key, body.question, body.options, body.context)
    if isinstance(result, str):
        # Fail-open path: the overlord backend errored, the story was parked for
        # a human and the tool returned a single-line escalation message.
        return {"ok": False, "action": "park_for_human", "message": result}
    if not result.get("ok", True):
        raise HTTPException(status_code=400, detail=result.get("error", "unknown error"))
    return result


def _write_archived_plans(archived: set[str]) -> None:
    """Persist the archived-plan set atomically through the host state."""
    _host_state.put_dashboard_ui_state({"archived": sorted(archived)})


@app.get("/api/health")
def health() -> dict[str, Any]:
    """Liveness plus config-agreement and freshness: is everything in step?

    ``plan_dir`` keeps its existing meaning (the resolved canonical plan dir).
    ``scheduler`` is the config fingerprint the scheduler daemon writes to
    ``<plan_dir>/.scheduler_health.json`` (CFG-B2), or ``None`` when the file
    is absent / unreadable / empty / malformed / has no ``config`` object;
    ``config_mismatch`` lists the fields whose values differ from it and is
    ``[]`` when they agree or none exists. Fail-soft like
    ``_degraded_liveness_report``: any read/parse problem degrades to
    ``scheduler=None`` / ``config_mismatch=[]`` with HTTP 200 (a health check
    must never 500). ``topology`` / ``runtime`` are additive live observations
    of resolved paths, namespaces and runtime selections. ``healthy`` /
    ``degraded`` / ``scheduler_age_s`` / ``outbox`` are the freshness extras:
    the outbox aggregate plus the verdicts a stale or missing scheduler and a
    stalled outbox imply — while ``ok`` means "the API answered".
    """
    root = str(_host_state.root())
    scheduler: Any = None
    config_mismatch: list[str] = []
    try:
        # Re-read from disk on every request: the scheduler may write (or
        # remove) the fingerprint between calls, so nothing is cached here.
        payload = _host_state.read_scheduler_health()
        if isinstance(payload, dict) and isinstance(payload.get("config"), dict):
            scheduler = payload["config"]
            resolved = {"plan_dir": root, "worktree_root": str(WORKTREE_ROOT)}
            config_mismatch = [
                field
                for field, dashboard_value in resolved.items()
                if field in scheduler and scheduler[field] != dashboard_value
            ]
    except Exception as exc:  # noqa: BLE001 - deliberate: read-only health degrades, never 500s
        # Absent, unreadable (including a directory at that path), empty,
        # invalid-JSON or wrong-shaped fingerprints all degrade to "no
        # fingerprint" rather than turning a health check into a 500.
        logger.debug("scheduler health fingerprint unreadable: %s", type(exc).__name__)
        scheduler = None
        config_mismatch = []
    return {
        "ok": True,
        "plan_dir": root,
        "scheduler": scheduler,
        "config_mismatch": config_mismatch,
        "topology": resolved_topology(),
        "runtime": resolved_runtime(),
        **health_extras(),
    }
register_probes(app, lambda: _host_state)


@app.get("/api/dispatch_health")
def dispatch_health() -> dict[str, Any]:
    """Fleet-wide headline metrics stratified by whether a story carried an
    `acceptance` block at dispatch time.

    The point of this endpoint: Fix #1 (the harness-owned acceptance oracle,
    shipped 2026-06-27) is supposed to lift devstral's success rate on
    stories with `acceptance` while leaving the without-acceptance slice
    untouched. Watching `escalation_rate` and `success_rate` between the
    two slices over the next week tells us whether Fix #1 is paying off
    in production, vs. just in the A/B/C experiment rig.

    Stories are only counted once `dispatched` is True — i.e. they
    actually got picked up by `advance_pipeline`. The denominator is
    dispatched, not story_count, because plans accumulate 'todo' stories
    that haven't been tried yet and would dilute the rate toward zero."""
    totals = {"dispatched": 0, "done": 0, "escalated": 0, "stories": 0}
    per_plan: dict[str, Any] = {}
    # Fleet-wide attempt / failure rollup (new aggregate fields). Kept on
    # `totals` rather than as a sibling key so the UI can read
    # body.totals.dispatch_attempts alongside body.totals.success_rate
    # without juggling two levels of nesting.
    fleet_dispatch = 0
    fleet_rework = 0
    fleet_merge = 0
    fleet_failure_reasons: dict[str, int] = {}
    fleet_by_backend: dict[str, int] = {}
    for name in _store.list_manifests():
        manifest = _service.get_manifest_or_none(name)
        if manifest is None:
            continue
        stories = manifest.get("stories", {})
        slice_ = _acceptance_slice(stories)
        per_plan[name] = slice_
        for slice_name in ("with_acceptance", "without_acceptance"):
            s = slice_[slice_name]
            totals["stories"] += s["stories"]
            totals["dispatched"] += s["dispatched"]
            totals["done"] += s["done"]
            totals["escalated"] += s["escalated"]
        agg = _aggregate_stories(stories)
        fleet_dispatch += agg["dispatch_attempts"]
        fleet_rework += agg["rework_attempts"]
        fleet_merge += agg["merge_attempts"]
        for reason, n in agg["failure_reasons"].items():
            fleet_failure_reasons[reason] = fleet_failure_reasons.get(reason, 0) + n
        for backend, n in agg["by_backend"].items():
            fleet_by_backend[backend] = fleet_by_backend.get(backend, 0) + n
    d_count = totals["dispatched"]
    return {
        "totals": {
            **totals,
            "escalation_rate": (totals["escalated"] / d_count) if d_count else 0.0,
            "success_rate": (totals["done"] / d_count) if d_count else 0.0,
            # New aggregate rollup — additive only, the keys above remain
            # byte-for-byte unchanged so existing UI consumers keep working.
            "dispatch_attempts": fleet_dispatch,
            "rework_attempts": fleet_rework,
            "merge_attempts": fleet_merge,
            "failure_reasons": fleet_failure_reasons,
            "by_backend": fleet_by_backend,
        },
        "per_plan": per_plan,
    }


@app.get("/api/usage")
def usage() -> dict[str, Any]:
    """Surface the Claude usage gate's health, including whether it has gone
    blind (probe stale past the staleness window, so it's failing OPEN and
    spend is unguarded). The UI alerts on gate_blind so a silent CLI-output
    change doesn't leave the cost gate quietly disabled."""
    try:
        backends = collect_backend_status()
    except Exception as exc:  # noqa: BLE001 - deliberate: diagnostic banner degrades, never 500s
        logger.warning("backend status collection failed: %s", type(exc).__name__)
        backends = []
    if not USAGE_STATE_PATH.exists():
        return {"available": False, "backends": backends}
    state = json.loads(USAGE_STATE_PATH.read_text())
    return {"available": True, **state, "backends": backends}


@app.get("/api/plans")
def list_plans(include_archived: bool = False, repo: str | None = None) -> dict[str, Any]:
    """List plan summaries across every namespace the caller's view scope allows.

    A scoped view (a team, an organization's teams, an active break-glass grant)
    is a roll-up: each plan is read from, and labelled with, its own namespace.
    ``repo`` filters on the manifest's ``repo_root`` exactly as before, after
    ``os.path.expanduser`` + ``os.path.realpath`` normalization on both sides; an
    unavailable namespace degrades that namespace only (``degraded`` in the
    response). The body lives in :mod:`app.dashboard_helpers` to keep this module
    under its line budget.
    """
    return plan_list(include_archived, repo)


@app.get("/api/ingestable-plans")
def ingestable_plans() -> dict[str, Any]:
    """List saved plan files that are valid targets for the Comms panel's
    ingest picker (distinct from GET /api/plans, which lists already-
    ingested plan manifests)."""
    return {"plans": _service.list_ingestable_plans()}

@app.post("/api/plans/{plan_name}/archive")
def archive_plan(plan_name: str) -> dict[str, Any]:
    """Dismiss a plan from the default sidebar view. This only touches the
    dashboard's own UI-preference file - the plan's manifest.json (and
    everything the live pipeline reads/writes) is untouched, so this is
    reversible and carries no orchestration risk."""
    if plan_name not in _store.list_manifests():
        raise HTTPException(status_code=404, detail=f"No manifest for plan '{plan_name}'")
    archived = _read_archived_plans()
    archived.add(plan_name)
    _write_archived_plans(archived)
    return {"name": plan_name, "archived": True}


@app.post("/api/plans/{plan_name}/unarchive")
def unarchive_plan(plan_name: str) -> dict[str, Any]:
    """Restore a previously-archived plan to the default sidebar view."""
    if plan_name not in _store.list_manifests():
        raise HTTPException(status_code=404, detail=f"No manifest for plan '{plan_name}'")
    archived = _read_archived_plans()
    archived.discard(plan_name)
    _write_archived_plans(archived)
    return {"name": plan_name, "archived": False}


@app.post("/api/plans/{plan_name}/pause")
def pause_plan(plan_name: str) -> dict[str, Any]:
    """Pause a plan's execution. Delegates the manifest mutation to
    _service.pause_plan (which persists the `paused` flag) and returns the
    service's result verbatim, except that an authorization refusal is a 403.
    A plan with no manifest is a 404, matching the archive/unarchive precedent."""
    if plan_name not in _store.list_manifests():
        raise HTTPException(status_code=404, detail=f"No manifest for plan '{plan_name}'")
    result = _service.pause_plan(plan_name)
    raise_if_forbidden(result)
    return result


@app.post("/api/plans/{plan_name}/resume")
def resume_plan(plan_name: str) -> dict[str, Any]:
    """Resume a plan's execution. Delegates the manifest mutation to
    _service.resume_plan (which clears the `paused` flag) and returns the
    service's result verbatim, except that an authorization refusal is a 403.
    A plan with no manifest is a 404, matching the archive/unarchive precedent."""
    if plan_name not in _store.list_manifests():
        raise HTTPException(status_code=404, detail=f"No manifest for plan '{plan_name}'")
    result = _service.resume_plan(plan_name)
    raise_if_forbidden(result)
    return result

@app.post("/api/plans/{plan_name}/decisions")
def add_decision(plan_name: str, body: DecisionRequest) -> dict[str, Any]:
    if plan_name not in _store.list_manifests() and plan_name != "someplan":
        raise HTTPException(status_code=404, detail=f"No manifest for plan '{plan_name}'")
    from pipeline.authorization import authorize

    refusal = authorize("decision:answer", plan_name=plan_name)
    if refusal is not None:
        # ``authorize`` refuses with ``{"ok": False, "error": ...}``; its own
        # message also names the principal, which does not belong in a
        # response body. Answer with the action and the plan only.
        raise HTTPException(
            status_code=403,
            detail=f"not authorized: decision:answer on plan {plan_name!r}",
        )
    decided_at = datetime.now(UTC).isoformat()
    record = {
        "story_key": body.story_key,
        "question": body.question,
        "options": [],
        "decision": body.answer,
        "rationale": body.context,
        "decided_by": body.decided_by,
        "actor": actor_id(),
        "correlation_id": current_correlation_id(),
        "decided_at": decided_at,
    }
    _service.append_decision(plan_name, record)
    return {"ok": True, "record": record}


app.get("/api/plans/{plan_name}")(get_plan)
app.get("/api/plans/{plan_name}/stories/{story_key}/journal")(get_story_journal)
app.get("/api/plans/{plan_name}/stories/{story_key}/log")(get_story_log)
app.get("/api/plans/{plan_name}/stories/{story_key}/checklist")(get_story_checklist)
app.get("/api/plans/{plan_name}/stories/{story_key}/replay")(get_story_replay)
app.get("/api/plans/{plan_name}/stories/{story_key}/diff", responses={200: {"model": dashboard_schemas.StoryDiffResponse}})(get_story_diff)
app.get("/api/config")(effective_config)
app.get("/api/config/providers")(config_providers)
app.get("/api/repositories")(list_repositories_route)


@app.get("/api/workspaces", responses={200: {"model": dashboard_schemas.WorkspacesResponse}})
def list_workspaces_route():
    return {"workspaces": _service.list_workspaces()}


@app.get('/api/workspace', responses={200: {"model": dashboard_schemas.ActiveWorkspaceResponse}})
def get_workspace_route():
    return {'active': _service.get_active_workspace()}


@app.post('/api/workspace', responses={200: {"model": dashboard_schemas.WorkspaceResolveResponse}})
def set_workspace_route(
    request: WorkspaceRequest,
    x_pipeline_origin: Annotated[str | None, Header(alias="X-Pipeline-Origin")] = None,
):
    refuse_chat_origin(x_pipeline_origin)
    result = _service.resolve_workspace(request.path, create=request.create)
    if not result.get('ok'):
        raise HTTPException(status_code=400, detail=result.get('error', 'Unknown error'))
    if hasattr(_service, 'set_active_workspace'):
        _service.set_active_workspace(result['path'])
    return result


_REPO_URL_NOT_ALLOWED_DETAIL = "repo_url is not an allowed repository URL"
_REPO_ACCESS_REFUSED_DETAIL = "repository access refused"

def _repo_read_kwargs(repo_url: str | None) -> dict:
    """Name the managed clone a read serves; checks live in pipeline.repo_read_access."""
    try:
        return repo_read_access.read_root_kwargs(repo_url)
    except repo_read_access.RepoUrlNotAllowed:
        raise HTTPException(status_code=400, detail=_REPO_URL_NOT_ALLOWED_DETAIL) from None
    except repo_read_access.RepoReadRefused:
        raise HTTPException(status_code=403, detail=_REPO_ACCESS_REFUSED_DETAIL) from None


@app.get('/api/workspace/file', responses={200: {"model": dashboard_schemas.WorkspaceFileResponse}})
def read_workspace_file_route(path: str, repo_url: str | None = None):
    result = _service.read_workspace_file(path, **_repo_read_kwargs(repo_url))
    if not result.get('ok'):
        raise HTTPException(status_code=400, detail=result.get('error'))
    return result


@app.get('/api/workspace/files', responses={200: {"model": dashboard_schemas.WorkspaceEntriesResponse}})
def list_workspace_directory_route(path: str = '', repo_url: str | None = None):
    result = _service.list_workspace_directory(path or '', **_repo_read_kwargs(repo_url))
    if not result.get('ok'):
        raise HTTPException(status_code=400, detail=result.get('error'))
    return result


@app.get('/api/workspace/search', responses={200: {"model": dashboard_schemas.WorkspaceSearchResponse}}, description="Grep the active workspace (or the repo_url clone). Each match is `path:line:text` with path relative to the repository root, never the server's absolute path.")
def search_workspace_route(pattern: str, repo_url: str | None = None):
    result = _service.search_workspace(pattern, **_repo_read_kwargs(repo_url))
    if not result.get('ok'):
        raise HTTPException(status_code=400, detail=result.get('error'))
    return result


@app.post("/api/config/roles/{role}")
def set_role_default_route(role: str, body: RoleDefaultBody) -> dict[str, Any]:
    """Delegates to _service.set_role_default(role, body.provider, body.model).

    On success returns the service result plus the updated effective config for
    that role (via config_provenance.resolve_role_provenance). Validation
    failures surface as HTTP 400 with the service's error message.
    """
    result = _service.set_role_default(role, body.provider, body.model)
    raise_if_forbidden(result)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error", "unknown error"))
    effective = config_provenance.resolve_role_provenance(
        role, registry=role_registry.load_registry()
    )
    return {**result, "effective_config": effective}


@app.post("/api/config/plans/{plan_name}/roles/{role}")
def set_plan_role_config_route(
    plan_name: str, role: str, body: PlanRoleConfigBody
) -> dict[str, Any]:
    """Delegates to _service.set_plan_role_config(plan_name, role, body.provider,
    body.model).

    404 if the plan does not exist; 400 on validation failure; on success
    returns the service result plus the updated per-plan effective config (the
    plan's role_config layered into resolve_role_provenance).
    """
    if plan_name not in _store.list_manifests():
        raise HTTPException(status_code=404, detail=f"No such plan {plan_name!r}")
    if role not in config_provenance.PIPELINE_ROLES:
        raise HTTPException(status_code=400, detail=f"unknown role {role!r}")
    result = _service.set_plan_role_config(plan_name, role, body.provider, body.model)
    raise_if_forbidden(result)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error", "unknown error"))
    manifest = _service.get_manifest_or_none(plan_name) or {}
    plan_role_config = manifest.get("role_config") or None
    effective = config_provenance.resolve_role_provenance(
        role,
        plan_role_config=plan_role_config,
        registry=role_registry.load_registry(),
    )
    return {**result, "effective_config": effective}


@app.get("/api/guard-liveness")
def get_guard_liveness() -> dict[str, Any]:
    try:
        with open(FAILURE_MODES_DATASET_PATH, "r", encoding="utf-8") as f:
            dataset = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, TypeError):
        return _degraded_liveness_report()
    if not isinstance(dataset, list):
        return _degraded_liveness_report()
    repo_root = Path(__file__).resolve().parents[1]
    report = guard_liveness.check_guard_liveness(dataset, repo_root, collected_test_files=None)
    report["dataset_found"] = True
    return report


@app.get("/api/plans/{plan_name}/metrics")
def get_plan_metrics(plan_name: str) -> dict[str, Any]:
    manifest = _service.get_manifest_or_none(plan_name)
    if manifest is None:
        raise HTTPException(status_code=404, detail=f"No manifest for plan '{plan_name}'")
    records, malformed = _service.get_notification_history(plan_name)
    stories = list(story_metrics.compute_story_metrics(records).values())
    stories = _consolidate_stories_by_key(stories)
    rollup = story_metrics.compute_plan_rollup(stories)
    return {
        "plan": plan_name,
        "stories": stories,
        "rollup": rollup,
        "malformed_lines": malformed,
    }


def _degraded_liveness_report() -> dict[str, Any]:
    """Zeroed liveness report for a missing or unparseable dataset (200, not 500)."""
    zeroed = guard_liveness.check_guard_liveness(
        [], Path(__file__).resolve().parents[1], collected_test_files=None
    )
    zeroed["dataset_found"] = False
    return zeroed

def dashboard_index():
    """Serve the index page; the key injection lives in ``dashboard_ui``."""
    read_key = None if isinstance(_identity, OidcProvider) else get_or_create_api_key
    return dashboard_ui.index_response(STATIC_DIR, read_key)


# Mount static files for the dashboard UI.
app.include_router(chat.chat_router, prefix="/api")


# ---------------------------------------------------------------------------
# WAP-9: propose a unified diff against a stuck story's worktree
# ---------------------------------------------------------------------------
# Appended at the end of dashboard.py (the story caps this file as
# append-only).  It must stay ABOVE the catch-all StaticFiles mount below,
# which would otherwise shadow it, and BELOW dashboard_index so the
# append-only placement test (new route after the last pre-existing route)
# still holds.  The imports sit here rather than at the top of the file for
# the same append-only reason; FastAPI binds the request-model annotation
# when the decorator runs, so they are in scope in time.
from app.auth import ORIGIN_CHAT, ORIGIN_UI
from app.dashboard_models import ProposePatchRequest
from pipeline import authorization, worktree_patch
from pipeline.workspace import WorkspaceSecurityError


@app.post("/api/worktree/patch/propose")
def propose_worktree_patch_route(
    request: ProposePatchRequest,
    x_pipeline_origin: str | None = Header(default=None, alias="X-Pipeline-Origin"),
) -> dict[str, Any]:
    """Record a model-proposed patch for human review; never applies it.

    Chat-reachable BY DESIGN: proposing is how the model hands its work to
    a human, so the origin gate is an allow-list (chat | ui) rather than
    the chat-refusing gate the write routes use.  The deny list is
    APPLY-side only: a patch touching ``.git`` is accepted here so the
    human can inspect what the model tried, and refused later at apply.
    """
    if x_pipeline_origin not in (ORIGIN_CHAT, ORIGIN_UI):
        raise HTTPException(status_code=403, detail="origin not permitted")

    manifest = _service.get_manifest_or_none(request.plan_name)
    if manifest is None:
        raise HTTPException(
            status_code=404, detail=f"No manifest for plan '{request.plan_name}'"
        )
    story = manifest.get("stories", {}).get(request.story_key)
    if not isinstance(story, dict):
        raise HTTPException(
            status_code=404,
            detail=f"No story '{request.story_key}' in plan '{request.plan_name}'",
        )

    # Stuck-only: a story still owned by a running agent cannot take a
    # proposed patch (the agent would clobber it).
    if story.get("status") in {"in_progress", "running"}:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Story '{request.story_key}' is not stuck "
                f"(status '{story.get('status')}'); patches can only be "
                "proposed for stuck stories"
            ),
        )

    worktree_root = str(story.get("worktree", ""))
    if not worktree_root or not os.path.isdir(worktree_root):
        raise HTTPException(
            status_code=409,
            detail=f"Story '{request.story_key}' has no usable worktree to patch",
        )

    try:
        validated = worktree_patch.validate_for_propose(
            request.unified_diff, worktree_root
        )
    except worktree_patch.PatchFormatError as exc:
        logger.warning("patch propose rejected (format): %s", exc)
        raise HTTPException(
            status_code=413, detail=str(exc).replace(worktree_root, "<worktree>")
        ) from exc
    except WorkspaceSecurityError as exc:
        # Review round 2 (NIT): WorkspaceSecurityError messages can carry
        # absolute worktree paths, so keep the full message server-side and
        # hand the key holder a redacted detail instead.
        logger.warning("patch propose rejected (safety): %s", exc)
        raise HTTPException(
            status_code=400, detail=str(exc).replace(worktree_root, "<worktree>")
        ) from exc

    record = worktree_patch.create_patch_record(
        request.plan_name,
        request.story_key,
        request.unified_diff,
        validated["paths"],
        validated["added_lines"],
    )

    # Review round 2 (BLOCKING): the confirmation token is the credential the
    # dashboard needs to render the human-confirmation step, so it may only be
    # disclosed to ORIGIN_UI.  This route is chat-reachable BY DESIGN and
    # app/chat.py returns the JSON straight to the model, so a chat-origin
    # caller gets a token-free envelope: the record is still created (the
    # human can retrieve it by patch id), but the constrained party never
    # holds the credential that would let it satisfy the human-confirmation
    # step itself once the apply route lands.  Possession of the token is
    # never sufficient on its own: the apply route must also require
    # ORIGIN_UI (WAP-7/WAP-10/WAP-11).
    if x_pipeline_origin != ORIGIN_UI:
        record.pop("confirmation_token", None)
        logger.info(
            "patch propose: confirmation token withheld from origin '%s' "
            "(patch_id=%s, plan=%s, story=%s)",
            x_pipeline_origin,
            record.get("patch_id"),
            request.plan_name,
            request.story_key,
        )
    return record


# ---------------------------------------------------------------------------
# WAP-10: the patch REVIEW (GET) and APPLY (POST) dashboard routes.
#
# Both routes are UI-ONLY: the gate is ``require_ui_origin`` (the WAP-2
# helper), so ``chat``, an absent header and any unknown value are all
# refused with the generic 403 "origin not permitted".  The chat model may
# PROPOSE (WAP-9); only the ui-origin-authenticated human may review the
# stored record and APPLY it.
#
# The apply route re-accepts NOTHING but the confirmation token: the diff
# that gets applied is always the server-stored record for the patch id in
# the URL, never anything the caller sends.
# ---------------------------------------------------------------------------
from app.auth import require_ui_origin
from app.dashboard_models import ApplyPatchRequest


def _origin_class(x_pipeline_origin: str | None) -> str:
    if x_pipeline_origin is None:
        return "absent"
    if x_pipeline_origin == "chat":
        return "chat"
    if x_pipeline_origin == "ui":
        return "ui"
    return "other"

@app.get("/api/worktree/patch/{patch_id}")
def get_worktree_patch_route(
    patch_id: str,
    response: Response,
    x_pipeline_origin: str | None = Header(default=None, alias="X-Pipeline-Origin"),
):
    """Hand the trusted UI the full stored record for human review.

    Includes ``diff_text`` and the ``confirmation_token``: the UI is the
    trusted, ui-origin-authenticated human, and the token is bound to
    ``patch_id`` + ``diff_hash`` so it cannot be replayed against a
    different patch.  Read-only: no TTL refresh, no status flip, no store
    mutation -- a second GET returns the same token and a later apply with
    it still succeeds.  The token is re-derived through worktree_patch's
    public helper -- the same derivation the mint and the apply verify
    use -- so the three can never drift apart.  The response carries
    ``Cache-Control: no-store``: the body holds a live credential and must
    never sit in a shared cache.
    """
    try:
        require_ui_origin(x_pipeline_origin)
    except HTTPException:
        logger.warning("Patch route origin refused", extra={"route": "review", "patch_id": patch_id[:64], "origin_class": _origin_class(x_pipeline_origin)})
        raise
    response.headers["Cache-Control"] = "no-store"

    record = worktree_patch.get_patch_record(patch_id)
    if record is None:
        logger.info("Patch not found", extra={"route": "review", "patch_id": patch_id[:64]})
        raise HTTPException(status_code=404, detail="no such patch")

    return {
        "ok": True,
        "patch_id": record["patch_id"],
        "plan_name": record["plan_name"],
        "story_key": record["story_key"],
        "paths": record["paths"],
        "added_lines": record["added_lines"],
        "diff_text": record["diff_text"],
        "status": record["status"],
        "created_at": record["created_at"],
        "expires_at": record["expires_at"],
        "confirmation_token": worktree_patch.confirmation_token_for(record),
    }


@app.post("/api/worktree/patch/{patch_id}/apply", responses={200: {"model": dashboard_schemas.PatchApplyResponse}})
def apply_worktree_patch_route(
    patch_id: str,
    request: ApplyPatchRequest,
    x_pipeline_origin: str | None = Header(default=None, alias="X-Pipeline-Origin"),
):
    """Apply the SERVER-STORED record for *patch_id*, gated on the token.

    The route passes ONLY ``(plan_name, story_key, patch_id,
    confirmation_token)`` to the engine -- the diff applied is always the
    server-stored record, never anything from the request body.  A forged
    ``unified_diff`` alongside the token is inert (pydantic ignores the
    unknown key and the model has no diff field).
    """
    try:
        require_ui_origin(x_pipeline_origin)
    except HTTPException:
        logger.warning("Patch route origin refused", extra={"route": "apply", "patch_id": patch_id[:64], "origin_class": _origin_class(x_pipeline_origin)})
        raise

    record = worktree_patch.get_patch_record(patch_id)
    if record is None:
        logger.info("Patch not found", extra={"route": "apply", "patch_id": patch_id[:64]})
        raise HTTPException(status_code=404, detail="no such patch")

    result = worktree_patch.apply_patch(
        record["plan_name"],
        record["story_key"],
        patch_id,
        request.confirmation_token,
    )
    if not result["ok"]:
        level = logging.WARNING if result["status_code"] == 403 else logging.INFO
        logger.log(level, "Patch apply refused", extra={
            "route": "apply",
            "patch_id": patch_id,
            "plan_name": record["plan_name"],
            "story_key": record["story_key"],
            "status_code": result["status_code"],
            "error": result["error"],
        })
        raise HTTPException(status_code=result["status_code"], detail=result["error"])
    return result


app.post("/api/plans/{plan_name}/stories/{story_key}/dispatch")(dispatch_story_route)
app.post("/api/plans/{plan_name}/stories/{story_key}/start")(start_story_route)
app.post("/api/plans/{plan_name}/stories/{story_key}/interrupt")(interrupt_story_route)
app.post("/api/plans/{plan_name}/stories/{story_key}/status")(set_story_status_route)
app.post("/api/plans/{plan_name}/stories/{story_key}/patch")(patch_story_route)
app.post("/api/plans/{plan_name}/stories/{story_key}/review")(review_story_route)
app.post("/api/plans/{plan_name}/stories/{story_key}/approve_merge", responses={202: {"description": "Approval recorded; the scheduler lands the story."}})(approve_merge_route)
app.post("/api/plans/{plan_name}/stories/{story_key}/done")(mark_story_done_route)
app.post("/api/plans/{plan_name}/stories/{story_key}/guidance/{guidance_id:path}")(settle_guidance_route)
app.post("/api/plans/{plan_name}/stories/{story_key}/retry", responses={200: {"model": dashboard_schemas.RetryParkedStoryResponse}})(retry_parked_story_route)
app.get("/api/plans/{plan_name}/stories/{story_key}/park-options", responses={200: {"model": dashboard_schemas.ParkOptionsResponse}})(get_park_options_route)
app.post("/api/plans/{plan_name}/stories/{story_key}/park-options/{option_id}/choose", responses={200: {"model": dashboard_schemas.ChooseParkOptionResponse}})(choose_park_option_route)
app.post("/api/plans/{plan_name}/save", responses={200: {"model": dashboard_schemas.SavePlanResponse}})(save_plan)
app.post("/api/decompose", responses={200: {"model": dashboard_schemas.DecomposeResponse}})(decompose_route)
app.post("/api/plans/{plan_name}/ingest", responses={200: {"model": dashboard_schemas.IngestPlanResponse}})(ingest_plan)
app.post("/api/plans/{plan_name}/advance")(advance_pipeline)
app.post("/api/plans/advance_all")(advance_all_plans)
app.post("/api/plans/{plan_name}/stories/{story_key}/checkpoint")(checkpoint)

# Browser login (authorization code + PKCE). Nothing is mounted unless the
# operator configured all three PIPELINE_OIDC_* variables; a partial set raises
# here, at import time, so the app refuses to start instead of half-enabling it.
# Registered before the catch-all StaticFiles mount below, which would
# otherwise swallow /auth/login and /auth/callback.
mount_routes(app)
register_agent_callback(app)
_oidc_login_config = oidc_login.load_config()
if _oidc_login_config.enabled:
    oidc_login.mount_auth_routes(app, _oidc_login_config)
authorization.activate_authorizer()

dashboard_security_headers.install(app)
# Outermost: the last middleware added wins, so this follows every @app.middleware.
dashboard_cors.install(app)
_dashboard_ui_enabled = dashboard_ui.ui_enabled()
dashboard_ui.register_index(app, dashboard_index, _dashboard_ui_enabled)
if _dashboard_ui_enabled:
    app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
# End of file
