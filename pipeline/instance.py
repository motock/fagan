"""Identity of this running pipeline instance.

A pid recorded beside work says nothing about which instance wrote it. After a
container restart a stale pid can name an unrelated process, and on a second
host it names nothing. An instance id recorded beside the pid lets a reader
tell this instance's pids from another's.

The id is derived from the hostname, the kernel boot id and the start time of
pid 1, so it changes when the container or host restarts and stays the same
when a pipeline process restarts inside a running container. Off Linux there
is no /proc, so the id is the hostname alone and a restart is not told apart.

Standard library only: this file loads by path without the rest of the package.
"""

from __future__ import annotations

import hashlib
import os
import re
import socket
import threading
from pathlib import Path

ENV_VAR = "PIPELINE_INSTANCE_ID"

_BOOT_ID_PATH = "/proc/sys/kernel/random/boot_id"
_PID1_STAT_PATH = "/proc/1/stat"
# Field 22 (start time), counted from the state field, which is field 3.
_START_TIME_INDEX = 19
_OVERRIDE_RE = re.compile(r"[a-z0-9][a-z0-9-]{7,63}")

_lock = threading.Lock()
_cached: str | None = None


def instance_id() -> str:
    """The id of this running instance: 16 lowercase hex characters, fixed per process.

    ``PIPELINE_INSTANCE_ID``, when set, replaces the computed id and must match
    ``[a-z0-9][a-z0-9-]{7,63}``. Any other value raises ValueError naming the
    variable and not the value.
    """
    global _cached
    with _lock:
        if _cached is None:
            _cached = _compute(os.environ.get(ENV_VAR))
        return _cached


def is_this_instance(value: object) -> bool:
    """True only for a str equal to this instance's id."""
    return isinstance(value, str) and value == instance_id()


def reset_for_tests() -> None:
    global _cached
    with _lock:
        _cached = None


def derive_instance_id(hostname: str, boot_id: str, pid1_start: str) -> str:
    """Hash the boot evidence into an id. With no boot evidence, hash the hostname alone."""
    if not boot_id and not pid1_start:
        evidence = hostname
    else:
        evidence = f"{hostname}\x00{boot_id}\x00{pid1_start}"
    return hashlib.sha256(evidence.encode("utf-8")).hexdigest()[:16]


def _compute(override: str | None) -> str:
    if override is not None:
        return _validated_override(override)
    return derive_instance_id(_hostname(), _boot_id(), _pid1_start())


def _validated_override(value: str) -> str:
    if _OVERRIDE_RE.fullmatch(value) is None:
        raise ValueError(
            f"{ENV_VAR} must be 8 to 64 lowercase letters, digits or hyphens, "
            "starting with a letter or digit"
        )
    return value


def _hostname() -> str:
    return socket.gethostname()


def _boot_id() -> str:
    return _read_text(_BOOT_ID_PATH).strip()


def _pid1_start() -> str:
    return _start_time_from_stat(_read_text(_PID1_STAT_PATH))


def _read_text(path: str) -> str:
    try:
        return Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""


def _start_time_from_stat(text: str) -> str:
    # The command name is in parentheses and may hold spaces or parentheses,
    # so the fields are counted after the last ')'.
    try:
        return text.rsplit(")", 1)[1].split()[_START_TIME_INDEX]
    except IndexError:
        return ""
