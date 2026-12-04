"""Unit tests for pipeline.usage_drop: the agent-side drop write and the
control-plane ingest of a sandboxed run's token usage.

Real files in tmp_path; the registry and the store are the only stubs.
"""

import json
import logging
import os

import pytest

from app import role_registry
from pipeline import checkpoint_drop, usage_drop, usage_record

PLAN = "usage-plan"
STORY = "S1"
NAMESPACE = "team-a"
SCOPE = {"namespace": NAMESPACE, "plan": PLAN, "story_key": STORY}
PROVIDER = "ollama"
MODEL = "gpt-oss:20b"
REGISTRY = {
    "providers": {
        PROVIDER: {"models": {"gpt": {"tag": MODEL, "input_usd_per_mtok": 2.0, "output_usd_per_mtok": 4.0}}},
    }
}
MAX_FILE_BYTES = 256 * 1024
MAX_LINES = 2000
MAX_TOKENS = 50_000_000


class _FakeStore:
    """Stands in for the store boundary: records what would be appended."""

    def __init__(self):
        self.appended = []

    def append_usage(self, namespace, plan, record):
        self.appended.append((namespace, plan, record))


@pytest.fixture
def store(monkeypatch):
    fake = _FakeStore()
    monkeypatch.setattr(usage_record, "_store", fake)
    monkeypatch.setattr(usage_record.telemetry_usage, "record", lambda record: None)
    return fake


@pytest.fixture
def registry(monkeypatch):
    monkeypatch.setattr(role_registry, "load_registry", lambda *a, **k: REGISTRY)
    return REGISTRY


@pytest.fixture
def file_mode(monkeypatch):
    monkeypatch.setenv(checkpoint_drop.MODE_ENV, "file")


@pytest.fixture
def no_file_mode(monkeypatch):
    monkeypatch.delenv(checkpoint_drop.MODE_ENV, raising=False)


def _line(**overrides):
    fields = {
        "role": "dispatch",
        "provider": PROVIDER,
        "model": MODEL,
        "input_tokens": 1000,
        "output_tokens": 500,
    }
    fields.update(overrides)
    return json.dumps(fields)


def _drop(tmp_path, *lines):
    path = tmp_path / usage_drop.DROP_NAME
    path.write_text("".join(line + "\n" for line in lines))
    return path


def _warnings(caplog):
    return [r for r in caplog.records if r.name == usage_drop.__name__]


# --- agent side -----------------------------------------------------------


def test_file_mode_one_model_call_writes_one_line_with_exactly_five_keys(
    tmp_path, file_mode, store
):
    usage_drop.record_model_call(
        str(tmp_path), role="dispatch", provider=PROVIDER, model=MODEL,
        input_tokens=1000, output_tokens=500,
    )

    lines = (tmp_path / usage_drop.DROP_NAME).read_text().splitlines()
    assert len(lines) == 1
    assert set(json.loads(lines[0])) == {"role", "provider", "model", "input_tokens", "output_tokens"}


def test_file_mode_without_scope_never_records_directly(tmp_path, file_mode, store):
    usage_drop.record_model_call(
        str(tmp_path), role="dispatch", provider=PROVIDER, model=MODEL,
        input_tokens=1, output_tokens=1,
    )

    assert store.appended == []


def test_file_mode_off_with_bound_scope_records_once_and_writes_no_file(
    tmp_path, no_file_mode, registry, store
):
    with usage_record.usage_scope(PLAN, STORY):
        usage_drop.record_model_call(
            str(tmp_path), role="dispatch", provider=PROVIDER, model=MODEL,
            input_tokens=1000, output_tokens=500,
        )

    assert not (tmp_path / usage_drop.DROP_NAME).exists()
    assert len(store.appended) == 1
    assert store.appended[0][1] == PLAN


def test_file_mode_with_bound_scope_records_once_and_writes_no_file(
    tmp_path, file_mode, registry, store
):
    with usage_record.usage_scope(PLAN, STORY):
        usage_drop.record_model_call(
            str(tmp_path), role="dispatch", provider=PROVIDER, model=MODEL,
            input_tokens=1000, output_tokens=500,
        )

    assert not (tmp_path / usage_drop.DROP_NAME).exists()
    assert len(store.appended) == 1


def test_file_mode_off_without_scope_writes_nothing(tmp_path, no_file_mode, store):
    usage_drop.record_model_call(
        str(tmp_path), role="dispatch", provider=PROVIDER, model=MODEL,
        input_tokens=1, output_tokens=1,
    )

    assert not (tmp_path / usage_drop.DROP_NAME).exists()
    assert store.appended == []


