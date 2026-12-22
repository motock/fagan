"""Throwaway certificate authorities and leaf certificates for the NATS TLS tests.

Every certificate is issued the same way, with the extensions OpenSSL's strict
chain check requires. ``ssl.create_default_context()`` sets
``VERIFY_X509_STRICT`` from Python 3.13, and under that check a CA without
``keyUsage`` is refused ("CA cert does not include key usage extension"). So a
CA carries ``basicConstraints`` ``CA:TRUE``, ``keyUsage`` ``keyCertSign`` and
``cRLSign``, and a subject key identifier; a leaf carries ``CA:FALSE``,
``keyUsage`` ``digitalSignature``, an authority key identifier and a subject key
identifier. Every private key is written owner-only (mode 600).

Certificates are made with the ``openssl`` command because core does not depend
on ``cryptography``.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

_EC_KEY = ("-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes")

_CA_EXTENSIONS = (
    "basicConstraints=critical,CA:TRUE\n"
    "keyUsage=critical,keyCertSign,cRLSign\n"
    "subjectKeyIdentifier=hash\n"
)

_LEAF_EXTENSIONS = (
    "basicConstraints=critical,CA:FALSE\n"
    "keyUsage=critical,digitalSignature\n"
    "subjectKeyIdentifier=hash\n"
    "authorityKeyIdentifier=keyid:always\n"
)


def _openssl(*args: str) -> None:
    subprocess.run(["openssl", *args], check=True, capture_output=True)


def write_key(root: Path, name: str, subject: str) -> Path:
    """Write ``<name>.key`` (owner-only) and its signing request ``<name>.csr``."""
    key = root / f"{name}.key"
    _openssl(
        "req", *_EC_KEY, "-subj", f"/CN={subject}",
        "-keyout", str(key), "-out", str(root / f"{name}.csr"),
    )
    key.chmod(0o600)
    return key


def _extensions_file(root: Path, name: str, text: str) -> Path:
    path = root / f"{name}.ext"
    path.write_text(text)
    return path


def issue_authority(root: Path, name: str, subject: str) -> None:
    """Write ``<name>.pem`` and ``<name>.key``: a self-signed certificate authority."""
    write_key(root, name, subject)
    _openssl(
        "x509", "-req", "-days", "1", "-set_serial", "1",
        "-extfile", str(_extensions_file(root, name, _CA_EXTENSIONS)),
        "-in", str(root / f"{name}.csr"),
        "-signkey", str(root / f"{name}.key"),
        "-out", str(root / f"{name}.pem"),
    )


def issue_leaf(
    root: Path,
    name: str,
    subject: str,
    issuer: str,
    purpose: str,
    serial: int,
    san: str | None = None,
) -> None:
    """Write ``<name>.pem`` and ``<name>.key``, signed by the authority *issuer*.

    *purpose* is the ``extendedKeyUsage`` value (``serverAuth`` or ``clientAuth``).
    A server certificate also needs *san*, the ``subjectAltName`` list.
    """
    write_key(root, name, subject)
    text = _LEAF_EXTENSIONS + f"extendedKeyUsage={purpose}\n"
    if san is not None:
        text += f"subjectAltName={san}\n"
    _openssl(
        "x509", "-req", "-days", "1", "-set_serial", str(serial),
        "-extfile", str(_extensions_file(root, name, text)),
        "-in", str(root / f"{name}.csr"),
        "-CA", str(root / f"{issuer}.pem"), "-CAkey", str(root / f"{issuer}.key"),
        "-out", str(root / f"{name}.pem"),
    )
