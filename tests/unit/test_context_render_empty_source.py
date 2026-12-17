from pipeline.context_sources import (
    _POLICY_PREAMBLE,
    _PREAMBLE,
    _render_section,
    render_context_block_with_digests,
)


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


def test_should_render_nothing_when_the_only_source_is_an_empty_policy_source():
    assert render_context_block_with_digests(
        [_resolved("team-policy", "", authority="policy")], max_total_chars=60000
    ) == ("", [])


def test_should_drop_an_empty_policy_source_and_keep_the_reference_section_alone():
    reference = _resolved("guide", "reference body", digest="sha256:ref")
    empty_policy = _resolved("team-policy", "", authority="policy", digest="sha256:pol")

    text, digests = render_context_block_with_digests(
        [empty_policy, reference], max_total_chars=60000
    )

    assert text == _PREAMBLE + _render_section(reference)
    assert _POLICY_PREAMBLE not in text
    assert "team-policy" not in text
    assert digests == ["sha256:ref"]


def test_should_render_one_policy_header_when_an_empty_and_a_non_empty_policy_source_are_present():
    empty_policy = _resolved("empty-policy", "", authority="policy", digest="sha256:empty")
    policy = _resolved("team-policy", "rule body", authority="policy", digest="sha256:pol")

    text, digests = render_context_block_with_digests(
        [empty_policy, policy], max_total_chars=60000
    )

    assert text == _PREAMBLE + _POLICY_PREAMBLE + _render_section(policy)
    assert text.count("## Context source: ") == 1
    assert "empty-policy" not in text
    assert digests == ["sha256:pol"]


def test_should_treat_whitespace_only_text_as_empty():
    reference = _resolved("guide", "reference body", digest="sha256:ref")
    blank = _resolved("blank", " \n\t\n ", digest="sha256:blank")

    text, digests = render_context_block_with_digests(
        [blank, reference], max_total_chars=60000
    )

    assert text == _PREAMBLE + _render_section(reference)
    assert "blank" not in text
    assert digests == ["sha256:ref"]


def test_should_not_raise_for_an_empty_required_source_too_big_for_the_budget():
    empty_required = _resolved("required-empty", "", required=True)
    budget = len(_PREAMBLE) + 1

    assert render_context_block_with_digests(
        [empty_required], max_total_chars=budget
    ) == ("", [])


def test_should_render_a_non_empty_source_set_as_before_the_change():
    first = _resolved("guide", "first body", digest="sha256:one")
    second = _resolved("policy", "second body", authority="policy", digest="sha256:two")
    expected = _PREAMBLE + _POLICY_PREAMBLE + _render_section(first) + _render_section(second)

    assert render_context_block_with_digests(
        [first, second], max_total_chars=60000
    ) == (expected, ["sha256:one", "sha256:two"])
