"""Scoped usage records: which plan/story/attempt a billable call belongs to.

A provider call is billable to exactly one plan and story attempt, but the code
that receives the provider response (backend transports, log translators) does
not know which story is being worked on. Rather than thread ``plan_name`` /
``story_key`` through every provider call, the story-scoped entry point binds a
scope with :func:`usage_scope` (or the :func:`scoped_story_call` decorator) and
any code underneath records with :func:`record_usage` and no arguments about
attribution.

The scope lives in a :class:`contextvars.ContextVar`, the same pattern as
``pipeline.actor.bind_correlation_id``, so it is per-thread and per-task and
nesting restores the enclosing binding exactly.

A usage record is a *record store record* (ADR 0012 decision 3) with the FIXED
key set in :data:`USAGE_FIELDS`: :func:`record_usage` appends it through the
store's namespaced record view (``_ServerRef('_store').records()``), the same
family as the outbox, so the append happens on the calling thread and joins a
held store transaction. The file store's record view keeps writing the per-plan
JSONL sidecar (``persistence._write_usage_record``), so the on-disk layout is
unchanged while the write path is the store's.

The field set is closed on purpose: it is an accounting artefact, so it carries
counts, ids and cost - never prompts, completions or any other payload. Values
arrive from provider responses and are therefore untrusted: token counts are
sanitized to non-negative ints, money and duration to non-negative numbers or
``None``, and a failure to write is dropped rather than propagated, because
losing an accounting line must never fail the work it was accounting for. A
record the store *refuses* (an invalid key, an invalid record) is dropped the
same way: nothing is stored and nothing is exported to telemetry, so a record
the store did not take is never reported as if it had been.
"""

from __future__ import annotations

import functools
import logging
import math
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

from app import role_registry

from . import telemetry_usage
from .actor import current_correlation_id, current_namespace
from .concurrency import _ServerRef
from .store_records import USAGE_RECORD_FIELDS

#: The complete, closed key set of a usage record. Anything not listed here is
#: not an accounting fact and must not be written.  This is the *same object* as
#: the store contract's :data:`pipeline.store_records.USAGE_RECORD_FIELDS`: the
#: artefact a caller writes and the field set a store validates cannot drift.
USAGE_FIELDS: tuple[str, ...] = USAGE_RECORD_FIELDS

logger = logging.getLogger(__name__)

#: The live record store, read from ``pipeline.server`` at call time (the
#: ``_ServerRef`` rule every store caller follows) so
#: ``monkeypatch.setattr(pipeline.server, "_store", ...)`` lands, and reloads of
#: either module keep seeing one binding.
_store = _ServerRef("_store")

#: The scope bound by :func:`usage_scope`: ``{"plan", "story_key", "attempt"}``.
_SCOPE: ContextVar[dict[str, Any] | None] = ContextVar("pipeline_usage_scope", default=None)


def _records() -> Any:
    """Return the live store's namespaced record view (ADR 0012).

    The file and sqlite stores expose the record contract through
    :meth:`records`; a store that *is* a record store (the in-memory one) is
    its own view, so it is used directly.
    """
    view = getattr(_store, "records", None)
    return _store if view is None else view()


def _token_count(value: Any) -> int:
    """Return *value* as a non-negative token count, or 0 when it is not one.

    ``bool`` is rejected explicitly: ``isinstance(True, int)`` is ``True``, and
    a flag is not a token count.
    """
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value


def _is_non_negative_number(value: Any) -> bool:
    """True for a finite, non-negative int or float; a bool is not a count."""
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value >= 0
    )


def priced_cost(
    provider: str, model: str, input_tokens: Any, output_tokens: Any
) -> float | None:
    """Return the USD cost of one call from the registry's declared prices.

    Both prices for *model* (as served by *provider*) must be declared: the
    cost is the input tokens at the input price plus the output tokens at the
    output price, per million tokens. Anything unknown is ``None``, never
    ``0.0``, because zero would claim the call was free: no price, a missing
    side, an unknown provider or model, or a registry that will not load.
    The registry is the only source; a cost arriving from a plan, a request
    or a team setting is never trusted.
    """
    if not (_is_non_negative_number(input_tokens) and _is_non_negative_number(output_tokens)):
        return None
    try:
        registry = role_registry.load_registry()
    except (role_registry.RoleRegistryError, OSError) as exc:
        logger.warning("usage cost unknown: model registry unusable", extra={"error_type": type(exc).__name__})
        return None
    prices = role_registry.declared_prices(registry, provider, model)
    if prices is None:
        return None
    input_price, output_price = prices
    if input_price is None or output_price is None:
        return None
    return input_tokens / 1_000_000 * input_price + output_tokens / 1_000_000 * output_price


