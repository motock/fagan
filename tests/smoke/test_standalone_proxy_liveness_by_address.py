"""The standalone proxy answers a client that connects by address with liveness only.

An AWS application load balancer re-encrypts to the proxy on port 8443, does not
verify its certificate, may send no server name, and sends health checks with the
target address as ``Host``. ``deploy/standalone/Caddyfile`` therefore has:

* a global ``default_sni`` so a handshake with no server name gets the public
  name's certificate, and
* a catch-all site for any other ``Host`` that answers ``GET /livez`` only, by
  the same upstream the named sites use, and refuses everything else with 404.

The static tests read the Caddyfile as text. The Docker tests run the pinned
Caddy image with this Caddyfile and a stub upstream on a private network; they
are marked ``docker`` and skip when no Docker daemon answers.
"""

from __future__ import annotations

import http.client
import re
import shutil
import socket
import ssl
import subprocess
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
CADDYFILE = REPO_ROOT / "deploy" / "standalone" / "Caddyfile"
COMPOSE_FILE = REPO_ROOT / "deploy" / "standalone" / "compose.yaml"
STUB_IMAGE = "python:3.12-alpine"
PUBLIC_HOSTNAME = "public.test"
ADDRESS_HOST = "10.0.1.23:443"
LIVENESS_BODY = b'{"live":true}'

# Paths a client that connects by address must not reach. Each answers 404 with
# an empty body: the console, API, MCP, identity and callback routes all live
# behind the named hostname only.
REFUSED_BY_ADDRESS = [
    "/",
    "/api/health",
    "/mcp",
    "/.well-known/oauth-protected-resource",
    "/realms/pipeline",
    "/resources/x",
    "/agent-callback/v1/done",
    "/no-such-thing",
    "/livez/",
]


def _caddyfile_text() -> str:
    return CADDYFILE.read_text(encoding="utf-8")


def _pinned_proxy_image() -> str:
    """The Caddy image the standalone compose file pins: the one the proxy runs."""
    for line in COMPOSE_FILE.read_text(encoding="utf-8").splitlines():
        if line.startswith("    image: caddy:"):
            return line.removeprefix("    image: ")
    raise AssertionError("deploy/standalone/compose.yaml pins no caddy image")


PROXY_IMAGE = _pinned_proxy_image()


def _block_body(text: str, opener: str) -> str:
    """Lines after the line equal to ``opener``, up to the first line that is exactly ``}``.

    Line-based on purpose: a regex that scans for the closing brace across
    repeated comment or line groups backtracks badly (CodeQL ``py/redos``).
    """
    lines = text.splitlines()
    assert opener in lines, f"no block opened by {opener!r}"
    body: list[str] = []
    for line in lines[lines.index(opener) + 1 :]:
        if line == "}":
            return "\n".join(body) + "\n"
        body.append(line)
    raise AssertionError(f"block opened by {opener!r} is never closed")


def _catch_all_block(text: str) -> str:
    return _block_body(text, ":8443 {")


def _named_block(text: str, address: str) -> str:
    return _block_body(text, f"{address} {{")


def _global_block(text: str) -> str:
    # The global options block is the first line that is exactly `{`; the
    # comment header above it is skipped.
    return _block_body(text, "{")


# ---------------------------------------------------------------------------
# Static contract (no Docker)
# ---------------------------------------------------------------------------


def test_should_give_the_public_name_certificate_to_a_handshake_without_sni() -> None:
    assert "default_sni {$PUBLIC_HOSTNAME}" in _global_block(_caddyfile_text())


def test_should_keep_the_admin_api_off() -> None:
    assert re.search(
        r"^\s*admin off\s*$", _global_block(_caddyfile_text()), re.MULTILINE
    )


def test_should_answer_only_get_liveness_on_the_catch_all_site() -> None:
    block = _catch_all_block(_caddyfile_text())

    assert "method GET" in block
    assert "path /livez" in block
    assert "reverse_proxy pipeline:8000" in block
    assert "respond 404" in block


def test_should_use_the_same_upstream_settings_for_catch_all_liveness_as_the_named_sites() -> (
    None
):
    block = _catch_all_block(_caddyfile_text())

    assert "lb_try_duration 60s" in block
    assert "lb_try_interval 250ms" in block


def test_should_not_import_the_routes_snippet_on_the_catch_all_site() -> None:
    assert "import routes" not in _catch_all_block(_caddyfile_text())


def test_should_keep_importing_the_routes_snippet_on_both_named_sites() -> None:
    text = _caddyfile_text()

    assert "import routes" in _named_block(text, "{$PUBLIC_HOSTNAME}:8443")
    assert "import routes" in _named_block(text, "proxy:8443")


def test_should_terminate_tls_on_the_catch_all_site() -> None:
    assert "tls internal" in _catch_all_block(_caddyfile_text())


def test_should_declare_no_plain_http_site_address() -> None:
    text = _caddyfile_text()

    assert not re.search(r"^http://", text, re.MULTILINE)
    assert not re.search(r"^:80\b", text, re.MULTILINE)


