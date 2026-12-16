"""Static contract for the Keycloak 26.8.2 upgrade (keycloak-upgrade-core).

Like the other tests in this directory these read the artifacts as text
(PyYAML is not a dependency). They pin the image tag in both stacks, the two
configuration changes the 26.x upgrade notes require, and the documented
migration path for an install made on 26.0.x.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DEPLOY = REPO_ROOT / "deploy"
SMOKE_COMPOSE = DEPLOY / "compose.yaml"
STANDALONE_COMPOSE = DEPLOY / "standalone" / "compose.yaml"
STANDALONE_DOC = REPO_ROOT / "docs" / "DEPLOY_STANDALONE.md"
CHANGELOG = REPO_ROOT / "CHANGELOG.md"
MIGRATION_PAGE = REPO_ROOT / "docs" / "KEYCLOAK_26_8_UPGRADE.md"

KEYCLOAK_IMAGE = "quay.io/keycloak/keycloak:26.8.2"
OLD_TAG = "26.0.7"
MIGRATION_TITLE = "# Moving Keycloak from 26.0.x to 26.8.x"
EXPORT_COMMAND = (
    "docker compose -f deploy/standalone/compose.yaml run --rm keycloak "
    "export --dir /opt/keycloak/data/export --realm pipeline --users realm_file"
)


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _service(text: str, name: str) -> str:
    """Return the body of a top-level service, from its key to the next one."""
    match = re.search(
        rf"^  {re.escape(name)}:\n(.*?)(?=^  [a-z][a-z0-9-]*:\n|\Z)",
        text,
        re.MULTILINE | re.DOTALL,
    )
    assert match, f"service {name!r} not found"
    return match.group(1)


def _keycloak_image_lines(text: str) -> list[str]:
    return re.findall(r"quay\.io/keycloak/keycloak:\S+", text)


def _unreleased_section(changelog: str) -> str:
    start = changelog.index("## [Unreleased]")
    end = changelog.index("\n## [", start + 1)
    return changelog[start:end]


def test_smoke_stack_pins_keycloak_26_8_2() -> None:
    images = _keycloak_image_lines(_text(SMOKE_COMPOSE))

    assert images == [KEYCLOAK_IMAGE]


def test_standalone_stack_pins_keycloak_26_8_2() -> None:
    images = _keycloak_image_lines(_text(STANDALONE_COMPOSE))

    assert images == [KEYCLOAK_IMAGE]


def test_no_compose_file_under_deploy_names_the_old_keycloak_tag() -> None:
    compose_files = [*DEPLOY.rglob("*.yaml"), *DEPLOY.rglob("*.yml")]

    assert compose_files, "expected compose files under deploy/"
    stale = [p for p in compose_files if OLD_TAG in _text(p)]

    assert stale == []


def test_smoke_idp_binds_all_interfaces_in_dev_mode() -> None:
    block = _service(_text(SMOKE_COMPOSE), "idp")

    assert "start-dev" in block
    assert "--http-host=0.0.0.0" in block


def test_standalone_keycloak_names_its_database_explicitly() -> None:
    block = _service(_text(STANDALONE_COMPOSE), "keycloak")

    assert re.search(r"^\s*KC_DB: dev-file$", block, re.MULTILINE)


def test_standalone_keycloak_sets_no_external_database_credentials() -> None:
    block = _service(_text(STANDALONE_COMPOSE), "keycloak")

    assert "KC_DB_PASSWORD" not in block
    assert "KC_DB_USERNAME" not in block


def test_standalone_doc_services_table_names_the_new_tag() -> None:
    doc = _text(STANDALONE_DOC)

    assert f"| `keycloak` | `{KEYCLOAK_IMAGE}` |" in doc
    assert f"`quay.io/keycloak/keycloak:{OLD_TAG}`" not in doc


def test_standalone_doc_links_the_migration_page_under_upgrading() -> None:
    doc = _text(STANDALONE_DOC)
    upgrading = doc[doc.index("### Upgrading") : doc.index("### Backup and restore")]

    assert "(KEYCLOAK_26_8_UPGRADE.md)" in upgrading


def test_migration_page_has_the_moving_title() -> None:
    page = _text(MIGRATION_PAGE)

    assert page.splitlines()[0] == MIGRATION_TITLE


def test_migration_page_gives_the_export_command() -> None:
    assert EXPORT_COMMAND in _text(MIGRATION_PAGE)


def test_changelog_unreleased_names_keycloak_26_8_2() -> None:
    section = _unreleased_section(_text(CHANGELOG))

    assert KEYCLOAK_IMAGE in section
