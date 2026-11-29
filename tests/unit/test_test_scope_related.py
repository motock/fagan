"""related_test_paths: tests that read a changed production file."""

import pytest

from pipeline.test_scope_related import related_test_paths

READER = "subprocess.run\n"


def _select(changed, tests, cap=100):
    return related_test_paths(changed, tests, cap)


def test_selected_when_reader_and_names_changed_path():
    tests = {"tests/test_a.py": READER + "p = 'pipeline/merge.py'\n"}
    assert _select(["pipeline/merge.py"], tests) == (["tests/test_a.py"], 0)


@pytest.mark.parametrize("marker", ["inspect.getsource", ".read_text(", "subprocess.", "open("])
def test_each_reader_marker_qualifies(marker):
    tests = {"tests/test_a.py": f"{marker}\n'pipeline.merge'\n"}
    assert _select(["pipeline/merge.py"], tests)[0] == ["tests/test_a.py"]


def test_not_selected_without_reader_marker():
    tests = {"tests/test_a.py": "from pipeline import merge\n'pipeline.merge'\n"}
    assert _select(["pipeline/merge.py"], tests) == ([], 0)


def test_not_selected_when_it_names_no_changed_file():
    tests = {"tests/test_a.py": READER + "'pipeline/other.py'\n"}
    assert _select(["pipeline/merge.py"], tests) == ([], 0)


@pytest.mark.parametrize("text", ["premerge.py", "merge.pyc", "x.merge.py", "merge.py2"])
def test_bare_name_matches_whole_token_only(text):
    tests = {"tests/test_a.py": READER + text + "\n"}
    assert _select(["pipeline/merge.py"], tests) == ([], 0)


def test_bare_name_matches_whole_token():
    tests = {"tests/test_a.py": READER + "'merge.py'\n"}
    assert _select(["pipeline/merge.py"], tests)[0] == ["tests/test_a.py"]


def test_dotted_module_does_not_match_longer_module():
    tests = {"tests/test_a.py": READER + "pipeline.merge_approve\n"}
    assert _select(["pipeline/merge.py"], tests) == ([], 0)


def test_dotted_module_matches_attribute_access():
    tests = {"tests/test_a.py": READER + "pipeline.merge.run\n"}
    assert _select(["pipeline/merge.py"], tests)[0] == ["tests/test_a.py"]


def test_init_matches_by_path_and_dotted_package():
    changed = ["pipeline/__init__.py"]
    by_path = {"tests/test_a.py": READER + "pipeline/__init__.py\n"}
    by_package = {"tests/test_b.py": READER + "import pipeline\n'pipeline'\n"}
    assert _select(changed, by_path)[0] == ["tests/test_a.py"]
    assert _select(changed, by_package)[0] == ["tests/test_b.py"]


def test_init_never_matches_bare_file_name():
    tests = {"tests/test_a.py": READER + "__init__.py\n"}
    assert _select(["pipeline/__init__.py"], tests) == ([], 0)


def test_changed_test_and_non_python_files_select_nothing():
    tests = {"tests/test_a.py": READER + "tests/test_x.py test_x.py README.md config.yaml\n"}
    changed = ["tests/test_x.py", "README.md", "config.yaml"]
    assert _select(changed, tests) == ([], 0)


def test_cap_keeps_most_specific_and_reports_remainder():
    tests = {
        "tests/test_a.py": READER + "merge.py\n",
        "tests/test_b.py": READER + "pipeline/merge.py\n",
        "tests/test_c.py": READER + "pipeline.merge\n",
    }
    assert _select(["pipeline/merge.py"], tests, cap=2) == (["tests/test_b.py", "tests/test_c.py"], 1)


def test_cap_zero_selects_nothing():
    tests = {"tests/test_a.py": READER + "pipeline/merge.py\n"}
    assert _select(["pipeline/merge.py"], tests, cap=0) == ([], 0)


def test_order_is_deterministic_regardless_of_input_order():
    texts = {f"tests/test_{n}.py": READER + "pipeline/merge.py\n" for n in "cab"}
    forward = _select(["pipeline/merge.py"], texts)
    backward = _select(["pipeline/merge.py"], dict(reversed(list(texts.items()))))
    assert forward == backward == (["tests/test_a.py", "tests/test_b.py", "tests/test_c.py"], 0)
