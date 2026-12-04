"""Token usage dropped as a file in the worktree by a sandboxed run.

A sandboxed agent has no store credentials and no bound usage scope, so its
model calls cannot be recorded in-process. Instead, when file mode is on
(``PIPELINE_CHECKPOINT_MODE=file``, the same switch as the checkpoint drop),
each model call appends one JSON line to ``.agent_usage`` in the worktree. The
control plane claims that file from its worktree scan and records the lines
under its own scope.

The file is written by untrusted code: every byte is hostile input. A drop is
claimed by rename (never opened by its own name), opened without following
links, size-capped before it is parsed, and deleted whether or not any line
was accepted. Each line is validated field by field; the file can lower the
run's own token counts but cannot set cost, timestamps, namespace, plan or
story. Logs carry counts and a reason code only, never line content.

This does not stop under-reporting: code running in the sandbox can simply
omit lines. Counting at an egress proxy would be needed for that.

Standard library only at module level: the agent imports this module per
model call, so ``pipeline.usage_record`` and the role registry are imported
inside the functions that need them.
"""

import json
import logging
import os
import secrets
import shutil
import stat

logger = logging.getLogger(__name__)

DROP_NAME = ".agent_usage"
#: Glob for a claimed copy: each claim renames to a unique name, so the claimed
#: copies are matched by pattern wherever the drop name is excluded from commits.
CLAIMED_GLOB = DROP_NAME + ".*.claimed"

#: Pipeline roles a usage line may name. Anything else is refused.
KNOWN_ROLES = frozenset({"overlord", "planner", "dispatch", "review", "decompose"})

_MAX_BYTES = 256 * 1024
_MAX_LINES = 2000
_MAX_TOKENS = 50_000_000

_warned = False


def write(worktree, *, role, provider, model, input_tokens, output_tokens) -> None:
    """Agent side: append one usage line to the drop. Never raises.

    The file is opened for append without following links, so one line is
    written per call. A failed write is logged once and the run goes on.
    """
    global _warned
    line = json.dumps(
        {
            "role": role,
            "provider": provider,
            "model": model,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
        }
    )
    try:
        fd = os.open(
            os.path.join(os.fspath(worktree), DROP_NAME),
            os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW,
            0o600,
        )
        with os.fdopen(fd, "ab") as fh:
            fh.write((line + "\n").encode("utf-8"))
    except Exception as exc:  # noqa: BLE001 - a failed write must not fail the run
        if not _warned:
            _warned = True
            logger.warning("agent usage drop write failed", extra={"error_type": type(exc).__name__})


def record_model_call(worktree, *, role, provider, model, input_tokens, output_tokens) -> None:
    """Record one model call's usage exactly once, by the path that applies.

    A bound usage scope means the call is attributable in this process, so it
    is recorded directly and no drop is written. Otherwise, with file mode on,
    the call is written to the drop for the control plane to ingest. With
    neither, nothing is recorded. Never raises.
    """
    try:
        from . import usage_record

        if usage_record.is_recording():
            usage_record.record_usage(
                role=role,
                backend=provider,
                model=model,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cost_usd=usage_record.priced_cost(provider, model, input_tokens, output_tokens),
            )
            return
        from . import checkpoint_drop

        if checkpoint_drop.is_file_mode():
            write(
                worktree,
                role=role,
                provider=provider,
                model=model,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
            )
    except Exception as exc:  # noqa: BLE001 - accounting must never fail the run
        logger.warning("agent usage record failed", extra={"error_type": type(exc).__name__})


def record_unscoped_call(worktree, *, role, provider, model, input_tokens, output_tokens) -> None:
    """Drop one call's usage only when no scope is bound and file mode is on.

    For a call the caller has already recorded in-process (the review loop's
    ``record_ollama_envelope``): a bound scope means that record stands, so
    nothing is written here. Never raises.
    """
    try:
        from . import checkpoint_drop, usage_record

        if usage_record.is_recording() or not checkpoint_drop.is_file_mode():
            return
        write(
            worktree,
            role=role,
            provider=provider,
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
        )
    except Exception as exc:  # noqa: BLE001 - accounting must never fail the run
        logger.warning("agent usage record failed", extra={"error_type": type(exc).__name__})


def scope_for(plan_name, story_key) -> dict:
    """The control plane's own attribution for a story: the bound namespace
    plus the plan and story the caller names. Never read from a drop."""
    from .actor import current_namespace

    return {"namespace": current_namespace(), "plan": plan_name, "story_key": story_key}


def ingest(worktree, scope) -> int:
    """Control plane: claim, validate and record one worktree's usage drop.

    Returns the number of accepted lines (0 when there is no drop, or it is
    refused). *scope* is ``scope_for(...)``: the namespace, plan and story come
    from the caller. Only runs in file mode, like the checkpoint drop.
    """
    from . import checkpoint_drop

    if not checkpoint_drop.is_file_mode() or not worktree:
        return 0
    directory = os.fspath(worktree)
    if not os.path.isdir(directory):
        return 0
    claimed, refused = _claim(directory)
    if claimed is None:
        if refused is not None:
            _log_ingest(0, 0, refused)
        return 0
    try:
        raw, refused = _read_claimed(claimed)
    finally:
        _remove(claimed)
    if raw is None:
        _log_ingest(0, 0, refused or "unreadable")
        return 0
    accepted, skipped, reason = _record_lines(raw, scope)
    _log_ingest(accepted, skipped, reason)
    return accepted


