"""Pick the git credential a clone host may receive, and feed it to git.

A token belongs to one forge, so it is offered only to that forge's hosts:

* ``PIPELINE_GIT_TOKEN_FILE`` (the operator's GitHub token) goes to non-GitLab
  hosts as ``x-access-token``. When ``PIPELINE_FORGE`` is explicitly ``gitlab``
  it is a GitLab token instead and goes only to GitLab hosts as ``oauth2``.
* ``PIPELINE_GITLAB_TOKEN_FILE`` goes only to GitLab hosts, as ``oauth2``.
* A host that matches no token gets none; git runs and fails at the remote.

A bound team namespace never reads those operator files. :func:`clone_auth`
offers it only its own forge token from the credential seam, by the same host
rules: GitHub's token to ``github.com`` and GitLab's token to exactly the
team's GitLab origin. A team with no token for a host clones without one.

The token is never placed in the child environment or in the helper script. The
helper reads the token from the file it is pointed at and answers the username
from ``PIPELINE_GIT_ASKPASS_USER``. A team's token is written to a private file
inside the askpass directory, which is removed when the clone ends.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import stat
import tempfile
from collections.abc import Iterator, Mapping
from pathlib import Path

from app.credentials import is_default_namespace
from pipeline.actor import current_namespace
from pipeline.forge import is_gitlab_host


# Defined here, not in repo_clone, so this module does not import its importer.
# repo_clone re-exports it, so ``pipeline.repo_clone.RepoCloneError`` is the same.
class RepoCloneError(RuntimeError):
    """git could not clone or fetch. The message never carries a credential.

    ``cause`` is one of the fixed ``CAUSE_*`` tokens, or None when it is not known.
    It never carries git's text.
    """

    def __init__(self, message: str, *, cause: str | None = None) -> None:
        super().__init__(message)
        self.cause = cause


CAUSE_ACCESS_DENIED = "clone_access_denied"
CAUSE_TIMED_OUT = "clone_timed_out"
CAUSE_FAILED = "clone_failed"

# git's stderr, lowercased, that means the forge refused the credential or does
# not show the repository to it. GitHub answers a private repository with
# "not found" for a caller without access, so that marker counts too.
_ACCESS_DENIED_MARKERS = (
    "could not read username",
    "could not read password",
    "authentication failed",
    "invalid username or",
    "repository not found",
    "the requested url returned error: 401",
    "the requested url returned error: 403",
)


def cause_of(stderr: str) -> str:
    """Return the cause token for git's stderr; the text itself is never kept."""
    text = stderr.lower()
    if any(marker in text for marker in _ACCESS_DENIED_MARKERS):
        return CAUSE_ACCESS_DENIED
    return CAUSE_FAILED


GITHUB_USERNAME = "x-access-token"
GITLAB_USERNAME = "oauth2"

_GIT_TOKEN_FILE = "PIPELINE_GIT_TOKEN_FILE"
_GITLAB_TOKEN_FILE = "PIPELINE_GITLAB_TOKEN_FILE"
_FORGE = "PIPELINE_FORGE"
_ASKPASS_USER = "PIPELINE_GIT_ASKPASS_USER"

# The helper reads the token from the file named in the child env, so the token
# itself never appears in the environment or in the script. The username comes
# from the environment too, so no credential is written into the script.
_ASKPASS_SCRIPT = """#!/bin/sh
case "$1" in
  *Username*) printf '%s\\n' "${PIPELINE_GIT_ASKPASS_USER:-x-access-token}" ;;
  *) cat "$PIPELINE_GIT_TOKEN_FILE" ;;
esac
"""


def _token_file(env: Mapping[str, str], variable: str = _GIT_TOKEN_FILE) -> Path | None:
    """Validate the token file named by ``variable`` and return it unread."""
    raw = env.get(variable)
    if not raw:
        return None
    path = Path(raw)
    try:
        info = path.lstat()
    except OSError:
        raise RepoCloneError(f"{variable} does not name a readable file") from None
    if not stat.S_ISREG(info.st_mode):
        raise RepoCloneError(f"{variable} must be a regular file")
    if info.st_mode & 0o077:
        raise RepoCloneError(f"{variable} must not be group or world accessible")
    if hasattr(os, "geteuid") and info.st_uid != os.geteuid():
        raise RepoCloneError(f"{variable} must be owned by the current user")
    if info.st_size == 0:
        raise RepoCloneError(f"{variable} is empty")
    return path


