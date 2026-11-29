import copy

import pytest

from pipeline.context_sources import (
    _POLICY_PREAMBLE,
    ContextSourceError,
    render_context_block_with_digests,
)

# The preamble is 346 characters. A reference section with a 1000-character
# body is 1098 characters and a policy section with a 300-character body is
# about 410, so with a 1500-character budget the reference section fits on its
# own, but the reference and policy sections together do not.
BUDGET = 1500


def _resolved(name, text="body", *, authority="reference", required=True, digest="sha256:abc"):
    return {
        "name": name,
        "provider": "dir",
        "authority": authority,
        "required": required,
        "text": text,
        "digest": digest,
        "bytes": len(text),
    }


def test_should_render_policy_and_skip_optional_reference_when_budget_is_short():
    resolved = [
        _resolved("ref", "r" * 1000, required=False),
        _resolved("pol", "p" * 300, authority="policy"),
    ]
    block, _ = render_context_block_with_digests(resolved, max_total_chars=BUDGET)
    assert "p" * 300 in block
    assert "r" * 1000 not in block


def test_should_return_only_policy_digest_when_reference_is_skipped():
    resolved = [
        _resolved("ref", "r" * 1000, required=False, digest="sha256:ref"),
        _resolved("pol", "p" * 300, authority="policy", digest="sha256:pol"),
    ]
    _, digests = render_context_block_with_digests(resolved, max_total_chars=BUDGET)
    assert digests == ["sha256:pol"]


def test_should_end_with_truncation_marker_when_reference_is_skipped_for_policy():
    resolved = [
        _resolved("ref", "r" * 1000, required=False),
        _resolved("pol", "p" * 300, authority="policy"),
    ]
    block, _ = render_context_block_with_digests(resolved, max_total_chars=BUDGET)
    assert block.endswith("\n[... context truncated at 1500 chars ...]\n")


def test_should_keep_reference_before_policy_in_render_order_when_everything_fits():
    resolved = [_resolved("ref", "reference text"), _resolved("pol", "policy text", authority="policy")]
    block, _ = render_context_block_with_digests(resolved, max_total_chars=5000)
    assert block.index("\nreference text\n") < block.index("\npolicy text\n")


def test_should_raise_when_required_policy_does_not_fit_even_alone():
    resolved = [_resolved("pol", "p" * 2000, authority="policy")]
    with pytest.raises(ContextSourceError, match=r"'pol' does not fit within 1500 chars"):
        render_context_block_with_digests(resolved, max_total_chars=BUDGET)


def test_should_keep_first_policy_in_resolved_order_and_skip_second_optional_policy():
    resolved = [
        _resolved("first", "a" * 900, authority="policy"),
        _resolved("second", "b" * 900, authority="policy", required=False),
    ]
    # The policy preamble is part of the budget; BUDGET was sized for _PREAMBLE alone.
    block, _ = render_context_block_with_digests(resolved, max_total_chars=BUDGET + len(_POLICY_PREAMBLE))
    assert "a" * 900 in block
    assert "\n[... skipped optional context source second: does not fit ...]\n" in block


def test_should_keep_first_reference_and_skip_second_when_no_policy_present():
    resolved = [
        _resolved("first", "a" * 900),
        _resolved("second", "b" * 900, required=False),
    ]
    block, _ = render_context_block_with_digests(resolved, max_total_chars=BUDGET)
    assert "a" * 900 in block
    assert "\n[... skipped optional context source second: does not fit ...]\n" in block


def test_should_raise_when_required_reference_does_not_fit_after_policy_takes_budget():
    resolved = [
        _resolved("ref", "r" * 1000),
        _resolved("pol", "p" * 300, authority="policy"),
    ]
    with pytest.raises(ContextSourceError, match="'ref'"):
        render_context_block_with_digests(resolved, max_total_chars=BUDGET)


def test_should_not_mutate_resolved_sources_when_granting_policy_budget():
    resolved = [
        _resolved("ref", "r" * 1000, required=False),
        _resolved("pol", "p" * 300, authority="policy"),
    ]
    original = copy.deepcopy(resolved)
    render_context_block_with_digests(resolved, max_total_chars=BUDGET)
    assert resolved == original
