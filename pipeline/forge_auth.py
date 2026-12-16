"""The forge credential for the pipeline's own git and gh commands.

A dispatched agent gets its namespace's forge token through
``pipeline/execution.py::_namespace_forge_env``. The pipeline process runs its
own ``git push``, ``gh pr create``, merge and CI-status commands too, and those
need the same token in a team namespace. :func:`env_kw` builds the keyword
arguments that carry it, meant to be splatted into a ``subprocess.run`` call::

    subprocess.run([...], cwd=..., **forge_auth.env_kw())

The default namespace gets exactly the call it had before: no keyword at all,
or ``env=base`` when the caller already passed an environment. A team
namespace never runs on the process token, and never runs on the operator's own
login. It gets its own token from the credential seam, or none; the operator's
gh login and git config are hidden from it, so a team without a token fails at
the remote instead of acting as the operator.
"""

import atexit
import ipaddress
import logging
import os
import re
import shutil
import tempfile
from functools import lru_cache

from app.credentials import (
    CredentialMissing,
    CredentialRef,
    is_default_namespace,
    resolve_for_injection,
)
from pipeline import forge_ca
from pipeline.actor import current_namespace
from pipeline.repo_clone import allowed_hosts

logger = logging.getLogger(__name__)

# The process's own forge tokens and GitLab host aliases. A team's commands
# never receive these: glab reads the host aliases, so an operator host must
# not redirect a team's token.
_PROCESS_FORGE_TOKENS = (
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GH_ENTERPRISE_TOKEN",
    "GITHUB_ENTERPRISE_TOKEN",
    "GITLAB_TOKEN",
    "GLAB_TOKEN",
    "CI_JOB_TOKEN",
    "GITLAB_HOST",
    "GL_HOST",
    "GITLAB_URI",
    "GITLAB_API_HOST",
)

# The first entry clears every credential helper the environment inherited,
# so only the gh helper below answers for github.com.
_GIT_CREDENTIAL_CONFIG = (
    ("credential.helper", ""),
    ("credential.https://github.com.helper", "!gh auth git-credential"),
)

# Answers git's ``get`` for the team's own GitLab origin only. The token is read
# from the child environment when git calls it, so it never enters a URL or argv.
_GITLAB_CREDENTIAL_HELPER = (
    '!f() { test "$1" = get || exit 0; echo username=oauth2; '
    'echo "password=$GITLAB_TOKEN"; }; f'
)

DEFAULT_GITLAB_ORIGIN = "https://gitlab.com"

_ORIGIN_RE = re.compile(
    r"https://(?P<host>[A-Za-z0-9.-]+|\[[0-9A-Fa-f:.]+\])(?::(?P<port>[0-9]{1,5}))?/?"
)
_DNS_LABEL_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


@lru_cache(maxsize=1)
def _empty_gh_config_dir() -> str:
    """An empty directory that holds no gh login, created once per process."""
    return _new_empty_dir()


@lru_cache(maxsize=1)
def _empty_glab_config_dir() -> str:
    """An empty directory that holds no glab login, created once per process."""
    return _new_empty_dir()


def _new_empty_dir() -> str:
    path = tempfile.mkdtemp(prefix="pipeline-forge-")
    atexit.register(shutil.rmtree, path, True)
    return path


def parse_gitlab_origin(value: str) -> str | None:
    """Return ``value`` as ``https://<host>[:<port>]``, or ``None`` if it is not one.

    Only a bare https origin is accepted: no userinfo, no path other than
    ``/``, no query or fragment, a DNS name or IP literal as host and a port
    from 1 to 65535. The result is lower-cased with port 443 dropped.
    """
    if not isinstance(value, str):
        return None
    match = _ORIGIN_RE.fullmatch(value)
    if match is None:
        return None
    host = _valid_host(match.group("host").lower())
    if host is None:
        return None
    origin = f"https://{host}"
    if match.group("port") is not None:
        port = int(match.group("port"))
        if not 1 <= port <= 65535:
            return None
        if port != 443:
            origin = f"{origin}:{port}"
    return origin


