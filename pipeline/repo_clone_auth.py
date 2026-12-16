"""Pick the git credential a clone host may receive, and feed it to git.

A token belongs to one forge, so it is offered only to that forge's hosts:

* ``PIPELINE_GIT_TOKEN_FILE`` (the operator's GitHub token) goes to non-GitLab
  hosts as ``x-access-token``. When ``PIPELINE_FORGE`` is explicitly ``gitlab``
  it is a GitLab token instead and goes only to GitLab hosts as ``oauth2``.
* ``PIPELINE_GITLAB_TOKEN_FILE`` goes only to GitLab hosts, as ``oauth2``.
* A host that matches no token gets none; git runs and fails at the remote.

The token is never placed in the child environment or in the helper script. The
helper reads the token from the file it is pointed at and answers the username
from ``PIPELINE_GIT_ASKPASS_USER``.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import stat
import tempfile
from collections.abc import Iterator, Mapping
from pathlib import Path

from pipeline.forge import is_gitlab_host


# Defined here, not in repo_clone, so this module does not import its importer.
# repo_clone re-exports it, so ``pipeline.repo_clone.RepoCloneError`` is the same.
class RepoCloneError(RuntimeError):
    """git could not clone or fetch. The message never carries a credential."""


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
