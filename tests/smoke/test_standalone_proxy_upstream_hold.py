"""The standalone proxy holds requests while an upstream container restarts.

Each ``reverse_proxy`` in ``deploy/standalone/Caddyfile`` retries its upstream
for ``lb_try_duration`` when it cannot connect, so a request made during a
container replacement waits instead of getting a 502. The proxy image must be
a Caddy release whose retried requests carry their bodies correctly.

The tests read the artifacts as text (PyYAML is not a dependency); no Docker.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
CADDYFILE = REPO_ROOT / "deploy" / "standalone" / "Caddyfile"
STANDALONE_COMPOSE = REPO_ROOT / "deploy" / "standalone" / "compose.yaml"
SMOKE_COMPOSE = REPO_ROOT / "deploy" / "compose.yaml"

PROXY_IMAGE = "caddy:2.11.9-alpine"
MCP_UPSTREAM = "pipeline:8080"
DASHBOARD_UPSTREAM = "pipeline:8000"
KEYCLOAK_UPSTREAM = "keycloak:8080"


def _upstream_block(caddyfile: str, upstream: str) -> str | None:
    """Body of the ``reverse_proxy <upstream> { ... }`` settings block.

    Returns None when the upstream has no settings block, including the bare
    ``reverse_proxy <upstream>`` form, or when the text does not name it.
    """
    match = re.search(
        rf"reverse_proxy\s+{re.escape(upstream)}\s*\{{([^{{}}]*)\}}", caddyfile
    )
    return match.group(1) if match else None


def _setting(block: str | None, name: str) -> str | None:
    """Value of the ``name <value>`` line in a settings block, or None."""
    if block is None:
        return None
    match = re.search(rf"^\s*{re.escape(name)}\s+(\S+)\s*$", block, re.MULTILINE)
    return match.group(1) if match else None


def _proxy_image(compose: Path) -> str | None:
    text = compose.read_text(encoding="utf-8")
    service = re.search(
        r"^  proxy:[ \t]*\n((?:    .*\n|[ \t]*\n)*)", text, re.MULTILINE
    )
    if service is None:
        return None
    image = re.search(r"^\s+image:\s*(\S+)", service.group(1), re.MULTILINE)
    return image.group(1) if image else None


def _caddyfile_text() -> str:
    return CADDYFILE.read_text(encoding="utf-8")


def _non_comment_lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if not line.lstrip().startswith("#")]


def test_should_retry_the_mcp_upstream_for_60_seconds() -> None:
    block = _upstream_block(_caddyfile_text(), MCP_UPSTREAM)

    assert _setting(block, "lb_try_duration") == "60s"


def test_should_retry_the_dashboard_upstream_for_60_seconds() -> None:
    block = _upstream_block(_caddyfile_text(), DASHBOARD_UPSTREAM)

    assert _setting(block, "lb_try_duration") == "60s"


def test_should_retry_the_keycloak_upstream_for_60_seconds() -> None:
    block = _upstream_block(_caddyfile_text(), KEYCLOAK_UPSTREAM)

    assert _setting(block, "lb_try_duration") == "60s"


def test_should_poll_each_upstream_every_250_milliseconds() -> None:
    text = _caddyfile_text()

    assert _setting(_upstream_block(text, MCP_UPSTREAM), "lb_try_interval") == "250ms"
    assert (
        _setting(_upstream_block(text, DASHBOARD_UPSTREAM), "lb_try_interval")
        == "250ms"
    )
    assert (
        _setting(_upstream_block(text, KEYCLOAK_UPSTREAM), "lb_try_interval") == "250ms"
    )


def test_should_not_buffer_request_bodies() -> None:
    code = _non_comment_lines(_caddyfile_text())

    assert not any("request_buffers" in line for line in code)


def test_should_run_the_proxy_on_caddy_2_11_9_in_the_standalone_stack() -> None:
    assert _proxy_image(STANDALONE_COMPOSE) == PROXY_IMAGE


def test_should_run_the_proxy_on_caddy_2_11_9_in_the_smoke_stack() -> None:
    assert _proxy_image(SMOKE_COMPOSE) == PROXY_IMAGE


def test_should_report_no_block_for_a_bare_reverse_proxy_line() -> None:
    bare = "handle @mcp {\n\t\treverse_proxy pipeline:8080\n\t}\n"

    assert _upstream_block(bare, MCP_UPSTREAM) is None


def test_should_report_no_block_for_an_upstream_the_text_does_not_name() -> None:
    fixture = (
        "handle @mcp {\n"
        "\t\treverse_proxy pipeline:8080 {\n"
        "\t\t\tlb_try_duration 60s\n"
        "\t\t}\n"
        "\t}\n"
    )

    assert _upstream_block(fixture, KEYCLOAK_UPSTREAM) is None


def test_should_report_no_retry_when_the_block_has_an_interval_but_no_duration() -> (
    None
):
    fixture = (
        "handle @mcp {\n"
        "\t\treverse_proxy pipeline:8080 {\n"
        "\t\t\tlb_try_interval 250ms\n"
        "\t\t}\n"
        "\t}\n"
    )
    block = _upstream_block(fixture, MCP_UPSTREAM)

    assert _setting(block, "lb_try_interval") == "250ms"
    assert _setting(block, "lb_try_duration") is None