def _valid_host(host: str) -> str | None:
    if host.startswith("["):
        try:
            address = ipaddress.ip_address(host[1:-1])
        except ValueError:
            return None
        return f"[{address}]" if address.version == 6 else None
    if len(host) > 253 or not all(
        _DNS_LABEL_RE.fullmatch(label) for label in host.split(".")
    ):
        return None
    return host


def team_forge_values(namespace: str) -> dict[str, str]:
    """Return the forge values a team's child processes get, from the seam.

    ``GH_TOKEN`` when the team has a GitHub token. ``GITLAB_TOKEN`` and
    ``GITLAB_HOST`` only when the team has a GitLab token and its origin (the
    team's ``gitlab_base_url``, else gitlab.com) parses and is on the operator's
    ``PIPELINE_REPO_URL_HOSTS`` allow-list. An origin that fails either check
    gives no GitLab value at all.
    """
    values: dict[str, str] = {}
    github_token = _seam_value(namespace, "github_token")
    if github_token is not None:
        values["GH_TOKEN"] = github_token
    gitlab_token = _seam_value(namespace, "gitlab_token")
    origin_setting = _seam_value(namespace, "gitlab_base_url")
    if gitlab_token is None:
        return values
    origin = _usable_gitlab_origin(namespace, origin_setting)
    if origin is not None:
        values["GITLAB_TOKEN"] = gitlab_token
        values["GITLAB_HOST"] = origin
    return values


def _seam_value(namespace: str, name: str) -> str | None:
    try:
        return resolve_for_injection(CredentialRef("forge", name, namespace=namespace))
    except CredentialMissing:
        return None


def _usable_gitlab_origin(namespace: str, setting: str | None) -> str | None:
    origin = parse_gitlab_origin(DEFAULT_GITLAB_ORIGIN if setting is None else setting)
    if origin is not None and origin.removeprefix("https://") in allowed_hosts(os.environ):
        return origin
    # The origin value is never logged: it can carry userinfo or a path.
    logger.warning("team gitlab origin unusable", extra={"namespace": namespace})
    return None


def env_kw(base: dict | None = None) -> dict:
    """Return the ``subprocess.run`` keyword arguments for the bound namespace.

    ``base`` is the environment the call would otherwise get; ``None`` means
    the process environment. It is copied, never mutated.
    """
    namespace = current_namespace()
    if is_default_namespace(namespace):
        return {} if base is None else {"env": base}
    env = dict(os.environ if base is None else base)
    for name in _PROCESS_FORGE_TOKENS:
        env.pop(name, None)
    env["GIT_TERMINAL_PROMPT"] = "0"
    # The operator's stored gh and glab logins and git config would answer for
    # the forges through their CLIs and the credential helper, so point all of
    # them away from the operator.
    env["GH_CONFIG_DIR"] = _empty_gh_config_dir()
    env["GLAB_CONFIG_DIR"] = _empty_glab_config_dir()
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    _append_git_config(env, _GIT_CREDENTIAL_CONFIG)
    values = team_forge_values(namespace)
    env.update(values)
    if "GITLAB_TOKEN" in values:
        _append_git_config(
            env,
            ((f"credential.{values['GITLAB_HOST']}.helper", _GITLAB_CREDENTIAL_HELPER),),
        )
    _append_git_config(env, tuple(forge_ca.git_ca_config()))
    return {"env": env}


def _append_git_config(env: dict, entries: tuple[tuple[str, str], ...]) -> None:
    """Append ``entries`` after any ``GIT_CONFIG_*`` pairs ``env`` already has."""
    try:
        count = max(int(env.get("GIT_CONFIG_COUNT", "0")), 0)
    except ValueError:
        count = 0
    for key, value in entries:
        env[f"GIT_CONFIG_KEY_{count}"] = key
        env[f"GIT_CONFIG_VALUE_{count}"] = value
        count += 1
    env["GIT_CONFIG_COUNT"] = str(count)
