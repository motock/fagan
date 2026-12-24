"""Operator upstream options for the standalone proxy's pipeline routes.

``deploy/standalone/Caddyfile`` imports ``/etc/caddy/upstream-options/mcp-*.caddy``
into the MCP upstream block and ``dashboard-*.caddy`` into both dashboard upstream
blocks. An empty directory adapts to the same routes as before; a file adds a second
upstream, a selection policy and an active health check to the block it is imported
into. A file that does not parse stops ``caddy adapt``, so the proxy does not start.

The ``(routes)`` snippet is imported into two sites, so the adapted JSON holds two MCP
handlers, two keycloak handlers and three dashboard handlers (two from the snippet and
one under ``@livez`` in the ``:8443`` site). Handlers are grouped by the dial of their
first upstream and every assertion compares the whole group.

These tests run ``caddy adapt`` in the pinned Caddy image with ``--network none`` and
read the adapted JSON. They are marked ``docker`` and skip when no Docker daemon
answers.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
CADDYFILE = REPO_ROOT / "deploy" / "standalone" / "Caddyfile"
PROXY_IMAGE = "caddy:2.11.9-alpine"
PUBLIC_HOSTNAME = "public.test"
MCP_UPSTREAM = "pipeline:8080"
DASHBOARD_UPSTREAM = "pipeline:8000"
KEYCLOAK_UPSTREAM = "keycloak:8080"

DASHBOARD_SECOND = """\
to pipeline-b:8000
lb_policy first
health_uri /readyz
health_interval 10s
health_headers {
	Host localhost
}
"""

MCP_SECOND = """\
to pipeline-b:8080
lb_policy first
health_uri /readyz
health_port 8000
"""

pytestmark = pytest.mark.docker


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


@pytest.fixture(scope="session")
def pulled_image() -> None:
    """Pull the proxy image once, so each `docker run` output holds only Caddy's."""
    if not _docker_usable():
        pytest.skip("docker daemon is not reachable (docker info failed)")
    subprocess.run(["docker", "pull", PROXY_IMAGE], capture_output=True, check=True)


@pytest.fixture
def options_dir(tmp_path: Path) -> Path:
    """An empty directory to mount as /etc/caddy/upstream-options."""
    directory = tmp_path / "upstream-options"
    directory.mkdir()
    return directory


def _adapt(tmp_path: Path, options: Path) -> subprocess.CompletedProcess[str]:
    """Run ``caddy adapt`` on the real Caddyfile with the given option files mounted."""
    extra_routes = tmp_path / "extra-routes"
    extra_routes.mkdir(exist_ok=True)
    return subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "-e",
            f"PUBLIC_HOSTNAME={PUBLIC_HOSTNAME}",
            "-e",
            "CADDY_TLS=internal",
            "-v",
            f"{CADDYFILE}:/etc/caddy/Caddyfile:ro",
            "-v",
            f"{extra_routes}:/etc/caddy/extra-routes:ro",
            "-v",
            f"{options}:/etc/caddy/upstream-options:ro",
            PROXY_IMAGE,
            "caddy",
            "adapt",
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


def _adapted(result: subprocess.CompletedProcess[str]) -> dict:
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _reverse_proxy_handlers(node: object) -> Iterator[dict]:
    """Every ``reverse_proxy`` handler anywhere in the adapted JSON."""
    if isinstance(node, dict):
        if node.get("handler") == "reverse_proxy":
            yield node
        for value in node.values():
            yield from _reverse_proxy_handlers(value)
    elif isinstance(node, list):
        for item in node:
            yield from _reverse_proxy_handlers(item)


def _dials(handler: dict) -> list[str]:
    return [up["dial"] for up in handler["upstreams"]]


def _handlers_led_by(config: dict, dial: str) -> list[dict]:
    """The handlers whose first upstream dials ``dial``: one group per pipeline route."""
    return [
        handler
        for handler in _reverse_proxy_handlers(config)
        if _dials(handler)[:1] == [dial]
    ]


def _pipeline_handlers(config: dict) -> list[dict]:
    return _handlers_led_by(config, MCP_UPSTREAM) + _handlers_led_by(
        config, DASHBOARD_UPSTREAM
    )


def test_empty_options_dir_gives_three_dashboard_two_mcp_and_two_keycloak_handlers(
    tmp_path: Path, options_dir: Path, pulled_image: None
) -> None:
    config = _adapted(_adapt(tmp_path, options_dir))

    assert (
        len(_handlers_led_by(config, DASHBOARD_UPSTREAM)),
        len(_handlers_led_by(config, MCP_UPSTREAM)),
        len(_handlers_led_by(config, KEYCLOAK_UPSTREAM)),
    ) == (3, 2, 2)


def test_empty_options_dir_adapts_the_caddyfile(
    tmp_path: Path, options_dir: Path, pulled_image: None
) -> None:
    result = _adapt(tmp_path, options_dir)

    assert result.returncode == 0, result.stderr


