import pytest

from pipeline.settings_registry import REGISTRY, accepts_jira_board

VALID_STATUS = {
    "in_progress": "In Progress",
    "in_review": "In Review",
    "done": "Done",
    "parent_review": "Parent Review",
}

VALID_BOARD = {
    "enabled": True,
    "project_key": "ABC",
    "repo_url": "https://github.com/acme/widgets",
    "poll_seconds": 300,
    "status": VALID_STATUS,
}

CONFIGURED_BY = "https://idp.example.test/realms/pipeline#alice"


def test_jira_board_accepts_a_well_formed_value():
    assert REGISTRY["jira_board"].accepts(VALID_BOARD) is True


def test_jira_board_accepts_a_value_with_a_configured_by_subject():
    value = {**VALID_BOARD, "configured_by": CONFIGURED_BY}
    assert accepts_jira_board(value) is True


def test_jira_board_accepts_a_value_without_configured_by():
    assert accepts_jira_board(VALID_BOARD) is True


@pytest.mark.parametrize(
    "configured_by",
    ["", "   ", "x" * 257, "line\nbreak", 42, None],
    ids=["empty", "blank", "over-256-characters", "control-character", "int", "none"],
)
def test_jira_board_refuses_a_malformed_configured_by(configured_by):
    value = {**VALID_BOARD, "configured_by": configured_by}
    assert accepts_jira_board(value) is False


def test_jira_board_refuses_an_extra_field_alongside_configured_by():
    value = {**VALID_BOARD, "configured_by": CONFIGURED_BY, "api_base": "https://x"}
    assert accepts_jira_board(value) is False


def test_jira_board_refuses_an_extra_field_without_configured_by():
    assert accepts_jira_board({**VALID_BOARD, "api_base": "https://x"}) is False
