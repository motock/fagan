"""The seam that holds browser sessions, with the in-memory store as default.

``app.oidc_login`` reads and writes every browser session through one
:class:`SessionStore`. With no plugin configured that store is
:class:`InMemorySessionStore`, which is the dict the module has always kept, so
nothing observable changes. An operator can replace it through
``PIPELINE_SESSION_STORE_PLUGIN=module:attr`` (for example a shared database, so
sessions survive a restart); the factory is loaded by :mod:`app.plugin_loader`
under the same rules as every other seam.

This module must not import :mod:`app.oidc_login`, which imports this one.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Protocol

from app.identity import Principal
from app.plugin_loader import (
    PluginError,
    load_plugin,
    plugin_env_name,
    plugin_spec,
    require_allowlist,
    require_methods,
)

SEAM = "session_store"


@dataclass
class Session:
    """An authenticated browser session: its principal and its deadlines."""

    session_id: str
    principal: Principal
    created_at: float
    last_seen: float
    #: The ID token from the login that opened this session, kept so sign-out
    #: can send it to the provider as ``id_token_hint``. Never in a repr or log.
    id_token: str = field(default="", repr=False)


class PendingLogin(Protocol):
    """One in-flight sign-in, keyed by its ``state``. Secrets: never log it."""

    nonce: str
    code_verifier: str
    expires_at: float
    next: str


class SessionStore(Protocol):
    """Where browser sessions and in-flight sign-ins live. Every method may raise; callers fail closed."""

    def save(self, session: Session, *, now: float) -> None:
        """Store ``session``, first dropping any stored session past its deadline."""
        ...

    def load(self, session_id: str) -> Session | None:
        """Return the stored record for ``session_id``, or None. No deadline applied."""
        ...

    def touch(self, session_id: str, last_seen: float) -> None:
        """Record activity at ``last_seen``; the stored value never moves backwards."""
        ...

    def delete(self, session_id: str) -> Session | None:
        """Remove ``session_id`` and return what was removed, or None."""
        ...

    def save_pending(
        self, state: str, pending: PendingLogin, *, now: float, limit: int
    ) -> bool:
        """Store ``pending`` under ``state`` and return True, unless ``limit`` or more
        live entries remain: then return False and store nothing. Entries past their
        ``expires_at`` are dropped first, so they never count against ``limit``."""
        ...

    def take_pending(self, state: str) -> PendingLogin | None:
        """Remove and return the entry for ``state``, or None. Single use: a second
        call for the same ``state`` returns None."""
        ...


#: The methods a plugin store must provide, read from the Protocol above so a
#: new method cannot be added to the seam without being checked at start-up.
_STORE_METHODS = tuple(
    name
    for name, value in vars(SessionStore).items()
    if callable(value) and not name.startswith("_")
)


class InMemorySessionStore:
    """Sessions and in-flight sign-ins in process-local dicts, guarded by one lock."""

    def __init__(
        self,
        sessions: dict[str, Session],
        lock: threading.Lock,
        *,
        idle_timeout_s: float,
        absolute_timeout_s: float,
        pending: dict[str, PendingLogin] | None = None,
    ) -> None:
        self._sessions = sessions
        self._pending = pending if pending is not None else {}
        self._lock = lock
        self._idle_timeout_s = idle_timeout_s
        self._absolute_timeout_s = absolute_timeout_s

    def _past_deadline(self, session: Session, now: float) -> bool:
        return (
            now - session.created_at >= self._absolute_timeout_s
            or now - session.last_seen >= self._idle_timeout_s
        )

    def save(self, session: Session, *, now: float) -> None:
        with self._lock:
            for stale in [
                key
                for key, item in self._sessions.items()
                if self._past_deadline(item, now)
            ]:
                self._sessions.pop(stale, None)
            self._sessions[session.session_id] = session

    def load(self, session_id: str) -> Session | None:
        if not session_id:
            return None
        with self._lock:
            return self._sessions.get(session_id)

    def touch(self, session_id: str, last_seen: float) -> None:
        with self._lock:
            session = self._sessions.get(session_id)
            if session is not None:
                session.last_seen = max(session.last_seen, last_seen)

    def delete(self, session_id: str) -> Session | None:
        with self._lock:
            return self._sessions.pop(session_id, None)

    def save_pending(
        self, state: str, pending: PendingLogin, *, now: float, limit: int
    ) -> bool:
        with self._lock:
            for stale in [
                key for key, item in self._pending.items() if now >= item.expires_at
            ]:
                self._pending.pop(stale, None)
            if len(self._pending) >= limit:
                return False
            self._pending[state] = pending
            return True

    def take_pending(self, state: str) -> PendingLogin | None:
        if not state:
            return None
        with self._lock:
            return self._pending.pop(state, None)


def resolve_store(default: SessionStore) -> SessionStore:
    """Return the configured store, or ``default`` when no plugin is set.

    The plugin is checked for every Protocol method before it is used. The
    absence of a plugin is the normal state, so ``required_methods`` is not
    passed to :func:`load_plugin` (it would log a warning for every default
    start-up). Errors name the variable and the method, never the spec's value.
    """
    if plugin_spec(SEAM) is None:
        return default
    env_name = plugin_env_name(SEAM)
    require_allowlist(SEAM)
    factory = load_plugin(SEAM)
    if factory is None:
        raise PluginError(f"{env_name} names no plugin")
    try:
        store = factory()
    # The factory is operator code: whatever it raises fails closed as a
    # PluginError, and its message is not echoed in case it carries a value.
    except Exception as exc:  # noqa: BLE001 - arbitrary plugin code; any failure fails closed
        raise PluginError(
            f"{env_name}: the store factory raised ({type(exc).__name__})"
        ) from None
    require_methods(store, _STORE_METHODS, env_name)
    return store
