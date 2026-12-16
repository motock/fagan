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

import contextlib
import hashlib
import os
import re
import ssl
import stat
import tempfile
from collections.abc import Mapping
from pathlib import Path

CA_FILE_VAR = "PIPELINE_FORGE_CA_FILE"
CA_HOSTS_VAR = "PIPELINE_FORGE_CA_HOSTS"

_FILE_MESSAGE = f"{CA_FILE_VAR} must name a readable PEM certificate bundle"
_HOSTS_MESSAGE = f"{CA_HOSTS_VAR} must list comma-separated host or host:port entries"
_BUNDLE_MESSAGE = "forge CA bundle directory is not private to this user"
_PEM_CERTIFICATE = b"-----BEGIN CERTIFICATE-----"
_ENTRY_RE = re.compile(
    r"(?P<host>[a-z0-9-]+(?:\.[a-z0-9-]+)*)(?::(?P<port>[1-9][0-9]{0,4}))?"
)
_MAX_PORT = 65535
_DEBIAN_ROOTS = "/etc/ssl/certs/ca-certificates.crt"
_BUNDLE_DIGEST_LENGTH = 16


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


def glab_cert_bundle(environ: Mapping[str, str] | None = None) -> Path | None:
    """Return a PEM bundle for ``glab``'s ``SSL_CERT_FILE``, or ``None`` when no CA is set.

    ``glab`` is a Go program: ``SSL_CERT_FILE`` replaces the system roots, so the
    bundle holds the system roots, then the prior ``SSL_CERT_FILE``, then the
    operator's CA. The file is named by the CA's digest, so an unchanged CA
    reuses its bundle and a changed one gets a new path. Errors propagate.
    """
    source = os.environ if environ is None else environ
    ca = ca_file(source)
    if ca is None:
        return None
    ca_bytes = ca.read_bytes()
    digest = hashlib.sha256(ca_bytes).hexdigest()[:_BUNDLE_DIGEST_LENGTH]
    bundle = _bundle_directory() / f"bundle-{digest}.pem"
    if not bundle.is_file():
        _write_atomically(bundle, _combined_bundle(source, ca_bytes))
    return bundle


def _bundle_directory() -> Path:
    """Create or validate the per-user bundle directory; refuse one not ours."""
    uid = os.getuid()
    directory = Path(tempfile.gettempdir()) / f"pipeline-forge-ca-{uid}"
    directory.mkdir(mode=0o700, exist_ok=True)
    info = os.lstat(directory)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid or info.st_mode & 0o077:
        raise PermissionError(_BUNDLE_MESSAGE)
    return directory


def _combined_bundle(source: Mapping[str, str], ca_bytes: bytes) -> bytes:
    """System roots, then the prior ``SSL_CERT_FILE``, then the CA; no duplicates."""
    chunks: list[bytes] = []
    roots = _system_roots()
    if roots is not None:
        chunks.append(roots)
    prior = source.get("SSL_CERT_FILE", "").strip()
    prior_bytes = _readable_bytes(prior) if prior else None
    for chunk in (prior_bytes, ca_bytes):
        if chunk is not None and chunk not in chunks:
            chunks.append(chunk)
    return b"".join(_ensure_newline(chunk) for chunk in chunks)


def _system_roots() -> bytes | None:
    """The default verify file when readable, else the Debian bundle, else None."""
    for candidate in (ssl.get_default_verify_paths().cafile, _DEBIAN_ROOTS):
        data = _readable_bytes(candidate) if candidate else None
        if data is not None:
            return data
    return None


def _readable_bytes(path: str) -> bytes | None:
    try:
        return Path(path).read_bytes()
    except OSError:
        return None


def _ensure_newline(data: bytes) -> bytes:
    return data if data.endswith(b"\n") else data + b"\n"


def _write_atomically(target: Path, content: bytes) -> None:
    """Write ``content`` to ``target`` via a same-directory temp file, mode 0644."""
    fd, temp = tempfile.mkstemp(dir=target.parent, prefix=".bundle-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
        os.chmod(temp, 0o644)
        os.replace(temp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise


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
