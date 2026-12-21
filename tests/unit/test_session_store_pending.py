"""In-flight sign-ins held behind the session-store seam.

``/auth/login`` saves its pending attempt through ``session_store().save_pending``
and ``/auth/callback`` consumes it with ``take_pending``. With no plugin the store
is the in-memory default over ``oidc_login._PENDING``. A recording store selected
through ``PIPELINE_SESSION_STORE_PLUGIN`` replaces it in the plugin tests. The
identity provider is mocked at the discovery, token and JWKS seams, and time is
read through ``oidc_login._now`` only.
"""

import json
import logging
import threading
import time
from dataclasses import replace
from urllib.parse import parse_qs, urlsplit

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import oidc, oidc_login
from app.session_store import InMemorySessionStore, Session

PLUGIN_ENV = "PIPELINE_SESSION_STORE_PLUGIN"
ALLOWLIST_ENV = "PIPELINE_PLUGIN_MODULES"

#: Derived from ``__name__`` so the spec names this module however pytest
#: imported it; the plugin loader checks that the factory belongs to it.
RECORDING_SPEC = f"{__name__}:make_pending_store"
INCOMPLETE_SPEC = f"{__name__}:make_store_without_take_pending"

ISSUER = "https://issuer.example"
DISCOVERY_URL = f"{ISSUER}/.well-known/openid-configuration"
AUTHORIZATION_ENDPOINT = f"{ISSUER}/authorize"
TOKEN_ENDPOINT = f"{ISSUER}/token"
JWKS_URI = f"{ISSUER}/jwks"
CLIENT_ID = "pipeline-dashboard"
REDIRECT_URI = "https://dashboard.example/auth/callback"
CLIENT_SECRET = "s3cr3t-client-secret-value"
KID = "k1"
START = 1000.0


