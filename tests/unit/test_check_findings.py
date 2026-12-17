"""A failing check with no job log hands its findings to the agent.

CodeQL's result is a check run of an app, not a GitHub Actions job, so its job
log answers 404. The findings sit in the check run's annotations. These tests
pin the formatting of one check's findings and the excerpt that
``GitHubForge.failure_log_excerpt`` builds from them.
"""

import logging
import subprocess

import pytest

from pipeline import ci as ci_mod
from pipeline import ci_rollup
from pipeline.check_findings import HEADER, MORE_LINE, findings_block
from pipeline.ci import _ci_rework_feedback, _ci_status_once
from pipeline.forge_github import CI_ROLLUP_MAX_AGE_ENV, GitHubForge

BRANCH = "agent/ccf-01"
REPO = "/stories/repo"
TEST_FILE = "tests/unit/test_forge_gitlab_hosts.py"
TITLE = "Incomplete URL substring sanitization"
MESSAGE_68 = "URL substring check may be bypassed by a hostile host name"
MESSAGE_218 = "Substring match on the host is not an anchored check"
NODEID = "tests/unit/test_a.py::test_x"


class _Result:
    def __init__(self, stdout="", returncode=0):
        self.stdout = stdout
        self.returncode = returncode


class _Settings:
    def value(self, key):
        return True


def _note(
    path=TEST_FILE,
    line=68,
    title=TITLE,
    message=MESSAGE_68,
    level="warning",
    **extra,
):
    return {
        "path": path,
        "start_line": line,
        "title": title,
        "message": message,
        "annotation_level": level,
        **extra,
    }


def _pr_2197_findings():
    return [_note(line=68), _note(line=218, message=MESSAGE_218)]


def _pytest_log(*nodeids):
    return (
        "\n".join(
            f"2026-11-13T10:00:00.0000000Z FAILED {nodeid} - AssertionError: boom"
            for nodeid in nodeids
        )
        + "\n"
    )


def _use_repo(monkeypatch):
    monkeypatch.setattr(ci_mod, "_scoped_repo_cwd", lambda: REPO)


def _use_cache(monkeypatch, states):
    monkeypatch.delenv(CI_ROLLUP_MAX_AGE_ENV, raising=False)
    monkeypatch.setattr(ci_rollup, "cached_snapshot", lambda *_args: dict(states))


def _route_gh(monkeypatch, routes):
    """Answer each ``gh`` argv by the first route whose key it contains.

    Put the more specific keys first. Every call is recorded as ``(argv, cwd)``;
    an unrouted call fails the test.
    """
    calls = []

    def _fake_run(argv, **kwargs):
        calls.append((list(argv), kwargs.get("cwd")))
        joined = " ".join(argv)
        for needle, result in routes.items():
            if needle in joined:
                if isinstance(result, BaseException):
                    raise result
                return result
        raise AssertionError(f"unexpected argv: {argv}")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    return calls


def _check_routes(check_ids, job_logs=None, annotations=None):
    """Routes for failing check runs ``check_ids``.

    ``job_logs`` maps an id to a ``_Result`` for its job log (default: not
    found). ``annotations`` maps an id to a ``_Result`` for its annotations
    (default: an empty list).
    """
    job_logs = job_logs or {}
    annotations = annotations or {}
    routes = {}
    for check_id in check_ids:
        routes[f"check-runs/{check_id}/annotations"] = annotations.get(
            check_id, _json_result([])
        )
    routes["check-runs"] = _Result(stdout="".join(f"{i}\n" for i in check_ids))
    for check_id in check_ids:
        routes[f"actions/jobs/{check_id}/logs"] = job_logs.get(
            check_id, _Result(returncode=1)
        )
    return routes


def _json_result(payload):
    import json

    return _Result(stdout=json.dumps(payload))


def _ran_run_log_command(calls):
    return any(argv[:2] == ["gh", "run"] for argv, _ in calls)


# ---------------------------------------------------------------------------
# findings_block: the text for one check
# ---------------------------------------------------------------------------
def test_should_name_each_finding_with_path_line_title_and_message_in_github_order():
    block = findings_block(_pr_2197_findings())

    assert block.splitlines() == [
        HEADER,
        f"- {TEST_FILE}:68 {TITLE}: {MESSAGE_68}",
        f"- {TEST_FILE}:218 {TITLE}: {MESSAGE_218}",
    ]


