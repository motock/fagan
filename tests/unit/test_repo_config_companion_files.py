"""``.fagan.json`` ``companion_files``: a valid block loads, a malformed one is refused."""

import json

import pytest

from pipeline.repo_config import RepoConfigError, load_repo_config


def _write(repo, companion_files):
    (repo / ".fagan.json").write_text(json.dumps({"companion_files": companion_files}))


def _rule(**extra):
    return {"when_brief": ["audit action"], "needs": ["docs/RUNBOOK.md"], **extra}


def test_valid_block_loads(tmp_path):
    rules = [
        _rule(why="every audit action is listed there"),
        {"when_files": ["pipeline/**/*.py"], "needs": ["docs/A.md", "docs/B.md"]},
        {
            "when_files": ["pipeline/*.py"],
            "when_brief": ["audit action"],
            "needs": ["docs/C.md"],
        },
    ]
    _write(tmp_path, rules)

    data = load_repo_config(tmp_path)

    assert data == {"companion_files": rules}


def test_repository_without_key_loads_as_before(tmp_path):
    (tmp_path / ".fagan.json").write_text(json.dumps({"test_globs": ["tests/**"]}))

    assert load_repo_config(tmp_path) == {"test_globs": ["tests/**"]}


def test_hundred_rules_are_accepted(tmp_path):
    _write(tmp_path, [_rule() for _ in range(100)])

    assert len(load_repo_config(tmp_path)["companion_files"]) == 100


def test_three_hundred_character_why_is_accepted(tmp_path):
    _write(tmp_path, [_rule(why="w" * 300)])

    assert load_repo_config(tmp_path)["companion_files"][0]["why"] == "w" * 300


def _refused(tmp_path, companion_files) -> str:
    _write(tmp_path, companion_files)
    with pytest.raises(RepoConfigError) as exc:
        load_repo_config(tmp_path)
    return str(exc.value)


@pytest.mark.parametrize(
    "value",
    ["not a list", {"when_brief": ["x"], "needs": ["a"]}, 7],
)
def test_non_list_block_is_refused(tmp_path, value):
    message = _refused(tmp_path, value)

    assert "companion_files" in message and "non-empty list" in message


def test_empty_list_is_refused(tmp_path):
    message = _refused(tmp_path, [])

    assert "companion_files" in message and "non-empty list" in message


def test_hundred_and_one_rules_are_refused(tmp_path):
    message = _refused(tmp_path, [_rule() for _ in range(101)])

    assert "companion_files" in message and "100" in message


@pytest.mark.parametrize("bad", ["a string", ["list"], 3, None])
def test_rule_that_is_not_an_object_names_its_position(tmp_path, bad):
    message = _refused(tmp_path, [_rule(), bad])

    assert "companion_files" in message
    assert "[1]" in message
    assert "must be an object" in message


def test_unknown_key_names_position_and_key(tmp_path):
    message = _refused(tmp_path, [_rule(), _rule(bogus=1)])

    assert "companion_files" in message
    assert "[1]" in message
    assert "bogus" in message


def test_rule_with_neither_condition_is_refused(tmp_path):
    message = _refused(tmp_path, [{"needs": ["docs/RUNBOOK.md"]}])

    assert "companion_files" in message
    assert "[0]" in message
    assert "when_files" in message and "when_brief" in message


@pytest.mark.parametrize(
    "rule",
    [
        {"when_brief": ["x"]},
        {"when_brief": ["x"], "needs": []},
        {"when_brief": ["x"], "needs": "docs/RUNBOOK.md"},
    ],
)
def test_needs_must_be_a_non_empty_list(tmp_path, rule):
    message = _refused(tmp_path, [rule])

    assert "companion_files" in message
    assert "needs" in message
    assert "[0]" in message


@pytest.mark.parametrize(
    "path",
    ["/etc/passwd", "docs/../secret.md", "docs\\RUNBOOK.md", "docs/a\x00b.md", "", 5],
)
def test_needs_path_must_be_repo_relative(tmp_path, path):
    message = _refused(tmp_path, [_rule(needs=[path])])

    assert "companion_files" in message
    assert "needs" in message
    assert "[0]" in message


@pytest.mark.parametrize("condition", ["when_files", "when_brief"])
def test_condition_list_must_be_non_empty_strings(tmp_path, condition):
    for bad in ([], [""], [3], "text"):
        message = _refused(tmp_path, [_rule(**{condition: bad})])
        assert condition in message


def test_why_of_301_characters_is_refused(tmp_path):
    message = _refused(tmp_path, [_rule(why="w" * 301)])

    assert "companion_files" in message
    assert "why" in message


def test_why_must_be_a_string(tmp_path):
    message = _refused(tmp_path, [_rule(why=["not", "text"])])

    assert "why" in message
