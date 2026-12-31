"""OllamaDriver — the harness mechanics for local models (the native-tool-
calling dispatch loop, the read-only review loop, checkpoint plumbing, the
cost sidecar) - mechanics shared by any local inference server. Which server
actually serves the model (Ollama today; LM Studio/MLX are documented stubs)
is a separate concern, selected via PIPELINE_LOCAL_PROVIDER - see
inference_providers.py.
"""
from __future__ import annotations

import datetime
import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import ClassVar

import httpx

from app import inference_providers, ollama_review_loop
from app.backend_types import AgentHandle
from app.cloud_served import is_cloud_served
from app.harness import HarnessRequest, get_harness, resolve_harness_name
from app.ollama_prompt_utils import (  # noqa: F401 (re-exported: OllamaDriver's methods reference these as bare names)
    _LOCAL_DEFAULT_MODEL,
    _LOCAL_MODEL_TUNING,
    _LOCAL_TIER_ENV,
    _append_review_log,
    _infer_review_tool_call,
    _recover_tool_calls,
    _resolve_local_model,
    _review_msg_chars,
    _run_readonly_tool,
    _trim_review_transcript,
    _tuned_num_ctx,
    _tuned_temperature,
    _tuned_think,
)
from app.ollama_resources import (  # noqa: F401 (re-exported: resource_status() references these as bare names; also re-exported further by app/backend.py)
    _OLLAMA_MODEL_WEIGHTS_CACHE,
    _ollama_loaded_models,
    _ollama_model_weights_mb,
    _ollama_serving_parallelism,
    _total_memory_mb,
)
from pipeline import execution, usage_record
from pipeline.pytest_temproot import with_temproot

# Rough chars-per-token estimate for sizing the review-loop trim budget below
# (no tokenizer available here) - deliberately NOT dynamically calibrated
# like scripts/local_agent.py's _measured_chars_per_token: the trigger for
# _review_loop's proactive trim is the turn's own real, measured
# prompt_eval_count (no estimation involved), and a fixed conservative ratio
# is sufficient for sizing how much to cut once triggered.
_CHARS_PER_TOKEN_ESTIMATE = 4

# Once a review turn's measured prompt_eval_count reaches this fraction of
# num_ctx, _review_loop trims the transcript BEFORE the next turn instead of
# letting it grow unbounded (see that method's trim block for the live
# overflow rates this addresses).
REVIEW_PROACTIVE_TRIM_THRESHOLD = float(
    os.environ.get("PIPELINE_LOCAL_REVIEW_PROACTIVE_TRIM_THRESHOLD", "0.85"))

_REVIEW_LOG_TRUNCATE = 2000

# Providers whose models are served off-host (e.g. litellm fronts a remote
# API): a hosted model has no local VRAM/RAM footprint, so a free-memory
# reading is not evidence about whether it can serve - resource_status()
# skips the free-memory floor for these providers (reachability still
# applies). Future hosted providers extend this registry.
_HOSTED_PROVIDERS = frozenset({"litellm", "gateway", "openai"})

_DEFAULT_MIN_FREE_MEMORY_MB = "512"
# Providers that pin a model's memory for the whole process lifetime with
# nothing to evict (see resource_status's docstring) keep the old, higher
# default; providers that CAN evict under pressure (ollama, lmstudio) use
# the lower _DEFAULT_MIN_FREE_MEMORY_MB unless the operator overrides it.
_PROVIDER_MIN_FREE_MEMORY_MB_DEFAULTS = {"mlx": "2048"}