def scan(manifest, plan_name) -> int:
    """Ingest the drop of every in-progress story. One story's failure is
    logged by exception type and does not stop the others."""
    from . import checkpoint_drop

    if not checkpoint_drop.is_file_mode():
        return 0
    total = 0
    for story_key, story in (manifest.get("stories") or {}).items():
        if not isinstance(story, dict) or story.get("status") != "in_progress":
            continue
        try:
            total += ingest(story.get("worktree"), scope_for(plan_name, story_key))
        except Exception as exc:  # noqa: BLE001 - one story must not stop the scan
            logger.warning(
                "agent usage drop scan failed for a story: %s",
                type(exc).__name__,
                extra={"plan": plan_name, "story": story_key},
            )
    return total


def _claim(directory: str) -> tuple[str | None, str | None]:
    """Rename the drop to a unique name. Returns (claimed_path, refusal_reason).

    Non-regular entries are deleted in place and never renamed. A drop over the
    size cap is deleted whole, before anything is read.
    """
    drop = os.path.join(directory, DROP_NAME)
    try:
        info = os.lstat(drop)
    except FileNotFoundError:
        return None, None
    if not stat.S_ISREG(info.st_mode):
        _remove(drop)
        return None, "not_regular"
    if info.st_size > _MAX_BYTES:
        _remove(drop)
        return None, "too_large"
    claimed = os.path.join(directory, f"{DROP_NAME}.{secrets.token_hex(8)}.claimed")
    try:
        os.replace(drop, claimed)
    except FileNotFoundError:
        return None, None
    except OSError:
        _remove(drop)
        return None, "claim_failed"
    return claimed, None


def _read_claimed(path: str) -> tuple[bytes | None, str | None]:
    """Read the claimed drop without following links or blocking on a FIFO."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None, "not_regular"
    with os.fdopen(fd, "rb") as fh:
        if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
            return None, "not_regular"
        raw = fh.read(_MAX_BYTES + 1)
    if len(raw) > _MAX_BYTES:
        return None, "too_large"
    return raw, None


def _record_lines(raw: bytes, scope: dict) -> tuple[int, int, str]:
    """Validate and record each line under the caller's scope. Returns
    (accepted, skipped, reason) where reason is ``ok`` or the sorted skip codes."""
    from . import usage_record
    from .actor import bind_namespace

    registry = _load_registry()
    bound = {"plan": scope["plan"], "story_key": scope["story_key"], "attempt": None}
    accepted = 0
    skipped = 0
    reasons: set[str] = set()
    data_lines = 0
    with bind_namespace(scope["namespace"]):
        for line in raw.split(b"\n")[:_MAX_LINES]:
            if not line.strip():
                continue
            data_lines += 1
            row, reason = _parse_line(line, registry)
            if row is None:
                skipped += 1
                reasons.add(reason)
                continue
            usage_record.record_usage(
                role=row["role"],
                backend=row["provider"],
                model=row["model"],
                input_tokens=row["input_tokens"],
                output_tokens=row["output_tokens"],
                cost_usd=usage_record.priced_cost(
                    row["provider"], row["model"], row["input_tokens"], row["output_tokens"]
                ),
                scope=bound,
            )
            accepted += 1
    if data_lines == 0:
        return 0, 0, "empty"
    return accepted, skipped, ",".join(sorted(reasons)) or "ok"


def _parse_line(line: bytes, registry: dict) -> tuple[dict | None, str]:
    """Validate one line. Only the five usage fields are read; anything else
    the line carries (cost, namespace, plan, story, timestamps) is ignored."""
    from app import role_registry

    try:
        fields = json.loads(line.decode("utf-8"))
    except (ValueError, RecursionError):
        return None, "not_json"
    if not isinstance(fields, dict):
        return None, "bad_field"
    role = fields.get("role")
    if not isinstance(role, str) or role not in KNOWN_ROLES:
        return None, "unknown_role"
    provider = fields.get("provider")
    model = fields.get("model")
    if not (isinstance(provider, str) and isinstance(model, str)):
        return None, "unknown_model"
    if role_registry.declared_prices(registry, provider, model) is None:
        return None, "unknown_model"
    input_tokens = _token_count(fields.get("input_tokens"))
    output_tokens = _token_count(fields.get("output_tokens"))
    if input_tokens is None or output_tokens is None:
        return None, "bad_tokens"
    return {
        "role": role,
        "provider": provider,
        "model": model,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
    }, ""


def _token_count(value) -> int | None:
    """A whole, non-negative count within the limit; a bool, float or string is not one."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if not 0 <= value <= _MAX_TOKENS:
        return None
    return value


def _load_registry() -> dict:
    """The live registry, or an empty one when it cannot be loaded: then no
    pair is declared and every line is skipped, never recorded as free."""
    from app import role_registry

    try:
        return role_registry.load_registry()
    except (role_registry.RoleRegistryError, OSError) as exc:
        logger.warning("usage drop skipped: model registry unusable", extra={"error_type": type(exc).__name__})
        return {}


def _log_ingest(accepted: int, skipped: int, reason: str) -> None:
    logger.info(
        "agent usage drop ingested",
        extra={"accepted": accepted, "skipped": skipped, "reason": reason},
    )


def _remove(path: str) -> None:
    """Delete whatever sits at *path* without following links."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return
    try:
        if stat.S_ISDIR(info.st_mode):
            shutil.rmtree(path)
        else:
            os.unlink(path)
    except OSError as exc:
        logger.warning("agent usage drop could not be removed", extra={"error_type": type(exc).__name__})

