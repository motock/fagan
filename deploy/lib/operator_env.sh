#!/bin/sh
# Operator environment for the container entrypoint: the operator's credentials,
# read from mounted secret files, and the repository roots the pipeline clones
# into.
#
# Sourced by deploy/entrypoint.sh before it starts anything. It starts nothing
# itself, which is why tests/smoke/test_entrypoint_secrets.py can source it
# directly and exercise the real shipped shell code.
#
# That split is deliberate. A "stop before the process start" switch inside the
# production entrypoint fails open: under dash - /bin/sh in the Debian-slim image
# and on the Ubuntu CI runners - a top-level `return` in an *executed* script
# stops it with status 0. Any invocation that reached such a branch (a rename in
# a derived image, a k8s `command:` override, a wrapper that copies the script, a
# stray variable leaking in from a shared .env) would then leave a container that
# looks healthy with the dashboard, the MCP transport and the scheduler all
# absent, exit 0, and no healthcheck firing. Here there is no branch to reach:
# every invocation of the entrypoint runs its start-up assertions.
#
# `set -eu` repeats the entrypoint's own mode (it only ever tightens the caller)
# so the library behaves the same when a test sources it on its own.
set -eu

log() {
    # Action + subject only: no paths, tokens or payloads (Secure by Design).
    echo "entrypoint: $*" >&2
}

die() {
    log "fatal: $1"
    exit 1
}

# GNU coreutils stat is what the image has; the BSD form keeps the checks
# working in a developer's macOS checkout, where the smoke tests run.
stat_mode() {
    stat -c %a "$1" 2>/dev/null || stat -f %Lp "$1" 2>/dev/null
}

stat_uid() {
    stat -c %u "$1" 2>/dev/null || stat -f %u "$1" 2>/dev/null
}

# True when $1 is a mount point: a directory whose device differs from its
# parent's. Used to refuse chmod-ing a path the container does not own (a bind
# mounted host directory), rather than silently repairing somebody else's tree.
# Unknown device numbers return false, which keeps the caller on its original
# tighten-then-verify path.
is_mount_point() {
    _mp_dev=$(stat -c %d "$1" 2>/dev/null || stat -f %d "$1" 2>/dev/null) || return 1
    _mp_parent_dev=$(stat -c %d "$1/.." 2>/dev/null || stat -f %d "$1/.." 2>/dev/null) \
        || return 1
    [ -n "$_mp_dev" ] && [ -n "$_mp_parent_dev" ] || return 1
    [ "$_mp_dev" != "$_mp_parent_dev" ]
}

# Credentials are mounted files, never environment values: an environment
# value is visible to `docker inspect` and in /proc/<pid>/environ of every
# child, including the agents. compose `secrets:` requires every listed file to
# exist, so the installer creates the unused ones empty; a missing or empty
# credential is therefore not an error here. The backend that needs it fails
# closed when it is used.
#
# Path indirection without eval: only the seven names this image mounts are
# accepted, so no future edit can turn an operator-supplied value into a
# re-parsed assignment.
secret_file_path() {
    case "$1" in
        ANTHROPIC_API_KEY_FILE) printf '%s' "${ANTHROPIC_API_KEY_FILE:-$2}" ;;
        CLAUDE_CODE_OAUTH_TOKEN_FILE)
            printf '%s' "${CLAUDE_CODE_OAUTH_TOKEN_FILE:-$2}" ;;
        GH_TOKEN_FILE) printf '%s' "${GH_TOKEN_FILE:-$2}" ;;
        GITLAB_TOKEN_FILE) printf '%s' "${GITLAB_TOKEN_FILE:-$2}" ;;
        OLLAMA_API_KEY_FILE) printf '%s' "${OLLAMA_API_KEY_FILE:-$2}" ;;
        PIPELINE_NOTIFY_EMAIL_PASSWORD_FILE)
            printf '%s' "${PIPELINE_NOTIFY_EMAIL_PASSWORD_FILE:-$2}" ;;
        SLACK_WEBHOOK_URL_FILE)
            printf '%s' "${SLACK_WEBHOOK_URL_FILE:-$2}" ;;
        *) return 1 ;;
    esac
}

