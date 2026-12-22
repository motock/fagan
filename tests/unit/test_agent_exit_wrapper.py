"""Agent exit wrapper: runs the agent, then posts its completion callback.

These tests drive the real script with ``sys.executable -I`` (the isolation
the dispatcher uses) against a loopback HTTP recorder. The recorder notes
whether the wrapper process was still alive when each POST arrived, which is
the ordering the advance depends on.
"""

import importlib.util
import itertools
import json
import secrets
import select
import signal
import subprocess
import sys
import threading
import urllib.parse
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parents[2]
CALLBACK_HOST_URL = "https://example.test/agent-callback/v1/done"
WRAPPER = ROOT / "pipeline" / "agent_exit_wrapper.py"
PLAN = "scan-signals-at-source-core"
STORY = "sigsrc-07"
WAIT_S = 10.0
# Longer than the 1 s first backoff, so a retry that should not happen has time to show.
NEGATIVE_WAIT_S = 2.5

TERM_READY = """
import os, signal, sys
def on_term(signum, frame):
    open(sys.argv[1], "w").close()
    os._exit(0)
signal.signal(signal.SIGTERM, on_term)
sys.stdout.write("ready\\n")
sys.stdout.flush()
signal.pause()
"""

TOKEN_STATE = """
import os, sys
state = "present" if os.path.exists(sys.argv[2]) else "absent"
open(sys.argv[1], "w").write(state)
"""

ENV_DUMP = """
import json, os, sys
open(sys.argv[1], "w").write(json.dumps(dict(os.environ)))
"""

PARENT_ARGV_DUMP = """
import os, subprocess, sys
out = subprocess.run(
    ["ps", "-ww", "-o", "command=", "-p", str(os.getppid())],
    capture_output=True, text=True, check=True,
).stdout
open(sys.argv[1], "w").write(out)
"""

MARK = """
import sys
open(sys.argv[1], "w").close()
"""

EXIT_WITH = """
import sys
sys.exit(int(sys.argv[1]))
"""


class _Hit(NamedTuple):
    body: dict[str, object]
    wrapper_alive: bool


class _Recorder:
    """Records callback POSTs and answers each with the next queued status (202 when empty)."""

    def __init__(self, statuses: list[int], url: str) -> None:
        self.url = url
        self.proc: subprocess.Popen[bytes] | None = None
        self._statuses = statuses
        self._cond = threading.Condition()
        self._hits: list[_Hit] = []
        self._gets = 0

    def record(self, body: dict[str, object]) -> int:
        alive = self.proc is None or self.proc.poll() is None
        with self._cond:
            self._hits.append(_Hit(body, alive))
            self._cond.notify_all()
            return self._statuses.pop(0) if self._statuses else 202

    def note_get(self) -> None:
        with self._cond:
            self._gets += 1

    @property
    def gets(self) -> int:
        with self._cond:
            return self._gets

    def wait_for(self, count: int, timeout: float) -> bool:
        with self._cond:
            return self._cond.wait_for(
                lambda: len(self._hits) >= count, timeout=timeout
            )

    @property
    def hits(self) -> list[_Hit]:
        with self._cond:
            return list(self._hits)


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        length = int(self.headers["Content-Length"])
        body = json.loads(self.rfile.read(length))
        status = self.server.recorder.record(body)  # type: ignore[attr-defined]
        self.send_response(status)
        if 300 <= status < 400:
            self.send_header("Location", "/elsewhere")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        self.server.recorder.note_get()  # type: ignore[attr-defined]
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *_args: object) -> None:
        return None


@contextmanager
def _serve(statuses: list[int] | None = None) -> Iterator[_Recorder]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    host, port = server.server_address[:2]
    recorder = _Recorder(
        list(statuses or []), f"http://{host}:{port}/agent-callback/v1/done"
    )
    server.recorder = recorder  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield recorder
    finally:
        server.shutdown()
        server.server_close()
        thread.join(WAIT_S)


def _token_file(tmp_path: Path, token: str, mode: int = 0o600) -> Path:
    path = tmp_path / "token"
    path.write_text(token)
    path.chmod(mode)
    return path


def _options(token_file: Path, url: str) -> dict[str, str]:
    return {
        "--token-file": str(token_file),
        "--url": url,
        "--namespace": "acme",
        "--plan": PLAN,
        "--story": STORY,
        "--attempt": "2",
    }


def _argv(options: dict[str, str], command: list[str]) -> list[str]:
    flat = list(itertools.chain.from_iterable(options.items()))
    return [sys.executable, "-I", str(WRAPPER), *flat, "--", *command]


def _agent(code: str, *args: str) -> list[str]:
    return [sys.executable, "-c", code, *args]


def _run(
    argv: list[str], recorder: _Recorder | None = None
) -> tuple[int, bytes, bytes]:
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if recorder is not None:
        recorder.proc = proc
    out, err = proc.communicate(timeout=WAIT_S)
    return proc.returncode, out, err