class PendingStore:
    """Records the pending-login calls; names in ``failing`` raise instead."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.saves: list[tuple[str, int]] = []
        self.takes: list[str] = []
        self.pending: dict[str, oidc_login._PendingLogin] = {}
        self.sessions: dict[str, Session] = {}
        self.accept = True
        self.failing: set[str] = set()

    def _enter(self, method: str) -> None:
        if method in self.failing:
            raise RuntimeError("store is down")

    def save(self, session: Session, *, now: float) -> None:
        self.sessions[session.session_id] = session

    def load(self, session_id: str) -> Session | None:
        return self.sessions.get(session_id)

    def touch(self, session_id: str, last_seen: float) -> None:
        return None

    def delete(self, session_id: str) -> Session | None:
        return self.sessions.pop(session_id, None)

    def save_pending(self, state, pending, *, now, limit) -> bool:
        self._enter("save_pending")
        self.saves.append((state, limit))
        if not self.accept:
            return False
        self.pending[state] = pending
        return True

    def take_pending(self, state):
        self._enter("take_pending")
        self.takes.append(state)
        return self.pending.pop(state, None)


STORE = PendingStore()


def make_pending_store() -> PendingStore:
    return STORE


def make_store_without_take_pending():
    """A store that can save a pending login but not take one: start-up refuses it."""

    class WithoutTake:
        def save(self, session, *, now):
            return None

        def load(self, session_id):
            return None

        def touch(self, session_id, last_seen):
            return None

        def delete(self, session_id):
            return None

        def save_pending(self, state, pending, *, now, limit):
            return True

    return WithoutTake()


class _Clock:
    """The single time seam the module exposes (``oidc_login._now``)."""

    def __init__(self, now: float = START) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class _FakeIdP:
    """The identity provider, mocked at the discovery, token and JWKS seams."""

    def __init__(self, pem: bytes) -> None:
        self._pem = pem
        self.token = ""
        self.exchanges = 0

    def fetch_json(self, url: str, *, allow_private: bool = False) -> dict:
        assert url == DISCOVERY_URL
        return {
            "issuer": ISSUER,
            "authorization_endpoint": AUTHORIZATION_ENDPOINT,
            "token_endpoint": TOKEN_ENDPOINT,
            "jwks_uri": JWKS_URI,
        }

    def post_form(self, url: str, form: dict, *, allow_private: bool = False) -> dict:
        assert url == TOKEN_ENDPOINT
        self.exchanges += 1
        return {"id_token": self.token, "token_type": "Bearer"}

    def mint(self, nonce: str) -> str:
        issued = int(time.time())
        claims = {
            "iss": ISSUER,
            "aud": CLIENT_ID,
            "sub": "user-1",
            "iat": issued,
            "exp": issued + 600,
            "nonce": nonce,
        }
        return jwt.encode(claims, self._pem, algorithm="RS256", headers={"kid": KID})


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    monkeypatch.delenv(PLUGIN_ENV, raising=False)
    monkeypatch.delenv(ALLOWLIST_ENV, raising=False)
    oidc_login.reset_state()
    oidc._JWKS_CACHE.clear()
    STORE.reset()
    yield
    oidc_login.reset_state()
    oidc._JWKS_CACHE.clear()


@pytest.fixture
def clock(monkeypatch) -> _Clock:
    fake = _Clock()
    monkeypatch.setattr(oidc_login, "_now", fake)
    return fake


@pytest.fixture
def idp(monkeypatch) -> _FakeIdP:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwk.update({"kid": KID, "alg": "RS256", "use": "sig"})
    document = {"keys": [jwk]}
    monkeypatch.setattr(oidc, "_fetch_jwks", lambda settings: document)
    fake = _FakeIdP(pem)
    monkeypatch.setattr(oidc_login, "_fetch_json", fake.fetch_json)
    monkeypatch.setattr(oidc_login, "_post_form", fake.post_form)
    return fake


@pytest.fixture
def config(tmp_path):
    secret_file = tmp_path / "oidc_client_secret"
    secret_file.write_text(CLIENT_SECRET + "\n", encoding="utf-8")
    secret_file.chmod(0o600)
    return oidc_login.load_config(
        {
            oidc_login.ENV_CLIENT_ID: CLIENT_ID,
            oidc_login.ENV_CLIENT_SECRET_FILE: str(secret_file),
            oidc_login.ENV_REDIRECT_URI: REDIRECT_URI,
            oidc_login.ENV_ISSUER: ISSUER,
        }
    )


@pytest.fixture
def recording(monkeypatch) -> PendingStore:
    """Select the recording store and drop any store resolved earlier."""
    monkeypatch.setenv(PLUGIN_ENV, RECORDING_SPEC)
    monkeypatch.setenv(ALLOWLIST_ENV, __name__)
    oidc_login.reset_state()
    return STORE


def _client(config) -> TestClient:
    """A browser-like client on https, so the ``Secure`` cookies round-trip."""
    app = FastAPI()
    oidc_login.mount_auth_routes(app, config)
    return TestClient(app, base_url="https://testserver")


def _start(client: TestClient) -> str:
    """Begin a sign-in and return the ``state`` the provider was sent."""
    response = client.get("/auth/login", follow_redirects=False)
    assert response.status_code == 302
    return parse_qs(urlsplit(response.headers["location"]).query)["state"][0]


def _refusal_reasons(caplog) -> list[str]:
    return [
        record.reason
        for record in caplog.records
        if record.getMessage() == "OIDC login refused"
    ]


def _store_failure_warnings(caplog) -> list[logging.LogRecord]:
    return [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING
        and getattr(record, "reason", None) == "session_store_failed"
    ]


def _memory_store(pending: dict) -> InMemorySessionStore:
    return InMemorySessionStore(
        {},
        threading.Lock(),
        idle_timeout_s=10,
        absolute_timeout_s=100,
        pending=pending,
    )


def _entry(expires_at: float) -> oidc_login._PendingLogin:
    return oidc_login._PendingLogin(nonce="n", code_verifier="v", expires_at=expires_at)


# ---------------------------------------------------------------------------
# The default store holds in-flight sign-ins in the module dict
# ---------------------------------------------------------------------------


def test_default_store_holds_a_started_sign_in_in_the_pending_dict(config, idp):
    state = _start(_client(config))

    assert state in oidc_login._PENDING


def test_default_store_callback_removes_the_pending_sign_in(config, idp):
    client = _client(config)
    state = _start(client)
    idp.token = idp.mint(oidc_login._PENDING[state].nonce)

    client.get(
        "/auth/callback",
        params={"state": state, "code": "auth-code-123"},
        follow_redirects=False,
    )

    assert state not in oidc_login._PENDING


# ---------------------------------------------------------------------------
# A plugin store receives the pending-login calls
# ---------------------------------------------------------------------------


def test_sign_in_start_saves_the_pending_login_with_the_capacity_limit(
    recording, config, idp
):
    state = _start(_client(config))

    assert recording.saves == [(state, oidc_login.MAX_PENDING_LOGINS)]


def test_callback_takes_the_pending_login_once_by_state(recording, config, idp):
    client = _client(config)
    state = _start(client)
    idp.token = idp.mint(recording.pending[state].nonce)

    client.get(
        "/auth/callback",
        params={"state": state, "code": "auth-code-123"},
        follow_redirects=False,
    )

    assert recording.takes == [state]


# ---------------------------------------------------------------------------
# A refused save answers as the capacity answer does today
# ---------------------------------------------------------------------------


def test_sign_in_start_answers_429_when_the_store_refuses_the_save(
    recording, config, idp
):
    recording.accept = False

    response = _client(config).get("/auth/login", follow_redirects=False)

    assert response.status_code == 429
    assert response.json() == oidc_login.TOO_MANY_REQUESTS
    assert "location" not in response.headers


# ---------------------------------------------------------------------------
# A failing store fails closed
# ---------------------------------------------------------------------------


def test_sign_in_start_answers_503_when_the_save_raises(recording, config, idp):
    recording.failing.add("save_pending")

    response = _client(config).get("/auth/login", follow_redirects=False)

    assert response.status_code == 503
    assert response.json() == oidc_login.AUTHENTICATION_UNAVAILABLE
    assert "location" not in response.headers


def test_sign_in_start_logs_a_warning_naming_only_the_store_failure(
    recording, config, idp, caplog
):
    recording.failing.add("save_pending")

    _client(config).get("/auth/login", follow_redirects=False)

    [warning] = _store_failure_warnings(caplog)
    assert warning.error_type == "RuntimeError"


def test_callback_with_a_raising_take_answers_400_unknown_state(
    recording, config, idp, caplog
):
    client = _client(config)
    state = _start(client)
    recording.failing.add("take_pending")

    response = client.get(
        "/auth/callback",
        params={"state": state, "code": "auth-code-123"},
        follow_redirects=False,
    )

    assert response.status_code == 400
    assert response.json() == oidc_login.INVALID_REQUEST
    assert _refusal_reasons(caplog) == ["unknown_state"]


def test_callback_with_a_raising_take_never_attempts_the_code_exchange(
    recording, config, idp
):
    client = _client(config)
    state = _start(client)
    recording.failing.add("take_pending")

    client.get(
        "/auth/callback",
        params={"state": state, "code": "auth-code-123"},
        follow_redirects=False,
    )

    assert idp.exchanges == 0


def test_callback_logs_a_warning_naming_only_the_store_failure(
    recording, config, idp, caplog
):
    client = _client(config)
    state = _start(client)
    recording.failing.add("take_pending")

    client.get(
        "/auth/callback",
        params={"state": state, "code": "auth-code-123"},
        follow_redirects=False,
    )

    [warning] = _store_failure_warnings(caplog)
    assert warning.error_type == "RuntimeError"


# ---------------------------------------------------------------------------
# Callback outcomes decided by what take_pending returns
# ---------------------------------------------------------------------------


def test_callback_with_no_pending_login_answers_400_unknown_state(
    recording, config, idp
):
    client = _client(config)
    state = _start(client)
    recording.pending.clear()

    response = client.get(
        "/auth/callback",
        params={"state": state, "code": "auth-code-123"},
        follow_redirects=False,
    )

    assert response.status_code == 400
    assert response.json() == oidc_login.INVALID_REQUEST


def test_callback_at_the_expiry_instant_is_refused_as_expired(
    recording, config, idp, clock, caplog
):
    client = _client(config)
    state = _start(client)
    recording.pending[state] = replace(recording.pending[state], expires_at=START)

    client.get(
        "/auth/callback",
        params={"state": state, "code": "auth-code-123"},
        follow_redirects=False,
    )

    assert _refusal_reasons(caplog) == ["expired_state"]


def test_callback_one_second_before_the_expiry_instant_is_accepted(
    recording, config, idp, clock
):
    client = _client(config)
    state = _start(client)
    recording.pending[state] = replace(recording.pending[state], expires_at=START + 1)
    idp.token = idp.mint(recording.pending[state].nonce)

    response = client.get(
        "/auth/callback",
        params={"state": state, "code": "auth-code-123"},
        follow_redirects=False,
    )

    assert response.status_code == 302


def test_replayed_callback_with_the_same_state_is_refused(
    recording, config, idp, caplog
):
    client = _client(config)
    state = _start(client)
    idp.token = idp.mint(recording.pending[state].nonce)
    params = {"state": state, "code": "auth-code-123"}
    client.get("/auth/callback", params=params, follow_redirects=False)
    client.cookies.set(oidc_login.LOGIN_STATE_COOKIE, state)

    response = client.get("/auth/callback", params=params, follow_redirects=False)

    assert response.status_code == 400
    assert _refusal_reasons(caplog) == ["unknown_state"]


# ---------------------------------------------------------------------------
# Start-up refuses a plugin that cannot take a pending login
# ---------------------------------------------------------------------------


def test_plugin_missing_take_pending_is_refused_at_start_up(monkeypatch, config):
    monkeypatch.setenv(PLUGIN_ENV, INCOMPLETE_SPEC)
    monkeypatch.setenv(ALLOWLIST_ENV, __name__)

    with pytest.raises(oidc_login.OidcLoginConfigError) as excinfo:
        oidc_login.mount_auth_routes(FastAPI(), config)

    assert "take_pending" in str(excinfo.value)


# ---------------------------------------------------------------------------
# The in-memory store on its own
# ---------------------------------------------------------------------------


def test_in_memory_save_pending_at_the_limit_is_refused():
    pending = {f"live-{n}": _entry(START + 600) for n in range(3)}
    store = _memory_store(pending)

    stored = store.save_pending("new", _entry(START + 600), now=START, limit=3)

    assert stored is False
    assert "new" not in pending


def test_in_memory_save_pending_below_the_limit_is_stored():
    pending = {f"live-{n}": _entry(START + 600) for n in range(2)}
    store = _memory_store(pending)

    stored = store.save_pending("new", _entry(START + 600), now=START, limit=3)

    assert stored is True
    assert "new" in pending


def test_in_memory_save_pending_drops_expired_entries_before_counting():
    pending = {f"old-{n}": _entry(START) for n in range(3)}
    store = _memory_store(pending)

    stored = store.save_pending("new", _entry(START + 600), now=START, limit=3)

    assert stored is True
    assert list(pending) == ["new"]


def test_in_memory_take_pending_returns_none_the_second_time():
    pending = {"state": _entry(START + 600)}
    store = _memory_store(pending)
    store.take_pending("state")

    assert store.take_pending("state") is None


def test_in_memory_take_pending_of_an_empty_state_returns_none():
    pending = {"": _entry(START + 600)}
    store = _memory_store(pending)

    assert store.take_pending("") is None


# ---------------------------------------------------------------------------
# Secrets never reach the log
# ---------------------------------------------------------------------------


def test_no_log_record_carries_the_state_nonce_or_verifier(config, idp, caplog):
    # The app's own records only: the test client logs each request URL, which
    # carries the state, and that line is the client's, not the store's.
    caplog.set_level(logging.DEBUG, logger=oidc_login.logger.name)
    client = _client(config)
    state = _start(client)
    pending = oidc_login._PENDING[state]
    secrets = [state, pending.nonce, pending.code_verifier]
    idp.token = idp.mint(pending.nonce)
    params = {"state": state, "code": "auth-code-123"}
    client.get("/auth/callback", params=params, follow_redirects=False)
    client.cookies.set(oidc_login.LOGIN_STATE_COOKIE, state)
    client.get("/auth/callback", params=params, follow_redirects=False)

    records = [r for r in caplog.records if r.name == oidc_login.logger.name]
    assert records
    for record in records:
        rendered = f"{record.getMessage()} {vars(record)!r}"
        for secret in secrets:
            assert secret not in rendered
