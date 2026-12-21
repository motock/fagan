"""Tests for the session-store seam behind ``app.oidc_login``.

Every browser session is read and written through ``session_store()``. With
``PIPELINE_SESSION_STORE_PLUGIN`` unset the store is the in-memory default over
``oidc_login._SESSIONS``. A plugin named by that variable replaces it; these
tests use a recording store defined in this module, so the stub is the store
and nothing else. The identity provider is mocked at the same two HTTP seams
the login-flow tests use, and time is read through ``oidc_login._now`` only.
"""

import json
import logging
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import oidc, oidc_login, session_store
from app.identity import Principal
from app.plugin_loader import PluginError
from app.session_store import InMemorySessionStore, Session

PLUGIN_ENV = "PIPELINE_SESSION_STORE_PLUGIN"
ALLOWLIST_ENV = "PIPELINE_PLUGIN_MODULES"

#: Derived from ``__name__`` so the spec names this module however pytest
#: imported it; the plugin loader checks that the factory belongs to it.
RECORDING_SPEC = f"{__name__}:make_recording_store"
INCOMPLETE_SPEC = f"{__name__}:make_incomplete_store"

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


class RecordingStore:
    """A session store that records every call and can be told to fail one method."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.touches: list[tuple[str, float]] = []
        self.sessions: dict[str, Session] = {}
        self.failing: set[str] = set()

    def _enter(self, method: str, session_id: str) -> None:
        self.calls.append((method, session_id))
        if method in self.failing:
            raise RuntimeError("store is down")

    def save(self, session: Session, *, now: float) -> None:
        self._enter("save", session.session_id)
        self.sessions[session.session_id] = session

    def load(self, session_id: str) -> Session | None:
        self._enter("load", session_id)
        return self.sessions.get(session_id)

    def touch(self, session_id: str, last_seen: float) -> None:
        self._enter("touch", session_id)
        self.touches.append((session_id, last_seen))

    def delete(self, session_id: str) -> Session | None:
        self._enter("delete", session_id)
        return self.sessions.pop(session_id, None)

    def save_pending(self, state: str, pending, *, now: float, limit: int) -> bool:
        self._enter("save_pending", state)
        # The login route reads the attempt back from the default dict, as
        # ``_sign_in`` below does, so the recording store keeps it there too.
        oidc_login._PENDING[state] = pending
        return True

    def take_pending(self, state: str):
        self._enter("take_pending", state)
        return oidc_login._PENDING.pop(state, None)


STORE = RecordingStore()


def make_recording_store() -> RecordingStore:
    return STORE


def make_incomplete_store():
    """A store with no ``touch``: start-up must refuse it, naming the method."""

    class Incomplete:
        def save(self, session, *, now):
            return None

        def load(self, session_id):
            return None

        def delete(self, session_id):
            return None

    return Incomplete()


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


def _env(tmp_path: Path) -> dict[str, str]:
    secret_file = tmp_path / "oidc_client_secret"
    secret_file.write_text(CLIENT_SECRET + "\n", encoding="utf-8")
    secret_file.chmod(0o600)
    return {
        oidc_login.ENV_CLIENT_ID: CLIENT_ID,
        oidc_login.ENV_CLIENT_SECRET_FILE: str(secret_file),
        oidc_login.ENV_REDIRECT_URI: REDIRECT_URI,
        oidc_login.ENV_ISSUER: ISSUER,
    }


@pytest.fixture
def config(tmp_path):
    return oidc_login.load_config(_env(tmp_path))


@pytest.fixture
def recording(monkeypatch) -> RecordingStore:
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


def _sign_in(client: TestClient, idp: _FakeIdP) -> object:
    login = client.get("/auth/login", follow_redirects=False)
    state = parse_qs(urlsplit(login.headers["location"]).query)["state"][0]
    idp.token = idp.mint(oidc_login._PENDING[state].nonce)
    return client.get(
        "/auth/callback",
        params={"state": state, "code": "auth-code-123"},
        follow_redirects=False,
    )


def _principal() -> Principal:
    return Principal(subject="user-1")


# ---------------------------------------------------------------------------
# The default store
# ---------------------------------------------------------------------------


def test_default_store_is_in_memory_when_no_plugin_is_set():
    assert isinstance(oidc_login.session_store(), InMemorySessionStore)


def test_created_session_is_found_in_the_module_dict_by_default():
    session_id = oidc_login._create_session(_principal())

    assert session_id in oidc_login._SESSIONS


# ---------------------------------------------------------------------------
# A plugin store is used for every session operation
# ---------------------------------------------------------------------------


def test_plugin_store_receives_save_on_sign_in(recording, config, idp):
    client = _client(config)

    response = _sign_in(client, idp)

    assert response.status_code == 302
    session_id = response.cookies.get(oidc_login.SESSION_COOKIE)
    assert recording.calls[-1] == ("save", session_id)


def test_plugin_store_receives_load_then_touch_on_a_request(recording):
    session_id = oidc_login._create_session(_principal())
    recording.calls.clear()

    session = oidc_login.load_session(session_id)

    assert session is not None
    assert recording.calls == [("load", session_id), ("touch", session_id)]


def test_plugin_store_receives_delete_on_logout(recording, config, idp):
    session_id = oidc_login._create_session(_principal())
    recording.calls.clear()
    client = _client(config)
    client.cookies.set(oidc_login.SESSION_COOKIE, session_id)

    client.get("/auth/logout", follow_redirects=False)

    assert recording.calls == [("delete", session_id)]


# ---------------------------------------------------------------------------
# Deadlines are decided by load_session, against the stored record
# ---------------------------------------------------------------------------


def test_refuses_and_deletes_a_session_at_the_absolute_deadline(recording, clock):
    recording.sessions["sid"] = Session(
        "sid",
        _principal(),
        created_at=clock.now - oidc_login.SESSION_ABSOLUTE_TIMEOUT_S,
        last_seen=clock.now,
    )

    assert oidc_login.load_session("sid") is None
    assert ("delete", "sid") in recording.calls
    assert "sid" not in recording.sessions


def test_accepts_a_session_one_second_inside_the_absolute_deadline(recording, clock):
    recording.sessions["sid"] = Session(
        "sid",
        _principal(),
        created_at=clock.now - oidc_login.SESSION_ABSOLUTE_TIMEOUT_S + 1,
        last_seen=clock.now,
    )

    assert oidc_login.load_session("sid") is not None


def test_refuses_and_deletes_a_session_at_the_idle_deadline(recording, clock):
    recording.sessions["sid"] = Session(
        "sid",
        _principal(),
        created_at=clock.now - 1,
        last_seen=clock.now - oidc_login.SESSION_IDLE_TIMEOUT_S,
    )

    assert oidc_login.load_session("sid") is None
    assert ("delete", "sid") in recording.calls


def test_accepts_a_session_one_second_inside_the_idle_deadline(recording, clock):
    recording.sessions["sid"] = Session(
        "sid",
        _principal(),
        created_at=clock.now - 1,
        last_seen=clock.now - oidc_login.SESSION_IDLE_TIMEOUT_S + 1,
    )

    assert oidc_login.load_session("sid") is not None


def test_touch_records_the_later_of_stored_activity_and_now(recording, clock):
    recording.sessions["sid"] = Session(
        "sid", _principal(), created_at=clock.now, last_seen=clock.now
    )
    clock.now = START - 100

    oidc_login.load_session("sid")

    assert recording.touches == [("sid", START)]


# ---------------------------------------------------------------------------
# Store failures fail closed, and never write the session id to the log
# ---------------------------------------------------------------------------


def test_load_failure_returns_none_and_logs_the_error_type_only(recording, caplog):
    recording.failing.add("load")
    session_id = "sid-that-must-not-be-logged"

    with caplog.at_level(logging.WARNING, logger=oidc_login.logger.name):
        assert oidc_login.load_session(session_id) is None

    [record] = [r for r in caplog.records if r.name == oidc_login.logger.name]
    assert record.getMessage() == "session store unavailable"
    assert record.error_type == "RuntimeError"
    assert session_id not in str(record.__dict__)


def test_touch_failure_still_returns_the_validly_loaded_session(recording, clock):
    recording.sessions["sid"] = Session(
        "sid", _principal(), created_at=clock.now, last_seen=clock.now
    )
    recording.failing.add("touch")

    session = oidc_login.load_session("sid")

    assert session is not None
    assert session.principal.subject == "user-1"


def test_save_failure_at_the_callback_answers_503_without_a_cookie(
    recording, config, idp
):
    recording.failing.add("save")
    client = _client(config)

    response = _sign_in(client, idp)

    assert response.status_code == 503
    assert response.json() == oidc_login.AUTHENTICATION_UNAVAILABLE
    assert "set-cookie" not in response.headers


def test_delete_failure_at_logout_still_clears_the_session_cookie(
    recording, config, idp
):
    session_id = oidc_login._create_session(_principal())
    recording.failing.add("delete")
    client = _client(config)
    client.cookies.set(oidc_login.SESSION_COOKIE, session_id)

    response = client.get("/auth/logout", follow_redirects=False)

    cookie = response.headers["set-cookie"]
    assert cookie.startswith(f'{oidc_login.SESSION_COOKIE}=""')
    assert "Max-Age=0" in cookie


# ---------------------------------------------------------------------------
# Start-up and the cached store
# ---------------------------------------------------------------------------


def test_plugin_without_the_module_allowlist_stops_startup(monkeypatch, config):
    monkeypatch.setenv(PLUGIN_ENV, RECORDING_SPEC)

    with pytest.raises(oidc_login.OidcLoginConfigError) as excinfo:
        oidc_login.mount_auth_routes(FastAPI(), config)

    message = str(excinfo.value)
    assert PLUGIN_ENV in message
    assert RECORDING_SPEC not in message


def test_plugin_missing_touch_is_refused_at_startup_naming_the_method(
    monkeypatch, config
):
    monkeypatch.setenv(PLUGIN_ENV, INCOMPLETE_SPEC)
    monkeypatch.setenv(ALLOWLIST_ENV, __name__)

    with pytest.raises(oidc_login.OidcLoginConfigError) as excinfo:
        oidc_login.mount_auth_routes(FastAPI(), config)

    message = str(excinfo.value)
    assert "touch" in message
    assert PLUGIN_ENV in message


def test_should_refuse_when_the_loader_returns_no_factory(monkeypatch):
    monkeypatch.setenv(PLUGIN_ENV, RECORDING_SPEC)
    monkeypatch.setenv(ALLOWLIST_ENV, __name__)
    monkeypatch.setattr(session_store, "load_plugin", lambda seam: None)

    with pytest.raises(PluginError) as excinfo:
        session_store.resolve_store(default=object())

    assert str(excinfo.value) == f"{PLUGIN_ENV} names no plugin"


def test_reset_state_drops_the_cached_store(monkeypatch):
    assert isinstance(oidc_login.session_store(), InMemorySessionStore)
    monkeypatch.setenv(PLUGIN_ENV, RECORDING_SPEC)
    monkeypatch.setenv(ALLOWLIST_ENV, __name__)

    oidc_login.reset_state()

    assert oidc_login.session_store() is STORE


# ---------------------------------------------------------------------------
# The in-memory store on its own
# ---------------------------------------------------------------------------


def test_in_memory_save_prunes_a_session_past_the_idle_timeout():
    sessions: dict[str, Session] = {}
    store = InMemorySessionStore(
        sessions, threading.Lock(), idle_timeout_s=10, absolute_timeout_s=100
    )
    sessions["old"] = Session("old", _principal(), created_at=0, last_seen=0)

    store.save(Session("new", _principal(), created_at=10, last_seen=10), now=10)

    assert list(sessions) == ["new"]


def test_in_memory_delete_of_an_unknown_id_returns_none():
    store = InMemorySessionStore(
        {}, threading.Lock(), idle_timeout_s=10, absolute_timeout_s=100
    )

    assert store.delete("never-stored") is None


def test_in_memory_load_of_an_empty_id_returns_none():
    sessions = {"": Session("", _principal(), created_at=0, last_seen=0)}
    store = InMemorySessionStore(
        sessions, threading.Lock(), idle_timeout_s=10, absolute_timeout_s=100
    )

    assert store.load("") is None
