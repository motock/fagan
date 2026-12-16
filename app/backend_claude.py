from __future__ import annotations

import json
import os
import subprocess
from datetime import UTC
from pathlib import Path

from app.backend_types import AgentHandle
from app.credentials import (
    CredentialMissing,
    CredentialRef,
    is_default_namespace,
    resolve,
)
from app.harness import (
    HarnessRequest,
    aider_binary_available,
    get_harness,
    resolve_harness_name,
)
from pipeline import (
    claude_log_translate,
    execution,
    tenant_exec,
    usage_record,
    worktree_files,
)
from pipeline.actor import current_namespace
from pipeline.clean_env import AGENT_KEPT_SETTINGS, without_operator_settings
from pipeline.pytest_temproot import with_temproot

# Vars that can redirect the `claude` CLI off the first-party Anthropic API
# (Bedrock/Vertex, a custom ANTHROPIC_BASE_URL, or an injected auth token/key)
# — see `claude --help`'s "3P providers" section. With no `env=` passed to a
# `claude` subprocess call, it inherits the caller's full environment; if the
# invoking shell (or the scheduler's) has one of these exported, every
# "claude"-backend call (dispatch/review/overlord) silently rides it while
# the audit sidecar still reports "backend": "claude". Stripped by default
# from every ClaudeCliDriver subprocess call; PIPELINE_CLAUDE_ALLOW_PROVIDER_ENV
# opts back into full inheritance for legitimate enterprise Bedrock/Vertex
# deployments. Claude Code's model-alias vars (ANTHROPIC_DEFAULT_OPUS_MODEL,
# ANTHROPIC_DEFAULT_SONNET_MODEL, and ANTHROPIC_DEFAULT_HAIKU_MODEL) redirect
# the CLI's tier selection and are stripped for the same reason.
_CLAUDE_PROVIDER_REDIRECT_VARS = (
    "ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY",
    "ANTHROPIC_MODEL", "ANTHROPIC_SMALL_FAST_MODEL",
    "ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX",
)


# Credentials the `claude` CLI never uses itself, but which a dispatched agent
# (whose Bash tool is model-driven) could exfiltrate from the child's
# environment to gain forge write access or the operator's model account.
# This list must cover every name in pipeline.execution._AGENT_SECRET_ENV
# except PIPELINE_ANTHROPIC_API_KEY, which is converted and dropped separately
# above; a test asserts that relation, so a credential added to the agent
# denylist cannot silently keep leaking to the `claude` subprocess.
_CLAUDE_AGENT_UNUSED_SECRETS = (
    "GH_TOKEN", "GITHUB_TOKEN", "GITLAB_TOKEN", "GLAB_TOKEN", "CI_JOB_TOKEN",
    "GITLAB_HOST", "GL_HOST", "GITLAB_URI", "GITLAB_API_HOST",
    "PLANE_API_KEY", "PIPELINE_NOTIFY_EMAIL_PASSWORD", "SLACK_WEBHOOK_URL",
    "OLLAMA_API_KEY",
)


def _validated_operator_key() -> str:
    """The operator's mounted Anthropic key, or "" when none is configured.

    A secret file that was not written cleanly (a value spanning two lines, a
    pasted ``/run/secrets/...`` path, an unexpanded ``${...}`` template) would
    otherwise reach the CLI verbatim and surface only as a confusing 401, so
    malformed values are refused here (fail closed, per Secure by Design).
    The value itself is never included in the error -- it must not reach logs,
    tracebacks or the audit sidecar.
    """
    try:
        secret = resolve(
            CredentialRef("model", "anthropic_api_key", namespace=current_namespace())
        )
    except CredentialMissing:
        return ""
    if secret is None:
        return ""
    key = secret.reveal().strip()
    if not key:
        return ""
    reason = ""
    if any(ch.isspace() for ch in key):
        reason = "contains internal whitespace or a newline"
    elif "/" in key:
        reason = "looks like a file path, not an API key"
    elif "$" in key or "{" in key:
        reason = "looks like an unexpanded template, not an API key"
    if reason:
        raise RuntimeError(
            "PIPELINE_ANTHROPIC_API_KEY is malformed: the mounted secret "
            f"{reason}; refusing to pass it to the claude CLI"
        )
    return key


