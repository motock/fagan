"""The ``/auth`` route handlers for the dashboard's OIDC login flow.

The flow's configuration, discovery, outbound HTTP, session store and the
cookie-authenticated request guard live in ``app.oidc_login``; this module holds
the request handlers that drive them and is imported lazily by
``app.oidc_login.mount_auth_routes``.

Every name kept in ``app.oidc_login`` is reached as ``core.<name>`` at call time
rather than imported directly, so tests (and operators) can retune a limit or a
clock by patching ``app.oidc_login`` and have the routes observe it.
"""

import hmac
import html
import secrets
import urllib.parse

import jwt
from fastapi import FastAPI, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from app import oidc
from app import oidc_login as core
from app.identity import IdentityError
from app.plugin_loader import PluginError

# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


def _with_query(url: str, params: dict[str, str]) -> str:
    """Append ``params`` to ``url``, preserving any query it already carries."""
    parts = urllib.parse.urlsplit(url)
    query = "&".join(filter(None, [parts.query, urllib.parse.urlencode(params)]))
    return urllib.parse.urlunsplit(
        (parts.scheme, parts.netloc, parts.path, query, parts.fragment)
    )


def validate_next_path(raw: object) -> str:
    """Return ``raw`` if it is a safe same-origin path, else ``"/"``.

    ``next`` arrives from a ``401``-triggered redirect, so it is
    attacker-influenced: a value that a browser resolves as an absolute URL
    turns the post-login redirect into an open redirect. The accepted shape is
    a path that starts with a single ``/`` and cannot be reinterpreted as an
    authority: no ``//`` prefix, no backslash (browsers normalise ``\\`` to
    ``/``, which would recreate ``//``), no scheme or netloc, and no control
    character that could split a header or smuggle a second value. Anything else
    - including a non-string or an empty value - becomes ``"/"``.
    """
    if not isinstance(raw, str) or not raw:
        return "/"
    if not raw.startswith("/") or raw.startswith("//"):
        return "/"
    if "\\" in raw:
        return "/"
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in raw):
        return "/"
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme or parsed.netloc:
        return "/"
    return raw


def _refuse(
    status: int, payload: dict[str, str], reason: str, *, clear_state: bool = True
) -> JSONResponse:
    """A fixed error body plus a log line that names only the action and reason."""
    core.logger.warning("OIDC login refused", extra={"reason": reason})
    response = JSONResponse(status_code=status, content=payload)
    if clear_state:
        _clear_login_state_cookie(response)
    return response


def _set_login_state_cookie(response: Response, state: str) -> None:
    """Bind ``state`` to this browser, one shot, for the attempt's lifetime.

    A browser holds one binding at a time, so a second login in the same browser
    supersedes the first attempt's cookie - and therefore fails its binding
    check instead of consuming it. That is the safe direction: the superseded
    attempt is refused, never spent by whoever presents it.
    """
    response.set_cookie(
        core.LOGIN_STATE_COOKIE,
        state,
        max_age=core.STATE_TTL_S,
        path="/",
        secure=True,
        httponly=True,
        samesite="lax",
    )


def _clear_login_state_cookie(response: Response) -> None:
    """Drop the binding cookie, on success and on every failure alike."""
    response.delete_cookie(
        core.LOGIN_STATE_COOKIE,
        path="/",
        secure=True,
        httponly=True,
        samesite="lax",
    )


def _state_is_from_this_browser(request: Request, state: str) -> bool:
    """Whether ``state`` came back with the cookie that vouched for it.

    Both values are compared in constant time. A non-ASCII cookie or ``state``
    cannot equal the URL-safe value that was minted, and is refused rather than
    handed to ``hmac.compare_digest``, which raises on non-ASCII text.
    """
    bound = request.cookies.get(core.LOGIN_STATE_COOKIE) or ""
    if not bound or not bound.isascii() or not state.isascii():
        return False
    return hmac.compare_digest(bound, state)


def _pending_store_failed(exc: Exception) -> None:
    """Log that the store failed on a sign-in. Only the exception type: never a value."""
    core.logger.warning(
        "OIDC login unavailable",
        extra={"reason": "session_store_failed", "error_type": type(exc).__name__},
    )


