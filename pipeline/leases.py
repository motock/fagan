"""Named leases behind a seam, with host-local built-in stores.

Every grant carries an integer token above every token ever granted for that
name, so a holder whose lease was taken over can be told apart. The scheduler
and plan leases use it. A multi-instance deployment supplies a shared
store through ``PIPELINE_LEASE_STORE_PLUGIN``. Owners are never logged.
"""

from __future__ import annotations

import fcntl
import json
import math
import os
import re
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from app.plugin_loader import (
    PluginError,
    load_plugin,
    plugin_env_name,
    plugin_spec,
    require_allowlist,
    require_methods,
)
from pipeline.host_state import build_host_state

SEAM = "lease_store"
PLUGIN_ENV = "PIPELINE_LEASE_STORE_PLUGIN"

#: The LeaseStore methods a plugin must provide, checked at start-up.
LEASE_METHODS = ("acquire", "renew", "release", "read")

MIN_TTL_SECONDS = 1
MAX_TTL_SECONDS = 86400

_NAME_RE = re.compile(r"[a-z0-9][a-z0-9._/-]{0,199}")
_OWNER_RE = re.compile(r"[ -~]{1,200}")

_LEASE_FILE = ".leases.json"
_LOCK_FILE = ".leases.lock"
_MALFORMED = "lease file is malformed"


class LeaseError(RuntimeError):
    """A lease request is invalid, or the lease store cannot be read or built."""


@dataclass(frozen=True)
class Lease:
    name: str
    owner: str
    token: int
    expires_at: float


class LeaseStore(Protocol):
    """Where named leases live. Every method may raise; callers fail closed."""

    shared: bool

    def acquire(self, name: str, owner: str, ttl_seconds: float) -> Lease | None:
        """Grant ``name`` unless it has an unexpired holder (the same owner included)."""

    def renew(self, lease: Lease, ttl_seconds: float) -> Lease | None:
        """Extend ``lease`` under its same token, or return None once it is taken over."""

    def release(self, lease: Lease) -> bool:
        """Free ``name`` when ``lease``'s token is current; True when it was freed."""

    def read(self, name: str) -> Lease | None:
        """Return the unexpired holder of ``name``, or None."""


def validate_name(name: str) -> str:
    """Return ``name`` when it is a lease name, else raise :class:`LeaseError`."""
    if not isinstance(name, str) or _NAME_RE.fullmatch(name) is None:
        raise LeaseError("lease name must match ^[a-z0-9][a-z0-9._/-]{0,199}$")
    return name


def _validate_owner(owner: str) -> None:
    if not isinstance(owner, str) or _OWNER_RE.fullmatch(owner) is None:
        raise LeaseError("lease owner must be 1 to 200 printable ASCII characters")


def _validate_ttl(ttl_seconds: float) -> None:
    if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, (int, float)):
        raise LeaseError("ttl_seconds must be a number")
    if not MIN_TTL_SECONDS <= ttl_seconds <= MAX_TTL_SECONDS:
        raise LeaseError("ttl_seconds must be from 1 to 86400")


# -- transitions, shared by every store (``owner`` None means free) ---------------


@dataclass
class _Record:
    token: int
    owner: str | None
    expires_at: float


def _acquire(
    records: dict[str, _Record], name: str, owner: str, ttl_seconds: float, now: float
) -> Lease | None:
    rec = records.get(name)
    if rec is not None and rec.owner is not None and now < rec.expires_at:
        return None
    token = (rec.token if rec is not None else 0) + 1
    expires_at = now + ttl_seconds
    records[name] = _Record(token, owner, expires_at)
    return Lease(name, owner, token, expires_at)


def _renew(
    records: dict[str, _Record], lease: Lease, ttl_seconds: float, now: float
) -> Lease | None:
    rec = records.get(lease.name)
    if rec is None or rec.owner is None or rec.token != lease.token:
        return None
    rec.expires_at = now + ttl_seconds
    return Lease(lease.name, rec.owner, rec.token, rec.expires_at)


def _release(records: dict[str, _Record], lease: Lease) -> bool:
    rec = records.get(lease.name)
    if rec is None or rec.owner is None or rec.token != lease.token:
        return False
    rec.owner = None
    return True


def _read(records: dict[str, _Record], name: str, now: float) -> Lease | None:
    rec = records.get(name)
    if rec is None or rec.owner is None or now >= rec.expires_at:
        return None
    return Lease(name, rec.owner, rec.token, rec.expires_at)


class InMemoryLeaseStore:
    """Leases in one process, guarded by one lock. Not shared between processes."""

    shared = False

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._records: dict[str, _Record] = {}

    def acquire(self, name: str, owner: str, ttl_seconds: float) -> Lease | None:
        validate_name(name)
        _validate_owner(owner)
        _validate_ttl(ttl_seconds)
        with self._lock:
            return _acquire(self._records, name, owner, ttl_seconds, float(self._clock()))

    def renew(self, lease: Lease, ttl_seconds: float) -> Lease | None:
        validate_name(lease.name)
        _validate_ttl(ttl_seconds)
        with self._lock:
            return _renew(self._records, lease, ttl_seconds, float(self._clock()))

    def release(self, lease: Lease) -> bool:
        validate_name(lease.name)
        with self._lock:
            return _release(self._records, lease)

    def read(self, name: str) -> Lease | None:
        validate_name(name)
        with self._lock:
            return _read(self._records, name, float(self._clock()))


