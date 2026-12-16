"""Loader/validator for a repo's optional root ``.fagan.json`` config.

A target repo may declare how fagan tests, lints and builds it by placing a
``.fagan.json`` file at its root. When present it wins over marker detection.
"""

import json
import sys
from pathlib import Path

from .context_sources import validate_context_config

_ALLOWED_KEYS = {
    "test_cmd",
    "test_cwd",
    "test_globs",
    "lint_cmd",
    "build_cmd",
    "context",
    "companion_files",
}
_COMMAND_KEYS = ("test_cmd", "lint_cmd", "build_cmd")


class RepoConfigError(ValueError):
    """Raised when a repo's ``.fagan.json`` is missing, malformed or invalid."""


def load_repo_config(repo_root: Path) -> dict | None:
    """Load and validate ``<repo_root>/.fagan.json``.

    Returns ``None`` when the file does not exist. Otherwise parses and
    validates it, raising :class:`RepoConfigError` with a message naming the
    offending key. Never falls back silently.
    """
    path = Path(repo_root) / ".fagan.json"
    if not path.exists():
        return None
    if not path.is_file():
        raise RepoConfigError(f".fagan.json is not a regular file: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise RepoConfigError(f"invalid JSON in .fagan.json: {error}") from error
    if not isinstance(data, dict):
        raise RepoConfigError(
            f".fagan.json must contain a JSON object, got {type(data).__name__}"
        )
    for key in data:
        if key not in _ALLOWED_KEYS:
            raise RepoConfigError(f"unknown key in .fagan.json: {key!r}")
    for key in _COMMAND_KEYS:
        if key in data:
            _validate_command_key(key, data[key])
    if "test_cwd" in data:
        _validate_test_cwd(Path(repo_root), data["test_cwd"])
    if "test_globs" in data:
        value = data["test_globs"]
        if not isinstance(value, list) or not all(
            isinstance(item, str) and item for item in value
        ):
            raise RepoConfigError(
                "test_globs in .fagan.json must be a list of non-empty strings"
            )
    if "context" in data:
        _validate_context(data["context"])
    if "companion_files" in data:
        _validate_companion_files(data["companion_files"])
    return data


_MAX_COMPANION_RULES = 100
_MAX_COMPANION_WHY = 300
_COMPANION_CONDITIONS = ("when_files", "when_brief")


def _validate_companion_files(value) -> None:
    if (
        not isinstance(value, list)
        or not value
        or len(value) > _MAX_COMPANION_RULES
    ):
        raise RepoConfigError(
            "companion_files in .fagan.json must be a non-empty list of at most "
            f"{_MAX_COMPANION_RULES} rules"
        )
    for position, rule in enumerate(value):
        _validate_companion_rule(position, rule)


def _validate_companion_rule(position: int, rule) -> None:
    where = f"companion_files[{position}] in .fagan.json"
    if not isinstance(rule, dict):
        raise RepoConfigError(f"{where} must be an object")
    allowed = {*_COMPANION_CONDITIONS, "needs", "why"}
    for key in rule:
        if key not in allowed:
            raise RepoConfigError(f"{where} has unknown key {key!r}")
    if not any(key in rule for key in _COMPANION_CONDITIONS):
        raise RepoConfigError(f"{where} needs when_files or when_brief")
    for key in _COMPANION_CONDITIONS:
        if key in rule:
            _validate_companion_strings(where, key, rule[key])
    needs = rule.get("needs")
    if not isinstance(needs, list) or not needs:
        raise RepoConfigError(f"{where}: needs must be a non-empty list of paths")
    for path in needs:
        if not _is_repo_relative_path(path):
            raise RepoConfigError(
                f"{where}: needs entry {path!r} must be a repo-relative path"
            )
    if "why" in rule:
        why = rule["why"]
        if not isinstance(why, str) or not why or len(why) > _MAX_COMPANION_WHY:
            raise RepoConfigError(
                f"{where}: why must be a non-empty string of at most "
                f"{_MAX_COMPANION_WHY} characters"
            )


def _validate_companion_strings(where: str, key: str, value) -> None:
    if (
        not isinstance(value, list)
        or not value
        or not all(isinstance(item, str) and item for item in value)
    ):
        raise RepoConfigError(
            f"{where}: {key} must be a non-empty list of non-empty strings"
        )


def _is_repo_relative_path(value) -> bool:
    if not isinstance(value, str) or not value:
        return False
    if value.startswith("/") or "\\" in value or "\x00" in value:
        return False
    return ".." not in value.split("/")


def _validate_context(value) -> None:
    if isinstance(value, dict):
        for key in sorted(value.keys() - {"sources"}, key=str):
            raise RepoConfigError(
                f"unknown key in .fagan.json context: {key!r} (only 'sources' is allowed)"
            )
    errors = validate_context_config(value, repo_level=True)
    if errors:
        raise RepoConfigError("; ".join(errors))


def _validate_command_key(key: str, value) -> None:
    if (
        not isinstance(value, list)
        or not value
        or not all(isinstance(item, str) and item for item in value)
    ):
        raise RepoConfigError(
            f"{key} in .fagan.json must be a non-empty list of non-empty strings"
        )


def _validate_test_cwd(repo_root: Path, value) -> None:
    if not isinstance(value, str) or not value:
        raise RepoConfigError("test_cwd in .fagan.json must be a non-empty string")
    relative = Path(value)
    if relative.is_absolute():
        raise RepoConfigError(f"test_cwd in .fagan.json must be relative: {value!r}")
    if ".." in relative.parts:
        raise RepoConfigError(
            f"test_cwd in .fagan.json must not contain '..': {value!r}"
        )
    root = Path(repo_root).resolve()
    resolved = (root / relative).resolve()
    if not resolved.is_dir() or not resolved.is_relative_to(root):
        raise RepoConfigError(
            f"test_cwd in .fagan.json must be an existing directory inside the repo: {value!r}"
        )


def invalid_config_command(error: RepoConfigError) -> list[str]:
    """Return a shell-free command that exits non-zero printing the reason.

    Used so a gate goes visibly red instead of crashing the scheduler when a
    repo's ``.fagan.json`` is invalid.
    """
    message = "fagan: invalid .fagan.json: " + str(error)
    return [sys.executable, "-c", f"import sys; sys.exit({message!r})"]