assert_no_placeholder_credentials() {
    # No eval: the three names are spelled out and their values only ever travel
    # as data, so an operator-supplied value cannot be re-parsed as shell.
    for _placeholder_pair in \
        "KEYCLOAK_ADMIN_PASSWORD=${KEYCLOAK_ADMIN_PASSWORD:-}" \
        "PIPELINE_DASHBOARD_CLIENT_SECRET=${PIPELINE_DASHBOARD_CLIENT_SECRET:-}" \
        "PIPELINE_MCP_CLIENT_SECRET=${PIPELINE_MCP_CLIENT_SECRET:-}"; do
        _placeholder_name=${_placeholder_pair%%=*}
        _placeholder_value=${_placeholder_pair#*=}
        # Case-insensitive and substring, so " Change-Me-x " and "changeme" are
        # caught as well; surrounding whitespace needs no trimming.
        case "$_placeholder_value" in
            *[Cc][Hh][Aa][Nn][Gg][Ee]-[Mm][Ee]* | \
            *[Cc][Hh][Aa][Nn][Gg][Ee][Mm][Ee]*)
                die "$_placeholder_name holds the example placeholder; generate a real credential"
                ;;
        esac
    done
    unset _placeholder_pair _placeholder_name _placeholder_value
}

# load_secret <ENV_NAME> <FILE_ENV_NAME> <default path>
#
# The value is exported into this process, so every child of the entrypoint
# inherits it. Be exact about what removes it before a child starts - today
# only this:
# - pipeline.execution._AGENT_SECRET_ENV strips GH_TOKEN, GITHUB_TOKEN,
#   GITLAB_TOKEN, GLAB_TOKEN and CI_JOB_TOKEN from every agent child, plus
#   SLACK_WEBHOOK_URL, which this file loads below and which an agent's Bash
#   tool could otherwise use to post into the operator's Slack workspace.
#   app.backend_claude._CLAUDE_AGENT_UNUSED_SECRETS drops the same set,
#   SLACK_WEBHOOK_URL included, from the `claude` CLI child. GITLAB_TOKEN is
#   loaded beside GH_TOKEN and is stripped by both lists in the same way.
# - Nothing else. PIPELINE_ANTHROPIC_API_KEY, OLLAMA_API_KEY and
#   CLAUDE_CODE_OAUTH_TOKEN reach agent children as well, and the `claude`
#   CLI child inherits GH_TOKEN too, because
#   app.backend_claude._first_party_claude_env() only drops the provider
#   redirect variables. CLAUDE_CODE_OAUTH_TOKEN is also the token the agent
#   process authenticates with. PIPELINE_NOTIFY_EMAIL_PASSWORD is stripped by
#   both denylists as well; SLACK_WEBHOOK_URL and that password are the only
#   two notification credentials this loader exports.
# So an agent - prompt-injectable code running as the same uid, whose Bash
# tool executes commands driven by repository content - can read the model
# keys, the OAuth token and (via the CLI child) the forge token. That is a
# tracked risk, not an accepted one; it is recorded in deploy/README.md,
# "Credentials", with the mitigations that bound it until a credential broker
# or a per-child scrub lands: scope every credential to what the pipeline
# needs, budget-cap the model account, and mount nothing an agent must not see.
# Changing this boundary means changing the strip sites above, not this file.
# The missing strips are deferred, not forgotten: SA-09 removes the model-key
# carrier from the `claude` CLI child and SF-03 adds the keys to the agent
# denylist (pipeline/execution.py::_AGENT_SECRET_ENV). Both files are outside
# this story's scope, which is why the deploy layer documents the gap instead
# of silently relying on it.
load_secret() {
    _secret_env=$1
    _secret_file_env=$2
    _secret_default=$3

    _secret_path=$(secret_file_path "$_secret_file_env" "$_secret_default") \
        || die "$_secret_env: unknown secret file variable $_secret_file_env"

    _secret_value=
    # Refuse a symlink before anything stat() resolves: `stat` follows links, so
    # without this any 0600 file the container uid owns (for example the OIDC
    # client secret) could be re-pointed at by ANTHROPIC_API_KEY_FILE and loaded
    # under a model-key name. The mount is a plain file written by the
    # orchestrator; a link is either a mistake or an attempt to widen what one
    # credential name can reach, so neither is accepted.
    if [ -h "$_secret_path" ]; then
        die "$_secret_env: secret file is a symlink; mount a regular file"
    fi
    if [ -f "$_secret_path" ]; then
        _secret_mode=$(stat_mode "$_secret_path") \
            || die "$_secret_env: cannot determine secret file mode"
        [ -n "$_secret_mode" ] \
            || die "$_secret_env: cannot determine secret file mode"
        # Group/other readable is a leak: any process in the container, including
        # an agent-spawned one, could read the credential from disk.
        [ $((0$_secret_mode & 077)) -eq 0 ] \
            || die "$_secret_env: secret file is group or other accessible; chmod 600 it"

        _secret_uid=$(stat_uid "$_secret_path") \
            || die "$_secret_env: cannot determine secret file owner"
        [ -n "$_secret_uid" ] \
            || die "$_secret_env: cannot determine secret file owner"
        # A file owned by someone else could be swapped between this check and
        # the read, so refuse it rather than trust a path we do not own.
        [ "$_secret_uid" = "$(id -u)" ] \
            || die "$_secret_env: secret file is not owned by this user"

        _secret_value=$(cat "$_secret_path") \
            || die "$_secret_env: secret file is not readable"
        # Empty, or nothing but whitespace, means "not mounted": an operator who
        # does not use this backend leaves the secret blank.
        case "$_secret_value" in
            *[![:space:]]*) ;;
            *) _secret_value= ;;
        esac
    else
        # Not mounted is not an error, but a directory in its place is a
        # misconfigured mount rather than an absent credential.
        if [ -e "$_secret_path" ]; then
            die "$_secret_env: secret file is not a regular file"
        fi
    fi

    if [ -z "$_secret_value" ]; then
        # Fail closed against inheritance: a credential never comes from an
        # environment value, so an ambient one is discarded here rather than
        # trusted as if the operator had mounted it.
        unset "$_secret_env"
        return 0
    fi

    # No eval: the assignment is performed by export itself, so the value is
    # never re-parsed as shell syntax.
    export "$_secret_env=$_secret_value"
    # Name only - the value never reaches a log line or a `die` message.
    log "loaded $_secret_env from secret file"
}

