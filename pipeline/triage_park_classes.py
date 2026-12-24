"""Park classes: the vocabulary failure triage uses to name a terminal park.

``classify_park`` reads the strings a caller already collected (the parked
reason, review feedback, test output, the branch diff) and names the park
after the live signal it carries. It is pure: no I/O, and it never raises --
input it cannot read classifies as ``unknown``.

``ALLOWED_ACTIONS`` says which ruling actions the overlord may return for each
class. A ruling outside that set is replaced with ``park_for_human`` by the
caller (see ``pipeline.triage.rule_on_story``).
"""

import logging
import re
from dataclasses import dataclass, field
from typing import Any

# with_lint_evidence is re-exported so pipeline.triage reads it from this module.
from .failure_reasons import MISSING_TEST_TOOL_REASON_PREFIX
from .triage_lint_evidence import lint_paths, with_lint_evidence  # noqa: F401

# Actions the triage vocabulary added with the park classes. Each has only a
# shadow-only executor stub until its own story replaces it.
NEW_ACTIONS = frozenset({"resolve_rebase", "retry_transient", "rebrief", "approve_test_edit", "resume_review"})

# The actions every triage ruling could carry before the park classes landed.
EXISTING_ACTIONS = frozenset({
    "escalate_model", "split_story", "repo_issue", "park_for_human",
    "mark_done", "patch_acceptance", "amend_scope",
})


@dataclass(frozen=True)
class ParkClass:
    """A named park and the live facts that identified it."""

    name: str
    facts: dict = field(default_factory=dict)


ALLOWED_ACTIONS: dict[str, frozenset[str]] = {
    "rebase_conflict": frozenset({"resolve_rebase", "park_for_human"}),
    "scope_gate": frozenset({"amend_scope", "park_for_human"}),
    "guard_demands_path": frozenset({"amend_scope", "rebrief", "park_for_human"}),
    "pin_removed_test_failure": frozenset({"approve_test_edit", "park_for_human"}),
    "no_commit_after_rework": frozenset({"rebrief", "amend_scope", "escalate_model", "park_for_human"}),
    "ci_red_after_rework": frozenset({"rebrief", "escalate_model", "park_for_human"}),
    "transient_bookkeeping": frozenset({"retry_transient", "park_for_human"}),
    "review_inconclusive": frozenset({"resume_review", "park_for_human"}),
    "high_risk_hold": frozenset({"park_for_human"}),
    "ci_not_started": frozenset({"park_for_human"}),
    "brief_conflicts_existing_test": frozenset({"amend_scope", "approve_test_edit", "rebrief", "park_for_human"}),
    "env_tool_missing": frozenset({"repo_issue", "park_for_human"}),
    "agent_failed_after_push": frozenset({"resume_review", "park_for_human"}),
    "own_lint_failure": frozenset({"rebrief", "park_for_human"}),
    "own_test_failure": frozenset({"rebrief", "escalate_model", "park_for_human"}),
    "no_commit_first_attempt": frozenset({"rebrief", "amend_scope", "park_for_human"}),
    "triage_cap_reached": frozenset({"park_for_human"}),
    "guardrail_refused": frozenset({"park_for_human"}),
    "rework_budget_exhausted": frozenset({"escalate_model", "park_for_human"}),
    "pr_open_failed": frozenset({"retry_transient", "park_for_human"}),
    "unknown": EXISTING_ACTIONS,
}

_CONFLICT_RE = re.compile(r"CONFLICT \(([^)]*)\): (?:Merge conflict in )?(\S+)")
_CONFLICT_KINDS = {"content": "content", "modify/delete": "modify_delete", "add/add": "add_add"}
_SCOPE_RE = re.compile(r"- Blocking: (\S+?): outside this story's `files` scope")
_GUARD_PHRASES = ("remove it", "add it", "must be listed")
_PATH_RE = re.compile(r"(?<![\w/.-])((?:[\w.-]+/)+[\w.-]+\.[A-Za-z0-9]+)")
_ATTR_RE = re.compile(r"AttributeError[^\n]*? has no attribute '(\w+)'")
_IMPORT_RE = re.compile(r"ImportError[^\n]*?cannot import name '(\w+)'")
_DIFF_HEADER_RE = re.compile(r"diff --git a/\S+ b/(\S+)")
_FAILED_RE = re.compile(r"^\s*FAILED\s+(\S+)", re.MULTILINE)
_OWN_TEST_MAX_IDS = 10
_NO_COMMIT_RE = re.compile(r"no new commit after (\d+) rework redispatches")
_TRANSIENT_MARKERS = ("branch head unavailable", "plan lock contended", "unchanged_since_last_review")
_CI_NOT_STARTED_PREFIX = "CI did not start:"
_HIGH_RISK_MARKER = "high risk held for human review"
_INCONCLUSIVE_PREFIX = "review inconclusive after "
_INCONCLUSIVE_RE = re.compile(r"review inconclusive after (\d+) attempts")
_BRIEF_CONFLICT_PREFIX = "plan conflict: pre-existing tests "
_BRIEF_CONFLICT_SUFFIX = " contradict the brief"
_MISSING_TOOL_RE = re.compile(r"FileNotFoundError[^\n]*?No such file or directory: '([A-Za-z0-9_.+-]+)'")
_EMPTY_BRANCH_PREFIX = "tests passed but agent branch has no new commits vs "
_TRIAGE_CAP_RE = re.compile(r"triage attempts \(\d+\) at or above cap \(\d+\)")
_GUARDRAIL_RE = re.compile(r"(\w+) refused by guardrail \(([^)]*)\)")
_REWORK_BUDGET_RE = re.compile(r"rework budget exhausted after (\d+) review cycles")
_PR_OPEN_PREFIX = "approved but the pull request could not be opened after "
_PR_OPEN_RE = re.compile(r"approved but the pull request could not be opened after (\d+) attempts")
_DONE_LINE_RE = re.compile(r"^\[step \d+\] DONE:", re.MULTILINE)


