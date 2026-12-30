"""The reviewer prompt must carry a net-diff criterion (item 6): the merge is a
squash merge, so only the net diff reaches the default branch. The reviewer
judges that net diff, not the branch's history, and must never ask the
implementer to rewrite history, because a hosted job runner accepts only
added commits. A real secret in any commit stays Blocking even when a later
commit removed it; the file is named, the value never is, and the secret is
rotated rather than rewritten out of history.

Regression context: on 2026-12-30 a story could not finish. The reviewer
blocked on a scratchpad file that an earlier commit had added and a later
commit had removed, and asked for the branch to be rewritten. The rewrite was
refused by the hosted runner (checkout_diverged), and the same finding came
back on the next cycle until the agent hit its step cap.

The prompt and the persona are shared artifacts, so these tests assert
membership of the phrases this story owns plus ordering relative to fixed
anchors, never the prompt's total contents or length.
"""

from pathlib import Path

from app import pipeline_mcp_server as p

_AGENTS_DIR = Path(__file__).resolve().parents[2] / "agents"

# Item (6) as one contiguous sentence. The prompt is assembled from adjacent
# f-string literals, so this only holds if the fragments are joined with the
# right single spaces and in the right order.
NET_DIFF_SENTENCE = (
    "(6) judge the net diff, not the branch's history: the merge is a squash "
    "merge, so only the net diff lands."
)

# Item (5) is the fixed anchor item (6) must follow.
FILE_INVENTORY_ANCHOR = "(5) the diff's file inventory"

# The secret exception, as one contiguous sentence.
SECRET_EXCEPTION_SENTENCE = (
    "The one exception: a real secret (a key, token or password) in any "
    "commit is still Blocking even if a later commit removed it."
)


def _capture_review_prompt(monkeypatch):
    """Run _run_reviewer against a fake backend driver and return the prompt
    the reviewer persona was handed."""
    captured = {}

    class _FakeDriver:
        def complete(self, prompt, **kwargs):
            captured["prompt"] = prompt
            captured["calls"] = captured.get("calls", 0) + 1
            return "VERDICT: APPROVE"

    monkeypatch.setattr(p.backend, "get_backend", lambda role, name=None: _FakeDriver())
    result = p._run_reviewer("/tmp/some-worktree", "agent/some-branch")
    assert result == "VERDICT: APPROVE"
    assert captured["calls"] == 1
    prompt = captured["prompt"]
    assert isinstance(prompt, str) and prompt
    return prompt


def test_the_net_diff_criterion_is_present_and_contiguous(monkeypatch):
    prompt = _capture_review_prompt(monkeypatch)
    assert NET_DIFF_SENTENCE in prompt


def test_the_net_diff_criterion_follows_the_file_inventory_criterion(
    monkeypatch,
):
    prompt = _capture_review_prompt(monkeypatch)
    assert FILE_INVENTORY_ANCHOR in prompt
    assert NET_DIFF_SENTENCE in prompt
    assert prompt.index(NET_DIFF_SENTENCE) > prompt.index(FILE_INVENTORY_ANCHOR)


def test_the_file_inventory_criterion_keeps_its_paragraph_break(monkeypatch):
    prompt = _capture_review_prompt(monkeypatch)
    # Item (6) must be its own fragment, not spliced onto item (5) - that
    # would destroy the blank line that separates the criteria.
    assert "is expected, not a finding.\n\n(6)" in prompt


def test_the_prompt_says_a_removed_line_is_not_a_finding(monkeypatch):
    prompt = _capture_review_prompt(monkeypatch)
    assert (
        "A file or line that an earlier commit added and a later commit "
        "removed is not a finding"
    ) in prompt


def test_the_prompt_caps_commit_history_at_a_suggestion(monkeypatch):
    prompt = _capture_review_prompt(monkeypatch)
    assert (
        "the number, order and messages of commits are at most a Suggestion" in prompt
    )


def test_the_prompt_says_not_to_ask_for_a_history_rewrite(monkeypatch):
    prompt = _capture_review_prompt(monkeypatch)
    assert (
        "Never ask the implementer to rewrite, amend, squash, rebase or "
        "force-push commits"
    ) in prompt
    assert "a hosted run may only add commits" in prompt


def test_the_prompt_says_a_rewrite_only_finding_is_resolved_by_a_clean_net_diff(
    monkeypatch,
):
    prompt = _capture_review_prompt(monkeypatch)
    assert (
        "A prior finding that only a history rewrite could resolve is "
        "resolved when the net diff is clean"
    ) in prompt
    assert "do not raise it again" in prompt


def test_the_prompt_keeps_the_secret_exception(monkeypatch):
    prompt = _capture_review_prompt(monkeypatch)
    assert SECRET_EXCEPTION_SENTENCE in prompt


def test_the_secret_exception_asks_for_rotation_and_never_the_value(
    monkeypatch,
):
    prompt = _capture_review_prompt(monkeypatch)
    assert "name the file and never the value" in prompt
    assert "ask for the secret to be rotated" in prompt
    assert "a person to handle the branch" in prompt
    assert "do not ask the agent to rewrite it" in prompt


def test_the_prompt_still_ends_with_the_verdict_instruction(monkeypatch):
    prompt = _capture_review_prompt(monkeypatch)
    assert prompt.rstrip().endswith("also include a PR title and body.")


def test_the_persona_states_the_net_diff_rule():
    text = (_AGENTS_DIR / "code-reviewer.md").read_text(encoding="utf-8")
    assert "Judge the net diff, not the branch's history" in text
    assert "The merge is a squash merge" in text
    assert "Never ask for a rewrite" in text
    assert "rebase or force-push" in text


def test_the_persona_keeps_the_secret_exception():
    text = (_AGENTS_DIR / "code-reviewer.md").read_text(encoding="utf-8")
    assert "a real secret" in text
    assert "Blocking even if removed later" in text
    assert "rotation" in text
    assert "never the value" in text