def test_empty_options_dir_gives_each_pipeline_handler_one_upstream(
    tmp_path: Path, options_dir: Path, pulled_image: None
) -> None:
    config = _adapted(_adapt(tmp_path, options_dir))

    assert {len(h["upstreams"]) for h in _pipeline_handlers(config)} == {1}


def test_empty_options_dir_adds_no_health_check(
    tmp_path: Path, options_dir: Path, pulled_image: None
) -> None:
    config = _adapted(_adapt(tmp_path, options_dir))

    assert {"health_checks" in h for h in _pipeline_handlers(config)} == {False}


def test_dashboard_second_file_adds_a_second_dashboard_upstream(
    tmp_path: Path, options_dir: Path, pulled_image: None
) -> None:
    (options_dir / "dashboard-second.caddy").write_text(DASHBOARD_SECOND)

    config = _adapted(_adapt(tmp_path, options_dir))

    dashboard = _handlers_led_by(config, DASHBOARD_UPSTREAM)
    assert {tuple(_dials(h)) for h in dashboard} == {
        (DASHBOARD_UPSTREAM, "pipeline-b:8000")
    }


def test_dashboard_second_file_selects_the_first_upstream(
    tmp_path: Path, options_dir: Path, pulled_image: None
) -> None:
    (options_dir / "dashboard-second.caddy").write_text(DASHBOARD_SECOND)

    config = _adapted(_adapt(tmp_path, options_dir))

    dashboard = _handlers_led_by(config, DASHBOARD_UPSTREAM)
    assert {h["load_balancing"]["selection_policy"]["policy"] for h in dashboard} == {
        "first"
    }


def test_dashboard_second_file_adds_an_active_health_check_on_readyz(
    tmp_path: Path, options_dir: Path, pulled_image: None
) -> None:
    (options_dir / "dashboard-second.caddy").write_text(DASHBOARD_SECOND)

    config = _adapted(_adapt(tmp_path, options_dir))

    dashboard = _handlers_led_by(config, DASHBOARD_UPSTREAM)
    assert {h["health_checks"]["active"]["uri"] for h in dashboard} == {"/readyz"}


def test_dashboard_second_file_leaves_the_mcp_handlers_on_one_upstream(
    tmp_path: Path, options_dir: Path, pulled_image: None
) -> None:
    (options_dir / "dashboard-second.caddy").write_text(DASHBOARD_SECOND)

    config = _adapted(_adapt(tmp_path, options_dir))

    mcp = _handlers_led_by(config, MCP_UPSTREAM)
    assert {tuple(_dials(h)) for h in mcp} == {(MCP_UPSTREAM,)}


def test_dashboard_second_file_leaves_the_keycloak_handlers_on_one_upstream(
    tmp_path: Path, options_dir: Path, pulled_image: None
) -> None:
    (options_dir / "dashboard-second.caddy").write_text(DASHBOARD_SECOND)

    config = _adapted(_adapt(tmp_path, options_dir))

    keycloak = _handlers_led_by(config, KEYCLOAK_UPSTREAM)
    assert {tuple(_dials(h)) for h in keycloak} == {(KEYCLOAK_UPSTREAM,)}


def test_mcp_second_file_adds_a_second_mcp_upstream(
    tmp_path: Path, options_dir: Path, pulled_image: None
) -> None:
    (options_dir / "mcp-second.caddy").write_text(MCP_SECOND)

    config = _adapted(_adapt(tmp_path, options_dir))

    mcp = _handlers_led_by(config, MCP_UPSTREAM)
    assert {tuple(_dials(h)) for h in mcp} == {(MCP_UPSTREAM, "pipeline-b:8080")}


def test_mcp_second_file_health_checks_the_mcp_port_on_port_8000(
    tmp_path: Path, options_dir: Path, pulled_image: None
) -> None:
    (options_dir / "mcp-second.caddy").write_text(MCP_SECOND)

    config = _adapted(_adapt(tmp_path, options_dir))

    mcp = _handlers_led_by(config, MCP_UPSTREAM)
    assert {h["health_checks"]["active"]["port"] for h in mcp} == {8000}


def test_mcp_second_file_leaves_the_dashboard_handlers_on_one_upstream(
    tmp_path: Path, options_dir: Path, pulled_image: None
) -> None:
    (options_dir / "mcp-second.caddy").write_text(MCP_SECOND)

    config = _adapted(_adapt(tmp_path, options_dir))

    dashboard = _handlers_led_by(config, DASHBOARD_UPSTREAM)
    assert {tuple(_dials(h)) for h in dashboard} == {(DASHBOARD_UPSTREAM,)}


def test_invalid_option_file_stops_the_adapt_with_a_nonzero_exit(
    tmp_path: Path, options_dir: Path, pulled_image: None
) -> None:
    (options_dir / "dashboard-second.caddy").write_text("nonsense_directive\n")

    result = _adapt(tmp_path, options_dir)

    assert result.returncode != 0