def _measure(value: Any) -> int | float | None:
    """Return *value* as a non-negative number, or ``None`` when it is not one.

    A legitimate ``0`` (a cached call costing nothing, a sub-millisecond call)
    is preserved; only non-numbers and negatives become ``None``.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return None
    return value


@contextmanager
def usage_scope(
    plan_name: str, story_key: str, *, attempt: int | None = None
) -> Iterator[None]:
    """Bind the plan/story/attempt that records written inside this block belong to."""
    token = _SCOPE.set({"plan": plan_name, "story_key": story_key, "attempt": attempt})
    try:
        yield
    finally:
        _SCOPE.reset(token)


def current_scope() -> dict[str, Any] | None:
    """Return a copy of the bound scope, or ``None`` when nothing is bound.

    A copy: the binding is shared by everything running under it, so a caller
    that mutates the returned dict must not be able to re-attribute later
    records.
    """
    bound = _SCOPE.get()
    return dict(bound) if bound is not None else None


def is_recording() -> bool:
    """True while a scope is bound, i.e. while ``record_usage`` would write."""
    return _SCOPE.get() is not None


def record_usage(
    *,
    role: str,
    backend: str,
    model: str,
    input_tokens: Any = 0,
    output_tokens: Any = 0,
    cache_creation_input_tokens: Any = None,
    cache_read_input_tokens: Any = None,
    cost_usd: Any = None,
    duration_ms: Any = None,
    served_model: str | None = None,
    scope: dict[str, Any] | None = None,
) -> None:
    """Append one usage record for a provider call. Never raises.

    The attribution is *scope* when given (a drain thread recording a call it
    handled on another thread's behalf), else the scope bound on this thread.
    With neither, the call is not attributable and nothing is written - no
    record, no file.

    Every value comes from a provider response and is sanitized here; a write
    failure is logged as a warning naming only the exception type and dropped,
    so accounting can never break the work being accounted for.
    """
    try:
        bound = scope if scope is not None else current_scope()
        if bound is None:
            return

        record: dict[str, Any] = {
            "ts": datetime.now(UTC).isoformat(),
            "plan": bound.get("plan"),
            "story_key": bound.get("story_key"),
            "attempt": bound.get("attempt"),
            "correlation_id": current_correlation_id() or None,
            "role": str(role),
            "backend": str(backend),
            "model": str(model),
            "served_model": None if served_model is None else str(served_model),
            "input_tokens": _token_count(input_tokens),
            "output_tokens": _token_count(output_tokens),
            "cache_creation_input_tokens": _token_count(cache_creation_input_tokens),
            "cache_read_input_tokens": _token_count(cache_read_input_tokens),
            "cost_usd": _measure(cost_usd),
            "duration_ms": _measure(duration_ms),
        }
        _records().append_usage(current_namespace(), record["plan"], record)
        telemetry_usage.record(record)
    except Exception as exc:  # noqa: BLE001 - accounting must never break a call
        logger.warning("usage record dropped", extra={"error_type": type(exc).__name__})


def scoped_story_call(fn):
    """Decorate a story-scoped method so its body runs inside a usage scope.

    The decorated method keeps its signature: ``(self, plan_name, story_key,
    ...)``. The two attribution arguments become the bound scope rather than
    being passed down to provider code that does not want them.
    """

    @functools.wraps(fn)
    def wrapper(self, plan_name, story_key, *args, **kwargs):
        with usage_scope(plan_name, story_key):
            return fn(self, plan_name, story_key, *args, **kwargs)

    return wrapper


def record_claude_result(
    payload: dict[str, Any],
    *,
    model: str,
    role: str,
    scope: dict[str, Any] | None = None,
) -> None:
    """Record token usage from a Claude CLI ``--output-format json`` result object."""
    if not isinstance(payload, dict):
        return
    raw_usage = payload.get("usage")
    usage = raw_usage if isinstance(raw_usage, dict) else {}
    record_usage(
        role=role,
        backend="claude",
        model=model,
        served_model=payload.get("model"),
        input_tokens=usage.get("input_tokens", 0),
        output_tokens=usage.get("output_tokens", 0),
        cache_creation_input_tokens=usage.get("cache_creation_input_tokens"),
        cache_read_input_tokens=usage.get("cache_read_input_tokens"),
        cost_usd=payload.get("total_cost_usd"),
        duration_ms=payload.get("duration_ms"),
        scope=scope,
    )


def record_ollama_envelope(
    envelope: dict,
    *,
    model: str,
    role: str,
    scope: dict[str, Any] | None = None,
    provider: str = "ollama",
) -> None:
    """Record token usage from an Ollama ``/api/chat`` response envelope.

    The envelope is shared by every OllamaDriver provider (``openai``,
    ``gateway``, ``lmstudio``, ``mlx``, ``litellm``), so *provider* is the
    backend the row is labelled with and whose declared prices price it.
    """
    if not isinstance(envelope, dict):
        return
    total_duration = envelope.get("total_duration")
    duration_ms = (
        total_duration / 1_000_000
        if isinstance(total_duration, (int, float))
        else None
    )
    input_tokens = envelope.get("prompt_eval_count", 0)
    output_tokens = envelope.get("eval_count", 0)
    record_usage(
        role=role,
        backend=provider,
        model=model,
        served_model=None,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cost_usd=priced_cost(provider, model, input_tokens, output_tokens),
        duration_ms=duration_ms,
        scope=scope,
    )