def test_should_read_only_the_existing_environment_variables() -> None:
    names = set(re.findall(r"\{\$([A-Z_]+)(?::[^}]*)?\}", _caddyfile_text()))

    assert names == {"PUBLIC_HOSTNAME", "CADDY_TLS"}


# ---------------------------------------------------------------------------
# Real Caddy (Docker; marked ``docker``, skipped when no daemon answers)
# ---------------------------------------------------------------------------

STUB_UPSTREAM = '''\
"""Stub pipeline: /livez answers the status in /stub/status, anything else 200."""
import http.server
import pathlib
import threading

STATUS = pathlib.Path("/stub/status")


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/livez"):
            code = int(STATUS.read_text().strip()) if STATUS.exists() else 200
            body = b'{"live":true}'
        else:
            code, body = 200, b"upstream"
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_POST = do_GET

    def log_message(self, *args):
        pass


def serve(port):
    http.server.ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()


for port in (8000, 8080):
    threading.Thread(target=serve, args=(port,), daemon=True).start()
threading.Event().wait()
'''


def _docker_usable() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        probe = subprocess.run(
            ["docker", "info"], capture_output=True, text=True, timeout=10, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return probe.returncode == 0


def _docker(*args: str) -> str:
    result = subprocess.run(
        ["docker", *args], capture_output=True, text=True, timeout=300, check=False
    )
    assert result.returncode == 0, f"docker {args[0]} failed: {result.stderr}"
    return result.stdout.strip()


def _insecure_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


class _Connection(http.client.HTTPSConnection):
    """HTTPS to 127.0.0.1 with a chosen SNI; ``sni=None`` sends no server name."""

    def __init__(self, port: int, sni: str | None, timeout: float) -> None:
        super().__init__(
            "127.0.0.1", port, timeout=timeout, context=_insecure_context()
        )
        self._sni = sni

    def connect(self) -> None:
        raw = socket.create_connection((self.host, self.port), self.timeout)
        self.sock = self._context.wrap_socket(raw, server_hostname=self._sni)


def _request(
    port: int, sni: str | None, host: str, method: str, path: str, timeout: float = 90
) -> tuple[int, bytes]:
    conn = _Connection(port, sni, timeout)
    try:
        conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        conn.putheader("Host", host)
        conn.endheaders()
        response = conn.getresponse()
        return response.status, response.read()
    finally:
        conn.close()


def _status_or_none(
    port: int, sni: str | None, host: str, method: str, path: str, timeout: float
) -> int | None:
    """The status, or ``None`` when the request timed out or the connection dropped."""
    try:
        return _request(port, sni, host, method, path, timeout)[0]
    except (OSError, http.client.HTTPException):
        return None


def _peer_certificate(port: int, sni: str | None) -> bytes:
    conn = _Connection(port, sni, timeout=30)
    try:
        conn.connect()
        assert conn.sock is not None
        return conn.sock.getpeercert(binary_form=True)
    finally:
        conn.close()


def _livez_answers_200(port: int) -> bool:
    try:
        return (
            _request(port, PUBLIC_HOSTNAME, PUBLIC_HOSTNAME, "GET", "/livez", 5)[0]
            == 200
        )
    except (OSError, http.client.HTTPException):
        return False


def _wait_until(check: Callable[[], bool], timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < deadline, f"not ready after {timeout}s"
        time.sleep(0.5)


@dataclass
class Stack:
    port: int
    stub_dir: Path
    stub_name: str


@pytest.fixture(scope="session")
def pulled_images() -> None:
    """Pull both images once, so `docker run` output is not mixed with pull notices."""
    if not _docker_usable():
        pytest.skip("docker daemon is not reachable (docker info failed)")
    _docker("pull", PROXY_IMAGE)
    _docker("pull", STUB_IMAGE)


@contextmanager
def _running_stack(tmp_path: Path) -> Iterator[Stack]:
    """Caddy (pinned image, real Caddyfile) on a private network with a stub upstream."""
    suffix = uuid.uuid4().hex[:10]
    network = f"lbh01-net-{suffix}"
    stub_name = f"lbh01-stub-{suffix}"
    proxy_name = f"lbh01-proxy-{suffix}"
    stub_dir = tmp_path / "stub"
    stub_dir.mkdir()
    (stub_dir / "stub.py").write_text(STUB_UPSTREAM, encoding="utf-8")
    (stub_dir / "status").write_text("200", encoding="utf-8")
    _docker("network", "create", network)
    try:
        _docker(
            "run",
            "-d",
            "--name",
            stub_name,
            "--network",
            network,
            "--network-alias",
            "pipeline",
            "--network-alias",
            "keycloak",
            "-v",
            f"{stub_dir}:/stub:ro",
            STUB_IMAGE,
            "python",
            "-I",
            "/stub/stub.py",
        )
        _docker(
            "run",
            "-d",
            "--name",
            proxy_name,
            "--network",
            network,
            "--network-alias",
            "proxy",
            "-e",
            f"PUBLIC_HOSTNAME={PUBLIC_HOSTNAME}",
            "-e",
            "CADDY_TLS=internal",
            "-p",
            "127.0.0.1::8443",
            "-v",
            f"{CADDYFILE}:/etc/caddy/Caddyfile:ro",
            PROXY_IMAGE,
            "caddy",
            "run",
            "--config",
            "/etc/caddy/Caddyfile",
            "--adapter",
            "caddyfile",
        )
        mapping = _docker("port", proxy_name, "8443/tcp").splitlines()[0]
        port = int(mapping.rsplit(":", 1)[1])
        stack = Stack(port=port, stub_dir=stub_dir, stub_name=stub_name)
        _wait_until(lambda: _livez_answers_200(port), timeout=90)
        yield stack
    finally:
        subprocess.run(
            ["docker", "rm", "-f", proxy_name, stub_name],
            capture_output=True,
            check=False,
        )
        subprocess.run(
            ["docker", "network", "rm", network], capture_output=True, check=False
        )


@pytest.fixture(scope="module")
def stack(
    tmp_path_factory: pytest.TempPathFactory, pulled_images: None
) -> Iterator[Stack]:
    with _running_stack(tmp_path_factory.mktemp("liveness")) as running:
        yield running


@pytest.mark.docker
def test_should_validate_the_caddyfile_with_the_pinned_image(
    pulled_images: None,
) -> None:
    result = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "-e",
            f"PUBLIC_HOSTNAME={PUBLIC_HOSTNAME}",
            "-e",
            "CADDY_TLS=internal",
            "-v",
            f"{CADDYFILE}:/etc/caddy/Caddyfile:ro",
            PROXY_IMAGE,
            "caddy",
            "validate",
            "--config",
            "/etc/caddy/Caddyfile",
            "--adapter",
            "caddyfile",
        ],
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.docker
def test_should_complete_a_handshake_with_no_server_name(stack: Stack) -> None:
    no_sni = _peer_certificate(stack.port, None)

    assert no_sni == _peer_certificate(stack.port, PUBLIC_HOSTNAME)


@pytest.mark.docker
def test_should_answer_liveness_for_an_address_host(stack: Stack) -> None:
    assert _request(stack.port, None, ADDRESS_HOST, "GET", "/livez") == (
        200,
        LIVENESS_BODY,
    )


@pytest.mark.docker
def test_should_accept_a_query_string_on_liveness_for_an_address_host(
    stack: Stack,
) -> None:
    assert _request(stack.port, None, ADDRESS_HOST, "GET", "/livez?x=1") == (
        200,
        LIVENESS_BODY,
    )


@pytest.mark.docker
def test_should_relay_the_upstream_503_on_liveness_for_an_address_host(
    stack: Stack,
) -> None:
    (stack.stub_dir / "status").write_text("503", encoding="utf-8")
    try:
        status, _ = _request(stack.port, None, ADDRESS_HOST, "GET", "/livez")
    finally:
        (stack.stub_dir / "status").write_text("200", encoding="utf-8")

    assert status == 503


@pytest.mark.docker
@pytest.mark.parametrize("path", REFUSED_BY_ADDRESS)
def test_should_refuse_every_other_path_for_an_address_host(
    stack: Stack, path: str
) -> None:
    assert _request(stack.port, None, ADDRESS_HOST, "GET", path) == (404, b"")


@pytest.mark.docker
def test_should_refuse_post_to_liveness_for_an_address_host(stack: Stack) -> None:
    assert _request(stack.port, None, ADDRESS_HOST, "POST", "/livez") == (404, b"")


@pytest.mark.docker
def test_should_still_serve_the_console_on_the_public_name(stack: Stack) -> None:
    assert _request(stack.port, PUBLIC_HOSTNAME, PUBLIC_HOSTNAME, "GET", "/") == (
        200,
        b"upstream",
    )


@pytest.mark.docker
def test_should_still_serve_liveness_on_the_public_name(stack: Stack) -> None:
    assert _request(stack.port, PUBLIC_HOSTNAME, PUBLIC_HOSTNAME, "GET", "/livez") == (
        200,
        LIVENESS_BODY,
    )


@pytest.mark.docker
def test_should_not_answer_200_for_liveness_when_the_upstream_is_down(
    tmp_path: Path, pulled_images: None
) -> None:
    """Runs its own stack: it kills the upstream, which the shared stack must keep.

    The catch-all keeps `lb_try_duration 60s`, so Caddy holds the request while
    the upstream is gone instead of answering at once. A client timeout, a 502
    and a 503 all count as "not alive"; only a 200 fails.
    """
    with _running_stack(tmp_path) as running:
        _docker("kill", running.stub_name)

        status = _status_or_none(
            running.port, None, ADDRESS_HOST, "GET", "/livez", timeout=5
        )

    assert status != 200
