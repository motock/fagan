"""Tests for ilh-01: a browser sign-out sends the ID token as a form POST.

``GET /auth/logout`` answers a session that kept its ID token with a small page
that submits a form by ``POST`` to the provider's end-session endpoint with
``id_token_hint``. The provider then signs the user out without its "Do you
want to log out?" confirmation, and the token never appears in a URL. A session
without a token keeps the redirect that fcf-01 defined.
"""

from __future__ import annotations

import logging
import urllib.parse
from html.parser import HTMLParser

import pytest
from fastapi import FastAPI, Request
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

import pipeline.server  # noqa: F401  (import cycle: pipeline.server first)
from app import auth, oidc_login
from app import dashboard as d
from app.identity import IdentityError, Principal
from app.oidc import OidcProvider

REDIRECT_URI = "https://dashboard.example/auth/callback"
SITE_ORIGIN = "https://dashboard.example"
SITE_ROOT = "https://dashboard.example/"
ISSUER = "https://issuer.example"
IDP_ORIGIN = "https://issuer.example"
END_SESSION = f"{ISSUER}/protocol/openid-connect/logout"
TOKEN = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJib2IifQ.signature-value"
CLIENT_ID = "pipeline-dashboard"
_PROBE_GET = "/api/_test/logout-hint-session-get"
_BEARER_TOKEN = "good"


class _FormPage(HTMLParser):
    """Collects the forms, inputs and script elements of a logout page."""

    def __init__(self) -> None:
        super().__init__()
        self.forms: list[dict] = []
        self.inputs: list[dict] = []
        self.scripts: list[dict] = []
        self._in_script = False

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "form":
            self.forms.append(values)
        elif tag == "input":
            self.inputs.append(values)
        elif tag == "script":
            self.scripts.append({"attrs": values, "text": ""})
            self._in_script = True

    def handle_endtag(self, tag):
        if tag == "script":
            self._in_script = False

    def handle_data(self, data):
        if self._in_script:
            self.scripts[-1]["text"] += data


def _parse(response) -> _FormPage:
    page = _FormPage()
    page.feed(response.text)
    page.close()
    return page


def _csp(response) -> dict[str, list[str]]:
    directives = {}
    for part in response.headers["content-security-policy"].split(";"):
        name, *sources = part.split()
        directives[name] = sources
    return directives


class _StubOidcProvider(OidcProvider):
    """An ``OidcProvider`` that accepts one bearer token with no network I/O."""

    def __init__(self) -> None:
        self._principal = Principal(subject=f"{ISSUER}#alice", auth_method="oidc")

    def authenticate(self, credential: str | None) -> Principal:
        if credential != _BEARER_TOKEN:
            raise IdentityError("invalid token")
        return self._principal


@pytest.fixture(autouse=True)
def _clean_state():
    oidc_login.reset_state()
    yield
    oidc_login.reset_state()


@pytest.fixture
def config() -> oidc_login.OidcLoginConfig:
    return oidc_login.OidcLoginConfig(
        enabled=True,
        client_id=CLIENT_ID,
        redirect_uri=REDIRECT_URI,
        issuer=ISSUER,
    )


def _stub_discovery(monkeypatch, endpoint):
    def discovery(_config):
        doc = {"authorization_endpoint": f"{ISSUER}/auth"}
        if endpoint is not None:
            doc["end_session_endpoint"] = endpoint
        return doc

    monkeypatch.setattr(oidc_login, "_discovery", discovery)


@pytest.fixture
def oidc_identity(monkeypatch, tmp_path, config):
    """Run the dashboard under OIDC so a session cookie is a credential."""
    monkeypatch.setattr(auth, "API_KEY_PATH", tmp_path / ".dashboard_api_key")
    monkeypatch.setattr(d, "_identity", _StubOidcProvider())
    monkeypatch.setattr(d, "_oidc_login_config", config)
    route = APIRoute(_PROBE_GET, _probe, methods=["GET"])
    d.app.router.routes.insert(0, route)
    yield
    d.app.router.routes.remove(route)


