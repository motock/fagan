"""Capturing a correction signal: the one capture path and the scheduler-only entry (ADR 0018)."""

from __future__ import annotations

import logging
import re

import pytest

from app.identity import LOCAL_OPERATOR, Principal
from pipeline import correction_signals, server
from pipeline.actor import bind_namespace, bind_principal
from pipeline.correction_signals import (
    capture_signal,
    prepare_excerpt,
    record_correction_signal,
)
from pipeline.rule_learning_records import EXCERPT_MAX
from pipeline.store_memory import InMemoryRecordStore
from pipeline.store_records import DEFAULT_NAMESPACE

NS = DEFAULT_NAMESPACE  # the in-memory store serves settings in the default namespace only
PLAN = "csc-plan"
STORY = "story-1"
MANIFEST = {
    "team": "acme",
    "repo_url": "https://github.com/acme/widgets.git",
    "stories": {STORY: {"status": "in_progress"}},
}
HUMAN = Principal(subject="bob", roles=frozenset({"approver"}), auth_method="oidc")
SIGNAL_ID = re.compile(r"[0-9a-f]{32}")


class _Store(InMemoryRecordStore):
    """The in-memory store, exposed the way the server's store exposes its record view."""

    def records(self):
        return self


class _NoCapability(_Store):
    """A store that offers none of the correction-signal methods."""

    append_correction_signal = None
    list_correction_signals = None
    assign_correction_signal = None
    prune_correction_signals = None


class _FailingAppend(_Store):
    def append_correction_signal(self, namespace, record):
        raise RuntimeError("disk full while writing the signal text")


def _store_with(manifest=MANIFEST, *, cls=_Store, enabled=True):
    store = cls()
    if manifest is not None:
        store.records().put_manifest(NS, PLAN, manifest)
    if enabled:
        store.records().put_settings(
            DEFAULT_NAMESPACE,
            "deployment",
            "",
            "",
            {"rule_proposals_enabled": True},
            [],
            "ops",
            None,
        )
    return store


@pytest.fixture
def bound(monkeypatch):
    """Bind the tenant namespace; a fresh in-memory store is the server's store."""

    def _use(store):
        monkeypatch.setattr(server, "_store", store)
        return bind_namespace(NS)

    return _use


def _signals(store):
    return store.list_correction_signals(DEFAULT_NAMESPACE)


# ---------- prepare_excerpt ----------


def test_should_strip_ansi_and_bell_but_keep_newline_and_tab():
    text = "\x1b[31mred\x1b[0m\x07 line\tcol\nnext"

    assert prepare_excerpt(text) == "red line\tcol\nnext"


def test_should_redact_a_github_token_in_place():
    token = "ghp_" + "a1B2" * 9

    result = prepare_excerpt(f"use {token} here")

    assert token not in result
    assert "[redacted]" in result


def test_should_return_empty_when_text_holds_a_private_key_header():
    text = "key follows\n-----BEGIN RSA PRIVATE KEY-----\nMIIBOgIB\n"

    assert prepare_excerpt(text) == ""


def test_should_return_empty_when_a_secret_survives_redaction(monkeypatch):
    monkeypatch.setattr(correction_signals, "redact", lambda text: text)

    assert prepare_excerpt("AKIA" + "A" * 16) == ""


def test_should_truncate_to_the_excerpt_bound():
    assert len(prepare_excerpt("x" * 2000)) == EXCERPT_MAX


def test_should_collapse_runs_of_more_than_two_blank_lines():
    assert prepare_excerpt("a\n\n\n\n\nb") == "a\n\n\nb"


def test_should_keep_two_blank_lines_unchanged():
    assert prepare_excerpt("a\n\n\nb") == "a\n\n\nb"


@pytest.mark.parametrize("value", [None, b"bytes", 42, ["list"]])
def test_should_return_empty_for_non_str_input(value):
    assert prepare_excerpt(value) == ""


# ---------- capture_signal ----------


def test_should_write_one_record_with_the_manifest_team_and_repo(bound):
    store = _store_with()
    with bound(store):
        signal_id = capture_signal(
            PLAN,
            STORY,
            source="review",
            originator="reviewer-1",
            files=["pipeline/a.py"],
            text="use the helper",
            ruling_ref="R-7",
        )

    [row] = _signals(store)
    assert SIGNAL_ID.fullmatch(signal_id)
    assert row["signal_id"] == signal_id
    assert row["team"] == "acme"
    assert row["repo"] == "github.com/acme/widgets"
    assert (row["plan"], row["story_key"]) == (PLAN, STORY)
    assert row["source"] == "review"
    assert row["originator"] == "reviewer-1"
    assert row["files"] == ["pipeline/a.py"]
    assert row["excerpt"] == "use the helper"
    assert row["ruling_ref"] == "R-7"
    assert row["assignment"] is None
    assert row["lesson_id"] is None