def test_failed_write_does_not_raise_and_logs_once_with_error_type(
    tmp_path, file_mode, caplog, monkeypatch
):
    # A directory at the drop name makes every append fail with IsADirectoryError.
    (tmp_path / usage_drop.DROP_NAME).mkdir()
    monkeypatch.setattr(usage_drop, "_warned", False)
    caplog.set_level(logging.WARNING, logger=usage_drop.__name__)

    for _ in range(2):
        usage_drop.record_model_call(
            str(tmp_path), role="dispatch", provider=PROVIDER, model=MODEL,
            input_tokens=1, output_tokens=1,
        )

    warnings = _warnings(caplog)
    assert len(warnings) == 1
    assert warnings[0].levelno == logging.WARNING
    assert "IsADirectoryError" in warnings[0].getMessage() or getattr(
        warnings[0], "error_type", None
    ) == "IsADirectoryError"


# --- control-plane ingest -------------------------------------------------


def test_ingest_two_valid_lines_records_two_usage_rows_under_caller_scope(
    tmp_path, file_mode, registry, store
):
    _drop(tmp_path, _line(input_tokens=1_000_000, output_tokens=500_000), _line(input_tokens=10, output_tokens=20))

    accepted = usage_drop.ingest(str(tmp_path), SCOPE)

    assert accepted == 2
    assert [(ns, plan) for ns, plan, _ in store.appended] == [(NAMESPACE, PLAN), (NAMESPACE, PLAN)]
    first = store.appended[0][2]
    assert first["story_key"] == STORY
    assert first["backend"] == PROVIDER
    assert first["model"] == MODEL
    assert first["role"] == "dispatch"
    # 1,000,000 input at $2/M plus 500,000 output at $4/M.
    assert first["cost_usd"] == pytest.approx(4.0)


def test_ingest_removes_the_drop_file(tmp_path, file_mode, registry, store):
    _drop(tmp_path, _line())

    usage_drop.ingest(str(tmp_path), SCOPE)

    assert not (tmp_path / usage_drop.DROP_NAME).exists()
    assert not any(p.name.startswith(usage_drop.DROP_NAME) for p in tmp_path.iterdir())


@pytest.mark.parametrize(
    "extra",
    [
        {"cost_usd": 999.0},
        {"namespace": "other-team"},
        {"plan_name": "other-plan"},
        {"story": "other-story"},
        {"ts": "2000-01-01T00:00:00+00:00"},
    ],
)
def test_ingest_ignores_attribution_and_cost_fields_in_the_drop(
    tmp_path, file_mode, registry, store, extra
):
    _drop(tmp_path, _line(**extra))

    usage_drop.ingest(str(tmp_path), SCOPE)

    (namespace, plan, record), = store.appended
    assert (namespace, plan, record["story_key"]) == (NAMESPACE, PLAN, STORY)
    assert record["cost_usd"] == pytest.approx(1000 / 1e6 * 2.0 + 500 / 1e6 * 4.0)
    assert record["ts"] != "2000-01-01T00:00:00+00:00"


@pytest.mark.parametrize(
    "bad_line",
    [
        _line(role="intruder"),
        _line(model="unlisted-model"),
        _line(provider="unlisted-provider"),
        _line(input_tokens=-1),
        _line(output_tokens=MAX_TOKENS + 1),
        _line(input_tokens=1.5),
        _line(output_tokens="100"),
        "not json",
        "[1, 2, 3]",
    ],
    ids=[
        "unknown-role",
        "model-not-in-registry",
        "provider-not-in-registry",
        "negative-tokens",
        "tokens-over-limit",
        "float-tokens",
        "string-tokens",
        "not-json",
        "json-array",
    ],
)
def test_ingest_skips_one_bad_line_and_keeps_the_good_one(
    tmp_path, file_mode, registry, store, bad_line
):
    _drop(tmp_path, bad_line, _line(input_tokens=7, output_tokens=8))

    accepted = usage_drop.ingest(str(tmp_path), SCOPE)

    assert accepted == 1
    assert [record["input_tokens"] for _, _, record in store.appended] == [7]


def test_ingest_refuses_a_file_holding_a_one_mebibyte_line_whole(
    tmp_path, file_mode, registry, store
):
    # A 1 MiB line cannot be read under the 256 KiB file cap, so the whole
    # drop is refused; the good line beside it is not kept in this case.
    _drop(tmp_path, _line(role="x" * (1024 * 1024)), _line())

    accepted = usage_drop.ingest(str(tmp_path), SCOPE)

    assert accepted == 0
    assert store.appended == []
    assert not (tmp_path / usage_drop.DROP_NAME).exists()


