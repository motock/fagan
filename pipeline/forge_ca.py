"""The operator's CA for self-managed forge hosts (ADR 0016 decision 7).

A self-managed GitLab behind a private CA needs git to trust that CA for the
forge's own hosts only. ``PIPELINE_FORGE_CA_FILE`` names a PEM bundle and
``PIPELINE_FORGE_CA_HOSTS`` lists the hosts it is trusted for; both unset means
no CA is configured. :func:`git_ca_config` turns the pair into the
``http.https://<host>/.sslCAInfo`` config entries git reads, and the git child
environment and the team forge environment both carry them.

Every value is read on each call, and every error names only the variable,
never the path or the entry, so a log line or an error response cannot echo the
operator's file layout.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from pathlib import Path

CA_FILE_VAR = "PIPELINE_FORGE_CA_FILE"
CA_HOSTS_VAR = "PIPELINE_FORGE_CA_HOSTS"

_FILE_MESSAGE = f"{CA_FILE_VAR} must name a readable PEM certificate bundle"
_HOSTS_MESSAGE = f"{CA_HOSTS_VAR} must list comma-separated host or host:port entries"
_PEM_CERTIFICATE = b"-----BEGIN CERTIFICATE-----"
_ENTRY_RE = re.compile(
    r"(?P<host>[a-z0-9-]+(?:\.[a-z0-9-]+)*)(?::(?P<port>[1-9][0-9]{0,4}))?"
)
_MAX_PORT = 65535


def ca_file(environ: Mapping[str, str] | None = None) -> Path | None:
    """Return the CA bundle path, or ``None`` when ``PIPELINE_FORGE_CA_FILE`` is unset."""
    raw = _value(environ, CA_FILE_VAR)
    if not raw:
        return None
    path = Path(raw)
    if not path.is_absolute() or not _is_pem_bundle(path):
        raise ValueError(_FILE_MESSAGE)
    return path


def ca_hosts(environ: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """Return the lower-cased, de-duplicated ``host[:port]`` entries, in order."""
    raw = _value(environ, CA_HOSTS_VAR)
    if not raw:
        return ()
    hosts: list[str] = []
    for piece in raw.split(","):
        entry = piece.strip().lower()
        match = _ENTRY_RE.fullmatch(entry)
        if match is None or _port_out_of_range(match.group("port")):
            raise ValueError(_HOSTS_MESSAGE)
        if entry not in hosts:
            hosts.append(entry)
    return tuple(hosts)


def git_ca_config(environ: Mapping[str, str] | None = None) -> list[tuple[str, str]]:
    """Return one ``sslCAInfo`` config pair per CA host, or ``[]`` when unset.

    The variables are set together or not at all: a bundle with no host, or a
    host list with no bundle, is a misconfiguration and raises ``ValueError``.
    """
    path = ca_file(environ)
    hosts = ca_hosts(environ)
    if path is None and not hosts:
        return []
    if path is None:
        raise ValueError(f"{CA_HOSTS_VAR} is set without {CA_FILE_VAR}")
    if not hosts:
        raise ValueError(f"{CA_FILE_VAR} is set without {CA_HOSTS_VAR}")
    return [(f"http.https://{host}/.sslCAInfo", str(path)) for host in hosts]


def _value(environ: Mapping[str, str] | None, name: str) -> str:
    source = os.environ if environ is None else environ
    return source.get(name, "").strip()


def _is_pem_bundle(path: Path) -> bool:
    try:
        if not path.is_file():
            return False
        with path.open("rb") as handle:
            return _PEM_CERTIFICATE in handle.read()
    except OSError:
        return False


def _port_out_of_range(port: str | None) -> bool:
    return port is not None and int(port) > _MAX_PORT