class OllamaDriver:
    """Backend driver for Ollama's native /api/chat endpoint.

    Uses the native API rather than Ollama's OpenAI-compatible /v1 surface
    because only the native API accepts `options.num_ctx`. That control turned
    out to matter in practice: Ollama's default context (131072) made a 24B
    model's KV cache blow past 24GB of unified memory, forcing a CPU/GPU
    split that made a single completion time out at 600s. Pinning num_ctx to
    a size that actually fits keeps the model 100% on GPU. This is an Ollama-
    specific knob - a future vLLM/cloud driver would set its context size
    differently (server-side, e.g. --max-model-len) and would not share this
    class.

    complete() has two modes, matching ClaudeCliDriver.complete()'s behavior:
    a self-contained prompt (overlord-style: allowed_tools without Bash, no
    cwd) is a single /api/chat round-trip; a review-style call (allowed_tools
    includes Bash + a worktree cwd, see _run_reviewer) runs a blocking
    READ-ONLY tool loop (bash to run tests + view_file) and ends when the model
    calls submit_review, returning a `VERDICT:` block for _parse_verdict. The
    loop exposes no edit tools, so review cannot modify the tree.

    dispatch() runs scripts/local_agent.py as a subprocess in `cwd`, giving
    the model a real native-tool-calling loop (create_file/str_replace/
    view_file/bash/checkpoint/done) to edit files, run tests, use git, and
    checkpoint. It deliberately does NOT use OpenHands: a full investigation
    (Local_LLM_Port_Plan.md §Status/§8) found OpenHands' CLI is the wrong
    harness for a 24B local model - its ~7 bloated tool schemas collapse
    devstral's native `[TOOL_CALLS]` adherence and its strict native-only
    parsing has no recovery when a tool call arrives as text. The minimal
    loop (clean tool set + tolerant parser + non-destructive editor + loop
    guard + commit enforcement) was validated end-to-end on real TDD stories.
    See scripts/local_agent.py for the loop and its guards.

    dispatch() refuses any allowed_tools that excludes Edit/Write: the local
    *dispatch* harness is write-oriented. Read-only roles don't use dispatch()
    at all — review goes through complete()'s review-loop mode above — so this
    guard is just a guard against misconfiguring a write role with read-only
    tools.
    """

    def __init__(self, provider_name: str | None = None) -> None:
        # Resolved per-instance (not module-cached) so a PIPELINE_LOCAL_PROVIDER
        # change between OllamaDriver() constructions takes effect, mirroring
        # this class's own live-env-read pattern elsewhere (see e.g.
        # review_max_steps below). complete()/resource_status() consult it
        # directly; dispatch() forwards self.provider.name to the subprocess
        # as LOCAL_AGENT_PROVIDER, which scripts/local_agent(_oracle).py use
        # to pick between Ollama's streaming /api/chat and a provider's
        # blocking chat() (see MODEL_PROVIDER_ABSTRACTION_PLAN.md S3).
        # provider_name= pins a specific provider (see _DRIVERS' "ollama"/
        # "lmstudio"/"mlx" entries, RELIABILITY_PLAN.md T16), bypassing the
        # env lookup; omitted/None keeps today's PIPELINE_LOCAL_PROVIDER-
        # resolved behavior (the "local" back-compat alias in _DRIVERS).
        self.provider = inference_providers.get_local_provider(provider_name)
        # Provider-scoped PIPELINE_LOCAL_ENDPOINT_<PROVIDER> is checked
        # before the process-wide PIPELINE_LOCAL_ENDPOINT, which is checked
        # before the provider's own default_endpoint (not a hardcoded
        # Ollama-specific fallback) - so two roles pinned to two different
        # local providers in the same process (e.g. dispatch=mlx,
        # review=ollama) resolve independent endpoints instead of silently
        # sharing one global override meant for a single provider. Found via
        # a live production-shaped run where review (ollama) inherited
        # dispatch's (mlx) PIPELINE_LOCAL_ENDPOINT override and 404'd
        # probing Ollama's /api/tags against MLX's port.
        if self.provider.name in ("gateway", "openai"):
            self.endpoint = self.provider.default_endpoint
        else:
            self.endpoint = (
                os.environ.get(f"PIPELINE_LOCAL_ENDPOINT_{self.provider.name.upper()}")
                or os.environ.get("PIPELINE_LOCAL_ENDPOINT")
                or self.provider.default_endpoint
            ).rstrip("/")
        # NOTE: the legacy PIPELINE_LOCAL_TIMEOUT_SECONDS knob (formerly read
        # into self.timeout here) is dead - _chat's wall-clock budget comes
        # from PIPELINE_ROLE_CALL_TIMEOUT_SECONDS via
        # inference_providers.resolve_role_call_timeout(), which no caller-
        # overridable attribute can bypass. See REFERENCE.md's env table.
        # 16384 fits 100% on GPU on a 24GB M4 and gives the agentic loop real
        # headroom; complete()'s self-contained prompts are smaller so the same
        # value is safe there too.
        self.num_ctx = int(os.environ.get("PIPELINE_LOCAL_NUM_CTX", "16384"))
        self.dispatch_timeout = float(
            os.environ.get("PIPELINE_LOCAL_DISPATCH_TIMEOUT_SECONDS", "900"))
        self.max_steps = int(os.environ.get("PIPELINE_LOCAL_MAX_STEPS", "40"))
        self.temperature = float(os.environ.get("PIPELINE_LOCAL_TEMPERATURE", "0.3"))
        self.review_max_steps = int(os.environ.get("PIPELINE_LOCAL_REVIEW_MAX_STEPS", "20"))
        self.chat_max_attempts = int(os.environ.get("PIPELINE_LOCAL_CHAT_MAX_ATTEMPTS", "3"))
        self.chat_retry_backoff = float(os.environ.get("PIPELINE_LOCAL_CHAT_RETRY_BACKOFF", "2"))

    def complete(
        self, prompt: str, *, system: str | None = None, model: str,
        bare: bool = False, allowed_tools: str | None = None, cwd: str | None = None,
        max_tokens: int | None = None,
        cell_dir: str | None = None,
        role: str = "complete",
    ) -> str:
        # max_tokens is not honored by either driver now (see
        # ClaudeCliDriver.complete); Ollama caps the response via the model's
        # own context window (num_ctx in _chat), so we accept the kwarg to
        # satisfy the protocol but don't act on it here.
        # Review-style call: allowed_tools includes Bash and a worktree cwd is
        # given (see _run_reviewer). The model must actually run the tests and
        # read files, then emit a VERDICT — so run a blocking read-only tool
        # loop, mirroring how ClaudeCliDriver.complete() transparently runs a
        # tool loop when `claude -p` is given allowed_tools+cwd. Overlord-style
        # calls (allowed_tools="Read", no cwd) fall through to single-shot.
        if cwd is not None and allowed_tools and "Bash" in allowed_tools.split(","):
            return self._review_loop(prompt, system=system, model=model,
                                     cwd=cwd, cell_dir=cell_dir)

        resolved_model = _resolve_local_model(model, provider=getattr(self.provider, "name", "ollama"))
        messages = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})
        try:
            envelope = self._chat(messages, resolved_model)
        except httpx.HTTPError as e:
            raise RuntimeError(
                f"Local backend at {self.endpoint} (model={resolved_model}) "
                f"is unreachable or errored: {e}"
            ) from e
        # envelope is the full /api/chat response; the assistant message
        # is in ["message"]. record_token_usage is best-effort and a no-op
        # when cell_dir is None, matching ClaudeCliDriver.complete()'s
        # "only record on the structured path" policy.
        usage_record.record_ollama_envelope(
            envelope, model=resolved_model, role=role,
            provider=getattr(self.provider, "name", "ollama"),
        )
        if cell_dir is not None:
            self.record_token_usage(
                {
                    "input_tokens": envelope.get("prompt_eval_count", 0),
                    "output_tokens": envelope.get("eval_count", 0),
                    "duration_ns": envelope.get("total_duration"),
                    "model": resolved_model,
                },
                cell_dir=cell_dir, role=role,
            )
        return envelope["message"]["content"]

    def _chat(self, messages: list, model: str, tools: list | None = None) -> dict:
        # num_ctx/temperature are resolved per call (env override > per-model
        # tuning table > constructor default), mirroring dispatch()'s
        # PIPELINE_LOCAL_MAX_STEPS pattern below, so a per-model override set
        # after this driver was constructed (e.g. tests/benchmark/models.py's
        # gptoss row, or an entry in _LOCAL_MODEL_TUNING) actually takes
        # effect for complete()/review calls too, instead of being silently
        # shadowed by the value captured at OllamaDriver.__init__ time.
        # The actual wire call (request shape, 429 detection, response
        # envelope) lives in self.provider - see inference_providers.py.
        num_ctx = _tuned_num_ctx(model, self.num_ctx, endpoint=self.endpoint)
        temperature = _tuned_temperature(model, self.temperature)
        think = _tuned_think(model)
        # Returns the full response envelope (not just the "message" body)
        # so callers that have structured usage data (review loop's
        # prompt_eval_count/eval_count/total_duration for the per-call
        # token-cost sidecar) can extract it. The single-shot complete()
        # path peels off ["message"] itself; the review loop peels off
        # both the message and the usage fields.
        last_exc: Exception | None = None
        # The 2026-09-02 scheduler freeze (pid 1609 wedged ~40 min in
        # sock_recv) was a retry loop whose budget reset on every attempt: 3
        # attempts x a 600s per-attempt timeout outlives any single timeout.
        # The wall-clock deadline is therefore computed ONCE, before the
        # first attempt, from PIPELINE_ROLE_CALL_TIMEOUT_SECONDS (via
        # inference_providers.resolve_role_call_timeout()), and is never
        # reassigned inside the loop - the whole call is bounded by it no
        # matter how many attempts fit. No caller-overridable attribute is
        # consulted here: a None override must never reach the wire as "no
        # timeout".
        role_call_timeout = inference_providers.resolve_role_call_timeout()
        started = time.monotonic()
        deadline = started + role_call_timeout
        attempts = max(1, int(self.chat_max_attempts))
        attempts_made = 0
        for attempt in range(1, attempts + 1):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break  # budget spent - do not sleep/retry past the deadline
            attempts_made += 1  # a real wire attempt is starting
            try:
                return self.provider.chat(
                    messages, model=model, num_ctx=num_ctx, temperature=temperature,
                    tools=tools, endpoint=self.endpoint,
                    timeout=min(role_call_timeout, remaining),
                    think=think,
                )
            except httpx.HTTPStatusError as e:
                if e.response.status_code < 500:
                    raise  # 4xx - bad request, retrying is pointless
                last_exc = e
            except httpx.TransportError as e:
                last_exc = e  # connect/read/timeout stall - transient, retry
            remaining = deadline - time.monotonic()
            if attempt < attempts and remaining > 0:
                # Cap the backoff at the remaining budget so a retry never
                # sleeps past the global deadline.
                time.sleep(min(self.chat_retry_backoff * attempt, remaining))
        if last_exc is None:
            last_exc = httpx.ReadTimeout(
                f"role-call budget of {role_call_timeout:.1f}s expired before "
                f"any attempt could run"
            )
        elapsed = time.monotonic() - started
        if attempts_made == 0:
            raise RuntimeError(
                f"Local backend at {self.endpoint} (model={model}) is "
                f"unreachable or errored: the role-call budget expired "
                f"before any attempt could run ({elapsed:.1f}s elapsed): "
                f"{last_exc}"
            ) from last_exc
        raise RuntimeError(
            f"Local backend at {self.endpoint} (model={model}) is unreachable "
            f"or errored after {attempts_made} attempt(s) in "
            f"{elapsed:.1f}s: {last_exc}"
        ) from last_exc

    # Read-only tools for the review loop. No create/edit — review must not
    # modify the tree (the "review does not merge / does not edit" guarantee).
    # bash is needed to run the test suite; like the Claude reviewer's
    # Bash+Read, it is not sandboxed, but it runs in the isolated worktree.
    # submit_review is the explicit terminator (like dispatch's `done`): far
    # more reliable for a weak local model than scanning free prose for a
    # VERDICT line, which in testing it failed to emit cleanly.
    _REVIEW_TOOLS: ClassVar[list[dict]] = [
        {"type": "function", "function": {
            "name": "bash", "description": "Run a bash command in the worktree (run tests, git diff/log, etc.).",
            "parameters": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}}},
        {"type": "function", "function": {
            "name": "view_file", "description": "Show a file's contents with line numbers.",
            "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}}},
        {"type": "function", "function": {
            "name": "submit_review", "description": "Submit your final review verdict. Call this once, after running the tests and inspecting the changes. If verdict is REQUEST_CHANGES, summary is required and must list the specific problems: which file, what is wrong, and what must change.",
            "parameters": {"type": "object", "properties": {
                "verdict": {"type": "string", "enum": ["APPROVE", "REQUEST_CHANGES"]},
                "summary": {"type": "string", "description": "brief justification; required when verdict is REQUEST_CHANGES - state the specific file, problem, and required fix"},
                "pr_title": {"type": "string", "description": "PR title (if APPROVE)"},
                "pr_body": {"type": "string", "description": "PR body (if APPROVE)"}},
                "required": ["verdict"]}}},
    ]

    def _review_loop(self, prompt: str, *, system: str | None, model: str,
                      cwd: str, cell_dir: str | None = None) -> str:
        """Blocking read-only agentic loop for review. The model runs tests and
        reads files via tools, then calls submit_review with its verdict. Returns
        a `VERDICT: ...` text block (so pipeline_mcp_server._parse_verdict, shared
        with the Claude path, scans it unchanged). Uses the same tolerant parsing
        as dispatch, plus key-based tool inference, since the local model
        intermittently emits tool calls as text and drops the tool name."""
        ctx = ollama_review_loop.start_review(self, model, cwd, cell_dir)
        messages = ollama_review_loop.build_messages(prompt, system)
        state = ollama_review_loop.ReviewState()
        verdict = ollama_review_loop.run_review_steps(ctx, state, messages)
        if verdict is not None:
            return verdict
        salvaged = ollama_review_loop.salvage_terminal_verdict(cwd, state.last_prose)
        if salvaged is not None:
            return salvaged
        final = ollama_review_loop.final_verdict_call(ctx, messages)
        if final is not None:
            return final
        _append_review_log(cwd, f"no verdict ({state.fallthrough_reason})\n")
        return ""

    # The local agent loop lives in a standalone script so it can run as a
    # pollable subprocess; run it with this project's venv python (which has
    # httpx and can import pipeline_mcp_server for in-process checkpointing).
    _AGENT_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "local_agent.py"
    _AGENT_SCRIPT_ORACLE = Path(__file__).resolve().parent.parent / "scripts" / "local_agent_oracle.py"
    _VENV_PYTHON = Path(__file__).resolve().parent.parent / ".venv" / "bin" / "python3"

    def record_token_usage(
        self, usage: dict, *, cell_dir: str | None = None,
        role: str = "review", step: int | None = None,
        verdict: str | None = None,
    ) -> None:
        """Append an Ollama usage record to <cell_dir>/review_token_costs.jsonl.

        Same JSONL sidecar as ClaudeCliDriver.record_token_usage; populated
        fields differ because Ollama's /api/chat envelope has
        prompt_eval_count/eval_count/total_duration (nanoseconds) but no
        cache fields. The backend is this driver's provider (openai, mlx,
        ...), and total_cost_usd is priced from the registry the same way
        as the usage record, or None when no price is declared. Best-effort:
        OSError is swallowed so a failed sidecar write never breaks the
        review loop - same pattern as ClaudeCliDriver.record_token_usage and
        _append_review_log.
        """
        if cell_dir is None:
            return
        provider_name = getattr(self.provider, "name", "ollama")
        model = usage.get("model", "?")
        input_tokens = usage.get("input_tokens", 0)
        output_tokens = usage.get("output_tokens", 0)
        try:
            record = {
                "ts": datetime.datetime.now(datetime.UTC).isoformat(),
                "backend": provider_name,
                "model": model,
                "role": role,
                "step": step,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cache_creation_input_tokens": None,
                "cache_read_input_tokens": None,
                "total_cost_usd": usage_record.priced_cost(
                    provider_name, model, input_tokens, output_tokens
                ),
                "duration_ms": None,
                "duration_ns": usage.get("duration_ns"),
                "verdict": verdict,
            }
            with open(Path(cell_dir) / "review_token_costs.jsonl", "a") as f:
                f.write(json.dumps(record) + "\n")
        except OSError:
            pass

    def _apply_cloud_relaxation(self, env: dict, resolved_model: str, max_steps: int) -> int:
        """Raise the step cap and wall-clock limit, and turn the park guards
        off, for a cloud-served model; return the step cap to use. On-device
        dispatch is returned unchanged."""
        if not is_cloud_served(
            self.provider.name, resolved_model, endpoint=self.endpoint
        ):
            return max_steps
        if "LOCAL_AGENT_PARK_ENABLED" not in os.environ:
            env["LOCAL_AGENT_PARK_ENABLED"] = "0"
        # Must stay below PIPELINE_DISPATCH_WATCHDOG_SECONDS (3600), or the
        # watchdog kills the run before its own time limit can resume it.
        env["LOCAL_AGENT_TIMEOUT"] = os.environ.get(
            "PIPELINE_CLOUD_DISPATCH_TIMEOUT_SECONDS", "2700")
        return int(os.environ.get("PIPELINE_CLOUD_MAX_STEPS", "120"))

    def dispatch(
        self, prompt: str, *, system: str | None = None, model: str,
        allowed_tools: str | None = None, cwd: Path, log_path: Path, append: bool,
        acceptance: list[str] | None = None,
        story_summary: str = "",
        resume_transcript_path: Path | None = None,
        resume_append_content: str | None = None,
        rework_full_suite: bool = False,
        review_feedback_rework: bool = False,
        test_scope_spec: dict | None = None,
        verify_commands: list[str] | None = None,
        scope_files: list[str] | None = None,
    ) -> AgentHandle:
        if allowed_tools and not ({"Edit", "Write"} & set(allowed_tools.split(","))):
            raise NotImplementedError(
                f"OllamaDriver.dispatch is a writing/coding harness and cannot "
                f"honor read-only allowed_tools={allowed_tools!r} (it would let "
                f"the agent edit files anyway). Keep this role on claude until a "
                f"read-only local tool set is implemented and verified."
            )
        resolved_model = _resolve_local_model(model, provider=getattr(self.provider, "name", "ollama"))
        # Fix #1: if the story carries an `acceptance` block, switch to the
        # oracle-graded harness variant (script + MODE env). The list is
        # passed as a JSON string to keep the env-var contract uniform with
        # the other LOCAL_AGENT_* knobs.
        acceptance = acceptance or []
        oracle_mode = bool(acceptance)
        agent_script = self._AGENT_SCRIPT_ORACLE if oracle_mode else self._AGENT_SCRIPT
        name = resolve_harness_name('local')
        if name != 'local':
            raise NotImplementedError(
                f"PIPELINE_AGENT_HARNESS={name!r}: OllamaDriver only implements "
                f"the 'local' harness; a cross-harness selection is a configuration error, not a silent fallback"
            )
        command = get_harness(name).build_agent_command(HarnessRequest(prompt=prompt, system=system, model=resolved_model, cwd=str(cwd), acceptance=acceptance or None, options={'python_executable': str(self._VENV_PYTHON), 'agent_script': str(agent_script), 'model': resolved_model, 'system': system or '', 'task': prompt, 'endpoint': self.endpoint, 'timeout': str(self.dispatch_timeout), 'provider': self.provider.name}))
        env = {
            **os.environ,
            **command.env,
        }
        # The agent loop runs its tool calls in this child process, so the
        # namespace the dispatcher is bound to must travel with it: without
        # this, checkpoint and patch calls land in the default partition.
        from pipeline.actor import current_namespace

        env["PIPELINE_WORKER_NAMESPACE"] = current_namespace()
        # num_ctx/temperature are resolved per dispatch (env override >
        # per-model tuning table > constructor default) so a per-model
        # override (e.g. tests/benchmark/models.py's gptoss row, or an entry
        # in _LOCAL_MODEL_TUNING keyed on the resolved model tag) actually
        # takes effect instead of being silently shadowed by the value
        # captured at OllamaDriver.__init__ time. Fall back to that captured
        # value when neither is set, so existing callers that rely on the
        # constructor default are not broken.
        num_ctx = _tuned_num_ctx(resolved_model, self.num_ctx, endpoint=self.endpoint)
        # Resolve temperature: use raw env if set to preserve boundary values
        temp_env = os.environ.get("PIPELINE_LOCAL_TEMPERATURE")
        if temp_env is not None:
            if temp_env == "":
                raise ValueError("empty PIPELINE_LOCAL_TEMPERATURE")
            temp_str = temp_env
        else:
            temp_str = str(_tuned_temperature(resolved_model, self.temperature))
        env["PIPELINE_TRANSPORT_NUM_CTX"]     = str(num_ctx)
        env["PIPELINE_TRANSPORT_TEMPERATURE"] = temp_str
        # PIPELINE_LOCAL_MAX_STEPS is the real, plist-honored step-cap knob



        # for the dispatch agent. Re-read it on every dispatch so launchd /
        # shell edits to the env actually take effect instead of being
        # silently shadowed by the value captured at OllamaDriver.__init__
        # time. Fall back to that captured value when the env var is unset,
        # so existing callers that rely on the constructor default are not
        # broken.
        max_steps = int(
            os.environ.get("PIPELINE_LOCAL_MAX_STEPS", str(self.max_steps))
        )
        # Cloud-model relaxation: a cloud-served frontier model (a ":cloud"
        # tag, a registry entry classed capable, or any tag on a hosted
        # endpoint such as https://ollama.com) is not a constrained on-device
        # model.
        # Give it a longer step leash than the on-device cap so a hard
        # multi-file story can finish, and disable the weak-model park guards
        # (LOCAL_AGENT_PARK_ENABLED kill-switch) so off-task-drift / read-heavy
        # / net-progress nudges steer but never terminate a capable model's
        # legitimate deep investigation or cross-file edits. num_ctx is already
        # raised via _tuned_num_ctx's :cloud branch. Genuine on-device dispatch
        # (gemma4, gpt-oss, devstral, qwen-mlx) is untouched - it keeps the
        # 60-step cap and the park guards it needs. An explicit
        # LOCAL_AGENT_PARK_ENABLED in the environment is honored, not clobbered.
        max_steps = self._apply_cloud_relaxation(env, resolved_model, max_steps)
        env["PIPELINE_TRANSPORT_MAX_STEPS"] = str(max_steps)

        # think is resolved the same way as num_ctx/temperature (env override
        # > per-model _LOCAL_MODEL_TUNING entry > omitted); anything else
        # leaves LOCAL_AGENT_THINK unset and local_agent.py omits the `think`
        # key from the /api/chat body entirely (no-op for models with no
        # tuned opinion). See scripts/local_agent.py THINK/_ollama_payload
        # and test_backend.py.
        think = _tuned_think(resolved_model)
        if think is not None:
            env["LOCAL_AGENT_THINK"] = "true" if think is True else (
                "false" if think is False else think
            )
        if oracle_mode:
            env["LOCAL_AGENT_ACCEPTANCE"] = json.dumps(acceptance)
            env["LOCAL_AGENT_MODE"] = "oracle"
            env["LOCAL_AGENT_STORY_SUMMARY"] = story_summary
        # L1 (REVIEWER_ESCALATION_PLAN.md): on a CI-fail-rework redispatch,
        # raise the agent's done-bar to full-suite-green. Only set when the
        # caller explicitly opts in (a CI-triggered rework); cold-start
        # dispatchs leave it unset so the oracle-green bar is unchanged.
        if rework_full_suite:
            env["LOCAL_AGENT_REWORK_FULL_SUITE"] = "1"
        # Reviewer-feedback rework: a signal distinct from rework_full_suite,
        # which both kinds of rework share. The oracle harness stands its
        # automatic done-bar down while this is set, because the oracle is
        # usually already green when such a round starts.
        if review_feedback_rework:
            env["LOCAL_AGENT_REVIEW_FEEDBACK_REWORK"] = "1"
        if test_scope_spec is not None:
            env["LOCAL_AGENT_TEST_SCOPE"] = json.dumps(test_scope_spec, sort_keys=True)
        if verify_commands:
            env["LOCAL_AGENT_VERIFY_COMMANDS"] = json.dumps(verify_commands)
        if scope_files:
            env["LOCAL_AGENT_SCOPE_FILES"] = json.dumps(scope_files)
        # Always persist the transcript so a later rework redispatch can
        # resume the prior message history instead of rebuilding a cold-start
        # prompt. The path is deterministic and lives inside the worktree (cwd)
        # so reworks — which reuse the existing worktree — find the same file.
        env["LOCAL_AGENT_TRANSCRIPT_PATH"] = str(Path(cwd) / ".agent_transcript.json")
        # Resume path: when set (a rework redispatch with an existing
        # transcript), local_agent.py loads the prior transcript and appends
        # resume_append_content (the reviewer's feedback) as a user message
        # instead of cold-starting from LOCAL_AGENT_TASK.
        if resume_transcript_path is not None:
            env["LOCAL_AGENT_RESUME_TRANSCRIPT_PATH"] = str(resume_transcript_path)
        if resume_append_content is not None:
            env["LOCAL_AGENT_RESUME_APPEND_CONTENT"] = resume_append_content
        env = with_temproot(env, Path(cwd))
        argv = command.argv
        handle = execution.spawn_harness(
            argv, cwd=cwd, log_path=log_path, append=append, env=env,
        )
        handle.model = resolved_model
        return handle

    def usage_probe_text(self) -> str:
        raise NotImplementedError(
            "OllamaDriver has no usage/cost concept - its resource gate is "
            "resource_status() (Ollama reachability), not a /cost probe."
        )

    def resource_status(self, model_tag: str | None = None) -> dict:
        """Local backend has no usage/cost limit to respect, so the gate is
        (1) whether the local inference server is up, and (2) T13: whether
        the host has enough free memory to actually run a dispatch on it -
        reachability alone doesn't mean there's headroom to complete one (see
        the qwen3-coder:30b session where free memory dropped to ~70MB and
        macOS silently killed backgrounded processes). (The concurrency
        ceiling is enforced separately by advance_pipeline via
        MAX_CONCURRENT_AGENTS.) This is what unlocks overnight autonomy
        decoupled from Claude's weekly limit: as long as the server is
        reachable and the host has headroom, local dispatch keeps running.
        Delegates to self.provider (never raises: an unimplemented stub
        provider reports "not ok" here rather than propagating
        NotImplementedError out of a method whose contract is to always
        return an {ok, reason} dict). Reachability is checked first and
        short-circuits the memory check entirely - an unreachable server
        can't dispatch regardless of memory, and that failure is the more
        actionable one to report.

        The floor itself is per-provider (`PIPELINE_LOCAL_MIN_FREE_MEMORY_MB_
        <PROVIDER>`, e.g. `_MLX`, falling back to the generic
        `PIPELINE_LOCAL_MIN_FREE_MEMORY_MB` when unset): Ollama can evict a
        model under pressure, so headroom above the generic floor is a real
        safety margin against runaway VRAM swapping, but mlx_lm.server pins
        one model's full footprint for its entire process lifetime with
        nothing to evict - once a model large enough to leave under 2048mb
        free is loaded, free memory never recovers, and the generic floor
        gates dispatch permanently (not transiently) for as long as the
        server runs (observed live 2026-07-14: free memory settled at
        ~1000-1900mb for the whole session with a 16GB model resident,
        never once clearing 2048mb). advance_pipeline's memory-pressure
        exception (RELIABILITY_PLAN.md Mode 18/T18) deliberately never
        interrupts an in-progress story on this gate on the theory that the
        pressure is transient and will clear - true for a one-time cold-load
        spike, false for MLX's steady state, so an ungated MLX floor would
        silently paralyze all future dispatch on this plan. The override
        does not change the generic floor or any other provider's default.
        The unset-env default is itself provider-aware: 2048mb for mlx
        (matching the steady-state measurement above), 512mb generically for
        providers that can evict a resident model (ollama, lmstudio) -- an
        explicit PIPELINE_LOCAL_MIN_FREE_MEMORY_MB or per-provider override
        always wins over either default.

        For Ollama there is a third, ORTHOGONAL check after the floor: the
        configured model's weights against TOTAL physical RAM, refusing a
        model too large to serve on this host at all (see the check's own
        comment for why it is not folded into the free-memory floor, and for
        the live calibration behind the default fraction). Like every other
        component here it fails open - an unresolvable tag, a cloud-served
        tag with no local footprint, or an unreadable total-RAM figure all
        leave dispatch permitted. The floor is likewise skipped for hosted
        providers (_HOSTED_PROVIDERS): their models are served off-host with
        no local VRAM/RAM footprint, so a free-memory reading is not evidence
        about whether they can serve.
        """
        try:
            ok, reason = self.provider.reachable(self.endpoint)
        except NotImplementedError as e:
            return {"ok": False, "reason": str(e)}
        if not ok:
            return {"ok": ok, "reason": reason}
        # Resolve the effective model tag for THIS story's gate. Callers pass
        # the story's resolved model; when omitted we fall back to the
        # env-default on-device tag (today's behavior). A :cloud-served tag
        # has zero local VRAM footprint, so the free-memory floor is
        # irrelevant to it - skip the floor for :cloud (reachability above
        # still applies). On-device tags keep the floor exactly as before.
        tag = model_tag if model_tag is not None else os.environ.get(
            "PIPELINE_LOCAL_MODEL_DEFAULT", _LOCAL_DEFAULT_MODEL
        )
        free_mb = self._free_memory_mb()
        # Hosted providers (see _HOSTED_PROVIDERS) serve their models
        # off-host: a hosted model has no local VRAM/RAM footprint, so a
        # free-memory reading is not evidence about whether it can serve -
        # skip the floor for them the same way it is skipped for cloud-served
        # models (reachability above still applies). A cloud-served model is
        # decided by tag suffix, registry class and endpoint together, so a
        # plain-named model on https://ollama.com skips the floor too.
        if free_mb is not None and not (
            is_cloud_served(self.provider.name, tag, endpoint=self.endpoint)
            or self.provider.name in _HOSTED_PROVIDERS
        ):
            provider_env = f"PIPELINE_LOCAL_MIN_FREE_MEMORY_MB_{self.provider.name.upper()}"
            provider_default = _PROVIDER_MIN_FREE_MEMORY_MB_DEFAULTS.get(
                self.provider.name, _DEFAULT_MIN_FREE_MEMORY_MB
            )
            floor_mb = int(os.environ.get(
                provider_env,
                os.environ.get("PIPELINE_LOCAL_MIN_FREE_MEMORY_MB", provider_default),
            ))
            if free_mb < floor_mb:
                return {
                    "ok": False,
                    "reason": f"insufficient free memory ({free_mb}mb < {floor_mb}mb floor)",
                }
        # Model-too-big-for-this-host gate. Deliberately ORTHOGONAL to the
        # free-memory floor above rather than folded into it: an earlier
        # attempt required `free >= floor + weights`, which paralyzed
        # dispatch outright (measured live on a 24576mb host: free 10837mb
        # against a 15202mb requirement, so every tick reported not-ok and
        # no local story could ever dispatch) - the same failure the floor's
        # own docstring warns about. Free memory is the wrong denominator on
        # macOS, which compresses and evicts under pressure: a 13GB model
        # demonstrably loads with well under 13GB "available".
        #
        # Weights against TOTAL physical RAM is the stable discriminator,
        # calibrated on live evidence: gpt-oss:20b (13154mb, 53.5% of
        # 24576mb) is the validated local workhorse, while devstral:24b
        # (~15GB, ~61%) 500-storms on every request (1-3 minutes per
        # failure) and cannot serve at all. The default fraction sits
        # between them, leaving the validated model ~6 points of margin -
        # deliberately biased toward never gating a model that works, since
        # a persistently-unservable model is ALSO caught downstream by the
        # infra-failure streak escalation (defense in depth, and the far
        # less damaging place to be wrong).
        #
        # Ollama-only: LM Studio JIT-loads with no equivalent listing, and
        # MLX pins one model for its process lifetime (already covered by
        # its provider-scoped floor override).
        if self.provider.name == "ollama":
            model_tag = tag
            weights_mb = _ollama_model_weights_mb(self.endpoint, model_tag)
            total_mb = _total_memory_mb()
            max_fraction = float(os.environ.get(
                "PIPELINE_LOCAL_MAX_MODEL_RAM_FRACTION", "0.60"))
            # `weights_mb` of 0 is a cloud-served tag (no local footprint);
            # None is an unresolvable tag or a failed probe. Both fail open.
            if weights_mb and total_mb and weights_mb > total_mb * max_fraction:
                return {
                    "ok": False,
                    "reason": (
                        f"model {model_tag} too large for this host "
                        f"({weights_mb}mb weights > {max_fraction:.0%} of "
                        f"{total_mb}mb total RAM); it will thrash rather than "
                        f"serve - pick a smaller model or raise "
                        f"PIPELINE_LOCAL_MAX_MODEL_RAM_FRACTION"
                    ),
                }
        return {"ok": ok, "reason": reason}

    def _free_memory_mb(self) -> int | None:
        """Best-effort available-memory read via macOS's vm_stat, in MB.

        Sums free + inactive + purgeable pages, not free alone: inactive and
        purgeable pages are readily reclaimable under real pressure - the
        same accounting macOS's own memory-pressure tooling uses - so a
        free-only read materially understates real headroom.
        RELIABILITY_PLAN.md's T12 (2026-07-13) observed the strict-free
        floor tripping every dispatch tick while a resident model held pages
        that were never actually scarce, stalling dispatch for hours.
        Missing inactive/purgeable fields (an unexpected vm_stat output
        shape) degrade that term to 0 rather than aborting the whole read -
        free alone is still a valid, if less generous, answer.

        Returns None (never raises) on any subprocess/parse failure - a
        non-macOS host without vm_stat, an unexpected output shape, or a
        timeout - so resource_status()'s memory-floor check fails open
        ("can't determine memory" is not the same as "low memory") rather
        than blocking dispatch on a platform where the check can't run.
        """
        try:
            result = subprocess.run(  # noqa: PLW1510 (check=False would break test fakes with fixed signatures; see backend.py test suite)
                ["vm_stat"], capture_output=True, text=True, timeout=5,
            )
            if result.returncode != 0:
                return None
            page_size_match = re.search(r"page size of (\d+) bytes", result.stdout)
            free_pages_match = re.search(r"Pages free:\s+(\d+)\.", result.stdout)
            if not page_size_match or not free_pages_match:
                return None
            page_size = int(page_size_match.group(1))
            free_pages = int(free_pages_match.group(1))
            inactive_match = re.search(r"Pages inactive:\s+(\d+)\.", result.stdout)
            purgeable_match = re.search(r"Pages purgeable:\s+(\d+)\.", result.stdout)
            inactive_pages = int(inactive_match.group(1)) if inactive_match else 0
            purgeable_pages = int(purgeable_match.group(1)) if purgeable_match else 0
            available_pages = free_pages + inactive_pages + purgeable_pages
            return (available_pages * page_size) // (1024 * 1024)
        except (OSError, ValueError, subprocess.SubprocessError):
            return None