# Load every credential this image knows about, then derive the defaults that
# follow from them. Safe to call once, at start-up.
load_operator_credentials() {
    load_secret PIPELINE_ANTHROPIC_API_KEY ANTHROPIC_API_KEY_FILE /run/secrets/anthropic_api_key
    load_secret CLAUDE_CODE_OAUTH_TOKEN CLAUDE_CODE_OAUTH_TOKEN_FILE /run/secrets/claude_code_oauth_token
    load_secret GH_TOKEN GH_TOKEN_FILE /run/secrets/gh_token
    load_secret GITLAB_TOKEN GITLAB_TOKEN_FILE /run/secrets/gitlab_token
    load_secret OLLAMA_API_KEY OLLAMA_API_KEY_FILE /run/secrets/ollama_api_key
    load_secret PIPELINE_NOTIFY_EMAIL_PASSWORD PIPELINE_NOTIFY_EMAIL_PASSWORD_FILE /run/secrets/notify_email_password
    load_secret SLACK_WEBHOOK_URL SLACK_WEBHOOK_URL_FILE /run/secrets/slack_webhook_url

    # Same path indirection as the git token below: the GitLab helper reads
    # the file at call time, so only the path is exported.
    if [ -n "${GITLAB_TOKEN:-}" ] && [ -z "${PIPELINE_GITLAB_TOKEN_FILE:-}" ]; then
        _gitlab_token_path=$(secret_file_path GITLAB_TOKEN_FILE /run/secrets/gitlab_token) \
            || _gitlab_token_path=
        if [ -n "$_gitlab_token_path" ] && [ -e "$_gitlab_token_path" ]; then
            PIPELINE_GITLAB_TOKEN_FILE=$_gitlab_token_path
            export PIPELINE_GITLAB_TOKEN_FILE
        fi
        unset _gitlab_token_path
    fi

    # A forge token is the github token unless the operator says otherwise. A
    # GitLab token or a GitLab host list is a GitLab signal, so a deployment
    # that has one is not pinned to GitHub; set PIPELINE_FORGE to choose.
    if [ -n "${GH_TOKEN:-}" ] && [ -z "${GITLAB_TOKEN:-}" ] \
        && [ -z "${PIPELINE_GITLAB_HOSTS:-}" ] && [ -z "${PIPELINE_FORGE:-}" ]; then
        PIPELINE_FORGE=github
        export PIPELINE_FORGE
    fi

    # The clone path takes the token *path*, not the value, so the same mounted
    # file serves both the forge CLI and repo_clone. Derive it from the resolved
    # GH_TOKEN_FILE instead of hardcoding the default: an operator who points
    # GH_TOKEN_FILE elsewhere would otherwise leave the clone path aimed at an
    # empty (or stale) /run/secrets/gh_token. Only a path that actually yielded a
    # token is adopted, so an empty mount stays an absent credential.
    if [ -z "${PIPELINE_GIT_TOKEN_FILE:-}" ] && [ -n "${GH_TOKEN:-}" ]; then
        _git_token_path=$(secret_file_path GH_TOKEN_FILE /run/secrets/gh_token) \
            || _git_token_path=
        if [ -n "$_git_token_path" ] && [ -e "$_git_token_path" ]; then
            PIPELINE_GIT_TOKEN_FILE=$_git_token_path
            export PIPELINE_GIT_TOKEN_FILE
        fi
        unset _git_token_path
    fi

    configure_git_credentials
    configure_forge_ca
}

