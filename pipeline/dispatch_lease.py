"""Dispatch lease primitive for pipeline stories (LOCKSTARVE-B2).

Today ``advance_pipeline`` holds the plan lock for the whole tick, so a
story cannot be dispatched twice. Stories B3/B4 release that lock across
the synchronous model phases, which opens a window where a second tick
(or a second MCP server process) could observe the story still in
``todo``/``interrupted`` and dispatch it again — two agents in one
worktree, the documented cause of repeated zero-output agent deaths (see
``_plan_lock``'s docstring in pipeline/concurrency.py).

The lease is the cross-tick / cross-process guard: a story carries

- ``dispatch_lease_expires_at`` — ISO-8601 UTC timestamp string,
- ``dispatch_lease_owner_pid`` — ``os.getpid()`` of the claimer,

and a second claimer must see the live lease and back off. This module
provides ONLY the primitive; B3 wires it into ``advance_pipeline``.
Scope: the check-then-set below is only cross-process safe when the
caller holds ``_plan_lock`` across the whole check-then-set and persists
the manifest before releasing it — B3 must wire callers that way.

Fail secure, in both directions:

- A live lease is never silently stolen: ``claim_dispatch_lease``
  returns False and leaves the story dict untouched.
- A missing, malformed, or expired lease never withholds work forever:
  it reads as not live and is re-claimable. A naive (timezone-less)
  timestamp is malformed — never guess a timezone.
- A lease whose recorded owner process is gone is not live either: the
  owner pid is trusted ONLY to prove an owner is dead, never to prove it
  alive (pid reuse can only keep a lease live until expiry, which is the
  safe direction). A pid that is not a plain positive ``int`` is an
  unknown owner and falls back to expiry-only.

``now`` / ``ttl_s`` are injectable purely so tests are deterministic;
production callers pass neither. No logging: manifests carry user work.
"""

import os
from datetime import UTC, datetime, timedelta

from . import instance as instance_identity
from . import process_liveness

_DEFAULT_TTL_S = 1800
# Sane upper cap on any resolved TTL: 30 days. Comfortably below
# ``timedelta`` overflow (``timedelta.max`` is ~2.5e11 seconds), so no
# ``timedelta(seconds=ttl)`` built from a validated TTL can overflow.
_MAX_TTL_S = 2_592_000
_TTL_ENV_VAR = "PIPELINE_DISPATCH_LEASE_TTL_SECONDS"


def _validated_ttl_s(ttl, *, from_env: bool) -> int:
    """The single validation point for a resolved TTL, applied BEFORE any
    ``timedelta(seconds=...)`` arithmetic.

    A usable TTL satisfies ``0 < ttl <= _MAX_TTL_S``. Outside that range:

    - ``from_env=True`` (value resolved from the environment): degrade to
      ``_DEFAULT_TTL_S`` — a malformed env value must never raise;
    - ``from_env=False`` (explicit ``ttl_s=`` argument): raise
      ``ValueError`` — fail secure, before any state mutation. A caller
      asking for a nonsense TTL must not get a silently useless lease.
    """
    if 0 < ttl <= _MAX_TTL_S:
        return ttl
    if from_env:
        return _DEFAULT_TTL_S
    raise ValueError(
        f"ttl_s must satisfy 0 < ttl_s <= {_MAX_TTL_S}, got {ttl!r}"
    )