def _explicit_gitlab_forge(env: Mapping[str, str]) -> bool:
    return env.get(_FORGE, "").strip().lower() == "gitlab"


def select_token(host: str, env: Mapping[str, str]) -> tuple[Path | None, str]:
    """Return ``(token file or None, username)`` for a clone of ``host``.

    Only the token file for ``host``'s forge is validated, so a malformed file
    for another forge is ignored rather than refusing an unrelated clone.
    """
    if is_gitlab_host(host, env):
        if env.get(_GITLAB_TOKEN_FILE):
            return _token_file(env, _GITLAB_TOKEN_FILE), GITLAB_USERNAME
        if _explicit_gitlab_forge(env):
            return _token_file(env, _GIT_TOKEN_FILE), GITLAB_USERNAME
        return None, GITLAB_USERNAME
    if _explicit_gitlab_forge(env):
        return None, GITHUB_USERNAME
    return _token_file(env, _GIT_TOKEN_FILE), GITHUB_USERNAME


def _team_credential(host: str, values: Mapping[str, str]) -> tuple[str | None, str]:
    """Return ``(team token or None, username)`` for a clone of ``host``.

    ``values`` is :func:`pipeline.forge_auth.team_forge_values` for the team. A
    GitLab token is offered only to the origin that value names, so a second
    GitLab host never receives it.
    """
    if host == "github.com":
        return values.get("GH_TOKEN") or None, GITHUB_USERNAME
    if values.get("GITLAB_HOST") == f"https://{host}":
        return values.get("GITLAB_TOKEN") or None, GITLAB_USERNAME
    return None, GITHUB_USERNAME


def _write_private_token(directory: Path, token: str) -> str:
    """Write ``token`` to a new 0600 file in ``directory`` and return its path."""
    path = directory / "team-token"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(token + "\n")
    return str(path)


@contextlib.contextmanager
def clone_auth(host: str, env: Mapping[str, str]) -> Iterator[dict[str, str]]:
    """Yield the git credential environment for a clone or fetch of ``host``.

    The default namespace gets the operator's token files, exactly as
    :func:`select_token` picks them. A team namespace never does: it gets the
    team's own forge token from the credential seam, or none. The seam's
    :class:`~app.credentials.CredentialMissing` is handled by ``team_forge_values``;
    any other error propagates before git runs.
    """
    namespace = current_namespace()
    if is_default_namespace(namespace):
        with _askpass(*select_token(host, env)) as auth:
            yield auth
        return
    # Imported here: forge_auth imports repo_clone, which imports this module.
    from pipeline.forge_auth import team_forge_values

    token, username = _team_credential(host, team_forge_values(namespace))
    with _askpass(None, username) as auth:
        if token:
            auth[_GIT_TOKEN_FILE] = _write_private_token(Path(auth["HOME"]), token)
        yield auth


@contextlib.contextmanager
def _askpass(token: Path | None, username: str = GITHUB_USERNAME) -> Iterator[dict[str, str]]:
    """Yield the git credential environment; never yield the token itself."""
    directory = Path(tempfile.mkdtemp(prefix="pipeline-git-"))
    os.chmod(directory, 0o700)
    try:
        script = directory / "askpass.sh"
        script.write_text(_ASKPASS_SCRIPT)
        os.chmod(script, 0o700)
        auth = {
            "GIT_ASKPASS": str(script),
            "GIT_TERMINAL_PROMPT": "0",
            # A scratch HOME keeps user-level hooks and templates out of reach.
            "HOME": str(directory),
            _ASKPASS_USER: username,
        }
        if token is not None:
            auth["PIPELINE_GIT_TOKEN_FILE"] = str(token)
        yield auth
    finally:
        # ``finally`` so a failed clone never leaves a live token file behind.
        shutil.rmtree(directory, ignore_errors=True)
