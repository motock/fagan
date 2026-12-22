"""Run an agent command, then post its completion callback after this wrapper exits.

Started as ``sys.executable -I <this file>`` so the agent's cwd never reaches
``sys.path``. The one-time token comes from a file removed before the agent
starts, never from argv or the environment. Standard library only.
"""

import contextlib
import http.client
import json
import os
import signal
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import IO

MAX_TOKEN_BYTES = 256
CALLBACK_TIMEOUT_S = 5.0
RETRY_DELAYS_S = (1, 2, 4, 8)
RETRY_STATUSES = frozenset({429, 503})
ORPHAN_WAIT_S = 10.0
ORPHAN_POLL_S = 0.05
FORWARDED_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
VALUE_OPTIONS = frozenset(
    {"--token-file", "--url", "--namespace", "--plan", "--story", "--attempt"}
)
USAGE_EXIT = 2
SPAWN_FAILED_EXIT = 127


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect, so a 3xx reaches the caller as an HTTPError."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: http.client.HTTPMessage,
        newurl: str,
    ) -> None:
        return None


# Ignore proxy environment variables: the callback goes to loopback or a configured endpoint.
# Never follow a redirect: the callback URL is the only host the token may reach.
_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}), _NoRedirectHandler()
)


@dataclass(frozen=True)
class _Options:
    token_file: str
    url: str
    namespace: str | None
    plan: str
    story_key: str
    attempt: int
    command: list[str]


def _parse_args(argv: list[str]) -> _Options | None:
    """Return the parsed options, or None when the separator, an option or the command is malformed."""
    if "--" not in argv:
        return None
    split = argv.index("--")
    flags, command = argv[:split], argv[split + 1 :]
    if not command or len(flags) % 2:
        return None
    values: dict[str, str] = {}
    for flag, value in zip(flags[::2], flags[1::2], strict=True):
        if flag not in VALUE_OPTIONS or flag in values or not value:
            return None
        values[flag] = value
    if set(values) != VALUE_OPTIONS:
        return None
    attempt = values["--attempt"]
    if not (attempt.isascii() and attempt.isdigit()):
        return None
    namespace = values["--namespace"]
    return _Options(
        token_file=values["--token-file"],
        url=values["--url"],
        namespace=None if namespace == "-" else namespace,
        plan=values["--plan"],
        story_key=values["--story"],
        attempt=int(attempt),
        command=command,
    )


def _arm_callback(token_path: str, url: str) -> str | None:
    """Return the one-time token when a callback may be armed, else None.

    The token file is removed whether or not it is usable, so the agent never
    sees it. The URL must be http or https to a loopback host, and must not
    carry userinfo.
    """
    try:
        token = _read_token(token_path)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(token_path)
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return None
    host = parts.hostname or ""
    if parts.scheme not in ("http", "https") or host not in LOOPBACK_HOSTS:
        return None
    if parts.username is not None or parts.password is not None:
        return None
    return token


def _read_token(token_path: str) -> str | None:
    """Return the token from an owner-only regular file of at most MAX_TOKEN_BYTES, else None."""
    try:
        fd = os.open(token_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_mode & 0o077
            or info.st_uid != os.getuid()
            or info.st_size > MAX_TOKEN_BYTES
        ):
            return None
        raw = os.read(fd, MAX_TOKEN_BYTES + 1)
    except OSError:
        return None
    finally:
        os.close(fd)
    if len(raw) > MAX_TOKEN_BYTES:
        return None
    try:
        token = raw.decode("ascii").strip()
    except ValueError:
        return None
    return token or None


def _run_agent(command: list[str]) -> int:
    """Run the agent with inherited stdio and env; return its status (128 + signal on a signal death).

    Signals to the wrapper are forwarded to the agent; ones that arrive before it exists are held.
    """
    pending: list[int] = []
    started: list[subprocess.Popen[bytes]] = []
    for signum in FORWARDED_SIGNALS:
        signal.signal(
            signum,
            lambda received, _frame: (
                started[0].send_signal(received)
                if started
                else pending.append(received)
            ),
        )
    agent = subprocess.Popen(command)
    started.append(agent)
    for held in pending:
        agent.send_signal(held)
    status = agent.wait()
    return 128 - status if status < 0 else status


def _deliver_callback(url: str, payload: dict[str, object]) -> None:
    """Fork a detached child that posts *payload* once this process has exited.

    The child detaches its stdio (nothing reaches agent.log) and always ends
    with os._exit, so it never returns into the caller.
    """
    wrapper_pid = os.getpid()
    if os.fork() != 0:
        return
    try:
        os.setsid()
        devnull = os.open(os.devnull, os.O_RDWR)
        for fd in (0, 1, 2):
            os.dup2(devnull, fd)
        if devnull > 2:
            os.close(devnull)
        deadline = time.monotonic() + ORPHAN_WAIT_S
        while os.getppid() == wrapper_pid and time.monotonic() < deadline:
            time.sleep(ORPHAN_POLL_S)
        request = urllib.request.Request(
            url,
            data=json.dumps(payload).encode(),
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        status: int | None = None
        for attempt in range(len(RETRY_DELAYS_S) + 1):
            if attempt:
                time.sleep(RETRY_DELAYS_S[attempt - 1])
            try:
                with _OPENER.open(request, timeout=CALLBACK_TIMEOUT_S) as response:
                    status = response.status
            except urllib.error.HTTPError as exc:
                status = exc.code
            except (OSError, http.client.HTTPException):
                status = None
            if status is not None and status not in RETRY_STATUSES:
                break
    finally:
        os._exit(0)


def main(argv: list[str]) -> int:
    options = _parse_args(argv)
    if options is None:
        return USAGE_EXIT
    token = _arm_callback(options.token_file, options.url)
    try:
        status = _run_agent(options.command)
    except OSError:
        return SPAWN_FAILED_EXIT
    if token is not None:
        payload: dict[str, object] = {
            "namespace": options.namespace,
            "plan": options.plan,
            "story_key": options.story_key,
            "attempt": options.attempt,
            "token": token,
        }
        _deliver_callback(options.url, payload)
    return status


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
