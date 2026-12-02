"""Mechanical guards for the python ignore rule in the docker entries of .github/dependabot.yml (dpi-01).

Both docker entries (directories `/` and `/deploy`) exist to refresh the pinned
`python:3.12-slim` digest in Dockerfile and deploy/Dockerfile. Tests and the
enterprise image pin the interpreter tag, so Dependabot must not propose a new
Python major or minor tag. Each docker entry therefore ignores the `python`
dependency for `version-update:semver-major` and `version-update:semver-minor`
and nothing else, so a new digest for the same tag is still proposed.

PyYAML is not a dependency of this repo (requirements-dev.txt does not list it),
so the file is checked as text, the same approach as
tests/unit/test_dependabot_codeql_group.py.
"""

from __future__ import annotations

import pathlib

DEPENDABOT = pathlib.Path(__file__).resolve().parents[2] / ".github" / "dependabot.yml"

ENTRY_PREFIX = "  - package-ecosystem: "
DIRECTORY_PREFIX = "    directory: "
DOCKER_DIRECTORIES = ["/", "/deploy"]
REQUIRED_UPDATE_TYPES = {"version-update:semver-major", "version-update:semver-minor"}

#: The ignore block the two docker entries must carry.
IGNORE_BLOCK = """\
    ignore:
      - dependency-name: "python"
        update-types:
          - "version-update:semver-major"
          - "version-update:semver-minor"
"""

PIP_ENTRY = (
    "  - package-ecosystem: pip\n"
    "    directory: /\n"
    "    schedule:\n"
    "      interval: weekly\n"
)


def _docker_entry(directory, ignore=""):
    return (
        "  - package-ecosystem: docker\n"
        f"    directory: {directory}\n"
        "    schedule:\n"
        "      interval: weekly\n" + ignore
    )


GOOD = (
    "version: 2\n"
    "updates:\n"
    + PIP_ENTRY
    + _docker_entry("/", IGNORE_BLOCK)
    + _docker_entry("/deploy", IGNORE_BLOCK)
)


def _entries(text):
    """Return (ecosystem, lines) for every update entry, each up to the next entry."""
    lines = text.splitlines()
    starts = [i for i, line in enumerate(lines) if line.startswith(ENTRY_PREFIX)]
    entries = []
    for n, start in enumerate(starts):
        end = starts[n + 1] if n + 1 < len(starts) else len(lines)
        ecosystem = lines[start][len(ENTRY_PREFIX) :].strip()
        entries.append((ecosystem, lines[start:end]))
    return entries


def _directory(entry):
    for line in entry:
        if line.startswith(DIRECTORY_PREFIX):
            return line[len(DIRECTORY_PREFIX) :].strip()
    return None


def _scalar(text):
    """Return a YAML scalar with its surrounding quotes removed."""
    return text.strip().strip('"')


def _ignore_rules(entry):
    """Return the ignore rules of an entry as dicts, or None if it has no `ignore:` key.

    Each rule maps `name` to its dependency-name and `types` to its update-types
    list, or to None when the rule has no update-types key.
    """
    start = None
    for i, line in enumerate(entry):
        if line == "    ignore:":
            start = i
            break
    if start is None:
        return None
    rules = []
    for line in entry[start + 1 :]:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if not line.startswith("      "):
            break
        if line.startswith("      - "):
            name = None
            if stripped.startswith("- dependency-name: "):
                name = _scalar(stripped[len("- dependency-name: ") :])
            rules.append({"name": name, "types": None})
        elif line.startswith("        update-types:") and rules:
            rules[-1]["types"] = []
        elif (
            line.startswith("          - ") and rules and rules[-1]["types"] is not None
        ):
            rules[-1]["types"].append(_scalar(stripped[2:]))
    return rules


def _check_docker_entry(directory, entry):
    """Raise AssertionError unless the docker entry ignores python major and minor only."""
    rules = _ignore_rules(entry)
    if rules is None:
        raise AssertionError(
            f"docker entry for '{directory}' has no 'ignore:' key; Dependabot "
            "would propose a new python tag, which is changed by hand"
        )
    python_rules = [rule for rule in rules if rule["name"] == "python"]
    if not python_rules:
        raise AssertionError(
            f"docker entry for '{directory}' ignores no 'python' dependency"
        )
    for rule in python_rules:
        if rule["types"] is None:
            raise AssertionError(
                f"docker entry for '{directory}' ignores 'python' with no "
                "update-types; every python update, digest refreshes included, "
                "would be ignored"
            )
        if set(rule["types"]) != REQUIRED_UPDATE_TYPES:
            raise AssertionError(
                f"docker entry for '{directory}' ignores 'python' update-types "
                f"{sorted(rule['types'])}; expected exactly "
                "version-update:semver-major and version-update:semver-minor"
            )


def assert_python_ignore(text):
    """Raise AssertionError unless every docker entry ignores python major and minor only."""
    docker = [
        (_directory(entry), entry)
        for ecosystem, entry in _entries(text)
        if ecosystem == "docker"
    ]
    if not docker:
        raise AssertionError("no 'docker' entry in dependabot.yml")
    for directory, entry in docker:
        _check_docker_entry(directory, entry)


def assert_two_docker_entries(text):
    """Raise AssertionError unless the docker entries are exactly `/` and `/deploy`."""
    directories = sorted(
        _directory(entry)
        for ecosystem, entry in _entries(text)
        if ecosystem == "docker"
    )
    if directories != sorted(DOCKER_DIRECTORIES):
        raise AssertionError(
            f"docker entries cover directories {directories}; expected exactly "
            f"{sorted(DOCKER_DIRECTORIES)}"
        )


def _assert_rejected(text):
    try:
        assert_python_ignore(text)
    except AssertionError:
        return
    raise AssertionError("the python ignore check accepted text it must reject")


def test_checked_in_file_ignores_python_major_and_minor_in_docker_entries():
    assert_python_ignore(DEPENDABOT.read_text(encoding="utf-8"))


def test_checked_in_file_has_exactly_two_docker_entries():
    assert_two_docker_entries(DEPENDABOT.read_text(encoding="utf-8"))


def test_accepts_python_ignore_in_both_docker_entries():
    assert_python_ignore(GOOD)


def test_rejects_docker_entries_with_no_ignore_block():
    text = GOOD.replace(IGNORE_BLOCK, "")
    assert text != GOOD
    _assert_rejected(text)


def test_rejects_ignore_block_listing_only_semver_major():
    text = GOOD.replace('          - "version-update:semver-minor"\n', "")
    assert text != GOOD
    _assert_rejected(text)


def test_rejects_ignore_block_for_another_dependency_name():
    text = GOOD.replace('dependency-name: "python"', 'dependency-name: "node"')
    assert text != GOOD
    _assert_rejected(text)


def test_rejects_ignore_block_placed_under_pip_entry_instead_of_docker():
    text = GOOD.replace(IGNORE_BLOCK, "").replace(PIP_ENTRY, PIP_ENTRY + IGNORE_BLOCK)
    assert IGNORE_BLOCK in text
    _assert_rejected(text)


def test_rejects_python_ignore_with_no_update_types():
    text = GOOD.replace(
        '          - "version-update:semver-major"\n'
        '          - "version-update:semver-minor"\n',
        "",
    )
    assert text != GOOD
    _assert_rejected(text)


def test_rejects_python_ignore_that_also_lists_semver_patch():
    text = GOOD.replace(
        '          - "version-update:semver-minor"\n',
        '          - "version-update:semver-minor"\n'
        '          - "version-update:semver-patch"\n',
    )
    assert text != GOOD
    _assert_rejected(text)
