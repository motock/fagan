"""Tests for ``PIPELINE_OIDC_LOGIN_IDENTITY_FIRST`` and the ``door=sso`` login.

With the flag on, ``/auth/login?door=sso`` starts the login without the
operator's ``kc_idp_hint``, so the identity provider shows its identity-first
page. The request may pre-fill that page with a syntactically checked
``login_hint``; it never supplies an identity-provider hint.

Nothing here touches the network: discovery and the rate limiter are replaced,
as in ``test_oidc_login_idp_hint.py``.
"""

import logging
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import oidc_login

ISSUER = "https://issuer.example"
AUTHORIZATION_ENDPOINT = f"{ISSUER}/authorize"
FLAG_ENV = "PIPELINE_OIDC_LOGIN_IDENTITY_FIRST"
HINT_ENV = "PIPELINE_OIDC_IDP_HINT"
HOSTILE_IDP = "evil"


def _config(
    *, idp_hint: str = "", identity_first_door: bool = False
) -> oidc_login.OidcLoginConfig:
    """A login-enabled config. No secret file is read by these routes."""
    return oidc_login.OidcLoginConfig(
        enabled=True,
        client_id="pipeline-dashboard",
        client_secret_file="/nonexistent/client-secret",
        redirect_uri="https://dashboard.example/auth/callback",
        issuer=ISSUER,
        idp_hint=idp_hint,
        identity_first_door=identity_first_door,
    )


def _app(config: oidc_login.OidcLoginConfig) -> FastAPI:
    app = FastAPI()
    oidc_login.mount_auth_routes(app, config)
    return app


def _client(config: oidc_login.OidcLoginConfig) -> TestClient:
    return TestClient(_app(config), base_url="https://testserver")


def _location_query(response) -> dict[str, list[str]]:
    """The query parameters of the login redirect's Location URL."""
    return parse_qs(urlsplit(response.headers["location"]).query)


@pytest.fixture
def secret_file(tmp_path):
    """A readable, owner-only client secret, as ``load_config`` requires."""
    path = tmp_path / "client-secret"
    path.write_text("s3cret\n", encoding="utf-8")
    path.chmod(0o600)
    return str(path)


def _base_env(secret_file: str, **extra: str) -> dict[str, str]:
    """A complete login environment, plus any extra variables."""
    env = {
        "PIPELINE_OIDC_CLIENT_ID": "pipeline-dashboard",
        "PIPELINE_OIDC_CLIENT_SECRET_FILE": secret_file,
        "PIPELINE_OIDC_REDIRECT_URI": "https://dashboard.example/auth/callback",
        "PIPELINE_OIDC_ISSUER": ISSUER,
    }
    env.update(extra)
    return env


@pytest.fixture
def login_ready(monkeypatch):
    """Point discovery at a fixed authorization endpoint, lift the rate limit
    and start from an empty pending store, so each attempt is observable."""
    monkeypatch.setattr(oidc_login, "_rate_limited", lambda *_a, **_k: False)
    monkeypatch.setattr(oidc_login, "_now", lambda: 0.0)
    monkeypatch.setattr(
        oidc_login,
        "_discovery",
        lambda _config: {"authorization_endpoint": AUTHORIZATION_ENDPOINT},
    )
    oidc_login._PENDING.clear()
    yield
    oidc_login._PENDING.clear()


# ---------------------------------------------------------------------------
# The door on /auth/login
# ---------------------------------------------------------------------------


def test_should_omit_kc_idp_hint_on_the_sso_door_when_flag_is_on(login_ready) -> None:
    client = _client(_config(idp_hint="google", identity_first_door=True))

    response = client.get("/auth/login", params={"door": "sso"}, follow_redirects=False)

    assert response.status_code == 302
    assert "kc_idp_hint" not in _location_query(response)


def test_should_send_kc_idp_hint_on_the_default_door_when_flag_is_on(
    login_ready,
) -> None:
    client = _client(_config(idp_hint="google", identity_first_door=True))

    response = client.get("/auth/login", follow_redirects=False)

    assert _location_query(response)["kc_idp_hint"] == ["google"]


def test_should_send_kc_idp_hint_on_the_sso_door_when_flag_is_off(login_ready) -> None:
    client = _client(_config(idp_hint="google", identity_first_door=False))

    response = client.get("/auth/login", params={"door": "sso"}, follow_redirects=False)

    assert _location_query(response)["kc_idp_hint"] == ["google"]


