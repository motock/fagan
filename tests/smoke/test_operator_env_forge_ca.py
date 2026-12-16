"""The operator CA for a self-managed forge reaches git as ``sslCAInfo``.

``deploy/lib/operator_env.sh`` writes ``http.https://<host>/.sslCAInfo`` to the
global git config for each host in ``PIPELINE_FORGE_CA_HOSTS``, so every git
process the container runs trusts the bundle for those hosts and no others.
A bad bundle stops start-up with the fixed message and never echoes the file.

Like ``tests/smoke/test_operator_env_git_credentials.py`` these tests source the
shipped library in a subprocess, with ``HOME`` in a temporary directory.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

TIMEOUT_SECONDS = 60

CERT = (
    "-----BEGIN CERTIFICATE-----\nMIIBszCCAVmgAwIBAgIUTEST\n-----END CERTIFICATE-----\n"
)
BAD_FILE_MESSAGE = "PIPELINE_FORGE_CA_FILE must name a readable PEM certificate bundle"
SECRET_CONTENT = "NOT-A-CERTIFICATE-SECRET-BODY"

SOURCE_PREFIX = (
    ". deploy/lib/operator_env.sh; load_operator_credentials; ensure_repos_root; "
)
CA_KEY = "http.https://code.acme.com/.sslCAInfo"


def _env(tmp_path: Path) -> dict[str, str]:
    """A hermetic environment: no ambient credentials, no real /run/secrets."""
    plans = tmp_path / "plans"
    plans.mkdir()
    worktrees = tmp_path / "worktrees"
    worktrees.mkdir()
    return {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"),
        "HOME": str(tmp_path),
        "PIPELINE_IDENTITY_PROVIDER": "none-for-test",
        "PLAN_DIR": str(plans),
        "WORKTREE_ROOT": str(worktrees),
        "PIPELINE_REPOS_ROOT": str(tmp_path / "repos"),
        "ANTHROPIC_API_KEY_FILE": str(tmp_path / "absent-anthropic"),
        "CLAUDE_CODE_OAUTH_TOKEN_FILE": str(tmp_path / "absent-oauth"),
        "GH_TOKEN_FILE": str(tmp_path / "absent-gh"),
        "OLLAMA_API_KEY_FILE": str(tmp_path / "absent-ollama"),
        "GITLAB_TOKEN_FILE": str(tmp_path / "absent-gitlab"),
        "PIPELINE_REPO_URL_HOSTS": "code.acme.com",
    }


def _bundle(path: Path, content: str = CERT) -> Path:
    path.write_text(content, encoding="utf-8")
    path.chmod(0o600)
    return path


def _run(probe: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    # -eu mirrors the entrypoint's own mode, so an unset-variable mistake in the
    # library surfaces here as the failure it would be in the container.
    return subprocess.run(
        ["sh", "-eu", "-c", SOURCE_PREFIX + probe],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=TIMEOUT_SECONDS,
        check=False,
    )


def test_valid_bundle_configures_sslcainfo_for_the_host(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path / "acme-ca.pem")
    env = _env(tmp_path)
    env["PIPELINE_FORGE_CA_FILE"] = str(bundle)
    env["PIPELINE_FORGE_CA_HOSTS"] = "code.acme.com"

    result = _run(f"git config --global --get {CA_KEY}", env)

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str(bundle)
    assert "forge CA configured for 1 hosts" in result.stderr


def test_unset_ca_configures_no_sslcainfo(tmp_path: Path) -> None:
    env = _env(tmp_path)

    result = _run(f"git config --global --get {CA_KEY}", env)

    assert result.returncode != 0, result.stdout
    assert "sslCAInfo" not in result.stdout


def test_bad_bundle_stops_start_up_without_echoing_the_file(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path / "not-a-cert.pem", SECRET_CONTENT)
    env = _env(tmp_path)
    env["PIPELINE_FORGE_CA_FILE"] = str(bundle)
    env["PIPELINE_FORGE_CA_HOSTS"] = "code.acme.com"

    result = _run(f"git config --global --get {CA_KEY}", env)

    assert result.returncode != 0
    assert BAD_FILE_MESSAGE in result.stderr
    assert SECRET_CONTENT not in result.stderr
    assert str(bundle) not in result.stderr
    assert result.stdout == ""