def _begin_login(config: core.OidcLoginConfig, request: Request) -> Response:
    """Mint ``state``/``nonce``/PKCE verifier, store them, and redirect."""
    if core._rate_limited(core._client_key(request), core._now()):
        return _refuse(429, core.TOO_MANY_REQUESTS, "rate_limited")
    try:
        endpoints = core._discovery(config)
    except core.OidcLoginError:
        core.logger.warning("OIDC login unavailable", extra={"reason": "discovery_failed"})
        return JSONResponse(status_code=503, content=core.AUTHENTICATION_UNAVAILABLE)

    now = core._now()
    state = core._new_token()
    nonce = core._new_token()
    verifier = core._new_code_verifier()
    pending = core._PendingLogin(
        nonce=nonce,
        code_verifier=verifier,
        expires_at=now + core.STATE_TTL_S,
        # Store the validated value, never the raw query string: this is what
        # the callback redirects to.
        next=validate_next_path(request.query_params.get("next")),
    )
    try:
        stored = core.session_store().save_pending(
            state, pending, now=now, limit=core.MAX_PENDING_LOGINS
        )
    except Exception as exc:  # noqa: BLE001 - fail closed on any store failure
        _pending_store_failed(exc)
        return JSONResponse(status_code=503, content=core.AUTHENTICATION_UNAVAILABLE)
    if not stored:
        # Unauthenticated callers cannot make the pending store unbounded.
        return _refuse(
            429, core.TOO_MANY_REQUESTS, "pending_logins_at_capacity", clear_state=False
        )

    # Only the exact value ``sso`` counts, and only the first value of a repeated
    # parameter: anything else is the default door, exactly as before.
    doors = request.query_params.getlist("door")
    sso_door = config.identity_first_door and bool(doors) and doors[0] == "sso"
    if sso_door:
        core.logger.info("OIDC login started", extra={"door": "sso"})
    else:
        core.logger.info("OIDC login started")
    params = {
        "response_type": "code",
        "client_id": config.client_id,
        "redirect_uri": config.redirect_uri,
        "scope": core.LOGIN_SCOPE,
        "state": state,
        "nonce": nonce,
        "code_challenge": core.pkce_challenge(verifier),
        "code_challenge_method": "S256",
    }
    if sso_door:
        # The door only removes the operator's hint; the request never chooses
        # a hint value. A ``login_hint`` that fails validation is dropped, and
        # the login starts all the same.
        login_hint = core.valid_login_hint(request.query_params.get("login_hint"))
        if login_hint is not None:
            params["login_hint"] = login_hint
    elif config.idp_hint:
        # The operator's value only: the request is never a source for this.
        params["kc_idp_hint"] = config.idp_hint
    location = _with_query(endpoints["authorization_endpoint"], params)
    response = RedirectResponse(location, status_code=302)
    _set_login_state_cookie(response, state)
    return response


