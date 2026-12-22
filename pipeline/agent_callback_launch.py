"""Stage a one-time completion callback for a local dispatch launch.

When the scan-signals-at-source switch is armed and ``PIPELINE_AGENT_CALLBACK_URL``
is a loopback http or https URL, :func:`staged` mints a token, writes it to a new
owner-only file and stages it. ``execution.spawn_harness`` then starts the agent
through ``agent_exit_wrapper.py`` via :func:`wrap_command`, and the wrapper reads
and removes that file before the agent starts. The story keeps only the token's
SHA-256, attempt and expiry; the token never enters the agent's argv or env.

A local dispatch with no docker sandbox is wrapped, including one started
through a tenant command wrap: the wrapper is the outermost prefix, so it, the
token file and the callback stay on the pipeline host and never enter the
operator's sandbox. ssh and docker-sandboxed launches are NOT wrapped: they
keep completing through the ``.agent_done`` markers and the dead-process check
on the 60-second backstop.

This module launches nothing; it only builds argv.
"""

from __future__ import annotations

import contextlib
import contextvars
import logging
import os
import secrets
import sys
import urllib.parse
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pipeline import agent_callback_token, host_state, scan_cadence
from pipeline.actor import current_namespace

CALLBACK_URL_ENV = "PIPELINE_AGENT_CALLBACK_URL"
_TOKEN_DIR = "agent_callback"
_EXIT_WRAPPER = "agent_exit_wrapper.py"
_LOOPBACK_SCHEMES = frozenset({"http", "https"})
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

logger = logging.getLogger(__name__)

_warned_invalid_url = False


@dataclass
class StagedLaunch:
    """One armed launch: where the wrapper finds its token, and the record to store."""

    namespace: str
    plan: str
    story: str
    attempt: int
    token_file: Path
    url: str
    record: dict[str, Any]
    used: bool = False


_staged: contextvars.ContextVar[StagedLaunch | None] = contextvars.ContextVar(
    "agent_callback_staged", default=None
)


def _callback_url() -> str | None:
    """Return the configured URL when it is loopback http or https, else None.

    The value is never logged. One WARNING per process names the variable only,
    and only when the variable is set to something unusable.
    """
    global _warned_invalid_url
    raw = os.environ.get(CALLBACK_URL_ENV, "").strip()
    if not raw:
        return None
    try:
        parts = urllib.parse.urlsplit(raw)
    except ValueError:
        parts = None
    if (
        parts is not None
        and parts.scheme in _LOOPBACK_SCHEMES
        and parts.hostname in _LOOPBACK_HOSTS
    ):
        return raw
    if not _warned_invalid_url:
        _warned_invalid_url = True
        logger.warning(
            "agent completion callback is off: %s is not a loopback http or https URL",
            CALLBACK_URL_ENV,
        )
    return None


def _write_token_file(token: str) -> Path:
    """Write *token* to a new, randomly named, owner-only file in the owner-only callback directory."""
    directory = host_state.build_host_state().root() / _TOKEN_DIR
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    path = directory / f"{secrets.token_hex(16)}.token"
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as handle:
        handle.write(token)
    return path


@contextmanager
def staged(plan: str, story_key: str, attempt: int) -> Iterator[StagedLaunch | None]:
    """Arm one launch for *plan*/*story_key*/*attempt*; yield the staged launch, or None.

    None when the switch is off, the URL is not usable, or the token file cannot
    be written (the 60-second backstop still completes the story). The token file
    is kept after a launch that was wrapped, for the wrapper to read. In every
    other case it is removed on exit.
    """
    url = _callback_url() if scan_cadence.signals_at_source_enabled() else None
    if url is None:
        yield None
        return
    namespace = current_namespace()
    token, record = agent_callback_token.mint(attempt, datetime.now(UTC))
    try:
        token_file = _write_token_file(token)
    except OSError as exc:
        logger.warning(
            "agent completion callback not armed: token file could not be written",
            extra={
                "plan": plan,
                "story": story_key,
                "namespace": namespace,
                "reason": type(exc).__name__,
            },
        )
        yield None
        return
    launch = StagedLaunch(
        namespace=namespace,
        plan=plan,
        story=story_key,
        attempt=attempt,
        token_file=token_file,
        url=url,
        record=record,
    )
    reset = _staged.set(launch)
    completed = False
    try:
        yield launch
        completed = True
    finally:
        _staged.reset(reset)
        if not (completed and launch.used):
            with contextlib.suppress(OSError):
                token_file.unlink()


def wrap_command(cmd: list[str], *, role: str, mode: str, sandbox: str) -> list[str]:
    """Return *cmd* started under the exit wrapper when a staged launch is eligible, else *cmd*.

    Eligible: a staged launch not yet used, a ``dispatch`` role, ``local`` mode
    and no docker sandbox. *cmd* is the complete local argv, already rewritten by
    the tenant command wrap when one is configured, so the exit wrapper is the
    outermost prefix and runs on the pipeline host. The argv names the token
    file, never the token.
    """
    launch = _staged.get()
    if launch is None or launch.used:
        return cmd
    if role != "dispatch" or mode != "local" or sandbox == "docker":
        return cmd
    launch.used = True
    return [
        sys.executable,
        "-I",
        str(Path(__file__).with_name(_EXIT_WRAPPER)),
        "--token-file",
        str(launch.token_file),
        "--url",
        launch.url,
        "--namespace",
        launch.namespace or "-",
        "--plan",
        launch.plan,
        "--story",
        launch.story,
        "--attempt",
        str(launch.attempt),
        "--",
        *cmd,
    ]
