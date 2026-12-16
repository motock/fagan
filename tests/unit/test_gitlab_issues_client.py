import logging

import httpx
import pytest

from app.credentials import CredentialError, CredentialMissing, CredentialRef
from pipeline import gitlab_issues_client
from pipeline.gitlab_issues_client import (
    GitLabIssuesClient,
    GitLabIssuesError,
    origin_for,
    token_source_for,
)

ORIGIN = "https://gitlab.example.test"
NETLOC = "gitlab.example.test"
PROJECT = "acme/widgets"
PROJECT_PATH = "/api/v4/projects/acme%2Fwidgets"
TOKEN = "glpat-do-not-leak-123"
PUBLIC = "203.0.113.10"
PRIVATE = "10.0.0.1"
ENVIRON = {"PIPELINE_REPO_URL_HOSTS": NETLOC}
CA_ENVIRON = {
    **ENVIRON,
    "PIPELINE_FORGE_CA_HOSTS": NETLOC,
    "PIPELINE_FORGE_CA_FILE": "/etc/pipeline/ca.pem",
}


def token():
    return TOKEN


def resolver(address=PUBLIC):
    """Stand in for the DNS guard: a public answer unless ``allow_private`` is off."""

    def resolve(url, *, allow_private=False, timeout=None):
        if address == PRIVATE and not allow_private:
            return None
        return address

    return resolve


class Factory:
    """Records each transport the client builds and serves it from ``handler``."""

    def __init__(self, handler):
        self.handler = handler
        self.built = []

    def __call__(self, address, hostname, bundle):
        self.built.append((address, hostname, bundle))
        return httpx.MockTransport(self.handler)


def make_client(handler, *, token_source=token, environ=ENVIRON):
    return GitLabIssuesClient(
        ORIGIN,
        PROJECT,
        token_source,
        environ=environ,
        transport_factory=Factory(handler),
    )


def respond(status=200, body=None, headers=None):
    if body is None:
        return httpx.Response(status, headers=headers)
    return httpx.Response(status, json=body, headers=headers)


def recording(responses):
    """Return (handler, seen): the handler records each request and pops one response."""
    seen = []
    queue = list(responses)

    def handler(request):
        seen.append(request)
        return queue.pop(0) if len(queue) > 1 else queue[0]

    return handler, seen


def failing(exc):
    def handler(request):
        raise exc

    return handler


@pytest.fixture(autouse=True)
def _public_dns(monkeypatch):
    """Every test resolves the origin to a public address unless it says otherwise."""
    monkeypatch.setattr(gitlab_issues_client, "resolve_public_address", resolver())


# ---------------------------------------------------------------------------
# construction: origin, allow-list and project path are checked before any request
# ---------------------------------------------------------------------------


def test_origin_host_outside_the_repo_url_allow_list_is_refused_with_zero_requests():
    handler, seen = recording([respond(body=[])])

    with pytest.raises(ValueError):
        GitLabIssuesClient(
            "https://evil.example.test",
            PROJECT,
            token,
            environ=ENVIRON,
            transport_factory=Factory(handler),
        )
    assert seen == []


@pytest.mark.parametrize(
    "origin",
    [
        "http://gitlab.example.test",
        "https://user:secret@gitlab.example.test",
        "https://gitlab.example.test/api",
        "gitlab.example.test",
        "",
    ],
)
def test_origin_that_is_not_a_bare_https_origin_is_refused(origin):
    with pytest.raises(ValueError) as raised:
        GitLabIssuesClient(origin, PROJECT, token, environ=ENVIRON)
    assert "secret" not in str(raised.value)


@pytest.mark.parametrize(
    "project",
    ["a/b/c", "a/..", "a b/c", "../b", "acme/", "/acme/widgets", "acme", "", "a/b?x"],
)
def test_project_path_that_is_not_group_and_project_is_refused(project):
    with pytest.raises(ValueError):
        GitLabIssuesClient(ORIGIN, project, token, environ=ENVIRON)


def test_token_source_that_is_not_callable_is_refused():
    with pytest.raises(TypeError):
        GitLabIssuesClient(ORIGIN, PROJECT, "glpat-plain", environ=ENVIRON)


# ---------------------------------------------------------------------------
# list_open_issues
# ---------------------------------------------------------------------------


