"""Command-wrap seam: an operator plugin may rewrite argv before repository code runs.

Repository-controlled commands (agent harnesses, reviews, tests, builds, setup,
lint, validation) run as plain subprocesses beside the control plane's
credentials. ``wrap`` is the one place such an argv can be rewritten, for
example into a container or a sandbox the operator provides.

With ``PIPELINE_COMMAND_WRAP_PLUGIN`` unset or blank there is no plugin and
``wrap`` returns the very list it was given. With it set, the plugin's answer
is the only answer: a failure to load, call or validate the plugin refuses the
command with ``CommandWrapError``, and the unwrapped argv is never used.

One prefix may sit outside the plugin's answer: for a dispatch launch with a
staged completion callback, ``execution.spawn_harness`` starts the answer under
``agent_exit_wrapper.py``. That wrapper is pipeline code, none of its arguments
selects what runs, and it runs the plugin's argv unchanged as its only child.

Cold import: this module imports only the standard library at module level.
The plugin loader and the actor helper load inside ``wrap``, on the configured
path only.
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any

WRAP_PLUGIN_ENV = "PIPELINE_COMMAND_WRAP_PLUGIN"
WRAP_KINDS = frozenset(
    {"agent", "review", "test", "build", "setup", "lint", "validate"}
)

# The last stderr line a wrap writes when it could not complete the command.
_INCOMPLETE_EXIT_CODES = frozenset({124, 125, 126})
_INCOMPLETE_LINE = re.compile(r"job runner: ([a-z0-9_]{1,64})")

_SEAM = "command_wrap"
_REFUSED = "command wrap refused"

logger = logging.getLogger("pipeline")

_cached: Any = None


class CommandWrapError(RuntimeError):
    """Raised when a configured command wrap refuses a command."""


def is_configured() -> bool:
    """Return True when ``PIPELINE_COMMAND_WRAP_PLUGIN`` is set and not blank."""
    return bool(os.environ.get(WRAP_PLUGIN_ENV, "").strip())


def incomplete_run_reason(returncode: int | None, stderr: str | None) -> str | None:
    """Return the reason a wrap gave for not completing a command, else None.

    A configured wrap that could not run the command exits 124, 125 or 126 and
    writes ``job runner: <reason>`` as the last non-blank stderr line. The
    reason is that name only; no other stderr text is ever returned. Without a
    wrap there is no such answer, so the result is None.
    """
    if not is_configured() or returncode not in _INCOMPLETE_EXIT_CODES:
        return None
    lines = [line.strip() for line in (stderr or "").splitlines() if line.strip()]
    if not lines:
        return None
    match = _INCOMPLETE_LINE.fullmatch(lines[-1])
    return match.group(1) if match else None


def runner_line_reason(line: str) -> str | None:
    """Return the reason in a ``job runner: <reason>`` log line, else None.

    None without a configured wrap, and for ``queued``, which is a progress
    notice rather than a failure to complete.
    """
    if not is_configured():
        return None
    match = _INCOMPLETE_LINE.fullmatch(line.strip())
    if match is None or match.group(1) == "queued":
        return None
    return match.group(1)


def wrap(argv: list[str], *, cwd: str, kind: str) -> list[str]:
    """Return the argv to run for ``argv``, rewritten by the plugin when configured.

    ``kind`` must be one of ``WRAP_KINDS``; anything else is a programming error.
    Unconfigured, the same list object comes back unchanged.
    """
    if kind not in WRAP_KINDS:
        raise ValueError(f"unknown command wrap kind {kind!r}")
    if not is_configured():
        return argv
    try:
        obj = _plugin()
        result = obj.wrap(list(argv), cwd=cwd, kind=kind, namespace=_namespace())
        if not _is_valid_argv(result):
            raise TypeError("malformed command wrap result")
    except Exception as exc:  # noqa: BLE001 - any failure to consult must refuse
        logger.warning(
            _REFUSED,
            extra={"wrap_kind": kind, "error_type": type(exc).__name__},
        )
        raise CommandWrapError(_REFUSED) from None
    return result


def reset_for_tests() -> None:
    """Drop the cached plugin object so the next ``wrap`` loads it afresh."""
    global _cached
    _cached = None


def _plugin() -> Any:
    """Return the built plugin object, loading it once per process."""
    global _cached
    if _cached is None:
        from app.plugin_loader import load_plugin, require_allowlist

        require_allowlist(_SEAM)
        factory = load_plugin(_SEAM)
        if factory is None:
            raise TypeError("'NoneType' object is not callable")
        obj = factory()
        if not callable(getattr(obj, "wrap", None)):
            raise TypeError("command wrap plugin has no wrap method")
        _cached = obj
    return _cached


def _namespace() -> str:
    from pipeline.actor import current_namespace

    return current_namespace()


def _is_valid_argv(result: object) -> bool:
    return (
        isinstance(result, list)
        and len(result) > 0
        and all(isinstance(item, str) for item in result)
    )