def test_should_return_an_empty_string_for_an_empty_list():
    assert findings_block([]) == ""


def test_should_return_an_empty_string_when_annotations_are_not_a_list():
    assert findings_block({"message": "not a list"}) == ""
    assert findings_block(None) == ""


def test_should_show_ten_findings_with_no_more_line():
    notes = [_note(line=i, message=f"finding {i}") for i in range(1, 11)]

    lines = findings_block(notes).splitlines()

    assert len(lines) == 11
    assert MORE_LINE not in lines


def test_should_show_ten_findings_and_the_more_line_when_there_are_eleven():
    notes = [_note(line=i, message=f"finding {i}") for i in range(1, 12)]

    lines = findings_block(notes).splitlines()

    assert len(lines) == 12
    assert lines[-1] == "... and more findings not shown"
    assert "finding 11" not in "\n".join(lines)


def test_should_keep_a_finding_of_exactly_300_characters_whole():
    # The rendered body "a.py:1 T: " is 10 characters, so 290 more make 300.
    note = _note(path="a.py", line=1, title="T", message="m" * 290)

    lines = findings_block([note]).splitlines()

    assert lines[1] == "- " + "a.py:1 T: " + "m" * 290


def test_should_cut_a_finding_longer_than_300_characters_to_300():
    note = _note(path="a.py", line=1, title="T", message="m" * 295)

    lines = findings_block([note]).splitlines()

    assert lines[1] == "- " + ("a.py:1 T: " + "m" * 295)[:300]


def test_should_keep_a_multiline_message_on_one_line():
    note = _note(message="first\nsecond\r\nthird\tfourth\x07fifth")

    lines = findings_block([note]).splitlines()

    assert len(lines) == 2
    assert lines[1].endswith("first second  third fourth fifth")


def test_should_mask_a_secret_in_a_message():
    note = _note(message="token ghp_" + "A" * 36 + " leaked")

    block = findings_block([note])

    assert "AAAA" not in block
    assert "[redacted]" in block


def test_should_mask_a_secret_that_straddles_the_300_character_cut():
    # The token starts near character 287 of the rendered body, so a cut
    # before masking would leave part of it in the output.
    token = "ghp_" + "Q" * 36
    note = _note(path="a.py", line=1, title="T", message="x" * 270 + " " + token)

    block = findings_block([note])

    assert "QQQQ" not in block
    assert "ghp_" not in block


def test_should_drop_an_absolute_path_and_keep_the_message():
    note = _note(path="/etc/passwd", line=3, title="T", message="keep me")

    assert findings_block([note]).splitlines()[1] == "- T: keep me"


def test_should_drop_a_path_with_a_parent_segment_and_keep_the_message():
    note = _note(path="../outside/x.py", line=3, title="T", message="keep me")

    assert findings_block([note]).splitlines()[1] == "- T: keep me"


def test_should_drop_a_path_with_a_backslash_parent_segment():
    note = _note(path="..\\outside\\x.py", line=3, title="T", message="keep me")

    assert findings_block([note]).splitlines()[1] == "- T: keep me"


def test_should_skip_entries_that_are_not_dicts():
    block = findings_block(["just text", 7, None, _note(message="kept")])

    assert block.splitlines() == [HEADER, f"- {TEST_FILE}:68 {TITLE}: kept"]


def test_should_skip_an_entry_without_a_non_empty_string_message():
    notes = [
        _note(message=None),
        _note(message=""),
        _note(message="   "),
        _note(message=42),
        _note(message="kept", line=9),
    ]

    lines = findings_block(notes).splitlines()

    assert lines == [HEADER, f"- {TEST_FILE}:9 {TITLE}: kept"]


def test_should_leave_out_a_missing_title_and_keep_the_location():
    note = _note(title=None, message="kept", line=4)
    del note["title"]

    assert findings_block([note]).splitlines()[1] == f"- {TEST_FILE}:4: kept"


def test_should_leave_out_a_line_that_is_not_an_int_and_keep_the_path():
    note = _note(line="68", message="kept")

    assert findings_block([note]).splitlines()[1] == f"- {TEST_FILE} {TITLE}: kept"


