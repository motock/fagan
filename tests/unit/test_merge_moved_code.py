"""Moved-code report for the overlord's diff evidence (ome-02)."""

# pre-existing import cycle: pipeline.server must be imported first
import pipeline.server  # noqa: F401
from pipeline import merge_diff_evidence as evidence
from pipeline import merge_moved_code as moved
from pipeline.merge_moved_code import moved_code_report

OLD = "def helper(x):\n    y = x + 1\n    return y\n"


def _body(report):
    assert report[0] == "moved code:"
    return report[1:]


def test_identical_move_across_files():
    report = moved_code_report([("a.py", OLD, ""), ("b.py", None, OLD)])
    assert _body(report) == [
        "helper: moved a.py -> b.py, body unchanged, signature unchanged"
    ]


def test_move_with_one_changed_statement():
    new = "def helper(x):\n    y = x + 2\n    return y\n"
    report = moved_code_report([("a.py", OLD, ""), ("b.py", "", new)])
    assert _body(report) == [
        "helper: moved a.py -> b.py, body CHANGED (1 of 2 statements differ)"
    ]


def test_docstring_only_change_is_unchanged():
    new = 'def helper(x):\n    """Doc."""\n    y = x + 1\n    return y\n'
    report = moved_code_report([("a.py", OLD, ""), ("b.py", "", new)])
    assert _body(report) == [
        "helper: moved a.py -> b.py, body unchanged, signature unchanged"
    ]


def test_method_moved_to_module_function_is_paired():
    old = "class K:\n    def run(self):\n        return 1\n"
    new = "def run(self):\n    return 1\n"
    report = moved_code_report(
        [("a.py", old, "class K:\n    pass\n"), ("b.py", "", new)]
    )
    assert _body(report) == [
        "run: moved a.py -> b.py, body unchanged, signature unchanged"
    ]


def test_removed_without_replacement():
    report = moved_code_report([("a.py", OLD, "")])
    assert _body(report) == ["helper: removed from a.py, no replacement found"]


def test_unchanged_candidate_is_paired_first():
    changed = "def helper(x):\n    return 0\n"
    report = moved_code_report(
        [("a.py", OLD, ""), ("b.py", "", changed), ("c.py", "", OLD)]
    )
    assert _body(report) == [
        "helper: moved a.py -> c.py, body unchanged, signature unchanged"
    ]


def _big(statements):
    return "def big():\n" + "".join(f"    s{i} = {i}\n" for i in range(statements))


def test_split_just_over_half_is_reported():
    after = _big(2) + "\ndef phase():\n    return 1\n"
    report = moved_code_report([("a.py", _big(5), after)])
    assert _body(report) == [
        "big: split in a.py (5 -> 2 statements), 1 new functions added"
    ]


def test_split_at_exactly_half_is_not_reported():
    after = _big(2) + "\ndef phase():\n    return 1\n"
    assert moved_code_report([("a.py", _big(4), after)]) == [moved.NONE]


def test_shrink_without_new_functions_is_not_a_split():
    assert moved_code_report([("a.py", _big(6), _big(1))]) == [moved.NONE]


def test_syntax_error_on_one_side():
    report = moved_code_report([("a.py", OLD, "def broken(:\n"), ("b.py", "", OLD)])
    assert _body(report) == ["a.py: not analysed (syntax)"]


def test_empty_input():
    assert moved_code_report([]) == [moved.NONE]


def _removed(count):
    return [(f"f{i}.py", f"def fn{i}():\n    return 1\n", "") for i in range(count)]


def test_cap_at_40_lines_has_no_overflow_line():
    body = _body(moved_code_report(_removed(40)))
    assert len(body) == 40
    assert not body[-1].startswith("...")


def test_cap_at_41_lines_adds_overflow_line():
    body = _body(moved_code_report(_removed(41)))
    assert len(body) == 41
    assert body[-1] == "... and 1 more"


def test_injected_failure_returns_unavailable(monkeypatch, caplog):
    def boom(_files):
        raise RuntimeError("secret detail")

    monkeypatch.setattr(moved, "_report", boom)
    with caplog.at_level("WARNING"):
        assert moved_code_report([("a.py", OLD, "")]) == [moved.UNAVAILABLE]
    assert "RuntimeError" in caplog.text
    assert "secret detail" not in caplog.text


