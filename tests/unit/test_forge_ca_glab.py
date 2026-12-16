"""Tests for the CA bundle ``glab`` runs with (ADR 0016 decision 7).

``glab`` is a Go program: ``SSL_CERT_FILE`` replaces the system roots, so the
bundle it gets must hold the system roots, the prior ``SSL_CERT_FILE`` and the
operator's CA. ``glab_cert_bundle`` builds that bundle; ``GitLabForge._run``
passes it to ``glab`` calls only. No test runs a real ``glab`` or ``git``:
``pipeline.forge_gitlab.subprocess.run`` is patched.
"""

import json
import logging
import os
import ssl
import stat
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from pipeline import forge_ca
from pipeline.forge_gitlab import GitLabForge

URL = "https://gitlab.acme.com/team/repo/-/merge_requests/7"
ROOT_CERT = "-----BEGIN CERTIFICATE-----\nUk9PVFJPT1RST09U\n-----END CERTIFICATE-----\n"
PRIOR_CERT = "-----BEGIN CERTIFICATE-----\nUFJJT1JQUklPUlBSSU9S\n-----END CERTIFICATE-----\n"
CA_CERT = "-----BEGIN CERTIFICATE-----\nT1BFUkFUT1JDQUNBU0VDUkVU\n-----END CERTIFICATE-----\n"
CA_SECRET_MARKER = "T1BFUkFUT1JDQUNBU0VDUkVU"


@pytest.fixture
def tmp_bundle_root(monkeypatch, tmp_path: Path) -> Path:
    """Send ``tempfile.gettempdir()`` (where bundles live) under ``tmp_path``."""
    root = tmp_path / "tmp"
    root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    return root


@pytest.fixture
def system_roots(monkeypatch, tmp_path: Path) -> Path:
    roots = tmp_path / "system-roots.pem"
    roots.write_text(ROOT_CERT, encoding="utf-8")
    monkeypatch.setattr(
        ssl, "get_default_verify_paths",
        lambda: SimpleNamespace(cafile=str(roots)),
    )
    return roots


@pytest.fixture
def ca_path(tmp_path: Path) -> Path:
    path = tmp_path / "acme-ca.pem"
    path.write_text(CA_CERT, encoding="utf-8")
    return path


