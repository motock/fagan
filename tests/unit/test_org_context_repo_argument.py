"""The org context seam's optional ``repo`` argument (ADR 0018, decision 5).

Core passes the plan's repository identity (``host/owner/name``) to a provider
whose ``org_sources`` accepts it. A provider that takes one argument is called
exactly as before, and a failing provider still refuses the ingest.
"""

from __future__ import annotations

import inspect
import logging
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

# pipeline.server must load before pipeline.ingest (circular import order).
import pipeline.server as p  # noqa: F401
from app.plugin_loader import ALLOWLIST_ENV
from pipeline import ingest as ingest_mod
from pipeline import org_context_hook
from pipeline import repo_identity as repo_identity_mod
from pipeline.actor import current_namespace
from pipeline.org_context_hook import ORG_CONTEXT_PLUGIN_ENV, PROVIDER_ERROR

NAMESPACE = current_namespace()
ORIGIN_IDENTITY = "github.com/acme/other"
SOURCE = {
    "name": "org-ux",
    "provider": "dir",
    "uri": "/mnt/org/ux",
    "phases": ["dispatch"],
}

_PROVIDER = """\
import json
import pathlib

RECEIVED = []


class Provider:
@@BODY@@


def build():
    return Provider()
"""

TWO_ARGUMENTS = """\
    def org_sources(self, namespace, repo=None):
        RECEIVED.append({"namespace": namespace, "repo": repo})
        return [SOURCE]
"""

ONE_ARGUMENT = """\
    def org_sources(self, namespace):
        RECEIVED.append({"namespace": namespace})
        return [SOURCE]
"""

KEYWORD_ARGUMENTS = """\
    def org_sources(self, namespace, **kwargs):
        RECEIVED.append({"namespace": namespace, **kwargs})
        return [SOURCE]
"""

RAISE_WITH_REPO = """\
    def org_sources(self, namespace, repo=None):
        raise RuntimeError("secret token sk-live-123")
"""


def _install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> str:
    """Write a fresh provider module, select it, and return its module name."""
    name = "org_context_repo_" + uuid.uuid4().hex
    source = _PROVIDER.replace("@@BODY@@", body).replace("SOURCE", repr(SOURCE))
    (tmp_path / f"{name}.py").write_text(source, encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv(ORG_CONTEXT_PLUGIN_ENV, f"{name}:build")
    monkeypatch.setenv(ALLOWLIST_ENV, name)
    return name


def _received(name: str) -> list[dict]:
    return sys.modules[name].RECEIVED


def _plan(repo_url: str | None = None) -> dict:
    plan: dict = {"epics": [{"summary": "E1", "stories": []}]}
    if repo_url is not None:
        plan["repo_url"] = repo_url
    return plan


def _git_repo_with_origin(path: Path, url: str) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "remote", "add", "origin", url], check=True)
    return path


@pytest.fixture(autouse=True)
def _no_plugin_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ORG_CONTEXT_PLUGIN_ENV, raising=False)
    monkeypatch.delenv(ALLOWLIST_ENV, raising=False)
    monkeypatch.delenv("PIPELINE_CONTEXT_CONFIG", raising=False)


@pytest.fixture(autouse=True)
def _git_search_stops_at_tmp_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # ``git -C`` walks up parent directories. Without this ceiling a tmp_path
    # that sits inside a checkout with an origin (pytest --basetemp inside a
    # clone) would resolve that checkout's origin and break the "no origin" cases.
    # The ceiling is tmp_path's parent: git checks the directory itself, then
    # never climbs past the ceiling.
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))