def test_render_diff_evidence_appends_moved_code(monkeypatch):
    texts = {
        "base:a.py": OLD,
        "HEAD:a.py": "",
        "base:b.py": None,
        "HEAD:b.py": OLD,
    }

    def fake(_story, *command):
        if command[0] == "merge-base":
            return "base\n"
        if command[0] == "show":
            return texts[command[1]]
        if "--name-only" in command:
            return "a.py\nb.py\n"
        return "" if "--stat" not in command else " 2 files changed\n"

    monkeypatch.setattr(evidence, "_git_output", fake)
    block = evidence.render_diff_evidence({"worktree": "/x", "files": []})
    assert (
        "moved code:\nhelper: moved a.py -> b.py, body unchanged, signature unchanged"
        in block
    )


def test_render_diff_evidence_merge_base_failure_is_unavailable_line(monkeypatch):
    def fake(_story, *command):
        if command[0] == "merge-base":
            return None
        return "" if "--name-only" not in command else "a.py\n"

    monkeypatch.setattr(evidence, "_git_output", fake)
    block = evidence.render_diff_evidence({"worktree": "/x"})
    assert "moved code: unavailable" in block


def _moved(old, new):
    return _body(moved_code_report([("a.py", old, ""), ("b.py", "", new)]))


def test_moved_with_changed_default():
    old = "def f(x=False):\n    return x\n"
    new = "def f(x=True):\n    return x\n"
    assert _moved(old, new) == [
        "f: moved a.py -> b.py, body unchanged, SIGNATURE CHANGED"
    ]


def test_moved_with_parameter_added():
    old = "def f(x):\n    return x\n"
    new = "def f(x, y):\n    return x\n"
    assert _moved(old, new) == [
        "f: moved a.py -> b.py, body unchanged, SIGNATURE CHANGED"
    ]


def test_moved_with_decorator_removed():
    old = "@locked\ndef f(x):\n    return x\n"
    new = "def f(x):\n    return x\n"
    assert _moved(old, new) == [
        "f: moved a.py -> b.py, body unchanged, DECORATORS CHANGED"
    ]


def test_moved_sync_to_async():
    old = "def f(x):\n    return x\n"
    new = "async def f(x):\n    return x\n"
    assert _moved(old, new) == [
        "f: moved a.py -> b.py, body unchanged, SIGNATURE CHANGED"
    ]


def test_moved_with_body_and_signature_and_decorators_changed():
    old = "@locked\ndef f(x):\n    y = 1\n    return y\n"
    new = "def f(x, z):\n    y = 2\n    return y\n"
    assert _moved(old, new) == [
        "f: moved a.py -> b.py, body CHANGED (1 of 2 statements differ), "
        + "SIGNATURE CHANGED, DECORATORS CHANGED"
    ]


def test_kept_with_decorator_removed():
    old = "@locked\ndef f(x):\n    return x\n"
    new = "def f(x):\n    return x\n"
    report = moved_code_report([("a.py", old, new)])
    assert _body(report) == ["f: in a.py, DECORATORS CHANGED"]


def test_kept_with_signature_changed():
    old = "class K:\n    def f(self, x=1):\n        return x\n"
    new = "class K:\n    def f(self, x=2):\n        return x\n"
    report = moved_code_report([("a.py", old, new)])
    assert _body(report) == ["K.f: in a.py, SIGNATURE CHANGED"]


def test_kept_with_only_body_changed_has_no_line():
    old = "def f(x):\n    return x\n"
    new = "def f(x):\n    return x + 1\n"
    assert moved_code_report([("a.py", old, new)]) == [moved.NONE]


def test_kept_identical_has_no_line():
    assert moved_code_report([("a.py", OLD, OLD)]) == [moved.NONE]


def test_candidate_matching_fully_is_preferred_over_body_only_match():
    body_only = "def helper(x, extra=0):\n    y = x + 1\n    return y\n"
    report = moved_code_report(
        [("a.py", OLD, ""), ("b.py", "", body_only), ("c.py", "", OLD)]
    )
    assert _body(report) == [
        "helper: moved a.py -> c.py, body unchanged, signature unchanged"
    ]


def test_body_match_preferred_over_first_candidate():
    other = "def helper(x):\n    return 0\n"
    body_only = "@d\ndef helper(x):\n    y = x + 1\n    return y\n"
    report = moved_code_report(
        [("a.py", OLD, ""), ("b.py", "", other), ("c.py", "", body_only)]
    )
    assert _body(report) == [
        "helper: moved a.py -> c.py, body unchanged, DECORATORS CHANGED"
    ]