async def _probe(request: Request):
    return {"ok": True}


def _client(config) -> TestClient:
    app = FastAPI()
    oidc_login.mount_auth_routes(app, config)
    return TestClient(app, base_url="https://testserver")


def _logout(config, session_id=None, method="get"):
    client = _client(config)
    headers = {"Cookie": f"{oidc_login.SESSION_COOKIE}={session_id}"} if session_id else {}
    if method == "post":
        return client.post("/auth/logout", headers=headers)
    return client.get("/auth/logout", headers=headers, follow_redirects=False)


def _new_session(id_token: str = TOKEN) -> str:
    principal = Principal(subject=f"{ISSUER}#bob", auth_method="oidc")
    return oidc_login._create_session(principal, id_token=id_token)


def _hidden(page: _FormPage) -> dict[str, str]:
    return {item["name"]: item["value"] for item in page.inputs if item.get("type") == "hidden"}


# --------------------------------------------------------------------------
# GET /auth/logout with a token-holding session
# --------------------------------------------------------------------------


def test_should_answer_a_token_holding_logout_with_a_post_form_and_no_redirect(
    config, monkeypatch
):
    _stub_discovery(monkeypatch, END_SESSION)

    response = _logout(config, session_id=_new_session())

    assert response.status_code == 200
    assert response.headers["content-type"] == "text/html; charset=utf-8"
    assert "location" not in response.headers
    page = _parse(response)
    assert len(page.forms) == 1
    form = page.forms[0]
    assert form["method"] == "post"
    assert form["action"] == END_SESSION
    assert _hidden(page) == {
        "id_token_hint": TOKEN,
        "client_id": CLIENT_ID,
        "post_logout_redirect_uri": SITE_ROOT,
    }
    assert len([item for item in page.inputs if item.get("type") == "hidden"]) == 3


def test_should_keep_the_token_out_of_every_response_header(config, monkeypatch):
    _stub_discovery(monkeypatch, END_SESSION)

    response = _logout(config, session_id=_new_session())

    for name, value in response.headers.items():
        assert TOKEN not in value, f"token leaked into the {name} header"


def test_should_send_the_routes_own_csp_with_a_fresh_nonce_per_response(
    config, monkeypatch
):
    _stub_discovery(monkeypatch, END_SESSION)

    first = _logout(config, session_id=_new_session())
    second = _logout(config, session_id=_new_session())

    page = _parse(first)
    nonce = page.scripts[0]["attrs"]["nonce"]
    assert _csp(first) == {
        "default-src": ["'none'"],
        "script-src": [f"'nonce-{nonce}'"],
        "form-action": [IDP_ORIGIN, SITE_ORIGIN],
        "frame-ancestors": ["'none'"],
        "base-uri": ["'none'"],
    }
    assert "'self'" not in _csp(first)["form-action"]
    assert _parse(second).scripts[0]["attrs"]["nonce"] != nonce


def test_should_send_no_store_caching_and_no_referrer_headers(config, monkeypatch):
    _stub_discovery(monkeypatch, END_SESSION)

    response = _logout(config, session_id=_new_session())

    assert response.headers["cache-control"] == "no-store"
    assert response.headers["pragma"] == "no-cache"
    assert response.headers["referrer-policy"] == "no-referrer"


def test_should_end_the_local_session_and_clear_the_cookie_on_the_form_page(
    config, monkeypatch
):
    _stub_discovery(monkeypatch, END_SESSION)
    session_id = _new_session()

    response = _logout(config, session_id=session_id)

    assert oidc_login.load_session(session_id) is None
    assert "Max-Age=0" in response.headers["set-cookie"]
    assert oidc_login.SESSION_COOKIE in response.headers["set-cookie"]


def test_should_refuse_a_replayed_cookie_after_the_form_page_is_built(
    config, monkeypatch, oidc_identity
):
    _stub_discovery(monkeypatch, END_SESSION)
    session_id = _new_session()
    _logout(config, session_id=session_id)

    dashboard = TestClient(d.app, base_url="https://testserver")
    response = dashboard.get(
        _PROBE_GET, headers={"Cookie": f"{oidc_login.SESSION_COOKIE}={session_id}"}
    )

    assert response.status_code == 401


