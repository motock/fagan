# Store plugins

A store plugin is a record store implemented outside this repository, for
example a Postgres store. It is selected with `PIPELINE_STORE=plugin` and
`PIPELINE_STORE_PLUGIN=module:attr`, and it must pass the published store
contract suites before it is trusted (ADR 0012 decision 7): the store suite,
plus the outbox, audit and transaction suites described below.

See the `PIPELINE_STORE=plugin` and `PIPELINE_STORE_PLUGIN` rows in
[REFERENCE.md](../../REFERENCE.md) for the environment contract and the trust
boundary.

## Implement the store

Implement every name in `PLUGIN_STORE_METHODS` (`pipeline/store_plugin.py`).
That is the record surface, `RECORD_STORE_METHODS` (`pipeline/store_records.py`),
plus the outbox methods (`append_outbox`, `read_outbox`, `ack_outbox`,
`list_outboxes`, `outbox_summary`) and `audit_log()`. Each record method takes a
`namespace` first. Core always passes `"default"`, and a store must refuse a
malformed namespace with `InvalidRecordKeyError` and a foreign one with
`UnknownNamespaceError`, unless it declares that kind as served in a foreign
namespace (see the fixture contract below).

The factory is called with no arguments and returns the store. The plugin
loader wraps that result in `PluginStore`, which serves the server's legacy
`Store` calls over your namespaced methods, so you implement the namespaced
surface only. A store missing any name in `PLUGIN_STORE_METHODS` is refused at
startup, and the refusal names the missing methods.

**Contract change (ADR 0015):** the record surface now includes the settings
kind, so `get_settings`, `put_settings` and `list_settings` are required. A
plugin built before this change is refused at startup naming those methods
until it implements them. A `put_settings` is compare-and-set on the version it
names, and a stale or duplicate create raises `SettingsVersionConflictError`.

**Contract change (ADR 0009):** the record surface now includes
`purge_namespace(namespace)`, so a plugin must implement it. It deletes every
record of one namespace: manifests, plan drafts, completion markers and reports,
decisions, usage, journals, notifications, outbox entries, context snapshots,
security-audit states and settings. It keeps the audit records and returns
their count as `retained`, and it never touches worktrees, branches or the bus.
It returns `{'deleted': {kind: n}, 'retained': {'audit': n}}` with every kind
present, so a repeat call returns zeros. The default namespace is refused with
`DefaultNamespacePurgeError`, a malformed one with `InvalidRecordKeyError`, and
a namespace the store does not serve with `UnknownNamespaceError`. Each plan is
purged inside its own `transaction`; a plan another writer holds raises
`NamespaceBusyError`, and the purge is then completed by a repeat call. The
conformance suite grades it in `pipeline/testing/store_conformance_purge.py`.

**Contract change (ADR 0009, decision 6):** the record surface also includes
`export_namespace(namespace)`, so a plugin must implement it. It returns a
single-pass stream of `(kind, record)` pairs in the order of `EXPORT_KINDS`, and
its `counts` property gives the records yielded per kind once the stream has
ended. Each record is JSON-serialisable and has the fields listed for its kind in
`EXPORT_FIELDS` (`pipeline/store_export.py`); the audit entries are read-only.
Settings records carry their value names, never a value. The export is
read-only and holds no lock across the stream. A malformed namespace is refused
with `InvalidRecordKeyError` and a namespace the store does not serve with
`UnknownNamespaceError`; the default namespace may be exported. The conformance
suite grades it in `pipeline/testing/store_conformance_export.py`.

**Contract change (ADR 0015, decision 7):** the record surface also includes
`remove_purged_audit(namespace, now)`, so a plugin must implement it. It removes
every audit record of a purged namespace, across all its chains, in one
transaction, once the namespace's retention has ended: the store records when it
first purged the namespace, and the retention runs twelve calendar months from
that date (`AUDIT_RETENTION_MONTHS`). A plugin may keep audit longer, never
shorter. `now` must be timezone-aware and the caller passes it; the store never
takes the due date from the caller. It returns `{'chains': [...]}` describing
each removed chain, sorted by chain, and a repeat call returns no chains. A
never-purged namespace raises `AuditRemovalNotPurgedError`, a purged one not yet
due raises `AuditRemovalNotDueError`, and the default namespace, a malformed
one and a foreign one are refused as the other namespace operations refuse
them. A backend that serves audit removal must provide the `purge_clock`
fixture the conformance cases use to set the purge moment; the suite grades it
in `pipeline/testing/store_conformance_audit_removal.py`.

