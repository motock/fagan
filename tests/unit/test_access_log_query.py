"""The uvicorn access log never carries a request's query string.

``/auth/callback?code=...&state=...`` holds a sign-in code and
``/auth/login?login_hint=...`` holds an email address; neither may reach the
log. The filter is checked on hand-built records, then on a real uvicorn
server started through ``run_http`` in a child process, and finally for the
installed filter after ``app.dashboard`` is imported.
"""

from __future__ import annotations

import logging
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path

import pytest

import pipeline.server  # noqa: F401 - imported first, as the repo's test-import rule requires
from pipeline.access_log import (
    ACCESS_LOGGER_NAME,
    QUERY_REMOVED,
    UNREADABLE_LINE,
    AccessLogQueryFilter,
    install_access_log_filter,
)

REPO_ROOT = Path(__file__).resolve().parents[2]

SECRET = "SECRET-CODE-7f3a"
STATE = "S2-STATE-91bc"
EMAIL = "alice@example.com"

#: uvicorn's own access format and argument order.
ACCESS_FORMAT = '%s - "%s %s HTTP/%s" %d'

#: Bound on how long the child server may take to answer the first request.
READY_SECONDS = 20.0

#: Bound on how long the child may take to exit after SIGTERM.
EXIT_SECONDS = 20.0

#: A tiny ASGI app served through the real ``run_http`` path.
CHILD = """
import sys

from pipeline.log_format import configure_logging_from_env
from pipeline.remote_transport import run_http


async def app(scope, receive, send):
    if scope["type"] != "http":
        return
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


configure_logging_from_env()
run_http(app, "127.0.0.1", int(sys.argv[1]))
"""


@pytest.fixture
def access_logger() -> Iterator[logging.Logger]:
    """Yield the uvicorn access logger and restore its filters afterwards."""
    logger = logging.getLogger(ACCESS_LOGGER_NAME)
    saved = list(logger.filters)
    yield logger
    logger.filters[:] = saved


def _access_record(*args: object, msg: str = ACCESS_FORMAT) -> logging.LogRecord:
    return logging.LogRecord(
        ACCESS_LOGGER_NAME, logging.INFO, __file__, 1, msg, args, None
    )


def _request_line(target: str) -> logging.LogRecord:
    return _access_record("127.0.0.1:5000", "GET", target, "1.1", 200)


def _filtered_text(record: logging.LogRecord) -> str:
    assert AccessLogQueryFilter().filter(record) is True
    return record.getMessage()


def test_callback_query_is_removed_and_path_and_status_kept() -> None:
    record = _request_line(f"/auth/callback?code={SECRET}&state={STATE}")

    text = _filtered_text(record)

    assert text == f'127.0.0.1:5000 - "GET /auth/callback{QUERY_REMOVED} HTTP/1.1" 200'


def test_login_hint_query_is_removed() -> None:
    record = _request_line(f"/auth/login?login_hint={EMAIL}")

    text = _filtered_text(record)

    assert text == f'127.0.0.1:5000 - "GET /auth/login{QUERY_REMOVED} HTTP/1.1" 200'
    assert "alice" not in text


def test_path_without_query_is_unchanged() -> None:
    record = _request_line("/healthz")

    text = _filtered_text(record)

    assert text == '127.0.0.1:5000 - "GET /healthz HTTP/1.1" 200'


def test_encoded_question_mark_in_path_is_not_cut() -> None:
    record = _request_line("/files/report%3Fdraft")

    text = _filtered_text(record)

    assert text == '127.0.0.1:5000 - "GET /files/report%3Fdraft HTTP/1.1" 200'


def test_unexpected_shape_with_question_mark_is_replaced_without_leak() -> None:
    record = _access_record(SECRET, msg="GET /auth/callback?code=%s")

    text = _filtered_text(record)

    assert text == UNREADABLE_LINE
    assert SECRET not in text


def test_unformattable_record_is_replaced_and_does_not_raise() -> None:
    record = _access_record(SECRET, msg="GET /auth/callback?code=%d")

    text = _filtered_text(record)

    assert text == UNREADABLE_LINE
    assert SECRET not in text


def test_unexpected_shape_without_question_mark_passes_through() -> None:
    record = _access_record("server started", msg="%s")

    text = _filtered_text(record)

    assert text == "server started"


def test_install_adds_one_filter_when_called_twice(
    access_logger: logging.Logger,
) -> None:
    access_logger.filters[:] = [
        f for f in access_logger.filters if not isinstance(f, AccessLogQueryFilter)
    ]

    install_access_log_filter()
    install_access_log_filter()

    installed = [
        f for f in access_logger.filters if isinstance(f, AccessLogQueryFilter)
    ]
    assert len(installed) == 1


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _get_status(port: int, target: str) -> int:
    """Return the status of one GET, retrying until the child server answers."""
    deadline = time.monotonic() + READY_SECONDS
    while True:
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}{target}", timeout=2
            ) as reply:
                return int(reply.status)
        except urllib.error.HTTPError as error:
            return int(error.code)
        except OSError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.05)


def _serve_and_log(
    target: str, extra_env: dict[str, str] | None = None
) -> tuple[int, str]:
    """Run ``run_http`` in a child, make one request, and return (status, log text)."""
    port = _free_port()
    env = {**os.environ, "PYTHONUNBUFFERED": "1", **(extra_env or {})}
    child = subprocess.Popen(
        [sys.executable, "-c", CHILD, str(port)],
        cwd=REPO_ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        status = _get_status(port, target)
    finally:
        child.send_signal(signal.SIGTERM)
        out, err = child.communicate(timeout=EXIT_SECONDS)
    return status, out + err


def test_run_http_access_log_keeps_callback_secrets_out() -> None:
    status, log = _serve_and_log(f"/auth/callback?code={SECRET}&state={STATE}")

    assert status == 200
    assert f'"GET /auth/callback{QUERY_REMOVED} HTTP/1.1" 200' in log
    assert SECRET not in log
    assert STATE not in log


def test_run_http_access_log_keeps_login_hint_out() -> None:
    status, log = _serve_and_log(f"/auth/login?login_hint={EMAIL}")

    assert status == 200
    assert f'"GET /auth/login{QUERY_REMOVED} HTTP/1.1" 200' in log
    assert "alice" not in log


def test_run_http_access_log_keeps_secrets_out_under_json_format() -> None:
    status, log = _serve_and_log(
        f"/auth/callback?code={SECRET}&state={STATE}",
        extra_env={"PIPELINE_LOG_FORMAT": "json"},
    )

    assert status == 200
    assert f"/auth/callback{QUERY_REMOVED}" in log
    assert SECRET not in log
    assert STATE not in log


def test_importing_dashboard_installs_the_access_log_filter() -> None:
    probe = (
        "import pipeline.server, logging;"
        "import app.dashboard;"
        "from pipeline.access_log import AccessLogQueryFilter as F;"
        "print(any(isinstance(f, F) for f in logging.getLogger('uvicorn.access').filters))"
    )

    result = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=READY_SECONDS * 6,
        check=True,
    )

    assert result.stdout.strip() == "True"