# A host is GitLab by the same rule as pipeline.forge.is_gitlab_host: gitlab.com,
# a name containing "gitlab", or an exact member of PIPELINE_GITLAB_HOSTS. The
# port is dropped first and the comparison is case-insensitive.
host_is_gitlab() {
    _gl_name=$(printf '%s' "${1%%:*}" | tr '[:upper:]' '[:lower:]')
    [ -n "$_gl_name" ] || return 1
    case "$_gl_name" in
        gitlab.com | *gitlab*) return 0 ;;
    esac
    _gl_listed=$(printf ',%s,' "${PIPELINE_GITLAB_HOSTS:-}" \
        | tr -d ' ' | tr '[:upper:]' '[:lower:]')
    case "$_gl_listed" in
        *",$_gl_name,"*) return 0 ;;
    esac
    return 1
}

# A host a credential helper may be written for: a DNS-style name with at most
# one colon, followed by digits. Anything else is skipped, never interpolated
# into a config key.
git_host_is_valid() {
    case "$1" in
        "" | *[!A-Za-z0-9.:-]* | *:*:* | :* | *:) return 1 ;;
        *:*)
            case "${1#*:}" in
                *[!0-9]*) return 1 ;;
            esac
            ;;
    esac
    return 0
}

# A token file is usable when it is named and readable. The helpers read it at
# call time, so this only decides whether a helper is written.
git_token_file_usable() {
    [ -n "$1" ] && [ -r "$1" ]
}