def test_should_keep_the_endpoints_query_and_leave_the_hint_fields_out_of_it(
    config, monkeypatch
):
    _stub_discovery(monkeypatch, f"{END_SESSION}?tenant=acme")

    response = _logout(config, session_id=_new_session())

    page = _parse(response)
    action = urllib.parse.urlsplit(page.forms[0]["action"])
    assert action.query == "tenant=acme"
    assert urllib.parse.parse_qs(action.query) == {"tenant": ["acme"]}
    assert _hidden(page)["id_token_hint"] == TOKEN


# --------------------------------------------------------------------------
# Escaping
# --------------------------------------------------------------------------


def test_should_escape_a_token_that_carries_markup(config, monkeypatch):
    _stub_discovery(monkeypatch, END_SESSION)
    hostile = '"><script>alert(1)</script>'

    response = _logout(config, session_id=_new_session(id_token=hostile))

    assert "<script>alert(1)" not in response.text
    page = _parse(response)
    assert len(page.scripts) == 1
    assert "nonce" in page.scripts[0]["attrs"]
    assert _hidden(page)["id_token_hint"] == hostile


# --------------------------------------------------------------------------
# Negative and boundary: the redirect is unchanged
# --------------------------------------------------------------------------


def test_should_keep_the_redirect_when_the_session_holds_no_token(config, monkeypatch):
    _stub_discovery(monkeypatch, END_SESSION)

    response = _logout(config, session_id=_new_session(id_token=""))

    assert response.status_code == 302
    assert response.headers["location"].startswith(END_SESSION)
    assert "id_token_hint" not in response.headers["location"]


def test_should_redirect_to_root_when_no_end_session_endpoint_even_with_a_token(
    config, monkeypatch
):
    _stub_discovery(monkeypatch, None)
    session_id = _new_session()

    response = _logout(config, session_id=session_id)

    assert response.status_code == 302
    assert response.headers["location"] == "/"
    assert oidc_login.load_session(session_id) is None


def test_should_redirect_to_root_when_discovery_fails_even_with_a_token(
    config, monkeypatch
):
    def discovery(_config):
        raise oidc_login.OidcLoginError("discovery document unavailable")

    monkeypatch.setattr(oidc_login, "_discovery", discovery)

    response = _logout(config, session_id=_new_session())

    assert response.status_code == 302
    assert response.headers["location"] == "/"


def test_should_redirect_without_a_hint_when_there_is_no_session_cookie(
    config, monkeypatch
):
    _stub_discovery(monkeypatch, END_SESSION)

    response = _logout(config)

    assert response.status_code == 302
    assert response.headers["location"].startswith(END_SESSION)
    assert "id_token_hint" not in response.headers["location"]


# --------------------------------------------------------------------------
# Session storage and the POST path
# --------------------------------------------------------------------------


def test_should_keep_the_token_out_of_the_session_repr(config):
    session_id = _new_session()

    assert TOKEN not in repr(oidc_login._SESSIONS[session_id])


def test_should_answer_post_logout_with_the_end_session_url_only(config, monkeypatch):
    _stub_discovery(monkeypatch, END_SESSION)

    response = _logout(config, session_id=_new_session(), method="post")

    assert response.status_code == 200
    assert response.json() == {"end_session_url": END_SESSION}
    assert TOKEN not in response.text


def test_should_not_log_the_token_on_a_get_logout(config, monkeypatch, caplog):
    _stub_discovery(monkeypatch, END_SESSION)

    with caplog.at_level(logging.DEBUG):
        _logout(config, session_id=_new_session())

    emitted = "\n".join(
        record.getMessage() + " " + repr(record.__dict__) for record in caplog.records
    )
    assert "OIDC logout completed" in emitted
    assert TOKEN not in emitted