@pytest.mark.parametrize(
    "query",
    [
        "door=SSO",
        "door=sso%20",
        "door=other",
        "door=",
        # A repeated parameter is judged by its first value, as it arrives.
        "door=other&door=sso",
    ],
)
def test_should_send_kc_idp_hint_when_door_is_not_exactly_sso(
    login_ready, query: str
) -> None:
    client = _client(_config(idp_hint="google", identity_first_door=True))

    response = client.get(f"/auth/login?{query}", follow_redirects=False)

    assert _location_query(response)["kc_idp_hint"] == ["google"]


def test_should_read_the_door_from_its_first_value_when_repeated(login_ready) -> None:
    client = _client(_config(idp_hint="google", identity_first_door=True))

    response = client.get("/auth/login?door=sso&door=other", follow_redirects=False)

    assert "kc_idp_hint" not in _location_query(response)


def test_should_never_take_an_idp_hint_from_the_request_on_the_sso_door(
    login_ready,
) -> None:
    client = _client(_config(idp_hint="google", identity_first_door=True))

    response = client.get(
        "/auth/login",
        params={"door": "sso", "kc_idp_hint": HOSTILE_IDP, "idp": HOSTILE_IDP},
        follow_redirects=False,
    )

    assert response.status_code == 302
    assert HOSTILE_IDP not in response.headers["location"]


def test_should_keep_state_and_pkce_on_the_sso_door_as_on_the_default_door(
    login_ready,
) -> None:
    client = _client(_config(idp_hint="google", identity_first_door=True))

    default = client.get("/auth/login", follow_redirects=False)
    sso = client.get("/auth/login", params={"door": "sso"}, follow_redirects=False)

    default_query = _location_query(default)
    sso_query = _location_query(sso)
    assert set(sso_query) == set(default_query) - {"kc_idp_hint"}
    assert sso_query["code_challenge_method"] == ["S256"]
    assert sso_query["state"] and sso_query["nonce"] and sso_query["code_challenge"]
    assert oidc_login.LOGIN_STATE_COOKIE in sso.headers.get("set-cookie", "")


def test_should_log_the_sso_door_without_the_login_hint(login_ready, caplog) -> None:
    client = _client(_config(identity_first_door=True))
    caplog.set_level(logging.INFO, logger="pipeline.auth")

    client.get(
        "/auth/login",
        params={"door": "sso", "login_hint": "alice@acme.example"},
        follow_redirects=False,
    )

    started = [r for r in caplog.records if r.getMessage() == "OIDC login started"]
    assert len(started) == 1
    assert started[0].door == "sso"
    # Only the app's own records are checked. The ``httpx2`` client logger
    # records the test client's own request URL, which carries the hint by
    # design; that is harness output, not something the app logged.
    app_records = [
        r for r in caplog.records if r.name.startswith(("pipeline", "app"))
    ]
    assert app_records
    for record in app_records:
        assert "alice" not in record.getMessage()
        assert "alice" not in str(record.__dict__)


def test_should_not_tag_the_default_door_in_the_log(login_ready, caplog) -> None:
    client = _client(_config(identity_first_door=True))
    caplog.set_level(logging.INFO, logger="pipeline.auth")

    client.get("/auth/login", follow_redirects=False)

    started = [r for r in caplog.records if r.getMessage() == "OIDC login started"]
    assert len(started) == 1
    assert not hasattr(started[0], "door")


def test_should_refuse_the_sso_door_when_rate_limited(login_ready, monkeypatch) -> None:
    monkeypatch.setattr(oidc_login, "_rate_limited", lambda *_a, **_k: True)
    client = _client(_config(identity_first_door=True))

    response = client.get("/auth/login", params={"door": "sso"}, follow_redirects=False)

    assert response.status_code == 429
    assert oidc_login._PENDING == {}


def test_should_refuse_the_sso_door_at_pending_login_capacity(
    login_ready, monkeypatch
) -> None:
    monkeypatch.setattr(oidc_login, "MAX_PENDING_LOGINS", 1)
    oidc_login._PENDING["already-pending"] = oidc_login._PendingLogin(
        nonce="n", code_verifier="v", expires_at=1e9
    )
    client = _client(_config(identity_first_door=True))

    response = client.get("/auth/login", params={"door": "sso"}, follow_redirects=False)

    assert response.status_code == 429
    assert set(oidc_login._PENDING) == {"already-pending"}


# ---------------------------------------------------------------------------
# login_hint pre-fill on the sso door
# ---------------------------------------------------------------------------