def test_should_treat_a_boolean_line_as_not_an_int():
    note = _note(line=True, message="kept")

    assert findings_block([note]).splitlines()[1] == f"- {TEST_FILE} {TITLE}: kept"


def test_should_skip_notices_when_a_failure_or_warning_exists():
    notes = [
        _note(message="just a notice", level="notice", line=1),
        _note(message="a warning", level="warning", line=2),
    ]

    lines = findings_block(notes).splitlines()

    assert lines == [HEADER, f"- {TEST_FILE}:2 {TITLE}: a warning"]


def test_should_keep_notices_when_nothing_else_exists():
    notes = [_note(message="just a notice", level="notice")]

    assert findings_block(notes).splitlines()[1].endswith("just a notice")


def test_should_return_an_empty_string_when_no_finding_is_left():
    notes = ["text", {"message": ""}, _note(message=None)]

    assert findings_block(notes) == ""


def test_should_never_include_blob_href_or_raw_details():
    note = _note(blob_href="https://example.test/blob", raw_details="RAW-DETAIL")

    block = findings_block([note])

    assert "example.test" not in block
    assert "RAW-DETAIL" not in block


# ---------------------------------------------------------------------------
# failure_log_excerpt: the findings of a check with no job log
# ---------------------------------------------------------------------------
def test_should_report_the_findings_of_a_check_whose_job_log_is_missing(monkeypatch):
    _use_repo(monkeypatch)
    calls = _route_gh(
        monkeypatch,
        _check_routes(
            [11],
            annotations={11: _json_result(_pr_2197_findings())},
        ),
    )

    excerpt = GitHubForge().failure_log_excerpt(BRANCH)

    assert f"{TEST_FILE}:68" in excerpt
    assert f"{TEST_FILE}:218" in excerpt
    assert TITLE in excerpt
    assert MESSAGE_68 in excerpt
    assert not _ran_run_log_command(calls)


def test_should_run_every_findings_gh_call_in_the_story_repository(monkeypatch):
    _use_repo(monkeypatch)
    calls = _route_gh(
        monkeypatch,
        _check_routes([11], annotations={11: _json_result(_pr_2197_findings())}),
    )

    GitHubForge().failure_log_excerpt(BRANCH)

    assert calls
    assert all(cwd == REPO for _, cwd in calls)


def test_should_name_the_file_and_line_in_the_rework_message(monkeypatch):
    _use_repo(monkeypatch)
    _use_cache(monkeypatch, {"CodeQL": "fail", "Lint": "pass"})
    monkeypatch.setattr(ci_mod, "get_forge", lambda _root: GitHubForge())
    _route_gh(
        monkeypatch,
        _check_routes([11], annotations={11: _json_result(_pr_2197_findings())}),
    )

    result = _ci_status_once(BRANCH, sha="abc123", settings=_Settings())

    assert result["state"] == "fail"
    message = _ci_rework_feedback(f"ci fail: {result['error']}", 1)
    assert f"{TEST_FILE}:68" in message
    assert TITLE in message


def test_should_give_the_failing_tests_and_the_findings_together(monkeypatch):
    _use_repo(monkeypatch)
    calls = _route_gh(
        monkeypatch,
        _check_routes(
            [11, 12],
            job_logs={11: _Result(stdout=_pytest_log(NODEID))},
            annotations={12: _json_result(_pr_2197_findings())},
        ),
    )

    excerpt = GitHubForge().failure_log_excerpt(BRANCH)

    assert excerpt.startswith(HEADER)
    assert "\n\nFailing tests:" in excerpt
    assert NODEID in excerpt
    assert f"{TEST_FILE}:68" in excerpt
    annotation_reads = [argv[-1] for argv, _ in calls if "annotations" in argv[-1]]
    assert annotation_reads == ["repos/{owner}/{repo}/check-runs/12/annotations"]


def test_should_keep_the_findings_when_a_long_job_log_is_present(monkeypatch):
    _use_repo(monkeypatch)
    noise = "noise line\n" * 300
    _route_gh(
        monkeypatch,
        _check_routes(
            [11, 12],
            job_logs={11: _Result(stdout=noise)},
            annotations={12: _json_result(_pr_2197_findings())},
        ),
    )

    excerpt = GitHubForge().failure_log_excerpt(BRANCH)

    assert excerpt.startswith(HEADER)
    assert f"{TEST_FILE}:218" in excerpt