def claim_dispatch_lease(
    story: dict,
    *,
    now: datetime | None = None,
    ttl_s: int | None = None,
) -> bool:
    """Claim the dispatch lease on ``story`` in place.

    Returns True iff the claim succeeded. If a live lease is already
    held, returns False WITHOUT mutating the story — somebody else owns
    the dispatch. Otherwise writes ``dispatch_lease_expires_at`` (ISO-8601
    UTC, ``now + ttl``), ``dispatch_lease_owner_pid`` (``os.getpid()``) and
    ``dispatch_lease_owner_instance`` (this instance's id).

    ``ttl_s`` defaults from ``PIPELINE_DISPATCH_LEASE_TTL_SECONDS``
    (default 1800); the env var is read at call time, never cached at
    import. The resolved TTL is validated in one place before any expiry
    arithmetic: an unparseable, non-positive (``<= 0``), or over-cap
    (``> _MAX_TTL_S``) env value degrades to the default and never
    raises. An explicit ``ttl_s`` outside ``(0, _MAX_TTL_S]`` raises
    ``ValueError`` before the story is touched (fail secure);
    ``ttl_s=None`` keeps meaning "resolve from env/default".

    Scope: this check-then-set is only cross-process safe when the caller
    holds ``_plan_lock`` across the whole check-then-set and persists the
    manifest before releasing it (B3 must wire callers that way).

    The injectable ``now`` must be timezone-aware; a naive value raises
    ``TypeError`` today, which is acceptable for a test-only injectable.
    """
    if now is None:
        now = datetime.now(UTC)

    if ttl_s is not None:
        ttl = _validated_ttl_s(ttl_s, from_env=False)
    else:
        raw = os.environ.get(_TTL_ENV_VAR)
        try:
            resolved = _DEFAULT_TTL_S if raw is None else int(raw)
        except ValueError:
            resolved = _DEFAULT_TTL_S
        ttl = _validated_ttl_s(resolved, from_env=True)

    # Guard first, mutate last: a rejected claim must leave all three lease
    # fields byte-identical (no refresh, no owner change, no partial
    # write), otherwise a losing poller could push the expiry forward
    # forever and the story would never be re-dispatched. The instance id
    # is resolved before the first write too: a malformed
    # PIPELINE_INSTANCE_ID raises here and leaves the story unclaimed.
    if lease_is_live(story, now=now):
        return False

    owner_instance = instance_identity.instance_id()
    story["dispatch_lease_expires_at"] = (
        now + timedelta(seconds=ttl)
    ).isoformat()
    story["dispatch_lease_owner_pid"] = os.getpid()
    story["dispatch_lease_owner_instance"] = owner_instance
    return True


def _owner_is_alive(story: dict) -> bool:
    """Return False only when ``story``'s recorded owner is provably dead.

    The owner pid is trusted ONLY to prove an owner is dead, never to prove
    it alive: pid reuse can only keep a lease live until expiry, which is
    the safe direction. An owner pid that is not a plain positive ``int``
    (``bool`` is rejected despite being an ``int`` subclass) is an UNKNOWN
    owner, so this returns True and the caller falls back to expiry-only —
    today's behavior.

    ``os.kill(pid, 0)`` is the liveness probe: ``ProcessLookupError`` means
    no such process (dead); ``PermissionError`` means the process exists but
    is owned by another user (alive); success means alive.
    """
    pid = story.get("dispatch_lease_owner_pid")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return True

    # An owner another instance recorded is never probed here: its pid names
    # nothing on this host. On a shared lease store that owner may still be
    # alive, so it counts as alive until the lease expiry ends it. On a store
    # that is not shared, the pid is still probed locally, as before: the
    # pinned test_pid_instance_recorded.py rejected-claim case depends on it.
    instance = story.get("dispatch_lease_owner_instance")
    if not process_liveness.may_signal(instance) and (
        process_liveness.owner_state(pid, instance) is process_liveness.Owner.ELSEWHERE
    ):
        return True

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def lease_is_live(story: dict, *, now: datetime | None = None) -> bool:
    """Return True only when ``story`` holds a live dispatch lease.

    The lease is live iff ``dispatch_lease_expires_at`` is present,
    parses as a timezone-aware ISO-8601 timestamp, and is strictly in
    the future relative to ``now`` (expiry is exclusive), AND the recorded
    owner process is not provably dead (see ``_owner_is_alive``). Anything
    else — missing field, non-string, unparseable, naive timestamp, expired,
    or a gone owner — is NOT live, so a corrupt field can never withhold
    work forever. This function never mutates ``story``.
    """
    if now is None:
        now = datetime.now(UTC)

    value = story.get("dispatch_lease_expires_at")
    if not isinstance(value, str) or not value:
        return False

    try:
        expires = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return False

    # A naive (timezone-less) timestamp is malformed: never guess a
    # timezone, and never compare naive to aware (that raises TypeError).
    if expires.tzinfo is None or expires.utcoffset() is None:
        return False

    # Expiry is exclusive: a lease expiring at exactly ``now`` is dead.
    if expires <= now:
        return False

    # The expiry says live; the owner pid can still prove it dead.
    return _owner_is_alive(story)