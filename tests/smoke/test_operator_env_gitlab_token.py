"""The operator's GitLab token is loaded and offered only to GitLab hosts.

``deploy/lib/operator_env.sh`` loads the optional ``gitlab_token`` secret as
``GITLAB_TOKEN`` and ``PIPELINE_GITLAB_TOKEN_FILE``, and scopes the git
credential helpers by forge:

* a GitLab host (``gitlab.com``, a name containing ``gitlab``, or an exact
  member of ``PIPELINE_GITLAB_HOSTS``, the port dropped first) gets a helper that
  returns the GitLab token as ``oauth2``;
* a non-GitLab host gets the GitHub token as ``x-access-token`` and never the
  GitLab token;
* ``GITHUB`` is inferred as the forge only when no GitLab signal is present,
  so a deployment with a GitLab token or GitLab hosts is not silently pinned
  to GitHub.

These tests source the shipped library in a subprocess and drive the git
credential protocol, so the behaviour under test is the shell code the
container runs. No test touches the network or a real remote.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

TIMEOUT_SECONDS = 60

GH_VALUE = "ghp_test_token"
GITLAB_VALUE = "glpat-test-token"

# Source the library the entrypoint sources, then run the caller's probe.
SOURCE_PREFIX = (
    ". deploy/lib/operator_env.sh; load_operator_credentials; ensure_repos_root; "
)

FILL_TEMPLATE = "printf 'protocol=https\\nhost=%s\\n\\n' '{host}' | GIT_TERMINAL_PROMPT=0 git credential fill"


def _env(tmp_path: Path, **secrets: Path) -> dict[str, str]:
    """A hermetic environment: no ambient credentials, no real /run/secrets.

    Every credential path points at a file that does not exist unless the
    caller passes it in ``secrets`` (``gh`` or ``gitlab``).
    """
    plans = tmp_path / "plans"
    plans.mkdir()
    worktrees = tmp_path / "worktrees"
    worktrees.mkdir()
    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"),
        "HOME": str(tmp_path),
        "PIPELINE_IDENTITY_PROVIDER": "none-for-test",
        "PLAN_DIR": str(plans),
        "WORKTREE_ROOT": str(worktrees),
        "PIPELINE_REPOS_ROOT": str(tmp_path / "repos"),
        "ANTHROPIC_API_KEY_FILE": str(tmp_path / "absent-anthropic"),
        "CLAUDE_CODE_OAUTH_TOKEN_FILE": str(tmp_path / "absent-oauth"),
        "GH_TOKEN_FILE": str(secrets.get("gh", tmp_path / "absent-gh")),
        "GITLAB_TOKEN_FILE": str(secrets.get("gitlab", tmp_path / "absent-gitlab")),
        "OLLAMA_API_KEY_FILE": str(tmp_path / "absent-ollama"),
        "PIPELINE_NOTIFY_EMAIL_PASSWORD_FILE": str(tmp_path / "absent-notify"),
        "SLACK_WEBHOOK_URL_FILE": str(tmp_path / "absent-slack"),
        "PIPELINE_REPO_URL_HOSTS": "github.com,gitlab.example",
    }
    return env


def _secret(path: Path, value: str, mode: int = 0o600) -> Path:
    path.write_text(value, encoding="utf-8")
    path.chmod(mode)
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


def _fill(host: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return _run(FILL_TEMPLATE.format(host=host), env)


def test_mounted_gitlab_token_is_exported_and_logged_by_name_only(
    tmp_path: Path,
) -> None:
    env = _env(tmp_path, gitlab=_secret(tmp_path / "gitlab", GITLAB_VALUE + "\n"))

    result = _run("printenv GITLAB_TOKEN; printenv PIPELINE_GITLAB_TOKEN_FILE", env)

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [GITLAB_VALUE, str(tmp_path / "gitlab")]
    assert result.stderr == "entrypoint: loaded GITLAB_TOKEN from secret file\n"
    assert GITLAB_VALUE not in result.stderr


def test_gitlab_host_is_offered_the_gitlab_token_as_oauth2(tmp_path: Path) -> None:
    env = _env(
        tmp_path,
        gh=_secret(tmp_path / "gh", GH_VALUE + "\n"),
        gitlab=_secret(tmp_path / "gitlab", GITLAB_VALUE + "\n"),
    )

    result = _fill("gitlab.example", env)

    assert result.returncode == 0, result.stderr
    assert "username=oauth2" in result.stdout
    assert f"password={GITLAB_VALUE}" in result.stdout
    assert GH_VALUE not in result.stdout


def test_github_host_is_offered_the_github_token_not_the_gitlab_token(
    tmp_path: Path,
) -> None:
    env = _env(
        tmp_path,
        gh=_secret(tmp_path / "gh", GH_VALUE + "\n"),
        gitlab=_secret(tmp_path / "gitlab", GITLAB_VALUE + "\n"),
    )

    result = _fill("github.com", env)

    assert result.returncode == 0, result.stderr
    assert "username=x-access-token" in result.stdout
    assert f"password={GH_VALUE}" in result.stdout
    assert GITLAB_VALUE not in result.stdout


def test_gitlab_token_is_never_offered_to_a_github_host(tmp_path: Path) -> None:
    # Only the GitLab token is mounted: github.com has no token to receive, so
    # git gets no password from any helper.
    env = _env(tmp_path, gitlab=_secret(tmp_path / "gitlab", GITLAB_VALUE + "\n"))

    result = _fill("github.com", env)

    assert "password=" not in result.stdout
    assert GITLAB_VALUE not in result.stdout
    assert GITLAB_VALUE not in result.stderr


def test_host_listed_in_gitlab_hosts_gets_the_gitlab_helper(tmp_path: Path) -> None:
    env = _env(
        tmp_path,
        gh=_secret(tmp_path / "gh", GH_VALUE + "\n"),
        gitlab=_secret(tmp_path / "gitlab", GITLAB_VALUE + "\n"),
    )
    env["PIPELINE_REPO_URL_HOSTS"] = "github.com,code.acme.com"
    env["PIPELINE_GITLAB_HOSTS"] = "code.acme.com"

    result = _fill("code.acme.com", env)

    assert result.returncode == 0, result.stderr
    assert "username=oauth2" in result.stdout
    assert f"password={GITLAB_VALUE}" in result.stdout


def test_host_with_a_port_is_classified_by_its_name(tmp_path: Path) -> None:
    # The port is dropped before the GitLab-host comparison, so a listed name
    # with a port on the remote still gets the GitLab helper.
    env = _env(
        tmp_path,
        gh=_secret(tmp_path / "gh", GH_VALUE + "\n"),
        gitlab=_secret(tmp_path / "gitlab", GITLAB_VALUE + "\n"),
    )
    env["PIPELINE_REPO_URL_HOSTS"] = "github.com,code.acme.com:8443"
    env["PIPELINE_GITLAB_HOSTS"] = "code.acme.com"

    result = _fill("code.acme.com:8443", env)

    assert result.returncode == 0, result.stderr
    assert "username=oauth2" in result.stdout
    assert f"password={GITLAB_VALUE}" in result.stdout


def test_gitlab_token_and_gh_token_leave_the_forge_unset(tmp_path: Path) -> None:
    env = _env(
        tmp_path,
        gh=_secret(tmp_path / "gh", GH_VALUE + "\n"),
        gitlab=_secret(tmp_path / "gitlab", GITLAB_VALUE + "\n"),
    )

    result = _run("printenv PIPELINE_FORGE || echo __UNSET__", env)

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "__UNSET__"


def test_gitlab_hosts_and_gh_token_leave_the_forge_unset(tmp_path: Path) -> None:
    env = _env(tmp_path, gh=_secret(tmp_path / "gh", GH_VALUE + "\n"))
    env["PIPELINE_GITLAB_HOSTS"] = "code.acme.com"

    result = _run("printenv PIPELINE_FORGE || echo __UNSET__", env)

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "__UNSET__"


def test_gh_token_alone_still_implies_the_github_forge(tmp_path: Path) -> None:
    env = _env(tmp_path, gh=_secret(tmp_path / "gh", GH_VALUE + "\n"))

    result = _run("printenv PIPELINE_FORGE", env)

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "github"


def test_explicit_gitlab_forge_serves_the_git_token_file_to_gitlab_hosts(
    tmp_path: Path,
) -> None:
    # With PIPELINE_FORGE=gitlab the mounted gh_token is the GitLab token, so
    # it is offered to GitLab hosts as oauth2 and to no other host.
    env = _env(tmp_path, gh=_secret(tmp_path / "gh", GH_VALUE + "\n"))
    env["PIPELINE_FORGE"] = "gitlab"

    gitlab_result = _fill("gitlab.example", env)
    github_result = _fill("github.com", env)

    assert gitlab_result.returncode == 0, gitlab_result.stderr
    assert "username=oauth2" in gitlab_result.stdout
    assert f"password={GH_VALUE}" in gitlab_result.stdout
    assert "password=" not in github_result.stdout


def test_empty_gitlab_token_file_configures_no_gitlab_helper(tmp_path: Path) -> None:
    env = _env(tmp_path, gitlab=_secret(tmp_path / "gitlab", "\n"))

    result = _run(
        "printenv PIPELINE_GITLAB_TOKEN_FILE || echo __UNSET__;"
        " git config --global --get credential.https://gitlab.example.helper"
        " || echo __NO_HELPER__",
        env,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["__UNSET__", "__NO_HELPER__"]
    assert "loaded GITLAB_TOKEN" not in result.stderr


def test_token_values_never_reach_gitconfig_stdout_or_stderr(tmp_path: Path) -> None:
    env = _env(
        tmp_path,
        gh=_secret(tmp_path / "gh", GH_VALUE + "\n"),
        gitlab=_secret(tmp_path / "gitlab", GITLAB_VALUE + "\n"),
    )
    env["PIPELINE_REPO_URL_HOSTS"] = "github.com,gitlab.example"

    result = _run('cat "$HOME/.gitconfig"', env)

    assert result.returncode == 0, result.stderr
    # The helper is present, so the absence of the value below is not vacuous.
    assert "$PIPELINE_GITLAB_TOKEN_FILE" in result.stdout
    assert GH_VALUE not in result.stdout
    assert GITLAB_VALUE not in result.stdout
    assert GH_VALUE not in result.stderr
    assert GITLAB_VALUE not in result.stderr


def test_invalid_host_entries_are_skipped(tmp_path: Path) -> None:
    env = _env(tmp_path, gitlab=_secret(tmp_path / "gitlab", GITLAB_VALUE + "\n"))
    # A space, a non-numeric port and a doubled colon are not hostnames.
    env["PIPELINE_REPO_URL_HOSTS"] = "bad host,gitlab.example:port,gitlab.example:1:2"

    result = _run(
        "git config --global --get-regexp 'credential\\.https://.*\\.helper'"
        " || echo __NONE__",
        env,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "__NONE__"
    assert "bad host" not in result.stdout
    assert GITLAB_VALUE not in result.stdout


def test_forge_value_is_normalised_before_the_helpers_compare_it(
    tmp_path: Path,
) -> None:
    # pipeline.forge treats "GitLab" as gitlab (trimmed, lower-cased). The shell
    # helpers must agree, or the GitHub token is offered to github.com while
    # Python reads the same file as a GitLab token.
    env = _env(tmp_path, gh=_secret(tmp_path / "gh", GH_VALUE + "\n"))
    env["PIPELINE_FORGE"] = "GitLab"

    github_result = _fill("github.com", env)
    gitlab_result = _fill("gitlab.example", env)

    # No helper supplies a password to github.com, so git cannot fill it.
    assert "password=" not in github_result.stdout
    assert GH_VALUE not in github_result.stdout
    assert gitlab_result.returncode == 0, gitlab_result.stderr
    assert "username=oauth2" in gitlab_result.stdout
    assert f"password={GH_VALUE}" in gitlab_result.stdout


def test_no_tokens_and_no_home_starts_without_configuring_git(
    tmp_path: Path,
) -> None:
    # A deployment with no forge token has no helper to write, so an unset HOME
    # must not stop start-up.
    env = _env(tmp_path)
    del env["HOME"]

    result = _run("printf '%s\\n' started", env)

    assert result.returncode == 0, result.stderr
    assert result.stdout == "started\n"


def test_token_with_no_home_still_dies_with_the_home_message(
    tmp_path: Path,
) -> None:
    # A helper has to be written, and there is no HOME to write it under.
    env = _env(tmp_path, gh=_secret(tmp_path / "gh", GH_VALUE + "\n"))
    del env["HOME"]

    result = _run("printf '%s\\n' started", env)

    assert result.returncode != 0
    assert "HOME is unset; cannot configure git credentials" in result.stderr
    assert "started" not in result.stdout
    assert GH_VALUE not in result.stderr


def test_stale_github_helper_for_a_gitlab_host_is_removed(tmp_path: Path) -> None:
    # A previous start left a GitHub helper for gitlab.example. This start has no
    # GitLab token, so the stale helper must go rather than keep offering the
    # GitHub token to a GitLab host.
    env = _env(tmp_path, gh=_secret(tmp_path / "gh", GH_VALUE + "\n"))
    env["PIPELINE_REPO_URL_HOSTS"] = "gitlab.example"

    result = _run(
        "git config --global credential.https://gitlab.example.helper stale;"
        " configure_git_credentials;"
        " git config --global --get credential.https://gitlab.example.helper"
        " || echo __NO_HELPER__",
        env,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "__NO_HELPER__"
