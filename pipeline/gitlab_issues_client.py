"""GitLab REST client for the GitLab Issues intake.

The API origin is the team's ``gitlab_base_url`` (default ``https://gitlab.com``),
a value a tenant controls, so it is checked before any request: it must be a
bare https origin whose ``host[:port]`` is on the operator's
``PIPELINE_REPO_URL_HOSTS`` allow-list.

Every request is pinned to the address the origin resolves to on that call,
and that address must be public. A ``host[:port]`` listed in
``PIPELINE_FORGE_CA_HOSTS`` may resolve to a private address; its connections
then verify against the operator's CA bundle. Redirects are never followed.

The token comes from a zero-argument ``token_source`` called once per request,
so it is never stored on the client, logged, or put in an exception. Issue
titles, bodies and notes are untrusted input and nothing here logs them.

Argument errors (a malformed origin, project path, label or issue id) raise
``ValueError`` or ``TypeError`` before any request. Failures from GitLab or the
network raise :class:`GitLabIssuesError`, whose message carries the kind and
HTTP status only.
"""

from __future__ import annotations

import logging
import os
import re
import ssl
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from app.credentials import (
    CredentialError,
    CredentialMissing,
    CredentialRef,
    resolve_for_injection,
)
from app.outbound_guard import PinnedTransport, resolve_public_address
from pipeline.forge_auth import DEFAULT_GITLAB_ORIGIN, parse_gitlab_origin
from pipeline.forge_ca import ca_hosts, glab_cert_bundle
from pipeline.repo_clone import allowed_hosts
from pipeline.secret_refs import SecretRefError, parse_ref
from pipeline.settings_registry import GITHUB_ISSUE_LABEL_RE

_LOGGER = logging.getLogger("pipeline.gitlab_issues_client")

API_PATH = "/api/v4/projects"
ERROR_KINDS = ("auth", "not_found", "rate_limited", "unavailable", "invalid")
TIMEOUT_SECONDS = 10.0
MAX_LIST_RESULTS = 100
FORGE_TOKEN_NAME = "gitlab_token"
ORIGIN_NAME = "gitlab_base_url"
TOKEN_NAME_PREFIX = "gitlab-issues"
# Labels the intake has already handled; excluded in the query, not filtered here.
EXCLUDED_LABELS = ("fagan-planned", "fagan-intake-failed")
_NAME_RE = re.compile(r"[A-Za-z0-9._-]+")
_DEFAULT_PORT = "443"

TokenSource = Callable[[], str | None]
TransportFactory = Callable[[str, str, Path | None], httpx.BaseTransport]


class GitLabIssuesError(Exception):
    """A GitLab request failed. ``kind`` is one of :data:`ERROR_KINDS`."""

    def __init__(self, kind: str, status: int | None = None) -> None:
        if kind not in ERROR_KINDS:
            raise ValueError("unknown GitLab Issues error kind")
        self.kind = kind
        self.status = status
        detail = f" (HTTP {status})" if status is not None else ""
        super().__init__(f"GitLab Issues request failed: {kind}{detail}")


class _CAPinnedTransport(PinnedTransport):
    """The pinned transport, verifying against the operator's CA bundle only."""

    def __init__(self, address: str, hostname: str, bundle: Path) -> None:
        # PinnedTransport.__init__ takes no TLS options, so this sets the pool
        # up directly with the bundle as the verify roots, then the pin.
        httpx.HTTPTransport.__init__(
            self, verify=ssl.create_default_context(cafile=str(bundle))
        )
        self._address = address
        self._hostname = hostname


def _default_transport(
    address: str, hostname: str, bundle: Path | None
) -> httpx.BaseTransport:
    if bundle is None:
        return PinnedTransport(address, hostname)
    return _CAPinnedTransport(address, hostname, bundle)


def _error(
    operation: str,
    kind: str,
    status: int | None = None,
    error_type: str | None = None,
) -> GitLabIssuesError:
    """Log the failure's identifiers and return the error to raise."""
    _LOGGER.warning(
        "gitlab issues request failed",
        extra={
            "gitlab_operation": operation,
            "error_kind": kind,
            "http_status": status,
            "error_type": error_type,
        },
    )
    return GitLabIssuesError(kind, status)


def _is_rate_limited(headers: httpx.Headers) -> bool:
    return headers.get("RateLimit-Remaining") == "0" or "Retry-After" in headers


def _kind_for_response(response: httpx.Response) -> str:
    status = response.status_code
    # GitLab answers 403 for a rate limit as well as a bad token; the headers tell them apart.
    if status == 429 or (status == 403 and _is_rate_limited(response.headers)):
        return "rate_limited"
    if status in (401, 403):
        return "auth"
    if status == 404:
        return "not_found"
    if status >= 500:
        return "unavailable"
    return "invalid"


def _is_name(value: str) -> bool:
    return (
        _NAME_RE.fullmatch(value) is not None
        and ".." not in value
        and value.strip(".") != ""
    )


def _is_project_path(value: object) -> bool:
    if not isinstance(value, str):
        return False
    parts = value.split("/")
    return len(parts) == 2 and all(_is_name(part) for part in parts)