def test_list_open_issues_gets_opened_issues_with_the_label_and_exclusions():
    handler, seen = recording([respond(body=[{"iid": 1, "title": "a"}])])

    issues = make_client(handler).list_open_issues("fagan", 25)

    assert issues == [{"iid": 1, "title": "a"}]
    request = seen[0]
    assert request.method == "GET"
    assert request.url.host == NETLOC
    assert request.url.raw_path.decode().startswith(f"{PROJECT_PATH}/issues?")
    assert request.url.params["state"] == "opened"
    assert request.url.params["labels"] == "fagan"
    assert request.url.params["not[labels]"] == "fagan-planned,fagan-intake-failed"
    assert request.url.params["per_page"] == "25"
    assert request.url.params["order_by"] == "created_at"
    assert request.url.params["sort"] == "asc"


def test_list_open_issues_sends_the_token_in_the_private_token_header():
    handler, seen = recording([respond(body=[])])

    make_client(handler).list_open_issues("fagan", 5)

    assert seen[0].headers["PRIVATE-TOKEN"] == TOKEN
    assert "Authorization" not in seen[0].headers


@pytest.mark.parametrize("label", ["", "has space", "a/b", "x" * 51, "..", "a,b"])
def test_list_open_issues_refuses_a_malformed_label_before_any_request(label):
    handler, seen = recording([respond(body=[])])

    with pytest.raises(ValueError):
        make_client(handler).list_open_issues(label, 5)
    assert seen == []


@pytest.mark.parametrize("max_results", [0, 101, True, "5", None])
def test_list_open_issues_refuses_a_limit_outside_one_to_one_hundred(max_results):
    handler, seen = recording([respond(body=[])])

    with pytest.raises(ValueError):
        make_client(handler).list_open_issues("fagan", max_results)
    assert seen == []


def test_list_open_issues_refuses_a_body_that_is_not_a_list():
    handler, _ = recording([respond(body={"message": "nope"})])

    with pytest.raises(GitLabIssuesError) as raised:
        make_client(handler).list_open_issues("fagan", 5)
    assert raised.value.kind == "invalid"


# ---------------------------------------------------------------------------
# get_issue, add_labels, remove_label
# ---------------------------------------------------------------------------


def test_get_issue_gets_the_issue_by_iid():
    handler, seen = recording([respond(body={"iid": 7, "title": "t"})])

    issue = make_client(handler).get_issue(7)

    assert issue == {"iid": 7, "title": "t"}
    assert seen[0].method == "GET"
    assert seen[0].url.raw_path.decode().startswith(f"{PROJECT_PATH}/issues/7")


def test_get_issue_refuses_a_body_that_is_not_an_object():
    handler, _ = recording([respond(body=[])])

    with pytest.raises(GitLabIssuesError) as raised:
        make_client(handler).get_issue(7)
    assert raised.value.kind == "invalid"


def test_add_labels_puts_the_comma_separated_names_as_add_labels():
    handler, seen = recording([respond(body={})])

    make_client(handler).add_labels(7, ["fagan-planned", "fagan-x"])

    assert seen[0].method == "PUT"
    assert seen[0].url.raw_path.decode().startswith(f"{PROJECT_PATH}/issues/7")
    assert seen[0].read() == b'{"add_labels":"fagan-planned,fagan-x"}'


def test_add_labels_with_no_labels_sends_no_request():
    handler, seen = recording([respond(body={})])

    make_client(handler).add_labels(7, [])

    assert seen == []


@pytest.mark.parametrize("labels", [["has space"], "fagan", ["a/b"], [None]])
def test_add_labels_refuses_a_bad_label_list_before_any_request(labels):
    handler, seen = recording([respond(body={})])

    with pytest.raises(ValueError):
        make_client(handler).add_labels(7, labels)
    assert seen == []


def test_remove_label_puts_the_label_as_remove_labels():
    handler, seen = recording([respond(body={})])

    make_client(handler).remove_label(7, "fagan-intake-failed")

    assert seen[0].method == "PUT"
    assert seen[0].url.raw_path.decode().startswith(f"{PROJECT_PATH}/issues/7")
    assert seen[0].read() == b'{"remove_labels":"fagan-intake-failed"}'


@pytest.mark.parametrize("label", ["", "a b", "a/../b"])
def test_remove_label_refuses_a_bad_label_before_any_request(label):
    handler, seen = recording([respond(body={})])

    with pytest.raises(ValueError):
        make_client(handler).remove_label(7, label)
    assert seen == []


@pytest.mark.parametrize("iid", [0, -1, True, "7", None, 1.0])
def test_issue_iid_that_is_not_a_positive_int_is_refused_before_any_request(iid):
    handler, seen = recording([respond(body={})])

    with pytest.raises(ValueError):
        make_client(handler).get_issue(iid)
    assert seen == []