_REASON_KEY_MAX = 80
_REASON_CUT_RE = re.compile(r"[:\n]")
_DIGITS_RE = re.compile(r"\d+")
# A hex run needs a letter, else a plain number would read as a hash.
_HEX_RE = re.compile(r"(?<![0-9A-Za-z])(?=[0-9a-f]*[a-f])[0-9a-f]{7,}(?![0-9A-Za-z])", re.IGNORECASE)


def classify_park(story: dict, evidence: dict) -> ParkClass:
    """Name the park by the live signal it carries; ``unknown`` if none match."""
    try:
        return _classify(_merged_view(story, evidence))
    except Exception as exc:  # noqa: BLE001 - classification must never raise
        logging.getLogger("pipeline").warning("park classification failed: %s", type(exc).__name__)
        return ParkClass(name="unknown", facts={})


def check_ruling_allowed(park_class: ParkClass, action: str) -> bool:
    """True iff ``action`` is an allowed ruling for ``park_class``.

    An unrecognised class name allows nothing (fail closed).
    """
    name: Any = getattr(park_class, "name", None)
    return action in ALLOWED_ACTIONS.get(name, frozenset())


def _merged_view(story, evidence) -> dict:
    view: dict = {}
    if isinstance(story, dict):
        view.update(story)
    if isinstance(evidence, dict):
        view.update(evidence)
    return view


def _text(view: dict, key: str) -> str:
    value = view.get(key)
    return value if isinstance(value, str) else ""


def _reason(view: dict) -> str:
    """The park reason: ``parked_reason``, else the overlord's ``park_reason``."""
    return _text(view, "parked_reason") or _text(view, "park_reason")


def reason_key(view: dict) -> str:
    """A short normalised key for the park reason, safe to store and group by.

    The reason (else the ``failure_reason``) is redacted, cut at the first ``:``
    or newline within ``_REASON_KEY_MAX`` characters, then lowercased; digit runs become
    ``N`` and runs of 7 or more hex characters become ``H``. Empty gives ``(none)``.
    """
    # Deferred: story_evidence reaches this module through parsers.
    from .story_evidence import redact

    view = view if isinstance(view, dict) else {}
    text = redact((_reason(view) or _text(view, "failure_reason")).strip())[:_REASON_KEY_MAX]
    head = _REASON_CUT_RE.split(text, maxsplit=1)[0]
    head = _DIGITS_RE.sub("N", _HEX_RE.sub("H", head.lower()))
    return head.strip() or "(none)"


def _files(view: dict) -> list:
    value = view.get("files")
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


