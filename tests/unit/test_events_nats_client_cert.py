"""Client-certificate (mutual TLS) tests for :mod:`pipeline.events_nats`.

The bus presents ``PIPELINE_NATS_TLS_CERT_FILE`` and
``PIPELINE_NATS_TLS_KEY_FILE`` to a broker that verifies its clients. These
tests run without a ``nats-server``: ``nats.connect`` is replaced by a recording
stand-in (the external boundary), and the certificates are generated with the
``openssl`` command because core does not depend on ``cryptography``.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import ssl
import sys
import types

import pytest

# pipeline.server is imported here, before the pipeline submodules this file
# uses, to defuse a pre-existing import cycle; see the same idiom in
# tests/unit/test_triage_cap_silent_skip.py.
import pipeline.server  # noqa: F401  # isort: skip
from pipeline.events_nats import (
    EventPublishError,
    NatsEventBus,
    nats_settings_from_env,
)
from pipeline.events_nats_consumer import _collect_consumer_status_async
from tests.unit._nats_pki_helpers import issue_authority, issue_leaf, write_key

LOCAL_URL = "nats://127.0.0.1:4222"
REMOTE_URL = "nats://nats.example.com:4222"
TLS_URL = "tls://nats.example.com:4222"

_NATS_ENV_VARS = (
    "PIPELINE_NATS_URL",
    "PIPELINE_NATS_CREDS_FILE",
    "PIPELINE_NATS_TLS_CA_FILE",
    "PIPELINE_NATS_TLS_CERT_FILE",
    "PIPELINE_NATS_TLS_KEY_FILE",
    "PIPELINE_NATS_STREAM",
    "PIPELINE_EVENT_PUBLISH_TIMEOUT_S",
    "PIPELINE_NATS_MANAGE_STREAM",
    "PIPELINE_NATS_DURABLE_TYPES",
)

EVENT_TYPE = "agent_dispatched"
PLAN = "client-cert-plan"

requires_openssl = pytest.mark.skipif(
    shutil.which("openssl") is None, reason="the openssl command is not installed"
)


@pytest.fixture(scope="module")
def pki(tmp_path_factory):
    """A throwaway CA, a client certificate it issued, and an unrelated key.

    ``other-ca`` is a second, unrelated CA; ``other-client`` is issued by it.
    Every certificate carries the extensions a strict chain check needs.
    """
    root = tmp_path_factory.mktemp("client-cert-pki")
    issue_authority(root, "ca", "pipeline-test-ca")
    issue_leaf(root, "client", "pipeline-client", "ca", "clientAuth", 2)
    write_key(root, "other", "unrelated")
    issue_authority(root, "other-ca", "other-test-ca")
    issue_leaf(root, "other-client", "pipeline-client", "other-ca", "clientAuth", 3)
    return {
        "ca.pem": root / "ca.pem",
        "ca.key": root / "ca.key",
        "client.pem": root / "client.pem",
        "client.key": root / "client.key",
        "other.key": root / "other.key",
        "other-ca.pem": root / "other-ca.pem",
        "other-ca.key": root / "other-ca.key",
        "other-client.pem": root / "other-client.pem",
    }


@pytest.fixture
def client_files(pki, tmp_path):
    """Copies of the client certificate and key, the key owner-only (mode 600)."""
    cert = tmp_path / "client.pem"
    key = tmp_path / "client.key"
    cert.write_bytes(pki["client.pem"].read_bytes())
    key.write_bytes(pki["client.key"].read_bytes())
    key.chmod(0o600)
    return {"cert": cert, "key": key}


class _FakeJetStream:
    async def stream_info(self, name):
        return {"config": {"name": name}}

    async def publish(self, subject, payload=b"", headers=None, **kwargs):
        return types.SimpleNamespace(duplicate=False)


class _FakeNatsConnection:
    def jetstream(self, **kwargs):
        return _FakeJetStream()

    async def close(self):
        return None


@pytest.fixture
def fake_nats(monkeypatch):
    """A ``nats`` module whose ``connect`` records its options and never dials."""
    connect_kwargs: list[dict] = []

    async def connect(**kwargs):
        connect_kwargs.append(kwargs)
        return _FakeNatsConnection()

    module = types.ModuleType("nats")
    module.connect = connect
    js_module = types.ModuleType("nats.js")
    errors_module = types.ModuleType("nats.js.errors")
    errors_module.NotFoundError = type("NotFoundError", (Exception,), {})
    js_module.errors = errors_module
    module.js = js_module

    monkeypatch.setitem(sys.modules, "nats", module)
    monkeypatch.setitem(sys.modules, "nats.js", js_module)
    monkeypatch.setitem(sys.modules, "nats.js.errors", errors_module)
    return connect_kwargs


@pytest.fixture
def clean_env(monkeypatch):
    """Start every case from "nothing NATS-related is set"."""
    for name in _NATS_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def _event():
    return {"type": EVENT_TYPE, "plan": PLAN, "story_key": "ncc-01", "payload": {}}


def _publish_once(clean_env, url, files, ca=None, key_override=None):
    """Publish one event through a fresh bus configured for *files*."""
    clean_env.setenv("PIPELINE_NATS_URL", url)
    if ca is not None:
        clean_env.setenv("PIPELINE_NATS_TLS_CA_FILE", str(ca))
    clean_env.setenv("PIPELINE_NATS_TLS_CERT_FILE", str(files["cert"]))
    clean_env.setenv(
        "PIPELINE_NATS_TLS_KEY_FILE", str(key_override or files["key"])
    )
    bus = NatsEventBus()
    try:
        bus.publish(_event())
    finally:
        bus.close()


# ---------------------------------------------------------------------------
# Unset: nothing is presented and the connect options are as before
# ---------------------------------------------------------------------------
def test_client_certificate_settings_are_unset_by_default(clean_env):
    clean_env.setenv("PIPELINE_NATS_URL", LOCAL_URL)

    settings = nats_settings_from_env()

    assert settings.tls_cert_file is None
    assert settings.tls_key_file is None


def test_connect_options_carry_no_tls_option_when_no_client_certificate_is_set(
    clean_env, fake_nats
):
    clean_env.setenv("PIPELINE_NATS_URL", LOCAL_URL)
    bus = NatsEventBus()
    try:
        bus.publish(_event())
    finally:
        bus.close()

    assert len(fake_nats) == 1
    assert "tls" not in fake_nats[0]


# ---------------------------------------------------------------------------
# The two variables are set together
# ---------------------------------------------------------------------------
def test_certificate_without_key_is_refused_naming_the_key_variable(
    clean_env, client_files
):
    clean_env.setenv("PIPELINE_NATS_URL", TLS_URL)
    clean_env.setenv("PIPELINE_NATS_TLS_CERT_FILE", str(client_files["cert"]))

    with pytest.raises(ValueError) as excinfo:
        nats_settings_from_env()

    assert str(excinfo.value) == (
        "PIPELINE_NATS_TLS_KEY_FILE must be set together with "
        "PIPELINE_NATS_TLS_CERT_FILE"
    )


def test_key_without_certificate_is_refused_naming_the_certificate_variable(
    clean_env, client_files
):
    clean_env.setenv("PIPELINE_NATS_URL", TLS_URL)
    clean_env.setenv("PIPELINE_NATS_TLS_KEY_FILE", str(client_files["key"]))

    with pytest.raises(ValueError) as excinfo:
        nats_settings_from_env()

    assert str(excinfo.value) == (
        "PIPELINE_NATS_TLS_CERT_FILE must be set together with "
        "PIPELINE_NATS_TLS_KEY_FILE"
    )


# ---------------------------------------------------------------------------
# Each file must exist; the key must be owner-only
# ---------------------------------------------------------------------------
def test_missing_certificate_file_is_refused_without_its_path(
    clean_env, client_files, tmp_path
):
    missing = tmp_path / "no-such-cert.pem"
    clean_env.setenv("PIPELINE_NATS_URL", TLS_URL)
    clean_env.setenv("PIPELINE_NATS_TLS_CERT_FILE", str(missing))
    clean_env.setenv("PIPELINE_NATS_TLS_KEY_FILE", str(client_files["key"]))

    with pytest.raises(ValueError) as excinfo:
        nats_settings_from_env()

    assert str(excinfo.value) == (
        "PIPELINE_NATS_TLS_CERT_FILE must name an existing file"
    )
    assert str(missing) not in str(excinfo.value)


def test_missing_key_file_is_refused_without_its_path(
    clean_env, client_files, tmp_path
):
    missing = tmp_path / "no-such-key.pem"
    clean_env.setenv("PIPELINE_NATS_URL", TLS_URL)
    clean_env.setenv("PIPELINE_NATS_TLS_CERT_FILE", str(client_files["cert"]))
    clean_env.setenv("PIPELINE_NATS_TLS_KEY_FILE", str(missing))

    with pytest.raises(ValueError) as excinfo:
        nats_settings_from_env()

    assert str(excinfo.value) == (
        "PIPELINE_NATS_TLS_KEY_FILE must name an existing file"
    )
    assert str(missing) not in str(excinfo.value)


def test_key_file_readable_by_others_is_refused_without_its_path(
    clean_env, client_files
):
    client_files["key"].chmod(0o644)
    clean_env.setenv("PIPELINE_NATS_URL", TLS_URL)
    clean_env.setenv("PIPELINE_NATS_TLS_CERT_FILE", str(client_files["cert"]))
    clean_env.setenv("PIPELINE_NATS_TLS_KEY_FILE", str(client_files["key"]))

    with pytest.raises(ValueError) as excinfo:
        nats_settings_from_env()

    assert str(excinfo.value) == (
        "PIPELINE_NATS_TLS_KEY_FILE must be readable by its owner only (mode 600)"
    )
    assert str(client_files["key"]) not in str(excinfo.value)


def test_owner_only_key_file_is_accepted(clean_env, client_files):
    clean_env.setenv("PIPELINE_NATS_URL", TLS_URL)
    clean_env.setenv("PIPELINE_NATS_TLS_CERT_FILE", str(client_files["cert"]))
    clean_env.setenv("PIPELINE_NATS_TLS_KEY_FILE", str(client_files["key"]))

    settings = nats_settings_from_env()

    assert settings.tls_cert_file == str(client_files["cert"])
    assert settings.tls_key_file == str(client_files["key"])


# ---------------------------------------------------------------------------
# A certificate must not ride on a connection that is not encrypted
# ---------------------------------------------------------------------------
def test_certificate_over_plain_loopback_without_a_ca_file_is_refused(
    clean_env, client_files
):
    clean_env.setenv("PIPELINE_NATS_URL", LOCAL_URL)
    clean_env.setenv("PIPELINE_NATS_TLS_CERT_FILE", str(client_files["cert"]))
    clean_env.setenv("PIPELINE_NATS_TLS_KEY_FILE", str(client_files["key"]))

    with pytest.raises(ValueError) as excinfo:
        nats_settings_from_env()

    assert str(excinfo.value) == (
        "PIPELINE_NATS_TLS_CERT_FILE needs a tls:// URL or PIPELINE_NATS_TLS_CA_FILE"
    )


def test_certificate_with_a_tls_url_is_accepted(clean_env, client_files):
    clean_env.setenv("PIPELINE_NATS_URL", TLS_URL)
    clean_env.setenv("PIPELINE_NATS_TLS_CERT_FILE", str(client_files["cert"]))
    clean_env.setenv("PIPELINE_NATS_TLS_KEY_FILE", str(client_files["key"]))

    settings = nats_settings_from_env()

    assert settings.tls_cert_file == str(client_files["cert"])


def test_certificate_with_a_remote_nats_url_and_a_ca_file_is_accepted(
    clean_env, client_files, pki
):
    clean_env.setenv("PIPELINE_NATS_URL", REMOTE_URL)
    clean_env.setenv("PIPELINE_NATS_TLS_CA_FILE", str(pki["ca.pem"]))
    clean_env.setenv("PIPELINE_NATS_TLS_CERT_FILE", str(client_files["cert"]))
    clean_env.setenv("PIPELINE_NATS_TLS_KEY_FILE", str(client_files["key"]))

    settings = nats_settings_from_env()

    assert settings.tls_cert_file == str(client_files["cert"])


# ---------------------------------------------------------------------------
# The connection presents the certificate and keeps verification on
# ---------------------------------------------------------------------------
def test_client_certificate_context_requires_the_broker_certificate(
    clean_env, fake_nats, client_files, pki
):
    _publish_once(clean_env, TLS_URL, client_files, ca=pki["ca.pem"])

    context = fake_nats[0]["tls"]
    assert isinstance(context, ssl.SSLContext)
    assert context.verify_mode == ssl.CERT_REQUIRED


def test_client_certificate_context_checks_the_broker_hostname(
    clean_env, fake_nats, client_files, pki
):
    _publish_once(clean_env, TLS_URL, client_files, ca=pki["ca.pem"])

    assert fake_nats[0]["tls"].check_hostname is True


def test_client_certificate_context_keeps_the_strict_chain_check(
    clean_env, fake_nats, client_files, pki
):
    _publish_once(clean_env, TLS_URL, client_files, ca=pki["ca.pem"])

    default_flags = ssl.create_default_context().verify_flags
    assert (fake_nats[0]["tls"].verify_flags & ssl.VERIFY_X509_STRICT) == (
        default_flags & ssl.VERIFY_X509_STRICT
    )


# ---------------------------------------------------------------------------
# A key that does not belong to the certificate fails the connect, quietly
# ---------------------------------------------------------------------------
@requires_openssl
def test_a_key_that_does_not_match_the_certificate_fails_the_publish(
    clean_env, fake_nats, client_files, pki
):
    with pytest.raises(EventPublishError):
        _publish_once(
            clean_env,
            TLS_URL,
            client_files,
            ca=pki["ca.pem"],
            key_override=pki["other.key"],
        )


@requires_openssl
def test_a_key_mismatch_error_names_neither_file_path(
    clean_env, fake_nats, client_files, pki
):
    with pytest.raises(EventPublishError) as excinfo:
        _publish_once(
            clean_env,
            TLS_URL,
            client_files,
            ca=pki["ca.pem"],
            key_override=pki["other.key"],
        )

    assert str(client_files["cert"]) not in str(excinfo.value)
    assert str(pki["other.key"]) not in str(excinfo.value)


@requires_openssl
def test_a_key_mismatch_log_records_name_neither_file_path(
    clean_env, fake_nats, client_files, pki, caplog
):
    caplog.set_level(logging.DEBUG)

    with pytest.raises(EventPublishError):
        _publish_once(
            clean_env,
            TLS_URL,
            client_files,
            ca=pki["ca.pem"],
            key_override=pki["other.key"],
        )

    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert str(client_files["cert"]) not in logged
    assert str(pki["other.key"]) not in logged


@requires_openssl
def test_a_malformed_certificate_fails_the_publish(
    clean_env, fake_nats, client_files, pki, tmp_path
):
    garbage = tmp_path / "garbage.pem"
    garbage.write_text("this is not a certificate\n")
    client_files["cert"] = garbage

    with pytest.raises(EventPublishError):
        _publish_once(clean_env, TLS_URL, client_files, ca=pki["ca.pem"])


# ---------------------------------------------------------------------------
# The health probe opens its own connection and presents the same identity
# ---------------------------------------------------------------------------
@pytest.fixture
def refusing_nats(monkeypatch):
    """A ``nats`` module whose ``connect`` records its options and then refuses.

    The health probe needs nothing past the connect, so a refusal stops it there
    and the recorded options are all these tests read.
    """
    connect_kwargs: list[dict] = []

    async def connect(**kwargs):
        connect_kwargs.append(kwargs)
        raise ConnectionRefusedError("recording stand-in: no broker")

    module = types.ModuleType("nats")
    module.connect = connect
    monkeypatch.setitem(sys.modules, "nats", module)
    return connect_kwargs


async def _probe_once():
    """Run the health probe's broker read; the recording stand-in refuses it."""
    with pytest.raises(ConnectionRefusedError):
        await _collect_consumer_status_async()