def _is_label(value: object) -> bool:
    return (
        isinstance(value, str)
        and GITHUB_ISSUE_LABEL_RE.fullmatch(value) is not None
        and value.strip(".") != ""
    )


def _check_id(value: object, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{what} must be a positive integer")
    return value


def _check_limit(max_results: object) -> int:
    if (
        isinstance(max_results, bool)
        or not isinstance(max_results, int)
        or not 1 <= max_results <= MAX_LIST_RESULTS
    ):
        raise ValueError("max_results must be between 1 and 100")
    return max_results


def _check_labels(labels: object) -> list[str]:
    if not isinstance(labels, (list, tuple)) or not all(
        _is_label(label) for label in labels
    ):
        raise ValueError("labels must be a list of plain label names")
    return list(labels)


def _is_https_link(value: object) -> bool:
    if not isinstance(value, str) or not value.isprintable() or " " in value:
        return False
    try:
        parts = urlsplit(value)
    except ValueError:
        return False
    return parts.scheme == "https" and bool(parts.hostname) and "@" not in parts.netloc


def _parse(response: httpx.Response, operation: str) -> Any:
    try:
        return response.json()
    except ValueError:
        raise _error(operation, "invalid", response.status_code) from None


def _objects(data: Any, operation: str, status: int) -> list[dict[str, Any]]:
    if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
        raise _error(operation, "invalid", status)
    return data


def _ca_host_keys(environ: Mapping[str, str]) -> frozenset[str]:
    """The ``PIPELINE_FORGE_CA_HOSTS`` entries, with a ``:443`` suffix dropped."""
    return frozenset(
        entry.removesuffix(f":{_DEFAULT_PORT}") for entry in ca_hosts(environ)
    )


class GitLabIssuesClient:
    """Read and write the GitLab issues a team's plans map onto."""

    def __init__(
        self,
        origin: str,
        project_path: str,
        token_source: TokenSource,
        *,
        environ: Mapping[str, str] | None = None,
        transport_factory: TransportFactory | None = None,
    ) -> None:
        env = os.environ if environ is None else environ
        resolved = parse_gitlab_origin(origin)
        if resolved is None:
            raise ValueError("GitLab origin must be a bare https://<host>[:port] URL")
        netloc = resolved.removeprefix("https://")
        if netloc not in allowed_hosts(env):
            raise ValueError("GitLab origin host is not on PIPELINE_REPO_URL_HOSTS")
        if not _is_project_path(project_path):
            raise ValueError("GitLab project path must be <group>/<project>")
        if not callable(token_source):
            raise TypeError("token_source must be callable")
        self._origin = resolved
        self._hostname = urlsplit(resolved).hostname or ""
        self._trusted_private = netloc in _ca_host_keys(env)
        self._environ = env
        self._project_root = f"{API_PATH}/{quote(project_path, safe='')}"
        self._token_source = token_source
        self._transport_factory = transport_factory or _default_transport

    def _token(self, operation: str) -> str:
        try:
            token = self._token_source()
        except CredentialError:
            raise _error(operation, "auth") from None
        if not token:
            raise _error(operation, "auth")
        return token

    def _pinned(self, operation: str) -> tuple[str, Path | None]:
        """Resolve the origin now; return the address to pin and the CA bundle, if any."""
        bundle: Path | None = None
        if self._trusted_private:
            try:
                bundle = glab_cert_bundle(self._environ)
            except (OSError, ValueError) as exc:
                raise _error(
                    operation, "unavailable", error_type=type(exc).__name__
                ) from None
            if bundle is None:
                raise _error(operation, "unavailable")
        address = resolve_public_address(
            self._origin, allow_private=self._trusted_private
        )
        if address is None:
            raise _error(operation, "unavailable")
        return address, bundle

    def _request(
        self,
        method: str,
        path: str,
        operation: str,
        json_body: Any = None,
        params: dict[str, Any] | None = None,
    ) -> httpx.Response:
        token = self._token(operation)
        address, bundle = self._pinned(operation)
        headers = {"PRIVATE-TOKEN": token, "Accept": "application/json"}
        try:
            with httpx.Client(
                transport=self._transport_factory(address, self._hostname, bundle),
                timeout=TIMEOUT_SECONDS,
                follow_redirects=False,
            ) as client:
                response = client.request(
                    method,
                    f"{self._origin}{self._project_root}{path}",
                    headers=headers,
                    json=json_body,
                    params=params,
                )
        except httpx.TransportError as exc:
            raise _error(
                operation, "unavailable", error_type=type(exc).__name__
            ) from None
        if not response.is_success:
            raise _error(
                operation, _kind_for_response(response), response.status_code
            ) from None
        return response

    def list_open_issues(self, label: str, max_results: int) -> list[dict[str, Any]]:
        """Return up to ``max_results`` opened issues carrying ``label``, oldest first.

        Issues carrying an intake label in :data:`EXCLUDED_LABELS` are left out
        by the query itself.
        """
        if not _is_label(label):
            raise ValueError("label must be a plain label name")
        limit = _check_limit(max_results)
        params = {
            "state": "opened",
            "labels": label,
            "not[labels]": ",".join(EXCLUDED_LABELS),
            "per_page": limit,
            "order_by": "created_at",
            "sort": "asc",
        }
        response = self._request("GET", "/issues", "list_open_issues", params=params)
        return _objects(
            _parse(response, "list_open_issues"),
            "list_open_issues",
            response.status_code,
        )

    def get_issue(self, iid: int) -> dict[str, Any]:
        """Return the raw issue document for ``iid``."""
        iid = _check_id(iid, "issue iid")
        response = self._request("GET", f"/issues/{iid}", "get_issue")
        data = _parse(response, "get_issue")
        if not isinstance(data, dict):
            raise _error("get_issue", "invalid", response.status_code)
        return data

    def add_labels(self, iid: int, labels: Sequence[str]) -> None:
        """Add ``labels`` to the issue without removing existing ones."""
        iid = _check_id(iid, "issue iid")
        names = _check_labels(labels)
        if not names:
            return
        body = {"add_labels": ",".join(names)}
        self._request("PUT", f"/issues/{iid}", "add_labels", body)

    def remove_label(self, iid: int, label: str) -> None:
        """Remove ``label`` from the issue."""
        iid = _check_id(iid, "issue iid")
        if not _is_label(label):
            raise ValueError("label must be a plain label name")
        self._request("PUT", f"/issues/{iid}", "remove_label", {"remove_labels": label})

    def add_note(self, iid: int, text: str, link: str | None = None) -> int:
        """Add a note to the issue and return the new note's id.

        ``link`` is appended as its own paragraph and must be a plain https URL.
        """
        iid = _check_id(iid, "issue iid")
        if not isinstance(text, str):
            raise TypeError("note text must be a string")
        body = text
        if link is not None:
            if not _is_https_link(link):
                raise ValueError("note link must be a plain https URL")
            body = f"{text}\n\n{link}"
        response = self._request(
            "POST", f"/issues/{iid}/notes", "add_note", {"body": body}
        )
        data = _parse(response, "add_note")
        note_id = data.get("id") if isinstance(data, dict) else None
        if isinstance(note_id, bool) or not isinstance(note_id, int):
            raise _error("add_note", "invalid", response.status_code)
        return note_id

    def update_note(self, iid: int, note_id: int, text: str) -> None:
        """Replace the text of an existing note on the issue."""
        iid = _check_id(iid, "issue iid")
        note_id = _check_id(note_id, "note id")
        if not isinstance(text, str):
            raise TypeError("note text must be a string")
        self._request(
            "PUT", f"/issues/{iid}/notes/{note_id}", "update_note", {"body": text}
        )

    def list_notes(self, iid: int, max_results: int) -> list[dict[str, Any]]:
        """Return up to ``max_results`` user notes on the issue, oldest first.

        System notes (label changes, assignments and the like) are dropped, so
        the page may hold fewer than ``max_results`` entries.
        """
        iid = _check_id(iid, "issue iid")
        limit = _check_limit(max_results)
        params = {"per_page": limit, "order_by": "created_at", "sort": "asc"}
        response = self._request(
            "GET", f"/issues/{iid}/notes", "list_notes", params=params
        )
        notes = _objects(
            _parse(response, "list_notes"), "list_notes", response.status_code
        )
        return [note for note in notes if not note.get("system")]


def token_source_for(namespace: str, token_ref: str) -> TokenSource:
    """Return the zero-argument token source for a team's ``gitlab_issues`` setting.

    An empty ``token_ref`` reads the namespace's forge ``gitlab_token``. Any
    other value must be a ``secret://`` reference whose name starts with
    ``gitlab-issues``, so this integration cannot read an arbitrary secret.
    Refusals name the rule only, never the reference.
    """
    if token_ref == "":
        ref = CredentialRef("forge", FORGE_TOKEN_NAME, namespace=namespace)

        def forge_token() -> str | None:
            try:
                return resolve_for_injection(ref)
            except CredentialMissing:
                return None

        return forge_token
    try:
        parsed = parse_ref(token_ref)
    except SecretRefError:
        raise ValueError("GitLab Issues token must be a secret:// reference") from None
    if not parsed.name.lower().startswith(TOKEN_NAME_PREFIX):
        raise ValueError("GitLab Issues token name must start with gitlab-issues")
    ref = CredentialRef("secret", f"{parsed.provider}/{parsed.name}")
    return lambda: resolve_for_injection(ref)


def origin_for(namespace: str) -> str:
    """Return the team's GitLab origin: its ``gitlab_base_url``, else gitlab.com.

    The value is not parsed here; :class:`GitLabIssuesClient` refuses anything
    that is not a bare https origin on the allow-list.
    """
    ref = CredentialRef("forge", ORIGIN_NAME, namespace=namespace)
    try:
        value = resolve_for_injection(ref)
    except CredentialMissing:
        return DEFAULT_GITLAB_ORIGIN
    return DEFAULT_GITLAB_ORIGIN if value is None else value