def _finish_login(config: core.OidcLoginConfig, request: Request) -> Response:
    """Consume ``state``, exchange the code, verify the ID token, start a session."""
    if core._rate_limited(core._client_key(request), core._now()):
        return _refuse(429, core.TOO_MANY_REQUESTS, "rate_limited")
    params = request.query_params
    state = params.get("state") or ""
    code = params.get("code") or ""
    if not state:
        return _refuse(400, core.INVALID_REQUEST, "unknown_state")
    if not _state_is_from_this_browser(request, state):
        # Login CSRF: a callback URL minted in another browser must not be
        # spendable here, so the entry is left untouched for its real owner.
        return _refuse(400, core.INVALID_REQUEST, "state_not_bound_to_browser")
    now = core._now()
    try:
        # Single use, unconditionally: the entry is removed before the expiry
        # check and before the exchange, so a replay or a failed exchange can
        # never be retried, and a later callback cannot restart the window.
        pending = core.session_store().take_pending(state) if state else None
    except Exception as exc:  # noqa: BLE001 - fail closed: an unreadable attempt is unknown
        _pending_store_failed(exc)
        pending = None
    if pending is None:
        return _refuse(400, core.INVALID_REQUEST, "unknown_state")
    if now >= pending.expires_at:
        return _refuse(400, core.INVALID_REQUEST, "expired_state")
    if params.get("error"):
        # The provider's error code is deliberately not echoed or logged: it is
        # attacker-influenced text and belongs to the provider, not to us.
        return _refuse(401, core.AUTHENTICATION_FAILED, "provider_error")
    if not code:
        return _refuse(400, core.INVALID_REQUEST, "missing_code")

    try:
        endpoints = core._discovery(config)
    except core.OidcLoginError:
        core.logger.warning("OIDC login unavailable", extra={"reason": "discovery_failed"})
        return JSONResponse(status_code=503, content=core.AUTHENTICATION_UNAVAILABLE)

    try:
        secret = core._read_client_secret(config)
    except core.OidcLoginConfigError:
        core.logger.error("OIDC login unavailable", extra={"reason": "secret_unavailable"})
        return JSONResponse(status_code=503, content=core.AUTHENTICATION_UNAVAILABLE)

    try:
        tokens = core._post_form(
            endpoints["token_endpoint"],
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": config.redirect_uri,
                "client_id": config.client_id,
                "client_secret": secret,
                "code_verifier": pending.code_verifier,
            },
            allow_private=config.allow_private,
        )
    except core.OidcLoginError:
        return _refuse(401, core.AUTHENTICATION_FAILED, "token_exchange_failed")

    id_token = tokens.get("id_token")
    if not isinstance(id_token, str) or not id_token:
        return _refuse(401, core.AUTHENTICATION_FAILED, "missing_id_token")

    try:
        settings = oidc.OidcSettings(
            issuer=config.issuer,
            audience=config.client_id,
            jwks_url=endpoints["jwks_uri"],
            allow_private_jwks=config.allow_private,
            extra_claims=oidc.extra_claim_names(),
        )
        principal = oidc.verify_token(id_token, settings)
    except IdentityError:
        return _refuse(401, core.AUTHENTICATION_FAILED, "id_token_rejected")

    try:
        # Signature, issuer, audience and expiry are already verified above;
        # only the nonce is read here, and only to compare it in constant time.
        claims = jwt.decode(
            id_token,
            options={
                "verify_signature": False,
                "verify_aud": False,
                "verify_exp": False,
                "verify_nbf": False,
                "verify_iat": False,
            },
        )
    except jwt.PyJWTError:
        return _refuse(401, core.AUTHENTICATION_FAILED, "id_token_rejected")
    token_nonce = claims.get("nonce") if isinstance(claims, dict) else None
    # ``compare_digest`` raises on non-ASCII text, and a provider (or an
    # attacker-supplied token) can put any string in a claim: refuse instead of
    # turning a mismatch into a 500 with a traceback.
    if (
        not isinstance(token_nonce, str)
        or not token_nonce.isascii()
        or not hmac.compare_digest(token_nonce, pending.nonce)
    ):
        return _refuse(401, core.AUTHENTICATION_FAILED, "nonce_mismatch")

    try:
        session_id = core._create_session(principal, id_token=id_token)
    except core.OidcLoginError:
        # Not signed in: no cookie is set, and the store's error is not logged.
        core.logger.warning("OIDC login unavailable", extra={"reason": "session_store_failed"})
        return JSONResponse(status_code=503, content=core.AUTHENTICATION_UNAVAILABLE)
    core.logger.info("OIDC login completed", extra={"principal_subject": principal.subject})
    # The destination was validated and stored when the attempt began; it is
    # never re-read from this request.
    response = RedirectResponse(pending.next, status_code=302)
    response.set_cookie(
        core.SESSION_COOKIE,
        session_id,
        max_age=core.SESSION_ABSOLUTE_TIMEOUT_S,
        path="/",
        secure=True,
        httponly=True,
        samesite="strict",
    )
    _clear_login_state_cookie(response)
    return response


def _end_session_url(config: core.OidcLoginConfig) -> str | None:
    """The provider's RP-initiated logout URL, or None when it has none.

    Discovery is best-effort: logout is local and must succeed even when the
    provider is unreachable.
    """
    try:
        return core._discovery(config).get("end_session_endpoint")
    except core.OidcLoginError:
        core.logger.warning(
            "OIDC logout metadata unavailable", extra={"reason": "discovery_failed"}
        )
        return None


def _origin(url: str) -> str:
    """The ``scheme://netloc`` of ``url``, without a path or query."""
    parts = urllib.parse.urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def _post_logout_url(config: core.OidcLoginConfig, end_session_url: str) -> str:
    """The end-session URL with the client and the site root to return to.

    The return target is the origin of the configured redirect URI, never
    anything from the request, and no ID token travels in the URL.
    """
    return _with_query(
        end_session_url,
        {
            "client_id": config.client_id,
            "post_logout_redirect_uri": f"{_origin(config.redirect_uri)}/",
        },
    )