# ---------------------------------------------------------------------------
# add_note, update_note, list_notes
# ---------------------------------------------------------------------------


def test_add_note_posts_the_body_and_returns_the_note_id():
    handler, seen = recording([respond(status=201, body={"id": 99})])

    note_id = make_client(handler).add_note(7, "Planned as PLAN-1")

    assert note_id == 99
    assert seen[0].method == "POST"
    assert seen[0].url.raw_path.decode().startswith(f"{PROJECT_PATH}/issues/7/notes")
    assert seen[0].read() == b'{"body":"Planned as PLAN-1"}'


def test_add_note_appends_an_https_link_paragraph_when_given():
    handler, seen = recording([respond(status=201, body={"id": 1})])

    make_client(handler).add_note(7, "Planned", link="https://pipeline.example.test/p")

    assert seen[0].read() == (
        b'{"body":"Planned\\n\\nhttps://pipeline.example.test/p"}'
    )


@pytest.mark.parametrize(
    "link",
    [
        "http://pipeline.example.test/p",
        "https://user:pw@pipeline.example.test/p",
        "https://pipeline.example.test/a b",
        "javascript:alert(1)",
    ],
)
def test_add_note_refuses_a_link_that_is_not_a_plain_https_url(link):
    handler, seen = recording([respond(status=201, body={"id": 1})])

    with pytest.raises(ValueError):
        make_client(handler).add_note(7, "Planned", link=link)
    assert seen == []


def test_add_note_refuses_a_response_without_a_note_id():
    handler, _ = recording([respond(status=201, body={"body": "no id"})])

    with pytest.raises(GitLabIssuesError) as raised:
        make_client(handler).add_note(7, "Planned")
    assert raised.value.kind == "invalid"


def test_update_note_puts_the_new_body_to_the_note():
    handler, seen = recording([respond(body={"id": 99})])

    make_client(handler).update_note(7, 99, "Done")

    assert seen[0].method == "PUT"
    assert seen[0].url.raw_path.decode().startswith(f"{PROJECT_PATH}/issues/7/notes/99")
    assert seen[0].read() == b'{"body":"Done"}'


@pytest.mark.parametrize("note_id", [0, -5, False, "99"])
def test_update_note_refuses_a_note_id_that_is_not_a_positive_int(note_id):
    handler, seen = recording([respond(body={})])

    with pytest.raises(ValueError):
        make_client(handler).update_note(7, note_id, "Done")
    assert seen == []


def test_list_notes_drops_system_notes_and_keeps_user_notes():
    body = [
        {"id": 1, "body": "user note", "system": False},
        {"id": 2, "body": "added label ~x", "system": True},
        {"id": 3, "body": "from a person"},
    ]
    handler, seen = recording([respond(body=body)])

    notes = make_client(handler).list_notes(7, 20)

    assert [note["id"] for note in notes] == [1, 3]
    assert seen[0].url.raw_path.decode().startswith(f"{PROJECT_PATH}/issues/7/notes")
    assert seen[0].url.params["per_page"] == "20"
    assert seen[0].url.params["sort"] == "asc"


def test_list_notes_refuses_a_body_that_is_not_a_list_of_objects():
    handler, _ = recording([respond(body=["not an object"])])

    with pytest.raises(GitLabIssuesError) as raised:
        make_client(handler).list_notes(7, 20)
    assert raised.value.kind == "invalid"


# ---------------------------------------------------------------------------
# status mapping, redirects, transport failures
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "headers", "kind"),
    [
        (401, None, "auth"),
        (403, None, "auth"),
        (403, {"RateLimit-Remaining": "0"}, "rate_limited"),
        (403, {"Retry-After": "30"}, "rate_limited"),
        (429, None, "rate_limited"),
        (404, None, "not_found"),
        (500, None, "unavailable"),
        (503, None, "unavailable"),
        (400, None, "invalid"),
        (422, None, "invalid"),
    ],
)
def test_status_maps_to_the_error_kind(status, headers, kind):
    with pytest.raises(GitLabIssuesError) as raised:
        make_client(lambda request: respond(status, headers=headers)).get_issue(7)

    assert raised.value.kind == kind
    assert raised.value.status == status