def test_should_not_read_annotations_for_a_check_whose_log_was_read(monkeypatch):
    _use_repo(monkeypatch)
    calls = _route_gh(
        monkeypatch,
        _check_routes(
            [11],
            job_logs={11: _Result(stdout=_pytest_log(NODEID))},
            annotations={11: _json_result(_pr_2197_findings())},
        ),
    )

    excerpt = GitHubForge().failure_log_excerpt(BRANCH)

    assert NODEID in excerpt
    assert not any("annotations" in argv[-1] for argv, _ in calls)


def test_should_return_the_run_log_fallback_when_the_listing_fails(monkeypatch):
    _use_repo(monkeypatch)
    _route_gh(
        monkeypatch,
        {
            "check-runs": _Result(returncode=1),
            "gh run list": _Result(stdout="42\n"),
            "gh run view 42 --log-failed": _Result(stdout=_pytest_log(NODEID)),
        },
    )

    excerpt = GitHubForge().failure_log_excerpt(BRANCH)

    assert excerpt.startswith("Failing tests:")
    assert NODEID in excerpt


@pytest.mark.parametrize(
    "unreadable",
    [
        _Result(returncode=1, stdout=""),
        _Result(stdout="not json"),
        _Result(stdout='{"message": "a dict, not a list"}'),
        _Result(stdout="[]"),
    ],
    ids=["gh-fails", "invalid-json", "dict", "empty-list"],
)
def test_should_return_none_when_the_findings_are_unreadable(monkeypatch, unreadable):
    _use_repo(monkeypatch)
    calls = _route_gh(
        monkeypatch,
        _check_routes([11], annotations={11: unreadable}),
    )

    assert GitHubForge().failure_log_excerpt(BRANCH) is None
    assert not _ran_run_log_command(calls)


def test_should_return_none_when_a_listed_check_yields_no_log_and_no_findings(
    monkeypatch,
):
    _use_repo(monkeypatch)
    calls = _route_gh(monkeypatch, _check_routes([11, 12]))

    assert GitHubForge().failure_log_excerpt(BRANCH) is None
    assert not _ran_run_log_command(calls)


def test_should_keep_the_run_log_fallback_when_no_check_run_failed(monkeypatch):
    _use_repo(monkeypatch)
    calls = _route_gh(
        monkeypatch,
        {
            "check-runs": _Result(stdout=""),
            "gh run list": _Result(stdout="42\n"),
            "gh run view 42 --log-failed": _Result(stdout=_pytest_log(NODEID)),
        },
    )

    excerpt = GitHubForge().failure_log_excerpt(BRANCH)

    assert NODEID in excerpt
    assert any(argv[:3] == ["gh", "run", "list"] for argv, _ in calls)


@pytest.mark.parametrize(
    "failure",
    [subprocess.TimeoutExpired(cmd="gh", timeout=20), OSError("gh not installed")],
    ids=["timeout", "os-error"],
)
def test_should_return_none_without_raising_when_the_annotations_call_fails(
    monkeypatch, failure
):
    _use_repo(monkeypatch)
    _route_gh(
        monkeypatch,
        _check_routes([11], annotations={11: failure}),
    )

    assert GitHubForge().failure_log_excerpt(BRANCH) is None


def test_should_log_only_the_exception_type_and_never_the_annotation_text(
    monkeypatch, caplog
):
    _use_repo(monkeypatch)
    caplog.set_level(logging.DEBUG)
    _route_gh(
        monkeypatch,
        _check_routes(
            [11],
            annotations={11: _Result(stdout='[{"message": "SECRET-MARKER-TEXT"')},
        ),
    )

    assert GitHubForge().failure_log_excerpt(BRANCH) is None
    assert "SECRET-MARKER-TEXT" not in caplog.text


def test_should_return_none_when_the_listing_is_unavailable_and_no_run_log_exists(
    monkeypatch,
):
    _use_repo(monkeypatch)

    def _boom(argv, **_):
        raise OSError("gh not installed")

    monkeypatch.setattr(subprocess, "run", _boom)

    assert GitHubForge().failure_log_excerpt(BRANCH) is None