# Give every child git process the mounted forge tokens for the allowed hosts.
# Each host is offered at most one token, chosen by its forge:
# - a GitLab host gets PIPELINE_GITLAB_TOKEN_FILE as oauth2 (with
#   PIPELINE_FORGE=gitlab, PIPELINE_GIT_TOKEN_FILE serves GitLab hosts instead);
# - any other host gets PIPELINE_GIT_TOKEN_FILE as x-access-token, unless
#   PIPELINE_FORGE=gitlab makes that file a GitLab token.
# The helpers read the token file at call time, so the secret never enters
# .gitconfig, an argv list, or a log line. A host with no matching token has any
# helper a previous start left behind removed, so a stale GitHub helper cannot
# keep offering the GitHub token to a GitLab host.
configure_git_credentials() {
    # Normalised the way pipeline.forge does (trimmed, lower-cased), once, so
    # the helper choice below agrees with the Python side. PIPELINE_FORGE itself
    # is exported unchanged.
    _git_forge=$(printf '%s' "${PIPELINE_FORGE:-}" \
        | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' | tr '[:upper:]' '[:lower:]')
    _git_github_file=
    if git_token_file_usable "${PIPELINE_GIT_TOKEN_FILE:-}" \
        && [ "$_git_forge" != gitlab ]; then
        _git_github_file=$PIPELINE_GIT_TOKEN_FILE
    fi
    _git_gitlab_helper=
    if git_token_file_usable "${PIPELINE_GITLAB_TOKEN_FILE:-}"; then
        _git_gitlab_helper='!f() { echo username=oauth2; echo "password=$(cat "$PIPELINE_GITLAB_TOKEN_FILE")"; }; f'
    elif [ "$_git_forge" = gitlab ] && git_token_file_usable "${PIPELINE_GIT_TOKEN_FILE:-}"; then
        _git_gitlab_helper='!f() { echo username=oauth2; echo "password=$(cat "$PIPELINE_GIT_TOKEN_FILE")"; }; f'
    fi
    _git_github_helper=
    if [ -n "$_git_github_file" ]; then
        _git_github_helper='!f() { echo username=x-access-token; echo "password=$(cat "$PIPELINE_GIT_TOKEN_FILE")"; }; f'
    fi
    _git_hosts="${PIPELINE_REPO_URL_HOSTS:-github.com}"
    _git_old_ifs=$IFS
    IFS=,
    for _git_host in $_git_hosts; do
        git_host_is_valid "$_git_host" || continue
        if host_is_gitlab "$_git_host"; then
            _git_helper=$_git_gitlab_helper
        else
            _git_helper=$_git_github_helper
        fi
        if [ -z "$_git_helper" ]; then
            # Without HOME there is no global config to clean up, and no
            # helper is needed, so start-up carries on.
            if [ -n "${HOME:-}" ]; then
                git config --global --unset-all "credential.https://$_git_host.helper" 2>/dev/null || true
            fi
            continue
        fi
        # A helper must be written, and git writes it to $HOME/.gitconfig.
        [ -n "${HOME:-}" ] || die "HOME is unset; cannot configure git credentials"
        git config --global --replace-all "credential.https://$_git_host.helper" "$_git_helper" \
            || die "could not configure git credentials for the mounted token"
    done
    IFS=$_git_old_ifs
    unset _git_github_file _git_gitlab_helper _git_github_helper _git_helper
    unset _git_hosts _git_host _git_old_ifs _git_forge
    GIT_TERMINAL_PROMPT=0
    export GIT_TERMINAL_PROMPT
}

# A CA bundle file is usable when it is an absolute path to a readable regular
# file that holds a PEM certificate. Its content is never echoed.
forge_ca_file_is_valid() {
    case "$1" in
        /*) ;;
        *) return 1 ;;
    esac
    [ -f "$1" ] && [ -r "$1" ] \
        && grep -q -F -- '-----BEGIN CERTIFICATE-----' "$1"
}

# A host entry for the forge CA: host or host:port, the same rule as
# pipeline.forge_ca. The host is DNS-style labels with no empty label; the port
# is 1-65535 with no leading zero. Anything else is refused, never interpolated.
forge_ca_host_is_valid() {
    case "$1" in
        "" | .* | *. | *..* | *.:* | *:*:* | :* | *[!a-z0-9.:-]*) return 1 ;;
    esac
    case "$1" in
        *:*)
            _ca_port=${1#*:}
            case "$_ca_port" in
                [1-9] | [1-9][0-9] | [1-9][0-9][0-9] | [1-9][0-9][0-9][0-9] | [1-9][0-9][0-9][0-9][0-9]) ;;
                *) return 1 ;;
            esac
            [ "$_ca_port" -le 65535 ] || return 1
            ;;
    esac
    return 0
}

# Trust the operator's CA for each host in PIPELINE_FORGE_CA_HOSTS, through the
# global git config, as http.https://<host>/.sslCAInfo. Both variables unset is
# no CA. Otherwise both must be set and valid, the same rules pipeline.forge_ca
# applies, or start-up stops. The log names the host count only.
configure_forge_ca() {
    if [ -z "${PIPELINE_FORGE_CA_FILE:-}" ] && [ -z "${PIPELINE_FORGE_CA_HOSTS:-}" ]; then
        return 0
    fi
    forge_ca_file_is_valid "${PIPELINE_FORGE_CA_FILE:-}" \
        || die "PIPELINE_FORGE_CA_FILE must name a readable PEM certificate bundle"
    [ -n "${PIPELINE_FORGE_CA_HOSTS:-}" ] \
        || die "PIPELINE_FORGE_CA_HOSTS must list comma-separated host or host:port entries"
    [ -n "${HOME:-}" ] || die "HOME is unset; cannot configure the forge CA"
    # A trailing comma lets one loop read every entry, and an empty entry (a
    # doubled or trailing comma) is refused like any other malformed one.
    _ca_rest="$PIPELINE_FORGE_CA_HOSTS,"
    _ca_seen=,
    _ca_count=0
    while [ -n "$_ca_rest" ]; do
        _ca_piece=${_ca_rest%%,*}
        _ca_rest=${_ca_rest#*,}
        _ca_host=$(printf '%s' "$_ca_piece" \
            | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' | tr '[:upper:]' '[:lower:]')
        forge_ca_host_is_valid "$_ca_host" \
            || die "PIPELINE_FORGE_CA_HOSTS must list comma-separated host or host:port entries"
        case "$_ca_seen" in
            *",$_ca_host,"*) continue ;;
        esac
        _ca_seen="$_ca_seen$_ca_host,"
        git config --global --replace-all "http.https://$_ca_host/.sslCAInfo" "$PIPELINE_FORGE_CA_FILE" \
            || die "could not configure the forge CA"
        _ca_count=$((_ca_count + 1))
    done
    unset _ca_rest _ca_seen _ca_piece _ca_host _ca_port
    log "forge CA configured for $_ca_count hosts"
    unset _ca_count
}

# The repository root the server owns; everything the clone path is allowed to
# touch lives under PIPELINE_ALLOWED_REPO_ROOTS, which defaults to it.
#
# Mutable state belongs on the volume, so the directory is created with least
# privilege rather than inherited from the umask.
#
# Failure is treated differently for the two cases, because they mean different
# things:
# - An operator-supplied PIPELINE_REPOS_ROOT that cannot be created or tightened
#   is a misconfiguration on the trust boundary, so it is fatal. A warning would
#   leave PIPELINE_ALLOWED_REPO_ROOTS pointing at a path that does not exist, and
#   pipeline.workspace.check_repo_root_allowed() resolves allowlist entries
#   without requiring them to exist.
# - The image default (/var/lib/pipeline/repos) may simply be absent on a
#   developer host that runs the script outside the image. It stays best effort
#   rather than an abort, and it is not a fail-open: pipeline.repo_clone.
#   _make_dirs() creates the root and its parents mode 0750 at clone time, and
#   only beneath a path the allowlist already admitted.
ensure_repos_root() {
    if [ -n "${PIPELINE_REPOS_ROOT:-}" ]; then
        _repos_root_explicit=1
    else
        _repos_root_explicit=
    fi
    PIPELINE_REPOS_ROOT="${PIPELINE_REPOS_ROOT:-/var/lib/pipeline/repos}"
    # This path is operator-supplied and the mode tightening below mutates
    # whatever it resolves to, which for a bind mount is a host directory. A
    # symlink would let a typo (or a link planted by a process in the container)
    # chmod an unrelated tree, so refuse the link rather than follow it. stat()
    # follows links; nothing below is allowed to.
    if [ -h "$PIPELINE_REPOS_ROOT" ]; then
        die "PIPELINE_REPOS_ROOT is a symlink; point it at a real directory"
    fi
    if [ ! -d "$PIPELINE_REPOS_ROOT" ]; then
        [ ! -e "$PIPELINE_REPOS_ROOT" ] \
            || die "PIPELINE_REPOS_ROOT exists but is not a directory"
        if mkdir -p "$PIPELINE_REPOS_ROOT" 2>/dev/null \
            && chmod 0750 "$PIPELINE_REPOS_ROOT" 2>/dev/null; then :; else
            if [ -n "$_repos_root_explicit" ]; then
                die "PIPELINE_REPOS_ROOT could not be created with mode 0750; mount a writable volume"
            fi
            log "warning: PIPELINE_REPOS_ROOT could not be created; the clone path creates it at clone time"
        fi
    fi
    # A pre-existing root is the clone trust boundary, so it gets the same
    # fail-closed treatment as a mounted secret: tighten it to the created mode
    # and refuse to start if it stays group-writable or accessible to other
    # users (a writable root lets any process in the container plant a
    # repository an agent then runs). 0750 - group read/traverse, no other
    # access - is the norm here, so the mask is group write plus every "other"
    # bit, not the secrets' 077.
    if [ -d "$PIPELINE_REPOS_ROOT" ]; then
        _repos_mode=$(stat_mode "$PIPELINE_REPOS_ROOT") \
            || die "PIPELINE_REPOS_ROOT: cannot determine directory mode"
        if [ -n "$_repos_mode" ] && [ $((0$_repos_mode & 027)) -ne 0 ]; then
            # A mount point is somebody else's tree - for a bind mount, the
            # host's. Never chmod it from in here; the operator sets the mode on
            # the volume and a wrong mode is a start-up error, not a silent
            # repair of a directory this process does not own.
            if is_mount_point "$PIPELINE_REPOS_ROOT"; then
                die "PIPELINE_REPOS_ROOT is a mount point that is group writable or other accessible; chmod 750 the mounted directory"
            fi
            chmod 0750 "$PIPELINE_REPOS_ROOT" 2>/dev/null || true
            _repos_mode=$(stat_mode "$PIPELINE_REPOS_ROOT") \
                || die "PIPELINE_REPOS_ROOT: cannot determine directory mode"
            if [ -z "$_repos_mode" ] || [ $((0$_repos_mode & 027)) -ne 0 ]; then
                die "PIPELINE_REPOS_ROOT is group writable or other accessible; chmod 750 it"
            fi
        fi
    fi
    PIPELINE_ALLOWED_REPO_ROOTS="${PIPELINE_ALLOWED_REPO_ROOTS:-$PIPELINE_REPOS_ROOT}"
    export PIPELINE_REPOS_ROOT PIPELINE_ALLOWED_REPO_ROOTS
}