def _new_token() -> str:
    return secrets.token_urlsafe(32)


def test_returns_agent_exit_code_zero_when_agent_succeeds(tmp_path):
    with _serve() as rec:
        options = _options(_token_file(tmp_path, _new_token()), rec.url)
        code, _, _ = _run(_argv(options, _agent(EXIT_WITH, "0")), rec)
    assert code == 0


def test_returns_agent_exit_code_three_when_agent_fails(tmp_path):
    with _serve() as rec:
        options = _options(_token_file(tmp_path, _new_token()), rec.url)
        code, _, _ = _run(_argv(options, _agent(EXIT_WITH, "3")), rec)
    assert code == 3


def test_returns_agent_exit_code_125_unchanged_when_agent_exits_125(tmp_path):
    with _serve() as rec:
        options = _options(_token_file(tmp_path, _new_token()), rec.url)
        code, _, _ = _run(_argv(options, _agent(EXIT_WITH, "125")), rec)
    assert code == 125


def test_forwards_sigterm_received_by_wrapper_to_agent(tmp_path):
    marker = tmp_path / "terminated"
    options = _options(tmp_path / "no-token-file", "http://127.0.0.1:9/unused")
    proc = subprocess.Popen(
        _argv(options, _agent(TERM_READY, str(marker))),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        ready, _, _ = select.select([proc.stdout], [], [], WAIT_S)
        assert ready, "agent never reported ready"
        assert proc.stdout.readline() == b"ready\n"
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(WAIT_S) == 0
    finally:
        proc.kill()
    assert marker.exists()


def test_removes_token_file_before_agent_starts(tmp_path):
    result = tmp_path / "state"
    token_path = _token_file(tmp_path, _new_token())
    with _serve() as rec:
        options = _options(token_path, rec.url)
        _run(_argv(options, _agent(TOKEN_STATE, str(result), str(token_path))), rec)
    assert result.read_text() == "absent"


def test_agent_environment_does_not_contain_token(tmp_path):
    token = _new_token()
    dump = tmp_path / "env.json"
    with _serve() as rec:
        options = _options(_token_file(tmp_path, token), rec.url)
        _run(_argv(options, _agent(ENV_DUMP, str(dump))), rec)
    assert token not in dump.read_text()


def test_wrapper_argv_visible_to_agent_does_not_contain_token(tmp_path):
    token = _new_token()
    dump = tmp_path / "parent-argv.txt"
    with _serve() as rec:
        options = _options(_token_file(tmp_path, token), rec.url)
        _run(_argv(options, _agent(PARENT_ARGV_DUMP, str(dump))), rec)
    text = dump.read_text()
    assert "agent_exit_wrapper" in text
    assert token not in text


def test_posts_callback_with_five_fields_and_token(tmp_path):
    token = _new_token()
    with _serve() as rec:
        options = _options(_token_file(tmp_path, token), rec.url)
        _run(_argv(options, _agent(EXIT_WITH, "0")), rec)
        assert rec.wait_for(1, WAIT_S)
    assert rec.hits[0].body == {
        "namespace": "acme",
        "plan": PLAN,
        "story_key": STORY,
        "attempt": 2,
        "token": token,
    }


def test_posts_null_namespace_when_namespace_option_is_dash(tmp_path):
    with _serve() as rec:
        options = _options(_token_file(tmp_path, _new_token()), rec.url)
        options["--namespace"] = "-"
        _run(_argv(options, _agent(EXIT_WITH, "0")), rec)
        assert rec.wait_for(1, WAIT_S)
    assert rec.hits[0].body["namespace"] is None


def test_callback_arrives_only_after_wrapper_has_exited(tmp_path):
    with _serve() as rec:
        options = _options(_token_file(tmp_path, _new_token()), rec.url)
        _run(_argv(options, _agent(EXIT_WITH, "0")), rec)
        assert rec.wait_for(1, WAIT_S)
    assert rec.hits[0].wrapper_alive is False


def test_retries_after_503_and_stops_on_202(tmp_path):
    with _serve([503]) as rec:
        options = _options(_token_file(tmp_path, _new_token()), rec.url)
        _run(_argv(options, _agent(EXIT_WITH, "0")), rec)
        assert rec.wait_for(2, WAIT_S)
        assert not rec.wait_for(3, NEGATIVE_WAIT_S)
    assert len(rec.hits) == 2


def test_does_not_retry_after_404(tmp_path):
    with _serve([404]) as rec:
        options = _options(_token_file(tmp_path, _new_token()), rec.url)
        _run(_argv(options, _agent(EXIT_WITH, "0")), rec)
        assert rec.wait_for(1, WAIT_S)
        assert not rec.wait_for(2, NEGATIVE_WAIT_S)
    assert len(rec.hits) == 1


def test_runs_agent_but_does_not_post_when_url_is_not_loopback_or_https(tmp_path):
    marker = tmp_path / "ran"
    with _serve() as rec:
        options = _options(
            _token_file(tmp_path, _new_token()), "http://0.0.0.0:9/agent-callback"
        )
        code, _, _ = _run(_argv(options, _agent(MARK, str(marker))), rec)
        assert not rec.wait_for(1, NEGATIVE_WAIT_S)
    assert code == 0
    assert marker.exists()


def test_does_not_post_when_url_is_https_to_a_non_loopback_host(tmp_path):
    marker = tmp_path / "ran"
    options = _options(_token_file(tmp_path, _new_token()), CALLBACK_HOST_URL)
    code, _, _ = _run(_argv(options, _agent(MARK, str(marker))))
    assert code == 0
    assert marker.exists()


def _load_wrapper_module():
    spec = importlib.util.spec_from_file_location("agent_exit_wrapper", WRAPPER)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_arm_callback_refuses_https_to_a_non_loopback_host(tmp_path):
    token_path = _token_file(tmp_path, _new_token())
    armed = _load_wrapper_module()._arm_callback(str(token_path), CALLBACK_HOST_URL)
    assert armed is None


def test_arm_callback_refuses_a_loopback_url_that_carries_userinfo(tmp_path):
    token_path = _token_file(tmp_path, _new_token())
    url = "http://user:pw@127.0.0.1:9/agent-callback/v1/done"
    armed = _load_wrapper_module()._arm_callback(str(token_path), url)
    assert armed is None


def test_does_not_post_when_url_carries_userinfo(tmp_path):
    marker = tmp_path / "ran"
    with _serve() as rec:
        port = urllib.parse.urlsplit(rec.url).port
        options = _options(
            _token_file(tmp_path, _new_token()), f"http://user:pw@127.0.0.1:{port}/x"
        )
        code, _, _ = _run(_argv(options, _agent(MARK, str(marker))), rec)
        assert not rec.wait_for(1, NEGATIVE_WAIT_S)
    assert code == 0
    assert marker.exists()


def test_posts_once_and_does_not_follow_a_302_redirect(tmp_path):
    with _serve([302]) as rec:
        options = _options(_token_file(tmp_path, _new_token()), rec.url)
        _run(_argv(options, _agent(EXIT_WITH, "0")), rec)
        assert rec.wait_for(1, WAIT_S)
        assert not rec.wait_for(2, NEGATIVE_WAIT_S)
    assert len(rec.hits) == 1
    assert rec.gets == 0


def test_does_not_post_when_token_file_is_group_readable(tmp_path):
    marker = tmp_path / "ran"
    with _serve() as rec:
        options = _options(_token_file(tmp_path, _new_token(), mode=0o644), rec.url)
        code, _, _ = _run(_argv(options, _agent(MARK, str(marker))), rec)
        assert not rec.wait_for(1, NEGATIVE_WAIT_S)
    assert code == 0
    assert marker.exists()


def test_does_not_post_when_token_file_exceeds_256_bytes(tmp_path):
    with _serve() as rec:
        options = _options(_token_file(tmp_path, "t" * 257), rec.url)
        _run(_argv(options, _agent(EXIT_WITH, "0")), rec)
        assert not rec.wait_for(1, NEGATIVE_WAIT_S)


def test_exits_2_without_running_agent_when_plan_option_is_missing(tmp_path):
    marker = tmp_path / "ran"
    with _serve() as rec:
        options = _options(_token_file(tmp_path, _new_token()), rec.url)
        del options["--plan"]
        code, _, _ = _run(_argv(options, _agent(MARK, str(marker))), rec)
    assert code == 2
    assert not marker.exists()


def test_exits_2_without_running_agent_when_command_is_empty(tmp_path):
    with _serve() as rec:
        options = _options(_token_file(tmp_path, _new_token()), rec.url)
        code, _, _ = _run(_argv(options, []), rec)
    assert code == 2


def test_exits_2_when_attempt_is_not_a_number(tmp_path):
    with _serve() as rec:
        options = _options(_token_file(tmp_path, _new_token()), rec.url)
        options["--attempt"] = "two"
        code, _, _ = _run(_argv(options, _agent(EXIT_WITH, "0")), rec)
    assert code == 2


def test_exits_127_without_callback_when_agent_binary_is_missing(tmp_path):
    with _serve() as rec:
        options = _options(_token_file(tmp_path, _new_token()), rec.url)
        code, _, _ = _run(_argv(options, [str(tmp_path / "no-such-agent")]), rec)
        assert not rec.wait_for(1, NEGATIVE_WAIT_S)
    assert code == 127


def test_writes_nothing_to_stdout_or_stderr(tmp_path):
    with _serve() as rec:
        options = _options(_token_file(tmp_path, _new_token()), rec.url)
        _, out, err = _run(_argv(options, _agent(EXIT_WITH, "0")), rec)
        assert rec.wait_for(1, WAIT_S)
    assert (out, err) == (b"", b"")