def _first_party_claude_env() -> dict:
    """Environment for a `claude` subprocess call, isolated from provider
    redirects unless PIPELINE_CLAUDE_ALLOW_PROVIDER_ENV explicitly restores
    full inheritance (deny-by-default, per Secure by Design). This is the
    single place a model credential is revealed for a child; a child never
    receives it any other way."""
    if os.environ.get("PIPELINE_CLAUDE_ALLOW_PROVIDER_ENV", "").strip():
        return dict(os.environ)
    env = dict(os.environ)
    for var in _CLAUDE_PROVIDER_REDIRECT_VARS:
        env.pop(var, None)
    # An operator-supplied key (a standalone server's mounted secret) is the
    # only ANTHROPIC_API_KEY the CLI may see: it authenticates against the
    # first-party API because every redirect var above stays stripped.
    # The PIPELINE_* carrier is then removed from the returned env: this dict
    # is handed verbatim as `env=` to spawn_harness, so leaving the secret in
    # it would give every dispatched (prompt-injectable) agent the operator's
    # long-lived credential under a second, easily-grepped name -- the SEC-2
    # leak class. The converted ANTHROPIC_API_KEY is needed by the CLI, but
    # the mounted secret name must not travel with it.
    # CLAUDE_CODE_OAUTH_TOKEN is not a redirect var and passes through as-is;
    # when both are mounted, CLI precedence (not this function) picks the
    # account/billing identity, so operators must mount exactly one. Those two
    # (ANTHROPIC_API_KEY above, CLAUDE_CODE_OAUTH_TOKEN here) ARE the CLI's own
    # authentication and are the only credentials it needs.
    # The forge tokens below are a different exposure: the CLI itself needs
    # none of them, but its Bash tool is model-driven, so a prompt-injected
    # agent could read them out of the child's /proc/self/environ and get
    # forge write access (or the operator's Ollama account). Dropped here as
    # well as in the agent denylist -- belt and braces, same SEC-2 class.
    operator_key = _validated_operator_key()
    env.pop("PIPELINE_ANTHROPIC_API_KEY", None)
    for var in _CLAUDE_AGENT_UNUSED_SECRETS:
        env.pop(var, None)
    if operator_key:
        env["ANTHROPIC_API_KEY"] = operator_key
    namespace = current_namespace()
    if not is_default_namespace(namespace):
        # The copy above inherits the process OAuth token; a non-default
        # namespace may only use the one its own reference resolves to.
        env.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
    try:
        oauth = resolve(
            CredentialRef("model", "claude_oauth_token", namespace=namespace)
        )
    except CredentialMissing:
        oauth = None
    if oauth is not None:
        env["CLAUDE_CODE_OAUTH_TOKEN"] = oauth.reveal()
    return env


def _dispatch_child_env() -> dict:
    """Environment for the native `claude` dispatch child.

    With no command wrap configured, the agent's shell has the operator
    settings removed so its test run matches the graded run; the correlation
    id stays so the process tree can find the story's processes. A configured
    wrap is a job client that reads those settings itself and forwards an
    allow-list, so its environment is passed through unchanged.
    """
    env = _first_party_claude_env()
    if tenant_exec.is_configured():
        return env
    return without_operator_settings(env, keep=AGENT_KEPT_SETTINGS)


class ProviderIdentityMismatch(RuntimeError):
    """The `claude` CLI's own JSON payload reports a served model that does
    not match the requested tier - T1's env strip was bypassed (e.g. via
    PIPELINE_CLAUDE_ALLOW_PROVIDER_ENV) or a redirect var outside the known
    set got through. Loud by design: a silent divergence here means review/
    dispatch/overlord decisions were made by a different model than the one
    requested."""


# Only tiers with a known Anthropic model-name prefix are checked; a custom
# or unrecognized tier string has no expected prefix to compare against, so
# verification is skipped for it (fail open on the unknown, not a guess).
_CLAUDE_TIER_MODEL_PREFIXES = {
    "opus": "claude-opus-",
    "sonnet": "claude-sonnet-",
    "haiku": "claude-haiku-",
}