def _classify(view: dict) -> ParkClass:
    reason = _reason(view)
    review = _text(view, "review_feedback")
    test_output = _text(view, "test_output")
    # A story at the triage cap or refused by a guardrail is checked before every
    # other class: none of the classes below may let an automatic action run on it.
    held = _held_park(reason)
    if held is not None:
        return held
    guard = _guard_facts(test_output, _files(view))
    if guard is not None:
        return ParkClass("guard_demands_path", guard)
    pin = _pin_facts(test_output, _text(view, "branch_diff"))
    if pin is not None:
        return ParkClass("pin_removed_test_failure", pin)
    scope_paths = _unique(_scope_conflict_paths(view) + _SCOPE_RE.findall(review))
    if scope_paths:
        return ParkClass("scope_gate", {"paths": scope_paths})
    if reason.startswith("rebase conflict:"):
        return ParkClass("rebase_conflict", _rebase_facts(reason))
    brief = _brief_conflict_facts(reason)
    if brief is not None:
        return ParkClass("brief_conflicts_existing_test", brief)
    missing = _missing_tool_facts(test_output) or _missing_test_tool_facts(_text(view, "failure_reason"))
    if missing is not None:
        return ParkClass("env_tool_missing", missing)
    if reason.startswith(_CI_NOT_STARTED_PREFIX):
        return ParkClass("ci_not_started", {})
    if _ci_is_red(view):
        return ParkClass("ci_red_after_rework", {"failing_ids": _ci_failing_ids(view)})
    no_commit = _NO_COMMIT_RE.search(reason)
    if no_commit:
        return ParkClass("no_commit_after_rework", {"n": int(no_commit.group(1))})
    if any(marker in reason for marker in _TRANSIENT_MARKERS):
        return ParkClass("transient_bookkeeping", {})
    if reason.startswith(_INCONCLUSIVE_PREFIX):
        return _review_inconclusive_park(reason)
    if _HIGH_RISK_MARKER in reason:
        return ParkClass("high_risk_hold", {})
    own_test = _own_test_facts(view)
    if own_test is not None:
        return ParkClass("own_test_failure", own_test)
    if _failed_after_push(view):
        return ParkClass("agent_failed_after_push", {})
    own_lint = _own_lint_facts(view)
    if own_lint is not None:
        return ParkClass("own_lint_failure", own_lint)
    # Last of all, so none of these takes a park an older class already names.
    return _late_park(view, reason) or ParkClass("unknown", {})


def _held_park(reason: str) -> ParkClass | None:
    """The two classes that allow only ``park_for_human``, from the park reason."""
    if _TRIAGE_CAP_RE.search(reason):
        return ParkClass("triage_cap_reached", {})
    refused = _GUARDRAIL_RE.search(reason)
    if refused:
        return ParkClass("guardrail_refused", {"action": refused.group(1), "guardrail": refused.group(2)})
    return None


def _late_park(view: dict, reason: str) -> ParkClass | None:
    """Reasons that classified as ``unknown`` before: rework budget, PR open, empty first attempt."""
    budget = _REWORK_BUDGET_RE.search(reason)
    if budget:
        return ParkClass("rework_budget_exhausted", {"n": int(budget.group(1))})
    opened = _PR_OPEN_RE.match(reason) if reason.startswith(_PR_OPEN_PREFIX) else None
    if opened:
        return ParkClass("pr_open_failed", {"n": int(opened.group(1))})
    if _text(view, "failure_reason").startswith(_EMPTY_BRANCH_PREFIX):
        return ParkClass("no_commit_first_attempt", {"agent_reported": bool(_DONE_LINE_RE.search(_text(view, "log_tail")))})
    return None


def _own_test_facts(view: dict) -> dict | None:
    """A failed test run that names one to ``_OWN_TEST_MAX_IDS`` failing test ids."""
    test = view.get("last_test_check")
    returncode = test.get("returncode") if isinstance(test, dict) else None
    if isinstance(returncode, bool) or not isinstance(returncode, int) or returncode == 0:
        return None
    ids = _failed_ids(_text(view, "test_output"))
    if not 1 <= len(ids) <= _OWN_TEST_MAX_IDS:
        return None
    return {"failing_ids": ids, "count": len(ids)}


def _own_lint_facts(view: dict) -> dict | None:
    """A red lint gate on a green suite, naming only files the story itself touched.

    The branch list comes from ``with_lint_evidence``; every named file must be
    on it or in the story's ``files``. A file outside both is a red baseline.
    """
    lint = view.get("last_lint_check")
    test = view.get("last_test_check")
    if not isinstance(lint, dict) or not isinstance(lint.get("returncode"), int) or lint["returncode"] == 0:
        return None
    if not isinstance(test, dict) or test.get("returncode") != 0:
        return None
    stdout = _text(view["last_lint_check"], "stdout_tail")
    paths = lint_paths(stdout + "\n" + _text(view["last_lint_check"], "stderr_tail"))
    owned = set(_branch_paths(view)) | set(_files(view))
    if not paths or not all(path in owned for path in paths):
        return None
    return {"paths": paths, "lint_excerpt": stdout[-1500:]}


def _branch_paths(view: dict) -> list:
    value = view.get("branch_paths")
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


def _scope_conflict_paths(view: dict) -> list:
    """Paths an agent reported as out of scope.

    Read from the story's ``scope_conflict`` record, whose ``paths`` list is
    the ``<path>`` of each ``SCOPE-CONFLICT: <path> :: <why>`` report.
    """
    record = view.get("scope_conflict")
    if not isinstance(record, dict):
        return []
    paths = record.get("paths")
    return [path for path in paths if isinstance(path, str) and path] if isinstance(paths, list) else []