def test_redirect_is_not_followed_to_another_host():
    handler, seen = recording(
        [httpx.Response(302, headers={"Location": "https://evil.example.test/x"})]
    )

    with pytest.raises(GitLabIssuesError) as raised:
        make_client(handler).get_issue(7)

    assert raised.value.kind == "invalid"
    assert len(seen) == 1
    assert seen[0].url.host == NETLOC


def test_no_token_raises_auth_with_zero_requests():
    handler, seen = recording([respond(body=[])])

    with pytest.raises(GitLabIssuesError) as raised:
        make_client(handler, token_source=lambda: None).list_open_issues("fagan", 5)

    assert raised.value.kind == "auth"
    assert seen == []


def test_token_source_reporting_a_credential_error_raises_auth_with_zero_requests():
    handler, seen = recording([respond(body=[])])

    def broken():
        raise CredentialError("credential_error")

    with pytest.raises(GitLabIssuesError) as raised:
        make_client(handler, token_source=broken).get_issue(7)

    assert raised.value.kind == "auth"
    assert seen == []


@pytest.mark.parametrize(
    "exc",
    [httpx.ConnectError("refused"), httpx.ReadTimeout("slow")],
)
def test_transport_failure_raises_unavailable(exc):
    with pytest.raises(GitLabIssuesError) as raised:
        make_client(failing(exc)).get_issue(7)

    assert raised.value.kind == "unavailable"


# ---------------------------------------------------------------------------
# address pinning and the private-host exception
# ---------------------------------------------------------------------------


def test_public_origin_is_pinned_to_the_resolved_address_with_the_host_kept():
    handler, _ = recording([respond(body={"iid": 7})])
    client = make_client(handler)

    client.get_issue(7)

    assert client._transport_factory.built == [(PUBLIC, NETLOC, None)]


def test_origin_resolving_to_a_private_address_is_refused_with_zero_requests(
    monkeypatch,
):
    handler, seen = recording([respond(body={})])
    monkeypatch.setattr(
        gitlab_issues_client, "resolve_public_address", resolver(PRIVATE)
    )
    client = GitLabIssuesClient(
        ORIGIN, PROJECT, token, environ=ENVIRON, transport_factory=Factory(handler)
    )

    with pytest.raises(GitLabIssuesError) as raised:
        client.get_issue(7)

    assert raised.value.kind == "unavailable"
    assert seen == []


def test_origin_resolving_to_a_private_address_is_allowed_when_listed_as_a_ca_host(
    monkeypatch, tmp_path
):
    bundle = tmp_path / "bundle.pem"
    bundle.write_text("-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n")
    monkeypatch.setattr(
        gitlab_issues_client, "resolve_public_address", resolver(PRIVATE)
    )
    monkeypatch.setattr(gitlab_issues_client, "glab_cert_bundle", lambda env: bundle)
    handler, seen = recording([respond(body={"iid": 7})])
    client = GitLabIssuesClient(
        ORIGIN,
        PROJECT,
        token,
        environ=CA_ENVIRON,
        transport_factory=Factory(handler),
    )

    assert client.get_issue(7) == {"iid": 7}
    assert client._transport_factory.built == [(PRIVATE, NETLOC, bundle)]
    assert len(seen) == 1


def test_listed_ca_host_without_a_ca_bundle_is_refused_with_zero_requests(monkeypatch):
    monkeypatch.setattr(
        gitlab_issues_client, "resolve_public_address", resolver(PRIVATE)
    )
    monkeypatch.setattr(gitlab_issues_client, "glab_cert_bundle", lambda env: None)
    handler, seen = recording([respond(body={})])
    client = GitLabIssuesClient(
        ORIGIN,
        PROJECT,
        token,
        environ=CA_ENVIRON,
        transport_factory=Factory(handler),
    )

    with pytest.raises(GitLabIssuesError) as raised:
        client.get_issue(7)

    assert raised.value.kind == "unavailable"
    assert seen == []


def test_ca_host_listing_does_not_admit_a_different_origin_host(monkeypatch):
    monkeypatch.setattr(
        gitlab_issues_client, "resolve_public_address", resolver(PRIVATE)
    )
    handler, seen = recording([respond(body={})])
    environ = {
        "PIPELINE_REPO_URL_HOSTS": f"{NETLOC},other.example.test",
        "PIPELINE_FORGE_CA_HOSTS": "other.example.test",
        "PIPELINE_FORGE_CA_FILE": "/etc/pipeline/ca.pem",
    }
    client = GitLabIssuesClient(
        ORIGIN, PROJECT, token, environ=environ, transport_factory=Factory(handler)
    )

    with pytest.raises(GitLabIssuesError):
        client.get_issue(7)
    assert seen == []