def test_health_probe_connect_options_carry_the_client_certificate_context(
    clean_env, refusing_nats, client_files, pki
):
    clean_env.setenv("PIPELINE_NATS_URL", TLS_URL)
    clean_env.setenv("PIPELINE_NATS_TLS_CA_FILE", str(pki["ca.pem"]))
    clean_env.setenv("PIPELINE_NATS_TLS_CERT_FILE", str(client_files["cert"]))
    clean_env.setenv("PIPELINE_NATS_TLS_KEY_FILE", str(client_files["key"]))

    asyncio.run(_probe_once())

    context = refusing_nats[0]["tls"]
    assert isinstance(context, ssl.SSLContext)
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True


@requires_openssl
def test_health_probe_refuses_to_dial_with_a_key_that_does_not_match(
    clean_env, refusing_nats, client_files, pki
):
    clean_env.setenv("PIPELINE_NATS_URL", TLS_URL)
    clean_env.setenv("PIPELINE_NATS_TLS_CA_FILE", str(pki["ca.pem"]))
    clean_env.setenv("PIPELINE_NATS_TLS_CERT_FILE", str(client_files["cert"]))
    clean_env.setenv("PIPELINE_NATS_TLS_KEY_FILE", str(pki["other.key"]))

    with pytest.raises(ssl.SSLError):
        asyncio.run(_collect_consumer_status_async())

    assert refusing_nats == []