def test_should_default_team_and_leave_repo_empty_when_manifest_names_neither(bound):
    store = _store_with(manifest={"stories": {STORY: {}}})
    with bound(store):
        capture_signal(PLAN, STORY, source="ci", originator="ci-bot")

    [row] = _signals(store)
    assert row["team"] == "local"
    assert row["repo"] == ""


def test_should_write_nothing_and_return_none_when_the_setting_is_off(bound):
    store = _store_with(enabled=False)
    with bound(store):
        result = capture_signal(
            PLAN, STORY, source="review", originator="r", text="secret-free"
        )

    assert result is None
    assert _signals(store) == []


def test_should_return_none_when_the_plan_has_no_manifest(bound):
    store = _store_with(manifest=None)
    with bound(store):
        result = capture_signal(PLAN, STORY, source="review", originator="r")

    assert result is None
    assert _signals(store) == []


def test_should_return_none_when_the_store_has_no_signal_capability(bound):
    store = _store_with(cls=_NoCapability)
    with bound(store):
        result = capture_signal(PLAN, STORY, source="review", originator="r", text="x")

    assert result is None


def test_should_return_none_and_log_only_the_error_type_when_the_store_raises(
    bound, caplog
):
    store = _store_with(cls=_FailingAppend)
    with (
        bound(store),
        caplog.at_level(logging.WARNING, logger="pipeline.correction_signals"),
    ):
        result = capture_signal(
            PLAN,
            STORY,
            source="review",
            originator="r",
            text="the private correction text",
        )

    assert result is None
    [record] = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert record.error_type == "RuntimeError"
    assert record.plan == PLAN
    assert record.story_key == STORY
    assert record.source == "review"
    assert "private correction text" not in caplog.text
    assert "disk full" not in caplog.text


def test_should_keep_the_first_twenty_valid_file_paths_and_drop_a_nul_path(bound):
    files = [f"pipeline/f{i}.py" for i in range(25)]
    files[3] = "bad\x00path.py"
    files[4] = ""
    files[5] = "x" * 201
    store = _store_with()
    with bound(store):
        capture_signal(PLAN, STORY, source="review", originator="r", files=files)

    [row] = _signals(store)
    assert len(row["files"]) == 20
    assert all("\x00" not in path for path in row["files"])
    assert row["files"][0] == "pipeline/f0.py"
    assert "pipeline/f3.py" not in row["files"]


# ---------- record_correction_signal ----------


def _record(namespace=NS, plan=PLAN, story=STORY, originator="pr-reviewer", **kwargs):
    return record_correction_signal(
        namespace, plan_name=plan, story_key=story, originator=originator, **kwargs
    )


def test_should_refuse_a_transport_bound_principal_and_write_nothing(bound):
    store = _store_with()
    with bound(store), bind_principal(HUMAN):
        result = _record(text="a comment")

    assert result == {"ok": False, "reason": "not_scheduler"}
    assert _signals(store) == []


def test_should_refuse_the_dashboard_login_bound_as_local_operator(bound):
    store = _store_with()
    with bound(store), bind_principal(LOCAL_OPERATOR):
        result = _record(text="a comment")

    assert result == {"ok": False, "reason": "not_scheduler"}
    assert _signals(store) == []


@pytest.mark.parametrize(
    ("kwargs"),
    [
        {"namespace": "../escape"},
        {"namespace": ""},
        {"plan": ""},
        {"plan": "bad/plan"},
        {"story": "bad story key"},
        {"originator": ""},
        {"originator": "x" * 201},
        {"originator": 7},
    ],
)
def test_should_refuse_bad_arguments_as_bad_argument(bound, kwargs):
    store = _store_with()
    with bound(store):
        result = _record(**kwargs)

    assert result == {"ok": False, "reason": "bad_argument"}
    assert _signals(store) == []


def test_should_refuse_an_unknown_story_as_no_such_story(bound):
    store = _store_with()
    with bound(store):
        result = _record(story="missing-story", text="a comment")

    assert result == {"ok": False, "reason": "no_such_story"}
    assert _signals(store) == []


def test_should_refuse_an_unknown_plan_as_no_such_story(bound):
    store = _store_with()
    with bound(store):
        result = _record(plan="other-plan", text="a comment")

    assert result == {"ok": False, "reason": "no_such_story"}


def test_should_record_a_pr_comment_signal_with_the_given_originator(bound):
    store = _store_with()
    with bound(store):
        result = _record(
            originator="pr-reviewer", files=["pipeline/a.py"], text="rename it"
        )

    assert result["ok"] is True
    [row] = _signals(store)
    assert row["signal_id"] == result["signal_id"]
    assert row["source"] == "pr_comment"
    assert row["originator"] == "pr-reviewer"
    assert row["excerpt"] == "rename it"


def test_should_answer_not_recorded_when_the_setting_is_off(bound):
    store = _store_with(enabled=False)
    with bound(store):
        result = _record(text="a comment")

    assert result == {"ok": False, "reason": "not_recorded"}
    assert _signals(store) == []