```python
# mystore/store.py
class PostgresRecordStore:
    ...


def build_store():
    return PostgresRecordStore(dsn=...)
```

Select it with:

```bash
export PIPELINE_STORE=plugin
export PIPELINE_STORE_PLUGIN=mystore.store:build_store
```

## Run the conformance gate in CI

The suite ships inside this package as `pipeline.testing.store_conformance`. It
needs no `tests/` tree from this repository. Your package's conftest supplies
the `record_store_factory` fixture, a fresh and empty store for namespace
`default`:

```python
import pytest

from pipeline import persistence
from pipeline.store_memory import InMemoryRecordStore


@pytest.fixture
def record_store_factory(tmp_path, monkeypatch):
    # The store reads plan drafts from the plans directory; keep it empty.
    monkeypatch.setattr(persistence, "PLAN_DIR", tmp_path)
    return InMemoryRecordStore()


@pytest.fixture
def record_store_serves_other():
    return frozenset(
        {"manifest", "decisions", "journal", "usage", "notification", "context_snapshot"}
    )


@pytest.fixture
def record_store_known_gaps():
    return {
        "malformed_get": "get_context_snapshot returns None for a malformed digest",
    }
```

Replace `InMemoryRecordStore()` with your store and declare its policy in the two
optional fixtures below. Then collect the suite from a
test module, because pytest collects tests only from test modules and not from
conftest files:

```python
from pipeline.testing.store_conformance import *  # noqa: F401,F403
```

Run it in your CI like any other test suite:

```bash
pytest -q tests/test_store_conformance.py
```

### Optional fixtures

The suite reads two more fixtures. Override them only when your store differs
from the default.

- `record_store_serves_other`: a frozenset of record-kind names your store
  serves in a foreign namespace. The default is none, which means every foreign
  namespace is refused. The kind names are `manifest`, `decisions`, `journal`,
  `usage`, `notification`, `plan_draft`, `completion`, `plan_report` and
  `context_snapshot`.
- `record_store_known_gaps`: a dict of strict-xfail reasons keyed by check name.
  Use it only for a defect you have recorded, because an unexpected pass fails
  the run.

## Run the outbox, audit and transaction suites

The plugin surface has three more published suites. Collect each one from a
test module the same way, next to the store suite:

```python
from pipeline.testing.outbox_conformance import *  # noqa: F401,F403
from pipeline.testing.audit_conformance import *  # noqa: F401,F403
from pipeline.testing.transaction_conformance import *  # noqa: F401,F403
```

They read three fixtures that the store suite does not. Add them to the same
conftest as `record_store_factory`:

```python
import pytest


@pytest.fixture
def audit_rewrite_raw():
    # Required by the audit suite. Replace the stored entries of one chain
    # verbatim, bypassing the protocol, so the suite can prove tamper detection.
    def rewrite(log, namespace, chain, entries):
        ...

    return rewrite


@pytest.fixture
def record_store_transaction_tier():
    # Required by the transaction suite: "atomic" if the outermost
    # transaction() block commits or rolls back every write it made, or
    # "ordered" if each write is durable when its call returns.
    return "atomic"


@pytest.fixture
def record_store_serves_other_namespaces():
    # Optional, read by the outbox, audit and transaction suites. True for a
    # store that serves every valid namespace; absent or False takes the
    # strict reading, where a foreign namespace is refused.
    return False
```

- `audit_rewrite_raw` is required. A callable `(log, namespace, chain, entries)`
  that replaces the stored entries of one chain. A store that cannot provide one
  cannot claim tamper detection, so a missing fixture is an error, not a skip.
- `record_store_transaction_tier` is required. Any value other than `"atomic"`
  or `"ordered"` is an error.
- `record_store_serves_other_namespaces` is optional. It is the same policy as
  the store suite's `record_store_serves_other` frozenset, but with a different
  name: the outbox, audit and transaction suites read a boolean under this name,
  and the store suite reads a frozenset under the shorter one. Set both to match
  your store.

The transaction suite also reads `record_store_plans_dir`, optional, for a
file-backed store: the directory it locks in. Given it, the suite checks that a
rejected key takes no lock file.

## Read the failures

A failing namespace test names the rule your store broke. For example,
`test_a_foreign_namespace_write_never_reaches_the_default_namespace[manifest]`
means a write to the foreign namespace was visible in the default namespace.
Fix the store. Do not weaken the suite.