@pytest.fixture
def audits(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    records: list[dict] = []

    def _record(**kwargs):
        records.append(kwargs)

    monkeypatch.setattr(org_context_hook, "append_host_audit", _record)
    return records


class TestProviderArgument:
    def test_should_pass_the_plan_repo_identity_to_a_provider_that_accepts_repo(
        self, tmp_path, monkeypatch, audits
    ) -> None:
        name = _install(tmp_path, monkeypatch, TWO_ARGUMENTS)

        context, error = ingest_mod._merged_context(
            _plan("https://github.com/acme/widgets"), tmp_path
        )

        assert error is None
        assert _received(name) == [
            {"namespace": NAMESPACE, "repo": "github.com/acme/widgets"}
        ]
        assert [s["name"] for s in context["sources"]] == ["org-ux"]

    def test_should_call_a_one_argument_provider_with_the_namespace_only(
        self, tmp_path, monkeypatch, audits
    ) -> None:
        name = _install(tmp_path, monkeypatch, ONE_ARGUMENT)

        context, error = ingest_mod._merged_context(
            _plan("https://github.com/acme/widgets"), tmp_path
        )

        assert error is None
        assert "repo" not in _received(name)[0]
        assert [s["name"] for s in context["sources"]] == ["org-ux"]

    def test_should_call_a_one_argument_provider_normally_when_signature_is_unavailable(
        self, tmp_path, monkeypatch, audits
    ) -> None:
        name = _install(tmp_path, monkeypatch, ONE_ARGUMENT)

        def _no_signature(_callable):
            raise ValueError("no signature")

        monkeypatch.setattr(inspect, "signature", _no_signature)

        sources, error = org_context_hook.plugin_org_sources(
            NAMESPACE, repo="github.com/acme/widgets"
        )

        assert error is None
        assert [s["name"] for s in sources] == ["org-ux"]
        assert _received(name) == [{"namespace": NAMESPACE}]

    def test_should_pass_repo_to_a_provider_that_accepts_keyword_arguments(
        self, tmp_path, monkeypatch, audits
    ) -> None:
        name = _install(tmp_path, monkeypatch, KEYWORD_ARGUMENTS)

        _context, error = ingest_mod._merged_context(
            _plan("https://github.com/acme/widgets"), tmp_path
        )

        assert error is None
        assert _received(name) == [
            {"namespace": NAMESPACE, "repo": "github.com/acme/widgets"}
        ]

    def test_should_refuse_ingest_when_a_repo_aware_provider_raises(
        self, tmp_path, monkeypatch, audits, caplog
    ) -> None:
        _install(tmp_path, monkeypatch, RAISE_WITH_REPO)

        with caplog.at_level(logging.ERROR, logger="pipeline"):
            context, error = ingest_mod._merged_context(
                _plan("https://github.com/acme/widgets"), tmp_path
            )

        assert context is None
        assert error == PROVIDER_ERROR
        assert audits[0]["detail"]["reason"] == "hook_error"
        # The provider's own RuntimeError, not a TypeError from a one-argument call.
        assert [r.error_type for r in caplog.records if hasattr(r, "error_type")] == [
            "RuntimeError"
        ]


class TestRepoIdentityFallback:
    def test_should_use_the_origin_remote_when_the_plan_has_no_repo_url(
        self, tmp_path, monkeypatch, audits
    ) -> None:
        checkout = _git_repo_with_origin(
            tmp_path / "checkout", "https://github.com/acme/other.git"
        )
        name = _install(tmp_path, monkeypatch, TWO_ARGUMENTS)

        _context, error = ingest_mod._merged_context(_plan(), checkout)

        assert error is None
        assert _received(name) == [{"namespace": NAMESPACE, "repo": ORIGIN_IDENTITY}]

    def test_should_pass_repo_none_when_there_is_no_repo_url_and_no_origin(
        self, tmp_path, monkeypatch, audits
    ) -> None:
        name = _install(tmp_path, monkeypatch, TWO_ARGUMENTS)
        no_origin = tmp_path / "no-origin"
        no_origin.mkdir()

        _context, error = ingest_mod._merged_context(_plan(), no_origin)

        assert error is None
        assert _received(name) == [{"namespace": NAMESPACE, "repo": None}]


class TestRepoIdentityNeverRaises:
    def test_should_return_none_when_git_is_missing(
        self, tmp_path, monkeypatch
    ) -> None:
        def _missing_git(*args, **kwargs):
            raise OSError("git: command not found")

        monkeypatch.setattr(subprocess, "run", _missing_git)

        assert repo_identity_mod.repo_identity(_plan(), tmp_path) is None

    def test_should_return_none_when_git_times_out(self, tmp_path, monkeypatch) -> None:
        def _hang(*args, **kwargs):
            raise subprocess.TimeoutExpired(cmd="git", timeout=10)

        monkeypatch.setattr(subprocess, "run", _hang)

        assert repo_identity_mod.repo_identity(_plan(), tmp_path) is None

    def test_should_prefer_the_plan_repo_url_over_the_origin_remote(
        self, tmp_path
    ) -> None:
        checkout = _git_repo_with_origin(
            tmp_path / "checkout", "https://github.com/acme/other.git"
        )

        identity = repo_identity_mod.repo_identity(
            _plan("https://github.com/acme/widgets.git"), checkout
        )

        assert identity == "github.com/acme/widgets"

    def test_should_return_none_for_an_unrecognised_repo_url_without_origin(
        self, tmp_path
    ) -> None:
        identity = repo_identity_mod.repo_identity(_plan("not a url"), tmp_path)

        assert identity is None
