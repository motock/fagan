"""Registry of the tenant settings keys and how each one combines across layers.

Declarative only: ``pipeline.settings_resolve`` applies the layer rules.
``kind`` is one of ``lock`` (read only from the deployment layer),
``ceiling`` (a layer may only tighten, unless the layer above opts in with
``allow_loosen``) or ``pref`` (the most specific valid layer wins).
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any

from app.plugin_loader import (
    PluginError,
    load_plugin,
    plugin_env_name,
    require_allowlist,
)
from pipeline.ownership import MAX_LENIENT_OWNER, _single_line
from pipeline.secret_refs import SecretRefError, parse_ref
from pipeline.test_scope import TEST_SCOPE_VALUES

LAYERS = ("deployment", "org", "team", "team_repo")
REQUEST_LAYER = "request"

_ALL_LAYERS = LAYERS
_TEST_SCOPE_LAYERS = LAYERS + (REQUEST_LAYER,)

SETTINGS_KEYS_SEAM = "settings_keys"
_PLUGIN_ENV = plugin_env_name(SETTINGS_KEYS_SEAM)
_PLURAL_PLUGIN_ENV = _PLUGIN_ENV + "S"
_KINDS = ("lock", "ceiling", "pref")
_TYPES = ("bool", "int", "enum")
_NAME_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")


def _on_is_tighter(a: bool, b: bool) -> bool:
    return a or b


_AUTONOMY_LEVELS = ("dry-run", "gated", "full")  # tightest first


def _lower_autonomy_is_tighter(a: str, b: str) -> str:
    return a if _AUTONOMY_LEVELS.index(a) <= _AUTONOMY_LEVELS.index(b) else b


_CLEAN_TREE_MODES = ("on", "shadow", "off")  # tightest first


def _clean_tree_tighter(a: str, b: str) -> str:
    return a if _CLEAN_TREE_MODES.index(a) <= _CLEAN_TREE_MODES.index(b) else b


def _off_is_tighter(a: bool, b: bool) -> bool:
    return a and b


def _shadow_is_tighter(a: str, b: str) -> str:
    return "shadow" if "shadow" in (a, b) else "execute"


def _lower_is_tighter(a: int, b: int) -> int:
    return min(a, b)


def _test_scope_tighter(a: str, b: str) -> str:
    return min(a, b, key=TEST_SCOPE_VALUES.index)


def _accepts_role_routing(value: Any) -> bool:
    """True when *value* pins each role to a provider and model declared in the
    live model registry (``PIPELINE_MODEL_REGISTRY_PATH`` or the repo default),
    or to an undeclared Ollama cloud model that resolution would accept
    (``is_allowed_undeclared_cloud_model``). The value check and role
    resolution apply the same rule.

    Every deny path returns False: a malformed value, an undeclared provider or
    model that is not an allowed cloud model, or a registry that cannot be read.
    """
    # Imported here: app.* must not load at module import (see test_preflight).
    from app.role_registry import (
        RoleRegistryError,
        is_allowed_undeclared_cloud_model,
        load_registry,
    )

    if not isinstance(value, dict):
        return False
    try:
        providers = load_registry().get("providers", {})
    except (OSError, RoleRegistryError):
        return False
    if not isinstance(providers, dict):
        return False
    for role, pin in value.items():
        if not isinstance(role, str) or not role or not isinstance(pin, dict):
            return False
        if set(pin) != {"provider", "model"}:
            return False
        provider, model = pin["provider"], pin["model"]
        if not isinstance(provider, str) or not isinstance(model, str):
            return False
        provider_cfg = providers.get(provider)
        if not isinstance(provider_cfg, dict):
            return False
        if model in provider_cfg.get("models", {}):
            continue
        if not is_allowed_undeclared_cloud_model(provider, model):
            return False
    return True


def _accepts_notification_routes(value: Any) -> bool:
    """True when *value* is a well-formed layer ``notification_routes`` value for
    the namespace bound to this write.

    Every deny path returns False: a malformed value, an inline secret, an
    environment name outside the default namespace, or a route to an instance
    the layer does not declare.
    """
    # Imported here: the notification modules load channel types and must not
    # run at module import (see the import guard in test_preflight).
    from pipeline.actor import current_namespace
    from pipeline.notification_routing import (
        NotificationConfigError,
        parse_layer_routes,
    )

    try:
        parse_layer_routes(value, current_namespace())
    except NotificationConfigError:
        return False
    return True


# Optional on both intake shapes: see _has_intake_fields.
CONFIGURED_BY_FIELD = "configured_by"

# Jira Cloud settings shapes (the jira_site and jira_board accept functions).
# Pure: no I/O, no logging. A malformed value is refused without echoing it,
# since a token-shaped value may have been pasted into the wrong field. The
# empty dict is the safe value for both keys (the integration is off).
SITE_FIELDS = frozenset({"site", "email", "token_ref", "account_id"})
BOARD_FIELDS = frozenset(
    {"enabled", "project_key", "repo_url", "poll_seconds", "status"}
)
STATUS_FIELDS = frozenset({"in_progress", "in_review", "done", "parent_review"})

POLL_SECONDS_MIN = 60
POLL_SECONDS_MAX = 3600
STATUS_NAME_MAX = 60

# Jira Cloud only: a single DNS label under atlassian.net, no path, no port.
SITE_RE = re.compile(r"https://[a-z0-9][a-z0-9-]{0,62}\.atlassian\.net")
EMAIL_RE = re.compile(r"[^@\s/]+@[^@\s/]+\.[^@\s/]+")
ACCOUNT_ID_RE = re.compile(r"[A-Za-z0-9:_-]{1,128}")
PROJECT_KEY_RE = re.compile(r"[A-Z][A-Z0-9_]{1,9}")
# Plain https only: no userinfo, query, fragment or port, so a URL that is
# later logged or shown cannot carry a credential.
REPO_URL_RE = re.compile(r"https://[A-Za-z0-9.-]+(?:/[A-Za-z0-9._~-]+)+")

JIRA_SITE_TYPE = "jira_site"
JIRA_BOARD_TYPE = "jira_board"


def _is_str(value: Any) -> bool:
    return isinstance(value, str)


def _is_plain_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_status_name(value: Any) -> bool:
    return (
        _is_str(value)
        and 1 <= len(value) <= STATUS_NAME_MAX
        and value.strip() != ""
        and value.isprintable()
    )


def _is_token_ref(value: Any) -> bool:
    if not _is_str(value):
        return False
    try:
        parse_ref(value)
    except SecretRefError:
        return False
    return True


def accepts_jira_site(value: Any) -> bool:
    """True for the empty safe value or a well-formed ``jira_site`` value."""
    if isinstance(value, dict) and not value:
        return True
    if not isinstance(value, dict) or set(value) != SITE_FIELDS:
        return False
    return (
        _is_str(value["site"])
        and SITE_RE.fullmatch(value["site"]) is not None
        and _is_str(value["email"])
        and EMAIL_RE.fullmatch(value["email"]) is not None
        and _is_token_ref(value["token_ref"])
        and _is_str(value["account_id"])
        and ACCOUNT_ID_RE.fullmatch(value["account_id"]) is not None
    )


def _is_configured_by(value: Any) -> bool:
    """True for a single-line subject of at most 256 characters once stripped."""
    if not isinstance(value, str) or not _single_line(value):
        return False
    return 0 < len(value.strip()) <= MAX_LENIENT_OWNER


def _has_intake_fields(value: dict[str, Any], required: frozenset[str]) -> bool:
    """True when *value* holds exactly *required*, optionally plus ``configured_by``.

    ``configured_by`` names the subject that configured the team's intake, which
    the intake makes the plan's delegate. Nothing else may be added.
    """
    keys = set(value)
    if keys == required:
        return True
    return keys == required | {CONFIGURED_BY_FIELD} and _is_configured_by(
        value[CONFIGURED_BY_FIELD]
    )


def accepts_jira_board(value: Any) -> bool:
    """True for the empty safe value or a well-formed ``jira_board`` value."""
    if isinstance(value, dict) and not value:
        return True
    if not isinstance(value, dict) or not _has_intake_fields(value, BOARD_FIELDS):
        return False
    status = value["status"]
    if not isinstance(status, dict) or set(status) != STATUS_FIELDS:
        return False
    return (
        isinstance(value["enabled"], bool)
        and _is_str(value["project_key"])
        and PROJECT_KEY_RE.fullmatch(value["project_key"]) is not None
        and _is_str(value["repo_url"])
        and REPO_URL_RE.fullmatch(value["repo_url"]) is not None
        and _is_plain_int(value["poll_seconds"])
        and POLL_SECONDS_MIN <= value["poll_seconds"] <= POLL_SECONDS_MAX
        and all(_is_status_name(status[name]) for name in STATUS_FIELDS)
    )


# GitHub Issues settings shape (the github_issues accept function). Pure, like
# the Jira shapes. github.com only: GitHub Enterprise Server hosts are refused.
GITHUB_ISSUES_FIELDS = frozenset(
    {"enabled", "repo_url", "label", "poll_seconds", "token_ref"}
)
GITHUB_ISSUE_LABEL_RE = re.compile(r"[A-Za-z0-9._-]{1,50}")
GITHUB_REPO_PREFIX = "https://github.com/"


def accepts_github_issues(value: Any) -> bool:
    """True for the empty safe value or a well-formed ``github_issues`` value.

    ``token_ref`` is "" (use the team's repository token) or a ``secret://``
    reference, so the issues client can hold a credential with narrower rights.
    """
    if isinstance(value, dict) and not value:
        return True
    if not isinstance(value, dict) or not _has_intake_fields(
        value, GITHUB_ISSUES_FIELDS
    ):
        return False
    repo_url = value["repo_url"]
    token_ref = value["token_ref"]
    return (
        isinstance(value["enabled"], bool)
        and _is_str(repo_url)
        and repo_url.startswith(GITHUB_REPO_PREFIX)
        and REPO_URL_RE.fullmatch(repo_url) is not None
        and _is_str(value["label"])
        and GITHUB_ISSUE_LABEL_RE.fullmatch(value["label"]) is not None
        and _is_plain_int(value["poll_seconds"])
        and POLL_SECONDS_MIN <= value["poll_seconds"] <= POLL_SECONDS_MAX
        and _is_str(token_ref)
        and (token_ref == "" or _is_token_ref(token_ref))
    )


# GitLab Issues settings shape (the gitlab_issues accept function). Pure, like
# the GitHub shape; the origin allow-list and the public-address rule are
# checked by the client, not here. The repository is <group>/<project>.
GITLAB_ISSUES_FIELDS = frozenset(
    {"enabled", "repo_url", "label", "poll_seconds", "token_ref"}
)
GITLAB_REPO_URL_RE = re.compile(
    r"https://(?P<host>[A-Za-z0-9.-]+)(?::(?P<port>[0-9]{1,5}))?"
    r"/(?P<group>[A-Za-z0-9._-]+)/(?P<project>[A-Za-z0-9._-]+)"
)
_MAX_PORT = 65535


def _is_gitlab_path_name(value: str) -> bool:
    # The same rule as the client's project-path check: no "..", not all dots.
    return ".." not in value and value.strip(".") != ""


def _is_gitlab_repo_url(value: str) -> bool:
    match = GITLAB_REPO_URL_RE.fullmatch(value)
    if match is None:
        return False
    port = match.group("port")
    if port is not None and not 1 <= int(port) <= _MAX_PORT:
        return False
    return _is_gitlab_path_name(match.group("group")) and _is_gitlab_path_name(
        match.group("project")
    )


def accepts_gitlab_issues(value: Any) -> bool:
    """True for the empty safe value or a well-formed ``gitlab_issues`` value.

    ``token_ref`` is "" (use the team's GitLab token) or a ``secret://``
    reference, as for ``github_issues``.
    """
    if isinstance(value, dict) and not value:
        return True
    if not isinstance(value, dict) or not _has_intake_fields(
        value, GITLAB_ISSUES_FIELDS
    ):
        return False
    repo_url = value["repo_url"]
    token_ref = value["token_ref"]
    return (
        isinstance(value["enabled"], bool)
        and _is_str(repo_url)
        and _is_gitlab_repo_url(repo_url)
        and _is_str(value["label"])
        and GITHUB_ISSUE_LABEL_RE.fullmatch(value["label"]) is not None
        and _is_plain_int(value["poll_seconds"])
        and POLL_SECONDS_MIN <= value["poll_seconds"] <= POLL_SECONDS_MAX
        and _is_str(token_ref)
        and (token_ref == "" or _is_token_ref(token_ref))
    )


@dataclass(frozen=True)
class SettingKey:
    name: str
    type: str
    kind: str
    safe_value: Any
    allowed_layers: tuple[str, ...]
    legacy_env: str
    tighter: Callable[[Any, Any], Any] | None = None
    choices: tuple[str, ...] = ()
    # Inclusive (low, high) limits for an int key; None keeps the positive-int rule.
    bounds: tuple[int, int] | None = None

    def accepts(self, value: Any) -> bool:
        if self.type == "bool":
            return isinstance(value, bool)
        if self.type == "int":
            # Timeouts and worker counts are positive; 0 and negatives are invalid.
            if not isinstance(value, int) or isinstance(value, bool):
                return False
            low, high = self.bounds or (1, value)
            return low <= value <= high
        if self.type == "str":
            return isinstance(value, str)
        if self.type == "routing":
            return _accepts_role_routing(value)
        if self.type == "notification_routes":
            return _accepts_notification_routes(value)
        if self.type == "jira_site":
            return accepts_jira_site(value)
        if self.type == "jira_board":
            return accepts_jira_board(value)
        if self.type == "github_issues":
            return accepts_github_issues(value)
        if self.type == "gitlab_issues":
            return accepts_gitlab_issues(value)
        return isinstance(value, str) and value in self.choices


CORE_REGISTRY: dict[str, SettingKey] = {
    key.name: key
    for key in (
        SettingKey(
            name="merge_ci_gate",
            type="bool",
            kind="ceiling",
            safe_value=True,
            allowed_layers=_ALL_LAYERS,
            legacy_env="PIPELINE_MERGE_CI_GATE",
            tighter=_on_is_tighter,
        ),
        SettingKey(
            name="merge_build_gate",
            type="bool",
            kind="ceiling",
            safe_value=True,
            allowed_layers=_ALL_LAYERS,
            legacy_env="PIPELINE_MERGE_BUILD_GATE",
            tighter=_on_is_tighter,
        ),
        SettingKey(
            name="test_scope",
            type="enum",
            kind="ceiling",
            safe_value=TEST_SCOPE_VALUES[0],
            allowed_layers=_TEST_SCOPE_LAYERS,
            legacy_env="PIPELINE_TEST_SCOPE",
            tighter=_test_scope_tighter,
            choices=TEST_SCOPE_VALUES,
        ),
        # Deployment-only: when True, the deployment layer's test_scope is final
        # for every tenant (see pipeline.test_scope.resolve_test_scope).
        SettingKey(
            name="tenant_test_policy_locked",
            type="bool",
            kind="lock",
            safe_value=False,
            allowed_layers=("deployment",),
            legacy_env="",
        ),
        # Deployment-only: when True, a story that resolved scoped (CI gates
        # the merge) runs no test command on the pipeline host.
        SettingKey(
            name="host_tests_skipped",
            type="bool",
            kind="lock",
            safe_value=False,
            allowed_layers=("deployment",),
            legacy_env="",
        ),
        # Comma-separated repository-relative test paths or node ids that a
        # scoped run always includes (see pipeline.test_scope_always).
        SettingKey(
            name="test_scope_always",
            type="str",
            kind="pref",
            safe_value="",
            allowed_layers=_ALL_LAYERS,
            legacy_env="",
        ),
        # Most existing tests that read a changed file a scoped run adds
        # (see pipeline.test_scope_related); 0 turns the rule off.
        SettingKey(
            name="test_scope_related_max",
            type="int",
            kind="pref",
            safe_value=100,
            allowed_layers=_ALL_LAYERS,
            legacy_env="",
            bounds=(0, 2000),
        ),
        # Deployment-only: when True, the scheduler dispatches no new story and
        # redispatches no interrupted one on any plan (see pipeline.dispatch_hold).
        SettingKey(
            name="dispatch_hold",
            type="bool",
            kind="lock",
            safe_value=False,
            allowed_layers=("deployment",),
            legacy_env="",
        ),
        SettingKey(
            name="merge_ci_timeout_s",
            type="int",
            kind="pref",
            safe_value=900,
            allowed_layers=_ALL_LAYERS,
            legacy_env="PIPELINE_MERGE_CI_TIMEOUT",
        ),
        SettingKey(
            name="merge_readiness_timeout_s",
            type="int",
            kind="pref",
            safe_value=180,
            allowed_layers=_ALL_LAYERS,
            legacy_env="PIPELINE_MERGE_READINESS_TIMEOUT",
        ),
        SettingKey(
            name="rework_on_ci_fail",
            type="bool",
            kind="pref",
            safe_value=False,
            allowed_layers=_ALL_LAYERS,
            legacy_env="PIPELINE_REWORK_ON_CI_FAIL",
        ),
        SettingKey(
            name="reverify_full_suite",
            type="bool",
            kind="pref",
            safe_value=False,
            allowed_layers=_ALL_LAYERS,
            legacy_env="PIPELINE_REVERIFY_FULL_SUITE",
        ),
        SettingKey(
            name="grade_xdist_workers",
            type="int",
            kind="ceiling",
            safe_value=1,
            allowed_layers=_ALL_LAYERS,
            legacy_env="PIPELINE_GRADE_XDIST_WORKERS",
            tighter=_lower_is_tighter,
        ),
        SettingKey(
            name="grade_clean_tree",
            type="enum",
            kind="ceiling",
            safe_value="off",
            allowed_layers=_ALL_LAYERS,
            legacy_env="",
            tighter=_clean_tree_tighter,
            choices=_CLEAN_TREE_MODES,
        ),
        SettingKey(
            name="grade_setup",
            type="str",
            kind="pref",
            safe_value="",
            allowed_layers=_ALL_LAYERS,
            legacy_env="",
        ),
        # Before role_routing: both have an empty legacy name, and the env guard
        # maps each legacy name to the last registry key that declares it.
        SettingKey(
            name="notification_routes",
            type="notification_routes",
            kind="pref",
            safe_value={},
            # The deployment layer is the host's own file, so it never holds these.
            allowed_layers=LAYERS[1:],
            # A new key has no retired environment name to refuse.
            legacy_env="",
        ),
        SettingKey(
            name="role_routing",
            type="routing",
            kind="pref",
            safe_value={},
            # Every layer except the host-only deployment layer, which LAYERS lists first.
            allowed_layers=LAYERS[1:],
            # A new key has no retired environment name to refuse.
            legacy_env="",
        ),
        SettingKey(
            name="autonomy",
            type="enum",
            kind="ceiling",
            safe_value="gated",
            allowed_layers=_ALL_LAYERS,
            legacy_env="",
            tighter=_lower_autonomy_is_tighter,
            choices=_AUTONOMY_LEVELS,
        ),
        SettingKey(
            name="auto_merge",
            type="bool",
            kind="ceiling",
            safe_value=True,
            allowed_layers=_ALL_LAYERS,
            legacy_env="",
            tighter=_off_is_tighter,
        ),
        SettingKey(
            name="triage_mode",
            type="enum",
            kind="ceiling",
            safe_value="shadow",
            allowed_layers=_ALL_LAYERS,
            legacy_env="",
            tighter=_shadow_is_tighter,
            choices=("shadow", "execute"),
        ),
        SettingKey(
            name="park_option_count",
            type="int",
            kind="pref",
            safe_value=3,
            allowed_layers=LAYERS[1:],
            legacy_env="",
            bounds=(2, 5),
        ),
        SettingKey(
            # How many recent human answers to the same park class the overlord
            # sees as precedent when it rules; 0 turns the block off.
            name="overlord_precedent_limit",
            type="int",
            kind="pref",
            safe_value=8,
            allowed_layers=_ALL_LAYERS,
            legacy_env="",
            bounds=(0, 50),
        ),
        SettingKey(
            # Correction-signal rule proposals (ADR 0018). Off by default; the
            # deployment layer's false is a kill switch for every team.
            name="rule_proposals_enabled",
            type="bool",
            kind="ceiling",
            safe_value=False,
            allowed_layers=("deployment", "org", "team"),
            legacy_env="",
            tighter=_off_is_tighter,
        ),
        SettingKey(
            # Occurrences of one correction class before a rule is proposed.
            # Never below 3, the ADR 0018 floor.
            name="rule_proposal_min_occurrences",
            type="int",
            kind="pref",
            safe_value=3,
            allowed_layers=("org", "team"),
            legacy_env="",
            bounds=(3, 20),
        ),
        SettingKey(
            # The look-back window for correction signals. Never above 90 days,
            # the signal retention period.
            name="rule_proposal_window_days",
            type="int",
            kind="pref",
            safe_value=30,
            allowed_layers=("org", "team"),
            legacy_env="",
            bounds=(1, 90),
        ),
        SettingKey(
            # The Jira Cloud site and its service account. Org layer only: the
            # token reference is a tenant credential, not a team preference.
            name="jira_site",
            type="jira_site",
            kind="pref",
            safe_value={},
            allowed_layers=("org",),
            legacy_env="",
        ),
        SettingKey(
            # The board a team's plans are read from. Team layer only.
            name="jira_board",
            type="jira_board",
            kind="pref",
            safe_value={},
            allowed_layers=("team",),
            legacy_env="",
        ),
        SettingKey(
            # The GitHub repository whose labelled issues a team's plans are
            # read from. Team layer only, like jira_board.
            name="github_issues",
            type="github_issues",
            kind="pref",
            safe_value={},
            allowed_layers=("team",),
            legacy_env="",
        ),
        SettingKey(
            # The GitLab project whose labelled issues a team's plans are read
            # from. Team layer only; the origin's allow-list is checked by the
            # client, not here.
            name="gitlab_issues",
            type="gitlab_issues",
            kind="pref",
            safe_value={},
            allowed_layers=("team",),
            legacy_env="",
        ),
        SettingKey(
            # Whether a plan that completes may file a proposal to update the
            # repository's CLAUDE.md or AGENTS.md. Off unless a layer turns it on.
            name="repo_instructions_proposals",
            type="bool",
            kind="pref",
            safe_value=False,
            allowed_layers=_ALL_LAYERS,
            legacy_env="",
        ),
    )
}


def _is_layer_subset(layers: Any) -> bool:
    return isinstance(layers, tuple) and all(layer in LAYERS for layer in layers)


def _choices_match_type(key: SettingKey) -> bool:
    if key.type != "enum":
        return key.choices == ()
    return (
        isinstance(key.choices, tuple)
        and len(key.choices) > 0
        and all(isinstance(choice, str) for choice in key.choices)
    )


def _validate_plugin_key(
    index: int, entry: Any, known: Mapping[str, SettingKey]
) -> SettingKey:
    """Return *entry* if it is a well-formed new key, else raise PluginError.

    Messages name the rule and the entry's position, never its values: a
    plugin entry may carry identifiers the operator did not intend to log.
    """
    where = f"settings key plugin entry {index}"
    if not isinstance(entry, SettingKey):
        raise PluginError(f"{where} is not a SettingKey")
    if not isinstance(entry.name, str) or not _NAME_RE.fullmatch(entry.name):
        raise PluginError(f"{where} has an invalid name")
    if entry.name in known:
        raise PluginError(f"{where} collides with an existing key")
    if entry.type not in _TYPES:
        raise PluginError(f"{where} has an unknown type")
    if entry.kind not in _KINDS:
        raise PluginError(f"{where} has an unknown kind")
    if not _is_layer_subset(entry.allowed_layers):
        raise PluginError(f"{where} lists a layer outside LAYERS")
    if not _choices_match_type(entry):
        raise PluginError(f"{where} has choices that do not match its type")
    if entry.kind == "ceiling":
        if not callable(entry.tighter):
            raise PluginError(f"{where} is a ceiling without a tighter function")
    elif entry.tighter is not None:
        raise PluginError(f"{where} sets tighter but is not a ceiling")
    if entry.legacy_env != "":
        raise PluginError(f"{where} must not declare a legacy environment name")
    if not entry.accepts(entry.safe_value):
        raise PluginError(f"{where} has a default its own type rejects")
    return entry


def _plugin_keys(
    core: Mapping[str, SettingKey], environ: Mapping[str, str]
) -> list[SettingKey]:
    """Return the validated operator-plugin keys, or raise PluginError."""
    if str(environ.get(_PLURAL_PLUGIN_ENV, "")).strip():
        # The loader would ignore this variable; refuse rather than run without it.
        raise PluginError(f"{_PLURAL_PLUGIN_ENV} is not supported; use {_PLUGIN_ENV}")
    require_allowlist(SETTINGS_KEYS_SEAM, environ)
    factory = load_plugin(SETTINGS_KEYS_SEAM, environ)
    if factory is None:
        return []
    try:
        entries = list(factory())
    except Exception as exc:  # any plugin failure fails closed
        raise PluginError("settings key plugin failed while building its keys") from exc
    known = dict(core)
    keys = []
    for index, entry in enumerate(entries):
        key = _validate_plugin_key(index, entry, known)
        known[key.name] = key
        keys.append(key)
    return keys


class _Registry(dict):
    """A plain dict of core keys that merges operator plugin keys on first read.

    Callers read and patch it as they always have. The plugin keys are validated
    and merged once; a plugin that fails validation makes every read raise, so
    the registry never runs without the keys the operator configured.
    """

    def __init__(self, core: Mapping[str, SettingKey]) -> None:
        super().__init__(core)
        self._core = core
        self._merged = False
        self._plugin_names: tuple[str, ...] = ()

    def _ensure(self) -> None:
        if self._merged:
            return
        keys = _plugin_keys(self._core, os.environ)
        for key in keys:
            dict.__setitem__(self, key.name, key)
        self._plugin_names = tuple(key.name for key in keys)
        self._merged = True

    def _reset(self) -> None:
        """Drop the plugin keys so the next read re-reads the environment."""
        for name in self._plugin_names:
            dict.pop(self, name, None)
        self._plugin_names = ()
        self._merged = False

    def __getitem__(self, name: str) -> SettingKey:
        self._ensure()
        return super().__getitem__(name)

    def __contains__(self, name: object) -> bool:
        self._ensure()
        return super().__contains__(name)

    def __iter__(self) -> Iterator[str]:
        self._ensure()
        return super().__iter__()

    def __len__(self) -> int:
        self._ensure()
        return super().__len__()

    def get(self, name: str, default: Any = None) -> Any:
        self._ensure()
        return super().get(name, default)

    def keys(self):
        self._ensure()
        return super().keys()

    def values(self):
        self._ensure()
        return super().values()

    def items(self):
        self._ensure()
        return super().items()


REGISTRY: dict[str, SettingKey] = _Registry(CORE_REGISTRY)
