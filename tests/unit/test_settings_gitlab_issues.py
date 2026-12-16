import pytest

from pipeline.settings_registry import REGISTRY, accepts_gitlab_issues

VALID_ISSUES = {
    "enabled": True,
    "repo_url": "https://gitlab.example.test/acme/widgets",
    "label": "fagan",
    "poll_seconds": 300,
    "token_ref": "",
}
CONFIGURED_BY = "https://idp.example.test/realms/pipeline#alice"


def test_gitlab_issues_accepts_a_well_formed_value_with_the_team_token():
    assert accepts_gitlab_issues(VALID_ISSUES) is True


def test_gitlab_issues_accepts_its_empty_safe_value():
    assert accepts_gitlab_issues({}) is True


@pytest.mark.parametrize(
    "repo_url",
    [
        "https://gitlab.example.test:8443/acme/widgets",
        "https://gitlab.com/acme/widgets",
        "https://gitlab.example.test/acme/my-widgets.v2",
    ],
)
def test_gitlab_issues_accepts_a_host_with_or_without_a_port(repo_url):
    assert accepts_gitlab_issues({**VALID_ISSUES, "repo_url": repo_url}) is True


def test_gitlab_issues_accepts_a_separate_secret_reference_token():
    value = {**VALID_ISSUES, "token_ref": "secret://file/gitlab-issues-token"}
    assert accepts_gitlab_issues(value) is True


def test_gitlab_issues_accepts_a_value_with_a_configured_by_subject():
    assert accepts_gitlab_issues({**VALID_ISSUES, "configured_by": CONFIGURED_BY})


@pytest.mark.parametrize("poll_seconds", [60, 3600])
def test_gitlab_issues_accepts_poll_seconds_at_the_bounds(poll_seconds):
    assert accepts_gitlab_issues({**VALID_ISSUES, "poll_seconds": poll_seconds}) is True


@pytest.mark.parametrize("poll_seconds", [59, 3601, 0, -60, True, "300", 300.0])
def test_gitlab_issues_refuses_poll_seconds_outside_the_bounds_or_wrong_type(
    poll_seconds,
):
    assert (
        accepts_gitlab_issues({**VALID_ISSUES, "poll_seconds": poll_seconds}) is False
    )


@pytest.mark.parametrize(
    "repo_url",
    [
        "https://gitlab.example.test/acme/widgets/extra",
        "https://gitlab.example.test/acme",
        "https://gitlab.example.test/",
        "https://gitlab.example.test/acme/widgets/",
        "http://gitlab.example.test/acme/widgets",
        "https://user:secret@gitlab.example.test/acme/widgets",
        "https://gitlab.example.test/acme/widgets?token=x",
        "https://gitlab.example.test:0/acme/widgets",
        "https://gitlab.example.test:70000/acme/widgets",
        "https://gitlab.example.test:/acme/widgets",
        "gitlab.example.test/acme/widgets",
    ],
)
def test_gitlab_issues_refuses_a_repo_url_that_is_not_host_group_project(repo_url):
    assert accepts_gitlab_issues({**VALID_ISSUES, "repo_url": repo_url}) is False


@pytest.mark.parametrize("label", ["", "has space", "a/b", "x" * 51, "ünicode"])
def test_gitlab_issues_refuses_a_malformed_label(label):
    assert accepts_gitlab_issues({**VALID_ISSUES, "label": label}) is False


@pytest.mark.parametrize(
    "token_ref",
    [
        "glpat-plaintexttoken",
        "secret://",
        "secret:///gitlab-issues",
        "env://GITLAB_TOKEN",
    ],
)
def test_gitlab_issues_refuses_a_token_ref_that_is_neither_empty_nor_a_secret_reference(
    token_ref,
):
    assert accepts_gitlab_issues({**VALID_ISSUES, "token_ref": token_ref}) is False


def test_gitlab_issues_refuses_a_non_boolean_enabled():
    assert accepts_gitlab_issues({**VALID_ISSUES, "enabled": "yes"}) is False


def test_gitlab_issues_refuses_an_extra_field():
    assert (
        accepts_gitlab_issues({**VALID_ISSUES, "api_base": "https://x.test"}) is False
    )


@pytest.mark.parametrize("missing", sorted(VALID_ISSUES))
def test_gitlab_issues_refuses_a_missing_field(missing):
    value = {name: v for name, v in VALID_ISSUES.items() if name != missing}
    assert accepts_gitlab_issues(value) is False


@pytest.mark.parametrize(
    "configured_by", ["", "   ", "x" * 257, "line\nbreak", 42, None]
)
def test_gitlab_issues_refuses_a_malformed_configured_by(configured_by):
    assert (
        accepts_gitlab_issues({**VALID_ISSUES, "configured_by": configured_by}) is False
    )


@pytest.mark.parametrize(
    "value", [None, "", [], "https://gitlab.example.test/acme/widgets"]
)
def test_gitlab_issues_refuses_a_value_that_is_not_a_dict(value):
    assert accepts_gitlab_issues(value) is False


@pytest.mark.parametrize(
    "repo_url",
    [
        "https://gitlab.example.test/acme/..",
        "https://gitlab.example.test/../widgets",
        "https://gitlab.example.test/acme/.",
    ],
)
def test_gitlab_issues_refuses_a_dot_segment_in_the_repo_path(repo_url):
    assert accepts_gitlab_issues({**VALID_ISSUES, "repo_url": repo_url}) is False


def test_gitlab_issues_is_registered_as_a_team_layer_pref_with_the_empty_safe_value():
    key = REGISTRY["gitlab_issues"]
    assert (key.kind, key.type, key.safe_value, key.allowed_layers) == (
        "pref",
        "gitlab_issues",
        {},
        ("team",),
    )


def test_registered_gitlab_issues_key_accepts_its_empty_safe_value():
    assert REGISTRY["gitlab_issues"].accepts({}) is True


def test_registered_gitlab_issues_key_accepts_a_well_formed_value():
    assert REGISTRY["gitlab_issues"].accepts(VALID_ISSUES) is True


@pytest.mark.parametrize(
    "value",
    [
        {**VALID_ISSUES, "repo_url": "https://gitlab.example.test/acme/widgets/extra"},
        {**VALID_ISSUES, "label": "has space"},
        {**VALID_ISSUES, "poll_seconds": 59},
        {"enabled": True},
        "https://gitlab.example.test/acme/widgets",
    ],
)
def test_registered_gitlab_issues_key_refuses_a_malformed_value(value):
    assert REGISTRY["gitlab_issues"].accepts(value) is False