@pytest.fixture
def clean_env(monkeypatch):
    monkeypatch.delenv("PIPELINE_FORGE_CA_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)


def _env(ca: Path, ssl_cert_file: str | None = None) -> dict[str, str]:
    env = {"PIPELINE_FORGE_CA_FILE": str(ca)}
    if ssl_cert_file is not None:
        env["SSL_CERT_FILE"] = ssl_cert_file
    return env


# --- the bundle's contents ----------------------------------------------------


def test_bundle_holds_roots_then_prior_ssl_cert_file_then_ca(
    tmp_bundle_root, system_roots, tmp_path, ca_path
):
    prior = tmp_path / "egress-proxy-ca.pem"
    prior.write_text(PRIOR_CERT, encoding="utf-8")

    bundle = forge_ca.glab_cert_bundle(_env(ca_path, str(prior)))

    text = bundle.read_text(encoding="utf-8")
    roots_at = text.index(ROOT_CERT)
    prior_at = text.index(PRIOR_CERT)
    ca_at = text.index(CA_CERT)
    assert roots_at < prior_at < ca_at


def test_bundle_omits_an_ssl_cert_file_already_named_as_the_roots(
    tmp_bundle_root, system_roots, ca_path
):
    bundle = forge_ca.glab_cert_bundle(_env(ca_path, str(system_roots)))

    assert bundle.read_text(encoding="utf-8").count(ROOT_CERT) == 1


def test_bundle_skips_an_unreadable_ssl_cert_file(
    tmp_bundle_root, system_roots, tmp_path, ca_path
):
    absent = tmp_path / "absent.pem"

    bundle = forge_ca.glab_cert_bundle(_env(ca_path, str(absent)))

    text = bundle.read_text(encoding="utf-8")
    assert ROOT_CERT in text and CA_CERT in text


def test_bundle_falls_back_to_the_debian_roots_when_python_has_none(
    monkeypatch, tmp_bundle_root, tmp_path, ca_path
):
    debian = tmp_path / "ca-certificates.crt"
    debian.write_text(ROOT_CERT, encoding="utf-8")
    monkeypatch.setattr(
        ssl, "get_default_verify_paths", lambda: SimpleNamespace(cafile=None)
    )
    monkeypatch.setattr(forge_ca, "_DEBIAN_ROOTS", str(debian))

    bundle = forge_ca.glab_cert_bundle(_env(ca_path))

    assert ROOT_CERT in bundle.read_text(encoding="utf-8")


def test_glab_cert_bundle_is_none_when_the_ca_is_unset(
    tmp_bundle_root, system_roots, clean_env
):
    assert forge_ca.glab_cert_bundle({}) is None
    assert not any(tmp_bundle_root.iterdir())


def test_glab_cert_bundle_refuses_a_ca_file_without_a_certificate(
    tmp_bundle_root, system_roots, tmp_path
):
    # A file that is not a PEM bundle is refused before anything is written.
    not_pem = tmp_path / "not-a-cert.pem"
    not_pem.write_text("no certificate here\n", encoding="utf-8")

    with pytest.raises(ValueError, match="readable PEM certificate bundle"):
        forge_ca.glab_cert_bundle(_env(not_pem))
    assert not any(tmp_bundle_root.iterdir())


# --- naming, reuse and atomic write -------------------------------------------


def test_second_call_returns_the_same_path_without_rewriting(
    tmp_bundle_root, system_roots, ca_path
):
    first = forge_ca.glab_cert_bundle(_env(ca_path))
    first.write_text("sentinel", encoding="utf-8")

    second = forge_ca.glab_cert_bundle(_env(ca_path))

    assert second == first
    assert second.read_text(encoding="utf-8") == "sentinel"


def test_bundle_name_is_keyed_by_the_ca_content(
    tmp_bundle_root, system_roots, ca_path
):
    bundle = forge_ca.glab_cert_bundle(_env(ca_path))

    assert bundle.parent == tmp_bundle_root / f"pipeline-forge-ca-{os.getuid()}"
    assert bundle.name.startswith("bundle-") and bundle.name.endswith(".pem")
    assert len(bundle.name) == len("bundle-") + 16 + len(".pem")


def test_a_changed_ca_file_gives_a_new_bundle_path(
    tmp_bundle_root, system_roots, ca_path
):
    before = forge_ca.glab_cert_bundle(_env(ca_path))

    ca_path.write_text(CA_CERT.replace("T1BF", "Q0hB"), encoding="utf-8")
    after = forge_ca.glab_cert_bundle(_env(ca_path))

    assert after != before
    assert CA_CERT.replace("T1BF", "Q0hB") in after.read_text(encoding="utf-8")


def test_directory_is_0700_and_bundle_is_0644(
    tmp_bundle_root, system_roots, ca_path
):
    bundle = forge_ca.glab_cert_bundle(_env(ca_path))

    assert stat.S_IMODE(bundle.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(bundle.stat().st_mode) == 0o644


def test_no_temporary_file_is_left_beside_the_bundle(
    tmp_bundle_root, system_roots, ca_path
):
    bundle = forge_ca.glab_cert_bundle(_env(ca_path))

    assert [p.name for p in bundle.parent.iterdir()] == [bundle.name]


# --- refusing a directory another user or a wider mode controls ---------------


def test_preexisting_directory_owned_by_another_uid_is_refused(
    monkeypatch, tmp_bundle_root, system_roots, ca_path
):
    directory = tmp_bundle_root / f"pipeline-forge-ca-{os.getuid()}"
    directory.mkdir(mode=0o700)
    real_lstat = os.lstat
    foreign = os.getuid() + 1

    def lstat_foreign_owner(path, *args, **kwargs):
        result = real_lstat(path, *args, **kwargs)
        if Path(path) != directory:
            return result
        return SimpleNamespace(st_mode=result.st_mode, st_uid=foreign)

    monkeypatch.setattr(os, "lstat", lstat_foreign_owner)

    with pytest.raises(OSError):
        forge_ca.glab_cert_bundle(_env(ca_path))


def test_preexisting_directory_with_mode_0777_is_refused(
    tmp_bundle_root, system_roots, ca_path
):
    directory = tmp_bundle_root / f"pipeline-forge-ca-{os.getuid()}"
    directory.mkdir()
    directory.chmod(0o777)

    with pytest.raises(OSError):
        forge_ca.glab_cert_bundle(_env(ca_path))
    assert not any(directory.iterdir())


def test_preexisting_directory_that_is_a_symlink_is_refused(
    tmp_bundle_root, system_roots, ca_path, tmp_path
):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    (tmp_bundle_root / f"pipeline-forge-ca-{os.getuid()}").symlink_to(elsewhere)

    with pytest.raises(OSError):
        forge_ca.glab_cert_bundle(_env(ca_path))
    assert not any(elsewhere.iterdir())


# --- GitLabForge: only glab carries the bundle --------------------------------


class FakeProcess:
    """Records every ``subprocess.run`` call; answers ``glab mr list`` with one MR."""

    def __init__(self):
        self.calls: list[tuple[list[str], dict]] = []

    def __call__(self, argv, **kwargs):
        self.calls.append((list(argv), kwargs))
        stdout = json.dumps([{"web_url": URL}]) if argv[:3] == ["glab", "mr", "list"] else ""
        return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr="")

    def glab_envs(self) -> list[dict]:
        return [kw["env"] for argv, kw in self.calls if argv[0] == "glab"]


@pytest.fixture
def fake_run(monkeypatch) -> FakeProcess:
    fake = FakeProcess()
    monkeypatch.setattr("pipeline.forge_gitlab.subprocess.run", fake)
    return fake


def test_glab_calls_carry_the_bundle_in_ssl_cert_file(
    monkeypatch, tmp_bundle_root, system_roots, ca_path, clean_env, fake_run
):
    monkeypatch.setenv("PIPELINE_FORGE_CA_FILE", str(ca_path))

    GitLabForge().open_pr("/wt", "agent/gfc-11", "title", "body")

    envs = fake_run.glab_envs()
    assert envs, "expected glab calls"
    bundle = Path(envs[0]["SSL_CERT_FILE"])
    assert bundle.parent == tmp_bundle_root / f"pipeline-forge-ca-{os.getuid()}"
    assert all(env["SSL_CERT_FILE"] == str(bundle) for env in envs)


def test_git_push_from_open_pr_does_not_carry_the_bundle(
    monkeypatch, tmp_bundle_root, system_roots, ca_path, clean_env, fake_run
):
    monkeypatch.setenv("PIPELINE_FORGE_CA_FILE", str(ca_path))

    GitLabForge().open_pr("/wt", "agent/gfc-11", "title", "body")

    pushes = [kw for argv, kw in fake_run.calls if argv[:2] == ["git", "push"]]
    assert pushes, "expected a git push"
    for kwargs in pushes:
        assert "env" not in kwargs


def test_unset_ca_passes_no_env_kwarg_to_glab(
    tmp_bundle_root, system_roots, clean_env, fake_run
):
    GitLabForge().open_pr("/wt", "agent/gfc-11", "title", "body")

    assert fake_run.calls
    for _argv, kwargs in fake_run.calls:
        assert "env" not in kwargs


def test_glab_bundle_keeps_the_prior_ssl_cert_file_for_glab(
    monkeypatch, tmp_path, tmp_bundle_root, system_roots, ca_path, fake_run
):
    prior = tmp_path / "egress-proxy-ca.pem"
    prior.write_text(PRIOR_CERT, encoding="utf-8")
    monkeypatch.setenv("PIPELINE_FORGE_CA_FILE", str(ca_path))
    monkeypatch.setenv("SSL_CERT_FILE", str(prior))

    GitLabForge().open_pr("/wt", "agent/gfc-11", "title", "body")

    bundle = Path(fake_run.glab_envs()[0]["SSL_CERT_FILE"])
    assert PRIOR_CERT in bundle.read_text(encoding="utf-8")


# --- negative: an unreadable CA stops glab and logs no secret -----------------


def test_unreadable_ca_stops_glab_and_propagates_the_error(
    monkeypatch, tmp_bundle_root, system_roots, ca_path, clean_env, fake_run
):
    monkeypatch.setenv("PIPELINE_FORGE_CA_FILE", str(ca_path))
    real_open = Path.open

    def refuse_the_ca(self, *args, **kwargs):
        if self == ca_path:
            raise PermissionError(13, "Permission denied")
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", refuse_the_ca)

    with pytest.raises(ValueError, match="readable PEM certificate bundle"):
        GitLabForge().open_pr("/wt", "agent/gfc-11", "title", "body")
    assert not any(argv[0] == "glab" for argv, _kw in fake_run.calls)


def test_bundle_failure_logs_one_warning_by_exception_type_only(
    monkeypatch, tmp_bundle_root, system_roots, ca_path, clean_env, fake_run, caplog
):
    monkeypatch.setenv("PIPELINE_FORGE_CA_FILE", str(ca_path))
    real_open = Path.open

    def refuse_the_ca(self, *args, **kwargs):
        if self == ca_path:
            raise PermissionError(13, "Permission denied")
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", refuse_the_ca)
    caplog.set_level(logging.DEBUG, logger="pipeline")

    with pytest.raises(ValueError):
        GitLabForge().open_pr("/wt", "agent/gfc-11", "title", "body")

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "ValueError" in warnings[0].getMessage()
    for record in caplog.records:
        assert CA_SECRET_MARKER not in record.getMessage()
        assert CA_SECRET_MARKER not in str(record.args)
        assert str(ca_path) not in record.getMessage()


def test_ca_content_never_appears_in_a_log_record_on_success(
    monkeypatch, tmp_bundle_root, system_roots, ca_path, clean_env, fake_run, caplog
):
    monkeypatch.setenv("PIPELINE_FORGE_CA_FILE", str(ca_path))
    caplog.set_level(logging.DEBUG)

    GitLabForge().open_pr("/wt", "agent/gfc-11", "title", "body")

    for record in caplog.records:
        assert CA_SECRET_MARKER not in record.getMessage()
        assert CA_SECRET_MARKER not in str(record.args)