# Cached result of ClaudeCliDriver.verify_identity(), module-scoped for the
# process's lifetime — mirrors the usage-gate's own cached, poller-fed state
# (see resource_status()'s docstring) rather than re-probing on every call.
# None means "never checked yet"; resource_status() must fail OPEN on that,
# not treat an unchecked identity as a failure.
_claude_identity_status: dict | None = None


def _usage_pct(state: dict, key: str) -> int:
    """A cached usage percentage as an int, or 0 when absent or garbled.

    The gate fails OPEN on a garbled reading, matching check_usage's own
    fail-open behavior, so a non-numeric value must not raise out of
    resource_status().
    """
    try:
        return int(state.get(key) or 0)
    except (TypeError, ValueError):
        return 0


class ClaudeCliDriver:
    """Backend driver wrapping the `claude` CLI."""

    def complete(
        self, prompt: str, *, system: str | None = None, model: str,
        bare: bool = False, allowed_tools: str | None = None, cwd: str | None = None,
        max_tokens: int | None = None, cell_dir: str | None = None,
        role: str = "complete",
    ) -> str:
        cmd = ["claude", "-p", prompt, "--model", model]
        # Least privilege: complete() never passes --mcp-config, so
        # --strict-mcp-config leaves the single-shot completion subprocess
        # with ZERO MCP servers - it must not recursively see this repo's own
        # pipeline-control tools (dispatch_story, ingest_plan, approve_merge,
        # ...) regardless of the invoking user's global ~/.claude.json or
        # which role (chat, planner, overlord, review) called complete().
        cmd += ["--strict-mcp-config"]
        if bare:
            cmd += ["--bare"]
        if system:
            cmd += ["--append-system-prompt", system]
        if allowed_tools:
            cmd += ["--allowedTools", allowed_tools]
        # `--max-tokens` was removed from the `claude` CLI (this project pins
        # v2.1.202+, which only exposes `--max-budget-usd`); passing it makes
        # the CLI exit 1 with an empty stdout, which callers silently read as
        # "" -> _parse_verdict returns UNKNOWN. max_tokens is accepted for
        # backward-compat signature parity with OllamaDriver.complete() (Ollama
        # caps via num_ctx, not a CLI flag) but is otherwise unused here.
        del max_tokens
        # When cell_dir is set, or a usage scope is bound, switch to
        # --output-format json so we can extract per-call usage (input_tokens,
        # output_tokens, total_cost_usd, duration_ms), append it to the cell's
        # token-cost sidecar and emit a scoped usage record. Falls back to text
        # output for any caller with neither (the overlord path, ad-hoc
        # single-shots).
        # The decision is made once, here: the guard below and the parse path
        # must agree with the command actually built.
        recording = cell_dir is not None or usage_record.is_recording()
        if recording:
            cmd += ["--output-format", "json"]
        # A completion with no working directory reads no repository, so only
        # a call that runs inside one goes through the command-wrap seam.
        argv = cmd if cwd is None else tenant_exec.wrap(cmd, cwd=str(cwd), kind="review")
        proc = subprocess.run(  # noqa: PLW1510 (check=False would break test fakes with fixed signatures; see backend.py test suite)
            argv, cwd=cwd, capture_output=True, text=True,
            env=_first_party_claude_env(),
        )
        if cell_dir is None and not recording:
            # Fail closed on CLI transport errors. A non-zero returncode or
            # an "API Error:" body (e.g. "API Error: Connection closed
            # mid-response...") is not valid output - returning it as-is
            # would feed garbage to callers (the planner would hand the
            # executor an error string as its tech-lead checklist, observed
            # live 2026-07-20). Raise so _run_planner's fails-open-to-None
            # guard catches it instead. _invoke_overlord has no such guard,
            # so the overlord path will now raise on a transport error - an
            # acceptable, surfacing behavior change (a dead CLI call should
            # not silently produce a decision).
            if proc.returncode != 0 or "API Error:" in (proc.stdout or ""):
                detail = (proc.stdout or getattr(proc, "stderr", "") or "").strip()
                raise RuntimeError(
                    f"claude CLI call failed (returncode={proc.returncode}): "
                    f"{detail[:500]}"
                )
            return proc.stdout
        # The recording path (no cell_dir, but a usage scope bound) asks for
        # JSON too, so it must apply the same fail-closed check: a transport
        # error is not valid output and must never be handed back as a review.
        # A benchmark cell_dir call keeps its existing behavior.
        if cell_dir is None and (proc.returncode != 0 or "API Error:" in (proc.stdout or "")):
            detail = (proc.stdout or getattr(proc, "stderr", "") or "").strip()
            raise RuntimeError(
                f"claude CLI call failed (returncode={proc.returncode}): {detail[:500]}"
            )
        # Structured path: parse the JSON envelope, record usage, return
        # just the `result` field so callers (and _parse_verdict) see the
        # same text they would have seen without --output-format json.
        try:
            payload = json.loads(proc.stdout)
        except json.JSONDecodeError:
            # Defensive: if the CLI somehow returned non-JSON despite
            # --output-format json, fall back to raw stdout so the caller's
            # verdict parser still has something to scan. No usage record
            # is written in that case.
            return proc.stdout
        result_text = payload.get("result", proc.stdout)
        usage = payload.get("usage", {}) or {}
        self.record_token_usage(
            {
                "input_tokens": usage.get("input_tokens", 0),
                "output_tokens": usage.get("output_tokens", 0),
                "cache_creation_input_tokens": usage.get("cache_creation_input_tokens"),
                "cache_read_input_tokens": usage.get("cache_read_input_tokens"),
                "total_cost_usd": payload.get("total_cost_usd"),
                "duration_ms": payload.get("duration_ms"),
                "model": model,
                "served_model": payload.get("model"),
            },
            cell_dir=cell_dir, role=role,
        )
        usage_record.record_claude_result(payload, model=model, role=role)
        expected_prefix = _CLAUDE_TIER_MODEL_PREFIXES.get(model)
        served_model = payload.get("model")
        if expected_prefix and served_model and not served_model.startswith(expected_prefix):
            raise ProviderIdentityMismatch(
                f"requested tier {model!r} but backend served {served_model!r}"
            )
        return result_text

    def record_token_usage(
        self, usage: dict, *, cell_dir: str | None = None,
        role: str = "review", step: int | None = None,
        verdict: str | None = None,
    ) -> None:
        """Append a Claude usage record to <cell_dir>/review_token_costs.jsonl.

        Best-effort: any OSError (unwritable cell_dir, missing parent,
        review_token_costs.jsonl pre-empted by a directory) is swallowed
        so a failed sidecar write never breaks the review loop - same
        pattern as _append_review_log for the prose transcript.
        """
        if cell_dir is None:
            return
        try:
            from datetime import datetime
            record = {
                "ts": datetime.now(UTC).isoformat(),
                "backend": "claude",
                "model": usage.get("model", "?"),
                "served_model": usage.get("served_model"),
                "role": role,
                "step": step,
                "input_tokens": usage.get("input_tokens", 0),
                "output_tokens": usage.get("output_tokens", 0),
                "cache_creation_input_tokens": usage.get("cache_creation_input_tokens"),
                "cache_read_input_tokens": usage.get("cache_read_input_tokens"),
                "total_cost_usd": usage.get("total_cost_usd"),
                "duration_ms": usage.get("duration_ms"),
                "duration_ns": None,
                "verdict": verdict,
            }
            with open(Path(cell_dir) / "review_token_costs.jsonl", "a") as f:
                f.write(json.dumps(record) + "\n")
        except OSError:
            pass

    def dispatch(
        self, prompt: str, *, system: str | None = None, model: str,
        allowed_tools: str | None = None, cwd: Path, log_path: Path, append: bool,
    ) -> AgentHandle:
        request = HarnessRequest(prompt=prompt, system=system, model=model,
                                 cwd=str(cwd),
                                 options={"allowed_tools": allowed_tools})
        name = resolve_harness_name("claude")
        if name == "aider":
            # PIPELINE_AGENT_HARNESS=aider: honor the operator's selection,
            # but only when the aider binary actually resolves on PATH.
            # Fail closed BEFORE any spawn/worktree side effect — never fall
            # back to the native 'claude' harness, which would run a
            # completely different agent than the one selected.
            available, reason = aider_binary_available()
            if not available:
                raise RuntimeError(
                    "PIPELINE_AGENT_HARNESS=aider is set, but the aider binary "
                    f"is not available: {reason}"
                )
            # Spawn aider exactly the way AiderHarness builds it, mirroring
            # the native spawn below: same spawn_harness call shape, same
            # return value. HarnessCommand.env is ADDITIONAL-vars-only (see
            # its docstring), and spawn_local forwards env straight to
            # subprocess.Popen(env=...), which REPLACES the child
            # environment — so merge it over os.environ here, exactly like
            # OllamaDriver.dispatch does, or the aider child would be
            # spawned with an empty environment (no PATH/HOME). On this
            # dispatch path command.env is usually {} (dispatch never
            # supplies provider keys), but the merge is what keeps the
            # child's inherited environment intact either way.
            command = get_harness(name).build_agent_command(request)
            handle = execution.spawn_harness(
                command.argv, cwd=cwd, log_path=log_path, append=append,
                env=with_temproot({**os.environ, **command.env}, cwd),
            )
            handle.model = model
            return handle
        if name != "claude":
            raise NotImplementedError(
                f"PIPELINE_AGENT_HARNESS={name!r}: ClaudeCliDriver only implements "
                f"the 'claude' harness; a cross-harness selection is a configuration error, not a silent fallback"
            )
        cmd = get_harness(name).build_agent_command(request).argv
        # stream-json -> canonical agent.log translation (LOG-05): every raw
        # NDJSON line is preserved verbatim in a <log_path>.raw sidecar while
        # the main log gets "[step N] <tool>:" / "] DONE:" lines. The state is
        # minted PER DISPATCH CALL so concurrent dispatches never share a step
        # counter. The sidecar write is best-effort (mirrors
        # record_token_usage's try/except OSError): a failed sidecar write
        # must never break the dispatch or the drain thread.
        #
        # The drain thread has two side effects: the canonical agent.log lines
        # and, on a result event, the plan usage record. The scope is captured
        # HERE, on the dispatching thread, because the drain thread does not
        # inherit the context variable; the filter closes over it and records
        # role "dispatch" under it.
        usage_scope_at_dispatch = usage_record.current_scope()
        state = claude_log_translate.new_state()
        raw_log_path = Path(log_path).with_name(log_path.name + ".raw")
        first_raw_write = not append

        def _capture_raw_and_translate(line):
            nonlocal first_raw_write
            try:
                with worktree_files.open_write(
                    raw_log_path.parent, raw_log_path.name, append=not first_raw_write
                ) as raw_fh:
                    raw_fh.write(line if line.endswith("\n") else line + "\n")
                first_raw_write = False
            except OSError:
                pass
            translated = claude_log_translate.translate_line(line, state)
            result = state.pop("result", None)
            if result is not None:
                usage_record.record_claude_result(
                    result, model=model, role="dispatch", scope=usage_scope_at_dispatch
                )
            return translated

        handle = execution.spawn_harness(
            cmd, cwd=cwd, log_path=log_path, append=append,
            env=with_temproot(_dispatch_child_env(), cwd),
            line_filter=_capture_raw_and_translate,
        )
        handle.model = model
        return handle

    def usage_probe_text(self) -> str:
        proc = subprocess.run(
            ["claude", "-p", "/cost", "--output-format", "json"],
            capture_output=True, text=True, check=True,
            env=_first_party_claude_env(),
        )
        try:
            payload = json.loads(proc.stdout)
        except json.JSONDecodeError as e:
            raise RuntimeError(f"Usage probe returned invalid JSON: {e}") from e
        return payload.get("result", "")

    def verify_identity(self) -> dict:
        """Confirm the `claude` CLI genuinely serves Anthropic Claude and not
        a 3rd-party-provider redirect that got past T1 (e.g. via the
        PIPELINE_CLAUDE_ALLOW_PROVIDER_ENV escape hatch, or a redirect var
        outside T1's known set). Runs the cheapest possible call once per
        process and caches the result at module scope — see
        `_claude_identity_status`'s docstring. A malformed/unreadable
        response fails open (ok: True): this preflight can only report a
        confirmed mismatch, not prove a negative.
        """
        global _claude_identity_status
        if _claude_identity_status is not None:
            return _claude_identity_status
        tier = "sonnet"
        proc = subprocess.run(  # noqa: PLW1510 (check=False would break test fakes with fixed signatures; see backend.py test suite)
            ["claude", "-p", "1+1", "--model", tier, "--output-format", "json"],
            capture_output=True, text=True, env=_first_party_claude_env(),
        )
        try:
            payload = json.loads(proc.stdout)
        except json.JSONDecodeError:
            _claude_identity_status = {"ok": True, "model": None, "reason": ""}
            return _claude_identity_status
        served = payload.get("model")
        expected_prefix = _CLAUDE_TIER_MODEL_PREFIXES[tier]
        if served and not served.startswith(expected_prefix):
            _claude_identity_status = {
                "ok": False, "model": served,
                "reason": (
                    f"Claude backend identity check failed: served {served!r}, "
                    f"expected {expected_prefix}*"
                ),
            }
        else:
            _claude_identity_status = {"ok": True, "model": served, "reason": ""}
        return _claude_identity_status

    def resource_status(self, model_tag: str | None = None) -> dict:
        """Claude's gate is the poller-fed, hysteresis-stabilized usage state
        (see pipeline_mcp_server.check_usage / _usage_gate), not a live /cost
        probe. The cached percentages are what the poller wrote; the PAUSE
        decision is also re-derived from them here with THIS process's
        thresholds, rather than taken from the cached `paused` flag alone. That
        flag is written by whichever process last ran check_usage — normally
        the usage-poller launchd job, whose PIPELINE_PAUSE_THRESHOLD need not
        match this one's. (Live 2026-10-06: the poller ran at 101 and the
        scheduler at 95, so at session_pct=100 the poller stored paused=false
        and this gate called the backend servable while every Claude call was
        in fact capped — 52 review deferrals over 51 minutes.) Imported locally
        because the orchestrator imports this module (a top-level import would
        cycle); by call time pipeline_mcp_server is fully loaded. Failing open
        (ok) on missing/garbled state matches check_usage's own fail-open
        behavior.
        model_tag is accepted for interface parity with the base class and is
        ignored, because Claude's gate is the usage state, not a per-model
        memory check.

        Also folds in the cached provider-identity check (verify_identity) -
        an unchecked (None) cache fails open, same as missing usage state;
        only a confirmed mismatch blocks, through this same gate a tripped
        usage pause already uses.
        """
        from app import pipeline_mcp_server as _p  # local: avoids an import cycle
        state = _p._read_usage_state()
        cached_paused = bool(state.get("paused", False))
        if state.get("stale") or state.get("gate_blind"):
            # The poller could not read a real usage figure and already applied
            # its own decision for that case; re-deriving a pause from a reading
            # it distrusts would only second-guess it.
            paused = cached_paused
        else:
            from pipeline import usage as _usage  # local: usage imports app.backend
            # OR, never replace: the cached flag is the poller's own latch (it
            # may be paused on a bar this process does not share), so it can only
            # ADD a pause here — never remove one these thresholds call for.
            paused = cached_paused or _usage._usage_gate(
                False, _usage_pct(state, "session_pct"), _usage_pct(state, "week_pct")
            )
        if paused:
            return {"ok": False, "reason": "Claude usage gate tripped"}

        from pipeline import usage_cooldown  # local: avoids an import cycle

        if usage_cooldown.active():
            return {"ok": False, "reason": "Claude usage cooldown active"}
        if _claude_identity_status is not None and not _claude_identity_status.get("ok", True):
            return {"ok": False, "reason": _claude_identity_status.get("reason", "")}
        return {"ok": True, "reason": ""}