def _post_logout_form(
    config: core.OidcLoginConfig, end_session_url: str, id_token: str
) -> HTMLResponse:
    """A page that POSTs the RP-initiated logout, with the ID token in its body.

    OpenID Connect RP-Initiated Logout 1.0 lets the request travel as a form
    ``POST``, so the hint never appears in a URL. The provider then does not ask
    the user to confirm. The page is one-shot: it is served after the session is
    gone, is not cacheable, and its script runs only under this response's nonce.
    The form-action source list names the provider too, because the browser also
    checks the provider's redirect back to ``post_logout_redirect_uri``.
    """
    nonce = secrets.token_urlsafe(16)
    idp_origin = _origin(end_session_url)
    site_origin = _origin(config.redirect_uri)
    fields = {
        "id_token_hint": id_token,
        "client_id": config.client_id,
        "post_logout_redirect_uri": f"{site_origin}/",
    }
    inputs = "".join(
        f'<input type="hidden" name="{html.escape(name, quote=True)}" '
        f'value="{html.escape(value, quote=True)}">'
        for name, value in fields.items()
    )
    body = (
        "<!DOCTYPE html>"
        '<html lang="en"><head><meta charset="utf-8"><title>Signing out</title></head>'
        "<body>"
        f'<form method="post" action="{html.escape(end_session_url, quote=True)}">'
        f"{inputs}"
        '<button type="submit">Continue signing out</button>'
        "</form>"
        f'<script nonce="{nonce}">document.forms[0].submit()</script>'
        "</body></html>"
    )
    response = HTMLResponse(body)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Content-Security-Policy"] = (
        "default-src 'none'; "
        f"script-src 'nonce-{nonce}'; "
        f"form-action {idp_origin} {site_origin}; "
        "frame-ancestors 'none'; base-uri 'none'"
    )
    return response


def _end_session(
    config: core.OidcLoginConfig, request: Request, *, as_json: bool
) -> Response:
    """End this browser's session, clear its cookie, and answer the caller.

    The local session is ended first, so it is gone whether or not the provider
    can be reached. A browser (``GET``) is then sent to the provider's
    end-session endpoint so its SSO session ends too, else the next login would
    complete silently; with no endpoint it goes to ``/``. When the session kept
    its ID token, the browser gets a form ``POST`` carrying it as
    ``id_token_hint`` instead, so the provider does not ask the user to confirm.
    The deletion is what
    makes the call effective:
    replaying the cookie afterwards resolves to no session. It sits outside the
    middleware's ``/api/`` same-origin check, but a cross-site request cannot
    reach it either - ``SameSite=Strict`` withholds the cookie. ``as_json`` adds
    the provider's end-session URL for the UI to follow.
    """
    session_id = request.cookies.get(core.SESSION_COOKIE) or ""
    try:
        session = core.session_store().delete(session_id) if session_id else None
    except Exception as exc:  # noqa: BLE001 - sign-out must clear the cookie whatever the store does
        core.logger.warning(
            "session store unavailable", extra={"error_type": type(exc).__name__}
        )
        session = None
    core.logger.info(
        "OIDC logout completed",
        extra={"principal_subject": session.principal.subject if session else None},
    )
    end_session_url = _end_session_url(config)
    response: Response
    if as_json:
        response = JSONResponse({"end_session_url": end_session_url})
    elif end_session_url and session is not None and session.id_token:
        response = _post_logout_form(config, end_session_url, session.id_token)
    else:
        target = _post_logout_url(config, end_session_url) if end_session_url else "/"
        response = RedirectResponse(target, status_code=302)
    response.delete_cookie(
        core.SESSION_COOKIE, path="/", secure=True, httponly=True, samesite="strict"
    )
    return response


def mount_auth_routes(app: FastAPI, config: core.OidcLoginConfig) -> None:
    """Register the ``/auth`` routes when login is enabled.

    Disabled login registers nothing at all, so an unconfigured dashboard has
    no ``/auth`` surface to probe.
    """
    if not config.enabled:
        return
    # Resolve the session store before anything is mounted, so a bad store
    # setting stops start-up rather than failing the first sign-in.
    try:
        core.session_store()
    except PluginError as exc:
        raise core.OidcLoginConfigError(f"OIDC login misconfigured: {exc}") from None

    @app.get("/auth/status")
    def status() -> dict[str, bool]:  # pragma: no cover - via TestClient
        """Tell an unauthenticated browser that login is available here.

        The UI probes this after a ``401`` to decide whether to send the user
        through login. It answers without authentication on purpose: the caller
        is, by definition, not logged in yet. It exists only when login is
        configured, so shared-secret mode answers ``404`` and the UI does not
        redirect.
        """
        return {"login": True}

    @app.get("/auth/login")
    def login(request: Request) -> Response:  # pragma: no cover - via TestClient
        return _begin_login(config, request)

    @app.get("/auth/callback")
    def callback(request: Request) -> Response:  # pragma: no cover - ditto
        return _finish_login(config, request)

    @app.get("/auth/logout")
    def logout(request: Request) -> Response:  # pragma: no cover - ditto
        return _end_session(config, request, as_json=False)

    @app.post("/auth/logout")
    def logout_post(request: Request) -> Response:  # pragma: no cover - ditto
        return _end_session(config, request, as_json=True)