# ---------------------------------------------------------------------------
# secrecy: the token never appears in an error, a repr or a log record
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "handler",
    [
        lambda request: httpx.Response(401),
        lambda request: httpx.Response(500),
        failing(httpx.ConnectError(f"boom {TOKEN}")),
    ],
    ids=["unauthorized", "server", "transport"],
)
def test_token_never_appears_in_an_error_repr_message_or_log(handler, caplog):
    caplog.set_level(logging.DEBUG)

    with pytest.raises(GitLabIssuesError) as raised:
        make_client(handler).get_issue(7)

    assert TOKEN not in str(raised.value)
    assert TOKEN not in repr(raised.value)
    for record in caplog.records:
        assert TOKEN not in record.getMessage()
        assert TOKEN not in repr(record.__dict__)


def test_log_record_does_not_carry_the_project_or_issue_iid(caplog):
    caplog.set_level(logging.DEBUG)

    with pytest.raises(GitLabIssuesError):
        make_client(lambda request: httpx.Response(404)).get_issue(7)

    text = " ".join(repr(record.__dict__) for record in caplog.records)
    assert "acme/widgets" not in text
    assert "issues/7" not in text


def test_error_kind_must_be_one_of_the_known_kinds():
    with pytest.raises(ValueError):
        GitLabIssuesError("teapot")


# ---------------------------------------------------------------------------
# token_source_for and origin_for
# ---------------------------------------------------------------------------


def test_empty_token_ref_reads_the_namespace_forge_gitlab_token(monkeypatch):
    seen = []

    def fake_resolve(ref):
        seen.append(ref)
        return TOKEN

    monkeypatch.setattr(gitlab_issues_client, "resolve_for_injection", fake_resolve)

    assert token_source_for("team-a", "")() == TOKEN
    assert seen == [CredentialRef("forge", "gitlab_token", namespace="team-a")]


def test_empty_token_ref_returns_none_when_the_namespace_has_no_forge_token(
    monkeypatch,
):
    def missing(ref):
        raise CredentialMissing("credential_missing")

    monkeypatch.setattr(gitlab_issues_client, "resolve_for_injection", missing)

    assert token_source_for("team-a", "")() is None


def test_secret_ref_named_gitlab_issues_resolves_through_the_secret_seam(monkeypatch):
    seen = []

    def fake_resolve(ref):
        seen.append(ref)
        return TOKEN

    monkeypatch.setattr(gitlab_issues_client, "resolve_for_injection", fake_resolve)

    source = token_source_for("team-a", "secret://file/gitlab-issues-token")

    assert source() == TOKEN
    assert seen == [CredentialRef("secret", "file/gitlab-issues-token")]


@pytest.mark.parametrize(
    "token_ref",
    [
        "secret://file/github-issues-token",
        "secret://env/GITLAB_TOKEN",
        "secret://file/forge-token",
        "secret://file/xgitlab-issues",
    ],
)
def test_secret_ref_whose_name_does_not_start_with_gitlab_issues_is_refused(
    monkeypatch, token_ref
):
    seen = []
    monkeypatch.setattr(
        gitlab_issues_client,
        "resolve_for_injection",
        lambda ref: seen.append(ref) or TOKEN,
    )

    with pytest.raises(ValueError):
        token_source_for("team-a", token_ref)
    assert seen == []


@pytest.mark.parametrize("token_ref", ["glpat_plaintext", "https://gitlab.com/acme"])
def test_token_ref_that_is_not_a_secret_reference_is_refused_without_echo(token_ref):
    with pytest.raises(ValueError) as raised:
        token_source_for("team-a", token_ref)
    assert token_ref not in str(raised.value)


def test_origin_for_reads_the_namespace_gitlab_base_url(monkeypatch):
    seen = []

    def fake_resolve(ref):
        seen.append(ref)
        return ORIGIN

    monkeypatch.setattr(gitlab_issues_client, "resolve_for_injection", fake_resolve)

    assert origin_for("team-a") == ORIGIN
    assert seen == [CredentialRef("forge", "gitlab_base_url", namespace="team-a")]


def test_origin_for_defaults_to_gitlab_com_when_no_base_url_is_set(monkeypatch):
    def missing(ref):
        raise CredentialMissing("credential_missing")

    monkeypatch.setattr(gitlab_issues_client, "resolve_for_injection", missing)

    assert origin_for("team-a") == "https://gitlab.com"