def test_should_pass_a_valid_login_hint_on_the_sso_door(login_ready) -> None:
    client = _client(_config(identity_first_door=True))

    response = client.get(
        "/auth/login",
        params={"door": "sso", "login_hint": "alice@acme.example"},
        follow_redirects=False,
    )

    assert response.status_code == 302
    assert _location_query(response)["login_hint"] == ["alice@acme.example"]


def test_should_keep_a_254_character_login_hint(login_ready) -> None:
    # 241 + len("@acme.example") == 254: the largest accepted value.
    value = "a" * 241 + "@acme.example"
    client = _client(_config(identity_first_door=True))

    response = client.get(
        "/auth/login",
        params={"door": "sso", "login_hint": value},
        follow_redirects=False,
    )

    assert _location_query(response)["login_hint"] == [value]


@pytest.mark.parametrize(
    "value",
    [
        # One character past the 254-character limit.
        "a" * 242 + "@acme.example",
        "alice",
        "a@b",
        "alice@@acme.example",
        "alice @acme.example",
        "alice@acme.example\r\nX: y",
        "ålice@acme.example",
        "",
    ],
)
def test_should_drop_an_invalid_login_hint_but_start_the_login(
    login_ready, value: str
) -> None:
    client = _client(_config(identity_first_door=True))

    response = client.get(
        "/auth/login",
        params={"door": "sso", "login_hint": value},
        follow_redirects=False,
    )

    assert response.status_code == 302
    assert "login_hint" not in _location_query(response)
    assert "kc_idp_hint" not in _location_query(response)


def test_should_never_send_login_hint_on_the_default_door(login_ready) -> None:
    client = _client(_config(idp_hint="google", identity_first_door=True))

    response = client.get(
        "/auth/login",
        params={"login_hint": "alice@acme.example"},
        follow_redirects=False,
    )

    assert "login_hint" not in _location_query(response)


def test_should_never_send_login_hint_when_flag_is_off(login_ready) -> None:
    client = _client(_config(identity_first_door=False))

    response = client.get(
        "/auth/login",
        params={"door": "sso", "login_hint": "alice@acme.example"},
        follow_redirects=False,
    )

    assert "login_hint" not in _location_query(response)


# ---------------------------------------------------------------------------
# PIPELINE_OIDC_LOGIN_IDENTITY_FIRST at load time
# ---------------------------------------------------------------------------


def test_should_default_the_door_off_when_flag_is_unset(secret_file) -> None:
    config = oidc_login.load_config(_base_env(secret_file))

    assert config.identity_first_door is False


@pytest.mark.parametrize("raw", ["0", " 0 ", ""])
def test_should_turn_the_door_off_for_zero_or_empty(secret_file, raw: str) -> None:
    config = oidc_login.load_config(_base_env(secret_file, **{FLAG_ENV: raw}))

    assert config.identity_first_door is False


def test_should_turn_the_door_on_for_one(secret_file) -> None:
    config = oidc_login.load_config(_base_env(secret_file, **{FLAG_ENV: "1"}))

    assert config.identity_first_door is True


@pytest.mark.parametrize("raw", ["true", "yes", "2"])
def test_should_refuse_any_other_flag_value_without_echoing_it(
    secret_file, raw: str
) -> None:
    with pytest.raises(oidc_login.OidcLoginConfigError) as raised:
        oidc_login.load_config(_base_env(secret_file, **{FLAG_ENV: raw}))

    message = str(raised.value)
    assert FLAG_ENV in message
    assert raw not in message


# ---------------------------------------------------------------------------
# valid_login_hint
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw", [None, 42, b"alice@acme.example", ["alice@acme.example"]]
)
def test_should_reject_a_login_hint_that_is_not_a_string(raw: object) -> None:
    assert oidc_login.valid_login_hint(raw) is None


def test_should_return_the_stripped_login_hint() -> None:
    assert oidc_login.valid_login_hint("  alice@acme.example  ") == "alice@acme.example"


def test_should_refuse_a_domain_without_a_dot() -> None:
    assert oidc_login.valid_login_hint("alice@localhost") is None


def test_should_refuse_a_domain_ending_in_a_dot() -> None:
    assert oidc_login.valid_login_hint("alice@acme.example.") is None


def test_should_accept_hyphen_and_dot_inside_the_domain() -> None:
    assert (
        oidc_login.valid_login_hint("a.b@acme-corp.example") == "a.b@acme-corp.example"
    )


def test_should_refuse_a_domain_starting_with_a_hyphen() -> None:
    assert oidc_login.valid_login_hint("alice@-acme.example") is None
