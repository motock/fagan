"""The test command of the nested project that owns a story's acceptance fixtures.

``detect_test_command`` answers for the whole repository from its root. A story
whose fixtures live in a nested project (a Vitest package beside a Cargo
workspace) must be graded by that project's own runner instead.
"""

from pathlib import Path

from .ecosystem_detect import _apply_pytest_collection_overrides, _test_command_for
from .repo_config import RepoConfigError, load_repo_config


def nested_acceptance_command(
    checkout: Path, acceptance_paths: list[str]
) -> tuple[Path, list[str]] | None:
    """``(test_dir, command)`` for the one project below the root that owns every fixture.

    None means "use ``detect_test_command``": the repository declares its own
    ``test_cmd`` (or its ``.fagan.json`` is invalid), a fixture belongs to the
    root project, or the fixtures belong to different projects.
    """
    checkout = Path(checkout)
    if not acceptance_paths or _config_decides(checkout):
        return None
    owners = {_owning_project(checkout, path) for path in acceptance_paths}
    owner = owners.pop() if len(owners) == 1 else None
    if owner is None:
        return None
    command = _test_command_for(owner)
    return None if command is None else (owner, _apply_pytest_collection_overrides(command))


def _config_decides(checkout: Path) -> bool:
    try:
        config = load_repo_config(checkout)
    except RepoConfigError:
        return True
    return config is not None and "test_cmd" in config


def _owning_project(checkout: Path, rel_path: str) -> Path | None:
    """The nearest directory below the root with a build marker, else None."""
    for parent in Path(rel_path).parents:
        if parent == Path("."):
            return None
        if _test_command_for(checkout / parent) is not None:
            return checkout / parent
    return None