def test_ingest_accepts_zero_and_maximum_token_counts(tmp_path, file_mode, registry, store):
    _drop(
        tmp_path,
        _line(input_tokens=0, output_tokens=0),
        _line(input_tokens=MAX_TOKENS, output_tokens=MAX_TOKENS),
    )

    accepted = usage_drop.ingest(str(tmp_path), SCOPE)

    assert accepted == 2


def test_ingest_reads_at_most_two_thousand_lines(tmp_path, file_mode, registry, store):
    lines = [_line(input_tokens=i, output_tokens=0) for i in range(MAX_LINES + 1)]
    _drop(tmp_path, *lines)

    accepted = usage_drop.ingest(str(tmp_path), SCOPE)

    assert accepted == MAX_LINES
    recorded_inputs = {record["input_tokens"] for _, _, record in store.appended}
    assert MAX_LINES - 1 in recorded_inputs
    assert MAX_LINES not in recorded_inputs


def test_ingest_accepts_a_file_of_exactly_the_size_cap(tmp_path, file_mode, registry, store):
    base = _line().encode()
    padded = base + b" " * (MAX_FILE_BYTES - len(base) - 1) + b"\n"
    (tmp_path / usage_drop.DROP_NAME).write_bytes(padded)

    assert usage_drop.ingest(str(tmp_path), SCOPE) == 1


def test_ingest_refuses_a_file_one_byte_over_the_size_cap_whole(
    tmp_path, file_mode, registry, store
):
    base = _line().encode()
    padded = base + b" " * (MAX_FILE_BYTES - len(base)) + b"\n"
    (tmp_path / usage_drop.DROP_NAME).write_bytes(padded)

    assert usage_drop.ingest(str(tmp_path), SCOPE) == 0
    assert store.appended == []


def test_ingest_never_follows_a_symlink_to_a_file_outside_the_worktree(
    tmp_path, file_mode, registry, store
):
    outside = tmp_path / "outside.txt"
    outside.write_text(_line() + "\n")
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    (worktree / usage_drop.DROP_NAME).symlink_to(outside)

    accepted = usage_drop.ingest(str(worktree), SCOPE)

    assert accepted == 0
    assert store.appended == []
    assert outside.read_text() == _line() + "\n"
    assert not os.path.lexists(worktree / usage_drop.DROP_NAME)


def test_ingest_refuses_a_directory_at_the_drop_name(tmp_path, file_mode, registry, store):
    (tmp_path / usage_drop.DROP_NAME).mkdir()

    assert usage_drop.ingest(str(tmp_path), SCOPE) == 0
    assert store.appended == []


def test_ingest_refuses_a_fifo_without_blocking(tmp_path, file_mode, registry, store):
    os.mkfifo(tmp_path / usage_drop.DROP_NAME)

    assert usage_drop.ingest(str(tmp_path), SCOPE) == 0
    assert store.appended == []
    assert not os.path.lexists(tmp_path / usage_drop.DROP_NAME)


def test_ingest_of_an_empty_drop_records_nothing_and_removes_the_file(
    tmp_path, file_mode, registry, store
):
    (tmp_path / usage_drop.DROP_NAME).write_text("")

    assert usage_drop.ingest(str(tmp_path), SCOPE) == 0
    assert store.appended == []
    assert not (tmp_path / usage_drop.DROP_NAME).exists()


def test_ingest_with_no_drop_records_nothing_and_raises_nothing(
    tmp_path, file_mode, registry, store
):
    assert usage_drop.ingest(str(tmp_path), SCOPE) == 0
    assert store.appended == []


def test_second_ingest_of_the_same_drop_records_nothing(tmp_path, file_mode, registry, store):
    _drop(tmp_path, _line())

    first = usage_drop.ingest(str(tmp_path), SCOPE)
    second = usage_drop.ingest(str(tmp_path), SCOPE)

    assert first == 1
    assert second == 0
    assert len(store.appended) == 1


def test_ingest_logs_one_info_with_counts_and_never_the_line_content(
    tmp_path, file_mode, registry, store, caplog
):
    secret_role = "intruder-role-marker"
    _drop(tmp_path, _line(role=secret_role), _line())
    caplog.set_level(logging.INFO, logger=usage_drop.__name__)

    usage_drop.ingest(str(tmp_path), SCOPE)

    infos = [r for r in caplog.records if r.name == usage_drop.__name__ and r.levelno == logging.INFO]
    assert len(infos) == 1
    assert infos[0].accepted == 1
    assert infos[0].skipped == 1
    assert all(secret_role not in r.getMessage() for r in caplog.records)
    assert all(secret_role not in str(vars(r)) for r in caplog.records)


def test_drop_name_is_the_documented_name():
    assert usage_drop.DROP_NAME == ".agent_usage"