def _brief_conflict_facts(reason: str) -> dict | None:
    """The pre-existing tests the overlord named when it parked a plan conflict."""
    if not reason.startswith(_BRIEF_CONFLICT_PREFIX):
        return None
    names, sep, _ = reason[len(_BRIEF_CONFLICT_PREFIX):].partition(_BRIEF_CONFLICT_SUFFIX)
    tests = _unique(name.strip() for name in names.split(",") if name.strip())
    return {"tests": tests} if sep and tests else None


def _failed_after_push(view: dict) -> bool:
    """A failed story whose branch head has no review verdict.

    ``last_commit`` is the branch head the agent left; the view carries no
    commits-ahead count, so a recorded head stands for "commits beyond base".
    """
    head = view.get("last_commit")
    if view.get("status") != "failed" or not isinstance(head, str) or not head:
        return False
    return head not in (view.get("review_verdict_sha"), view.get("last_reviewed_sha"))


def _missing_tool_facts(test_output: str) -> dict | None:
    """A test run that died because a bare tool binary is not on PATH."""
    match = _MISSING_TOOL_RE.search(test_output)
    return {"tool": match.group(1)} if match else None


def _missing_test_tool_facts(failure_reason: str) -> dict | None:
    """An agent that stopped because its test tool is not installed."""
    if not failure_reason.startswith(MISSING_TEST_TOOL_REASON_PREFIX):
        return None
    return {"tool": failure_reason[len(MISSING_TEST_TOOL_REASON_PREFIX):].split("'")[1]}


def _review_inconclusive_park(reason: str) -> ParkClass:
    """A review that never reached a verdict; an unreadable count fails closed to ``unknown``."""
    match = _INCONCLUSIVE_RE.match(reason)
    if match is None:
        return ParkClass("unknown", {})
    return ParkClass("review_inconclusive", {"attempts": int(match.group(1))})


def _rebase_facts(reason: str) -> dict:
    matches = _CONFLICT_RE.findall(reason)
    kind = _CONFLICT_KINDS.get(matches[0][0], "other") if matches else "other"
    return {"paths": _unique(path for _, path in matches), "kind": kind}


def _guard_facts(test_output: str, files: list) -> dict | None:
    declared = set(files)
    paths: list = []
    for line in test_output.splitlines():
        if not any(phrase in line for phrase in _GUARD_PHRASES):
            continue
        paths.extend(
            path for path in _PATH_RE.findall(line)
            if path not in declared and not _is_test_path(path)
        )
    paths = _unique(paths)
    if not paths:
        return None
    return {"paths": paths, "test_ids": _failed_ids(test_output)}


def _pin_facts(test_output: str, branch_diff: str) -> dict | None:
    names = [m.group(1) for m in _ATTR_RE.finditer(test_output)]
    names += [m.group(1) for m in _IMPORT_RE.finditer(test_output)]
    if not names or not branch_diff:
        return None
    removed = list(_removed_lines(branch_diff))
    for name in names:
        pattern = re.compile(rf"\b{re.escape(name)}\b")
        if any(pattern.search(text) for text in removed):
            return {"name": name, "test_files": _unique(p for p in _PATH_RE.findall(test_output) if _is_test_path(p))}
    return None


def _ci_is_red(view: dict) -> bool:
    if view.get("ci_rework"):
        return True
    return _pr_checks(view).get("state") == "fail"


def _ci_failing_ids(view: dict) -> list:
    pr_checks = _pr_checks(view)
    texts = [_text(view, "review_feedback"), _text(view, "test_output")]
    texts += [value for value in pr_checks.values() if isinstance(value, str)]
    return _failed_ids("\n".join(texts))


def _pr_checks(view: dict) -> dict:
    evidence = view.get("merge_park_evidence")
    if not isinstance(evidence, dict):
        return {}
    checks = evidence.get("pr_checks")
    return checks if isinstance(checks, dict) else {}


def _removed_lines(diff: str):
    current = None
    for line in diff.splitlines():
        header = _DIFF_HEADER_RE.match(line)
        if header:
            current = header.group(1)
            continue
        if line.startswith("-") and not line.startswith("---") and current and not _is_test_path(current):
            yield line[1:]


def _is_test_path(path: str) -> bool:
    parts = path.split("/")
    name = parts[-1]
    return (
        any(part in ("tests", "test") for part in parts[:-1])
        or name.startswith("test_")
        or name.endswith("_test.py")
    )


def _failed_ids(text: str) -> list:
    return _unique(m.group(1) for m in _FAILED_RE.finditer(text))


def _unique(items) -> list:
    seen: list = []
    for item in items:
        if item not in seen:
            seen.append(item)
    return seen