class FileLeaseStore:
    """Leases in one JSON file under ``directory``: read-modify-write under ``flock``.

    A thread lock sits in front of the ``flock`` so threads of one process queue.
    """

    shared = False

    def __init__(self, directory: Path, clock: Callable[[], float] = time.time) -> None:
        self._directory = Path(directory)
        self._clock = clock
        self._thread_lock = threading.Lock()

    @contextmanager
    def _locked(self) -> Iterator[None]:
        self._directory.mkdir(parents=True, exist_ok=True)
        with self._thread_lock:
            fd = os.open(self._directory / _LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                yield
            finally:
                os.close(fd)  # closing the descriptor releases the flock

    def acquire(self, name: str, owner: str, ttl_seconds: float) -> Lease | None:
        validate_name(name)
        _validate_owner(owner)
        _validate_ttl(ttl_seconds)
        with self._locked():
            records = _load(self._directory)
            lease = _acquire(records, name, owner, ttl_seconds, float(self._clock()))
            if lease is not None:
                _save(self._directory, records)
            return lease

    def renew(self, lease: Lease, ttl_seconds: float) -> Lease | None:
        validate_name(lease.name)
        _validate_ttl(ttl_seconds)
        with self._locked():
            records = _load(self._directory)
            renewed = _renew(records, lease, ttl_seconds, float(self._clock()))
            if renewed is not None:
                _save(self._directory, records)
            return renewed

    def release(self, lease: Lease) -> bool:
        validate_name(lease.name)
        with self._locked():
            records = _load(self._directory)
            freed = _release(records, lease)
            if freed:
                _save(self._directory, records)
            return freed

    def read(self, name: str) -> Lease | None:
        validate_name(name)
        with self._locked():
            return _read(_load(self._directory), name, float(self._clock()))


def _load(directory: Path) -> dict[str, _Record]:
    """Return the stored records. A missing file is empty; anything unreadable is an error.

    An empty reading for a damaged file would hand out a lease someone holds, so
    a damaged file is never treated as empty.
    """
    try:
        raw = (directory / _LEASE_FILE).read_bytes()
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise LeaseError(f"lease file is unreadable ({type(exc).__name__})") from None
    try:
        data = json.loads(raw)
    except ValueError:
        raise LeaseError(_MALFORMED) from None
    return _parse(data)


def _parse(data: object) -> dict[str, _Record]:
    names = data.get("names") if isinstance(data, dict) else None
    if not isinstance(names, dict):
        raise LeaseError(_MALFORMED)
    records: dict[str, _Record] = {}
    for name, entry in names.items():
        if not isinstance(name, str) or _NAME_RE.fullmatch(name) is None or not isinstance(entry, dict):
            raise LeaseError(_MALFORMED)
        token, owner, expires_at = entry.get("token"), entry.get("owner"), entry.get("expires_at")
        if isinstance(token, bool) or not isinstance(token, int) or token < 0:
            raise LeaseError(_MALFORMED)
        if owner is not None and (not isinstance(owner, str) or _OWNER_RE.fullmatch(owner) is None):
            raise LeaseError(_MALFORMED)
        if not isinstance(expires_at, float) or not math.isfinite(expires_at):
            raise LeaseError(_MALFORMED)
        records[name] = _Record(token, owner, expires_at)
    return records


def _save(directory: Path, records: dict[str, _Record]) -> None:
    payload = {
        "names": {
            name: {"token": rec.token, "owner": rec.owner, "expires_at": rec.expires_at}
            for name, rec in records.items()
        }
    }
    # mkstemp creates the file with mode 0600, and os.replace keeps that mode.
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".leases.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        os.replace(tmp, directory / _LEASE_FILE)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


# -- selection ----------------------------------------------------------------

_cache_lock = threading.Lock()
_cached: LeaseStore | None = None


def lease_store() -> LeaseStore:
    """Return the configured lease store, built once per process. A failing plugin never falls back."""
    global _cached
    with _cache_lock:
        if _cached is None:
            _cached = _build_store()
        return _cached


def reset_for_tests() -> None:
    global _cached
    with _cache_lock:
        _cached = None


def _build_store() -> LeaseStore:
    if plugin_spec(SEAM) is None:
        return FileLeaseStore(build_host_state().root())
    return _plugin_store()


def _plugin_store() -> LeaseStore:
    env_name = plugin_env_name(SEAM)
    # Messages name the variable, never the spec's value; plugin exceptions by type only.
    try:
        require_allowlist(SEAM)
        factory = load_plugin(SEAM)
    except PluginError as exc:
        raise LeaseError(str(exc)) from None
    if factory is None:
        raise LeaseError(f"{env_name} names no plugin")
    try:
        built = factory()
    except Exception as exc:  # noqa: BLE001 - arbitrary plugin code; any failure fails closed
        raise LeaseError(
            f"{env_name}: the lease store factory raised ({type(exc).__name__})"
        ) from None
    try:
        require_methods(built, LEASE_METHODS, env_name)
    except PluginError as exc:
        raise LeaseError(str(exc)) from None
    if not isinstance(getattr(built, "shared", None), bool):
        raise LeaseError(f"{env_name}: the lease store's shared must be a bool")
    return built
