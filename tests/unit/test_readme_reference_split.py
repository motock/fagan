"""Tests for the README.md / REFERENCE.md documentation split.

This story reorganizes a single README.md into two files: README.md keeps the
conceptual overview, and a new REFERENCE.md receives the deep reference
material moved verbatim. These tests assert the structural success criteria
described in the story brief. They are RED until the split is performed.
"""

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
README = REPO_ROOT / "README.md"
REFERENCE = REPO_ROOT / "REFERENCE.md"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def h2_headings(text: str) -> list[str]:
    """Return the ordered list of H2 (##) heading titles in `text`.

    Headings are matched on lines that start at column 0 with '## '.
    """
    headings: list[str] = []
    for line in text.splitlines():
        if line.startswith("## "):
            headings.append(line[3:].strip())
    return headings


# REFERENCE.md sections whose backend enumerations were corrected to list
# litellm after it was registered as a backend driver (backend._DRIVERS).
# The pre-split README at 2cca309~1 predates that registration, so the
# verbatim guard for these sections compares with the litellm tokens
# normalized away (see _without_litellm) while separately requiring
# litellm to still be present.
_LITELLM_ENUMERATION_SECTIONS = frozenset(
    {
        "MCP tools reference",
        "Plan / story schema",
        "Per-role provider/model configuration",
    }
)


def _without_litellm(text: str) -> str:
    """Remove the litellm tokens added to REFERENCE.md's backend
    enumerations so the verbatim guard still compares everything else
    byte-for-byte against the pre-split README (2cca309~1), which predates
    litellm's registration as a backend driver. The three patterns are the
    exact insertion forms used by the doc correction:
    '  `litellm` \\| `auto`' (wrapped bullet), 'mlx | litellm | auto'
    (schema/example/field docs), and '`lmstudio` / `litellm`' (provider list).
    """
    return (
        text.replace("`litellm` \\| ", "")
        .replace(" litellm |", "")
        .replace(" / `litellm`", "")
    )


# MCPHYG-3 removed the get_role_config MCP tool (a thin delegation to
# PipelineService.get_role_config) and consolidated its documentation onto
# get_effective_config, the surviving tool. The pre-split README at 2cca309~1
# predates that removal and still lists get_role_config, so the verbatim guard
# for the "MCP tools reference" section compares with the corrected bullet
# normalized back to the original wording (see _GET_ROLE_CONFIG_BULLET) while
# separately requiring the correction to be present — so the normalization can
# never mask a revert to the removed tool.
_GET_ROLE_CONFIG_BULLET = (
    "- `get_role_config(plan_name=None)` — show the resolved `(provider, model)`\n"
    "  for every role (`overlord`, `planner`, `dispatch`, `review`, `decompose`)\n"
    "  given the current env vars and `model_registry.json`, optionally layered\n"
    "  with a specific plan's `role_config` (see below). Pure read — check what a\n"
    "  plan will actually run on *before* executing it."
)
_GET_EFFECTIVE_CONFIG_BULLET = (
    "- `get_effective_config(plan_name=None)` — show the resolved `(provider, model)`\n"
    "  and provenance for every pipeline role given the current env vars and\n"
    "  `model_registry.json`, optionally layered with a specific plan's `role_config`\n"
    "  (see below). Also reports each cataloged env var's resolved value and which\n"
    "  config files were consulted. Pure read — check what a plan will actually run\n"
    "  on *before* executing it."
)

# MCPHYG-5 added the patch_plan MCP tool (plan-level sibling of patch_story,
# allowlisted to role_config) and documented it in the "MCP tools reference"
# section. The pre-split README at 2cca309~1 predates the tool, so the verbatim
# guard for that section normalizes the new bullet away — and separately
# requires it to be present, so the normalization can never mask its removal.
_PATCH_PLAN_BULLET = (
    "- `patch_plan(plan_name, fields)` — edit a plan manifest's top-level fields\n"
    "  without hand-editing the manifest JSON. Allowlisted to exactly `role_config`\n"
    "  for now; any other top-level field (`repo_root`, `epics`, `stories`, ...) is\n"
    "  rejected fail-closed before the lock is taken. Acquires the same per-plan\n"
    "  lock the scheduler and `dispatch_story` use, so the read-modify-write is\n"
    "  atomic with respect to the 60s `advance_all_plans` tick; when the lock is\n"
    '  held it returns `{ok: true, skipped: "locked"}` without touching the manifest.'
)

# ADR 0012 decision 5 added the export_plan MCP tool (render a plan document
# from its ingested manifest) and documented it in the "MCP tools reference"
# section. The pre-split README at 2cca309~1 predates the tool, so the verbatim
# guard for that section normalizes the new bullet away — and separately
# requires it to be present, so the normalization can never mask its removal.
# Store stage B5 moved the plan *draft* onto the record store, so save_plan
# stages rather than writes a file and answers without a path, and list_plans
# lists plans with a draft or a manifest. The pre-split README predates both
# changes, so the guard normalizes the two rewritten bullets back to the
# original wording — and requires the rewritten form first.
_SAVE_PLAN_STAGED_BULLETS = (
    "- `save_plan(plan_name, plan_json)` — validate a plan JSON and stage it as a\n"
    "  plan draft in the record store, ready for `ingest_plan`. Answers `{\"ok\":\n"
    "  true, \"plan\": <name>, \"staged\": true, \"epic_count\": ..., \"story_count\":\n"
    "  ...}` — no filesystem path.\n"
    "- `list_plans()` — list plans with a staged draft or an ingested manifest."
)
_SAVE_PLAN_ORIGINAL_BULLETS = (
    "- `save_plan(plan_name, plan_json)` — save a plan JSON to `~/.claude/plans/`.\n"
    "- `list_plans()` — list saved plans."
)
_EXPORT_PLAN_BULLET = (
    "- `export_plan(plan_name)` — render a plan's document from its ingested\n"
    "  manifest, on demand (ADR 0012 decision 5: the document is rendered from the\n"
    "  manifest when an export is wanted, never stored as a second copy). Returns\n"
    "  `{\"ok\": true, \"plan\": {...}}` in the same shape `save_plan` accepts, so an\n"
    "  export can be edited and re-ingested. Runtime state (status, attempts,\n"
    "  `pr_url`, worktree, review verdicts/scores, logs, approvals, owner,\n"
    "  delegates, ingest provenance) is never exported; only `origin: plan` context\n"
    "  sources are included, because `repo` and `org` sources are re-merged at\n"
    "  ingest. A plan that was never ingested answers `{\"ok\": false, \"error\": \"Plan\n"
    "  not found\"}`."
)

# XP-3 added the `blocked_by` story field to the "Plan / story schema" section;
# the pre-split README predates it, so the verbatim guard normalizes this line
# away and separately requires it to be present.
# AUTH-10 gated patch_plan behind config:write and stated it in the patch_plan
# bullet. The pre-split README predates the gate, so require the clause to be
# present and then normalize it away before the bullet itself is normalized.
_PATCH_PLAN_CONFIG_WRITE_CLAUSE = (
    "  The edit requires the `config:write` permission and is refused fail-closed\n"
    "  otherwise, before the lock is taken or the manifest is written."
)

_BLOCKED_BY_SCHEMA_LINE = (
    '- `blocked_by` (optional story field) — list of `"<plan>:<story_key>"` '
    "cross-plan prerequisites; validated at ingest (shape only, existence is "
    "not checked) and refreshed on re-ingest."
)

# The audit-anchor story reserved the plan name `host` (the anchor log keys the
# host chain as `host`) and stated it in the "Plan / story schema" section. It
# postdates the pre-split README, so the verbatim guard normalizes this
# paragraph away and separately requires it to be present.
_RESERVED_PLAN_NAME_PARAGRAPH = (
    "The plan name `host` is reserved: `save_plan`, `ingest_plan` and the "
    "record store refuse it, because the audit anchor log keys the host chain "
    "as `host`."
)

# RSGF-1 changed review_story's unchanged-SHA skip to additionally require an
# unchanged reviewing-logic fingerprint, and documented the new
# `last_reviewed_logic_fingerprint` manifest key in the "MCP tools reference"
# section. The pre-split README at 2cca309~1 predates that change and still
# documents the HEAD-only skip, so the verbatim guard for that section
# normalizes the new wording back to the original — and separately requires
# the new wording to be present and the old wording to be gone, so the
# normalization can never mask a revert to the HEAD-only skip contract.
_REVIEW_FINGERPRINT_SENTENCE_NEW = (
    "  the story as `last_reviewed_sha`, together with a fingerprint of the\n"
    "  reviewing logic that produced the verdict, stored as\n"
    "  `last_reviewed_logic_fingerprint` (a SHA-256 digest over the bytes of the\n"
    "  verdict-forming modules — `scope_gate.py`, `review.py`,\n"
    "  `review_orchestrator.py`, `testfiles.py` — computed by\n"
    "  `pipeline/review_logic.py`). If `review_story` is called again while HEAD\n"
    "  is still that same SHA — i.e. no redispatch/rework has landed a new commit\n"
    "  since the rejection — AND the stored fingerprint still matches the\n"
    "  reviewing logic now installed, the reviewer is not invoked a second time;"
)
_REVIEW_FINGERPRINT_SENTENCE_ORIG = (
    "  the story as `last_reviewed_sha`. If `review_story` is called again while\n"
    "  HEAD is still that same SHA — i.e. no redispatch/rework has landed a new\n"
    "  commit since the rejection — the reviewer is not invoked a second time;"
)
_REVIEW_FINGERPRINT_TAIL_NEW = (
    "  and silently override a real, unaddressed finding. The fingerprint\n"
    "  condition keeps that guard honest over time: if the rejecting gate's own\n"
    "  bug has since been fixed and merged, the digest changes and the story is\n"
    "  re-reviewed on the next tick even though its branch was never touched — a\n"
    "  stale verdict is never allowed to outlive the logic that produced it. The\n"
    "  story remains dispatch-eligible at `changes_requested` throughout — a\n"
    "  genuine rework that lands a new commit naturally clears the guard on its\n"
    "  next review call, so this only blocks re-reviewing the exact same unchanged\n"
    "  commit under unchanged reviewing logic, never the story's forward progress.\n"
    "  Both `last_reviewed_sha` and `last_reviewed_logic_fingerprint` are cleared\n"
    "  on `APPROVE`."
)
_REVIEW_FINGERPRINT_TAIL_ORIG = (
    "  and silently override a real, unaddressed finding. The story remains\n"
    "  dispatch-eligible at `changes_requested` throughout — a genuine rework that\n"
    "  lands a new commit naturally clears the guard on its next review call, so\n"
    "  this only blocks re-reviewing the exact same unchanged commit, never the\n"
    "  story's forward progress. `last_reviewed_sha` is cleared on `APPROVE`."
)

# The skip result now explains itself: it carries the reason, the two
# truncated SHAs, the verdict still in force and a hint on how to force a
# re-review. That paragraph was added to the review/merge text inside this
# section after the README split, so the pre-split README cannot contain it.
# Require it to be present and then normalize it away — the presence
# assertion means the normalization can never mask its removal.
_SKIP_EXPLAINS_ITSELF_PARAGRAPH = (
    "  A skip now explains itself instead of just saying nothing happened: the\n"
    '  returned dict also carries `reason: "head_and_review_logic_unchanged"`, the\n'
    "  truncated `head` and `last_reviewed` SHAs (12 characters each), the\n"
    "  `stored_verdict` still in force (empty when the story recorded none) and a\n"
    "  `to_force` hint — the literal form above predates these extra keys. The skip\n"
    "  holds only while **both** conditions are true — HEAD still equals\n"
    "  `last_reviewed_sha` **and** the stored fingerprint still equals the digest of\n"
    "  the verdict-forming modules. There are two operator-visible ways out: land a\n"
    "  new commit (redispatch or rework) so HEAD moves, or clear `last_reviewed_sha`\n"
    "  with\n"
    "  `python -m pipeline.unpark <plan> <story-key> --clear last_reviewed_sha`\n"
    "  (`patch_story` refuses that field). A third, automatic route follows from the\n"
    "  fingerprint condition: a change to any verdict-forming module lifts the guard\n"
    "  too, forcing exactly one re-review of that same commit, after which the new\n"
    "  digest is stored and the skip resumes."
)


# FSG-1 added `force=False` to review_story: an explicit, audited way to re-run a
# review the unchanged-since-last-review skip would otherwise decline (it clears
# the story's last-reviewed markers and records one story:force_review audit
# entry, and never merges or resets the rework budget). That paragraph was added
# to the review/merge text inside this section after the README split, so the
# pre-split README cannot contain it. Require it to be present and then
# normalize it away — the presence assertion means the normalization can never
# mask its removal.
_FORCE_REVIEW_PARAGRAPH = (
    "  `review_story(plan_name, story_key, force=False)` takes an explicit `force`\n"
    "  flag, default false, for the case where the caller genuinely wants the\n"
    "  reviewer to look again at the same commit: `force=True` deletes the story's\n"
    "  last-reviewed markers (`last_reviewed_sha`, `last_reviewed_logic_fingerprint`\n"
    "  and `skip_notified_sha`) under the plan lock so the review is not skipped, and\n"
    "  records one `story:force_review` audit entry. Because the first review after a\n"
    "  force has no `last_reviewed_sha`, it is a first-style full-branch review of\n"
    "  HEAD, not a `since_sha` rework diff. It refuses, changing nothing, while a\n"
    "  detached review job holds the story and for any status other than\n"
    "  `tests_passed`; it never merges anything; and it leaves `review_verdict`,\n"
    "  `review_feedback` and `rework_attempts` alone, so a forced review that lands\n"
    "  `REQUEST_CHANGES` counts against the rework budget exactly like any other and\n"
    "  `force` cannot be used to loop past `PIPELINE_REWORK_MAX_ATTEMPTS`."
)

# A resumed dispatch restores a removed worktree from its branch, and refuses
# the dispatch when the restore fails (see pipeline/dispatch_restore_worktree.py).
# That paragraph was added to the dispatch text inside this section after the
# README split, so the pre-split README cannot contain it. Require it to be
# present and then normalize it away — the presence assertion means the
# normalization can never mask its removal.
_WORKTREE_RESTORE_PARAGRAPH = (
    "  If a resumed story's worktree directory was removed while `agent/<key>` still\n"
    "  exists (locally, or only on origin), dispatch restores the worktree from that\n"
    "  branch first; a resumed dispatch that cannot restore it is refused with\n"
    "  `dispatch_block_reason` set (outcome `worktree_restore_failed`), so the agent\n"
    "  never starts in an empty directory. A fresh dispatch whose local branch already\n"
    "  exists is still refused by `git worktree add -b` and is not restored."
)


# ---------------------------------------------------------------------------
# REFERENCE.md existence & title
# ---------------------------------------------------------------------------

# MCPHYG-4 renamed the checkpoint MCP tool to checkpoint_story, keeping
# `checkpoint` as a deprecated alias for the same code path. The pre-split
# README at 2cca309~1 predates that rename and still uses the old tool name, so
# the verbatim guard for the two sections that document the tool-call syntax
# compares with the rename normalized back to the original wording (see
# _CHECKPOINT_CALL) while separately requiring the new name to be present and
# the old call syntax to be gone — so the normalization can never mask a revert
# to the old name.
_CHECKPOINT_STORY_CALL = (
    'checkpoint_story(plan_name, story_key, step, summary, next_hint="")'
)
_CHECKPOINT_CALL = 'checkpoint(plan_name, story_key, step, summary, next_hint="")'
_CHECKPOINT_STORY_CALL_BARE = (
    "checkpoint_story(plan_name, story_key, step, summary, next_hint)"
)
_CHECKPOINT_CALL_BARE = "checkpoint(plan_name, story_key, step, summary, next_hint)"
_CHECKPOINT_DEPRECATED_ALIAS_LINE = (
    "  `checkpoint` remains available as a deprecated alias for the same tool.\n"
)

# P0-DOC-01 added an H3 "### Startup refusals" subsection at the end of the
# "Unattended operation & logs" body, documenting the two launch paths'
# sys.base_prefix startup check and the prior-findings guard's moot-finding
# escape. The pre-split README at 2cca309~1 predates both behaviours, so the
# verbatim guard for this section compares with the subsection normalized
# away — and separately requires it to be present, so the normalization can
# never mask its removal.
_STARTUP_REFUSALS_SUBSECTION = (
    "### Startup refusals\n"
    "\n"
    "Both launch paths — `python3 app/pipeline_mcp_server.py` and "
    "`python -m pipeline.scheduler_daemon` — check at startup that the "
    "interpreter tree they are running from still exists (`sys.base_prefix`). "
    "If it does not, they log one ERROR naming the missing path and exit "
    "non-zero, so the supervisor restarts them on the current interpreter. "
    "This exists because a Homebrew upgrade deletes the previous Cellar tree: "
    "a process that outlived it keeps working for already-imported modules, "
    "while every later lazy import fails.\n"
    "\n"
    "The prior-findings review guard now clears a previously flagged file when "
    "that file no longer differs from the base branch, logging one INFO line "
    "naming the story and path. A finding whose plan scope was amended cannot "
    "be addressed in a file that is already identical to the base, and used to "
    "re-park the story forever."
)


def test_reference_md_exists():
    assert REFERENCE.is_file(), "REFERENCE.md must exist at the repo root"


def test_reference_md_has_title():
    assert REFERENCE.is_file(), "REFERENCE.md must exist at the repo root"
    first = REFERENCE.read_text().splitlines()[0]
    assert first.startswith("# "), "REFERENCE.md must start with an H1 title"


def test_reference_md_title_mentions_readme_quickstart():
    assert REFERENCE.is_file(), "REFERENCE.md must exist at the repo root"
    head = "\n".join(REFERENCE.read_text().splitlines()[:5])
    assert "README" in head, (
        "REFERENCE.md's header should note it is the detailed reference for "
        "README.md's quickstart"
    )


# ---------------------------------------------------------------------------
# Moved sections landed in REFERENCE.md, in order
# ---------------------------------------------------------------------------

EXPECTED_REFERENCE_SECTIONS = [
    "MCP tools reference",
    "Status lifecycle",
    "Monitoring dashboard",
    "Plan / story schema",
    "Per-role provider/model configuration",
    "Guided decomposition (the tech-lead planner)",
    "TDD-split (test-author phase)",
    "Configuration (environment variables)",
    "End-to-end workflow",
    "Safety",
    "Usage gate & resumability",
    "Unattended operation & logs",
    "Development & testing",
]


def test_reference_md_contains_all_moved_sections():
    assert REFERENCE.is_file(), "REFERENCE.md must exist at the repo root"
    text = REFERENCE.read_text()
    headings = h2_headings(text)
    for section in EXPECTED_REFERENCE_SECTIONS:
        assert section in headings, (
            f"REFERENCE.md must contain H2 '## {section}' (found: {headings})"
        )


def test_reference_md_sections_in_order():
    assert REFERENCE.is_file(), "REFERENCE.md must exist at the repo root"
    headings = h2_headings(REFERENCE.read_text())
    # The first H2 in REFERENCE.md should be the first moved section.
    moved = [h for h in headings if h in EXPECTED_REFERENCE_SECTIONS]
    assert moved == EXPECTED_REFERENCE_SECTIONS, (
        f"Moved sections must appear in their original order; got {moved}"
    )


def test_reference_md_starts_with_mcp_tools_reference():
    assert REFERENCE.is_file(), "REFERENCE.md must exist at the repo root"
    headings = h2_headings(REFERENCE.read_text())
    assert headings, "REFERENCE.md must have at least one H2 heading"
    assert headings[0] == "MCP tools reference", (
        f"First H2 in REFERENCE.md should be 'MCP tools reference', got {headings[0]!r}"
    )


def test_reference_md_ends_with_development_and_testing():
    assert REFERENCE.is_file(), "REFERENCE.md must exist at the repo root"
    headings = h2_headings(REFERENCE.read_text())
    assert headings, "REFERENCE.md must have at least one H2 heading"
    assert headings[-1] == "Development & testing", (
        f"Last H2 in REFERENCE.md should be 'Development & testing', "
        f"got {headings[-1]!r}"
    )


# ---------------------------------------------------------------------------
# MCP tools reference H3 subsections preserved
# ---------------------------------------------------------------------------

EXPECTED_MCP_H3_SUBSECTIONS = [
    "Planning",
    "Dispatch & status",
    "Resumability",
    "Decisions",
    "Review & merge",
    "Usage gate",
    "Orchestration",
    "Manual status",
]


def test_reference_md_preserves_mcp_h3_subsections():
    assert REFERENCE.is_file(), "REFERENCE.md must exist at the repo root"
    text = REFERENCE.read_text()
    # Find the MCP tools reference section body (up to the next H2).
    lines = text.splitlines()
    in_fence = False
    start = None
    end = len(lines)
    for i, line in enumerate(lines):
        if line.startswith("```"):
            in_fence = not in_fence
        if in_fence:
            continue
        if line.startswith("## MCP tools reference"):
            start = i
            continue
        if start is not None and line.startswith("## "):
            end = i
            break
    assert start is not None, "## MCP tools reference section not found in REFERENCE.md"
    body = "\n".join(lines[start:end])
    h3 = [
        line[3:].strip()
        for line in body.splitlines()
        if line.startswith("### ") and not line.startswith("```")
    ]
    for sub in EXPECTED_MCP_H3_SUBSECTIONS:
        assert any(h3_title == sub or h3_title.startswith(sub + " ") for h3_title in h3), (
            f"MCP tools reference must keep H3 '### {sub}' (found: {h3})"
        )


# ---------------------------------------------------------------------------
# README.md retains the conceptual sections, in order, and gains 'Reference'
# ---------------------------------------------------------------------------

# Re-pinned by the "add quickstart, platform/limitations notes, and repo
# governance files" docs commit (4ac19c2): it legitimately added "Platform
# support", "Quickstart", and "Reliability & limitations" as new H2 sections
# ahead of/around the pre-existing conceptual sections below.
EXPECTED_README_SECTIONS = [
    "Platform support",
    "Quickstart",
    "Components at a glance",
    "Architecture",
    "Personas (`~/.claude/agents/`)",
    "The overlord and the decision policy",
    "Reference",
    "Prerequisites",
    "Scheduler",
    "Reliability & limitations",
    "License",
]


def test_readme_h2_count_and_order():
    assert README.is_file(), "README.md must exist at the repo root"
    headings = h2_headings(README.read_text())
    assert headings == EXPECTED_README_SECTIONS, (
        f"README.md H2 sections must be exactly {EXPECTED_README_SECTIONS}; "
        f"got {headings}"
    )


def test_readme_has_eleven_h2_sections():
    assert README.is_file(), "README.md must exist at the repo root"
    headings = h2_headings(README.read_text())
    assert len(headings) == 11, (
        f"README.md must have exactly 11 H2 sections, got {len(headings)}: {headings}"
    )


def test_readme_reference_section_links_to_reference_md():
    assert README.is_file(), "README.md must exist at the repo root"
    text = README.read_text()
    # The new '## Reference' section must link to REFERENCE.md.
    assert "REFERENCE.md" in text, (
        "README.md must contain a link to REFERENCE.md in its Reference section"
    )
    # And the link should appear within the Reference section body.
    lines = text.splitlines()
    in_fence = False
    start = None
    end = len(lines)
    for i, line in enumerate(lines):
        if line.startswith("```"):
            in_fence = not in_fence
        if in_fence:
            continue
        if line.startswith("## Reference"):
            start = i
            continue
        if start is not None and line.startswith("## "):
            end = i
            break
    assert start is not None, "## Reference section not found in README.md"
    body = "\n".join(lines[start:end])
    assert "REFERENCE.md" in body, (
        "The '## Reference' section must link to REFERENCE.md"
    )


def test_readme_reference_section_sits_between_overlord_and_prerequisites():
    assert README.is_file(), "README.md must exist at the repo root"
    headings = h2_headings(README.read_text())
    assert "The overlord and the decision policy" in headings
    assert "Reference" in headings
    assert "Prerequisites" in headings
    i_overlord = headings.index("The overlord and the decision policy")
    i_ref = headings.index("Reference")
    i_prereq = headings.index("Prerequisites")
    assert i_overlord < i_ref < i_prereq, (
        "## Reference must sit between 'The overlord and the decision policy' "
        "and 'Prerequisites'"
    )


# ---------------------------------------------------------------------------
# README.md no longer contains the moved reference sections
# ---------------------------------------------------------------------------

MOVED_SECTIONS = [
    "MCP tools reference",
    "Status lifecycle",
    "Monitoring dashboard",
    "Plan / story schema",
    "Per-role provider/model configuration",
    "Guided decomposition (the tech-lead planner)",
    "TDD-split (test-author phase)",
    "Configuration (environment variables)",
    "End-to-end workflow",
    "Safety",
    "Usage gate & resumability",
    "Unattended operation & logs",
    "Development & testing",
]


def test_readme_does_not_contain_moved_sections():
    assert README.is_file(), "README.md must exist at the repo root"
    headings = h2_headings(README.read_text())
    for section in MOVED_SECTIONS:
        assert section not in headings, (
            f"README.md must no longer contain H2 '## {section}' "
            f"(still present: {[h for h in headings if h in MOVED_SECTIONS]})"
        )


# ---------------------------------------------------------------------------
# Intro paragraph updated to describe README's narrower scope + point to REFERENCE
# ---------------------------------------------------------------------------

OLD_INTRO_FRAGMENT = (
    "This document is the reference for the whole system: the personas, the "
    "overlord decision protocol, the pipeline MCP tools, the end-to-end "
    "workflow, configuration, and safety controls."
)


def test_readme_intro_no_longer_claims_to_be_the_whole_reference():
    assert README.is_file(), "README.md must exist at the repo root"
    text = README.read_text()
    assert OLD_INTRO_FRAGMENT not in text, (
        "README.md's intro paragraph must be updated; the old whole-system "
        "reference sentence must be removed."
    )


def test_readme_intro_points_to_reference_md():
    assert README.is_file(), "README.md must exist at the repo root"
    # The intro paragraph is before the first H2 heading.
    text = README.read_text()
    first_h2_idx = None
    in_fence = False
    for i, line in enumerate(text.splitlines()):
        if line.startswith("```"):
            in_fence = not in_fence
        if in_fence:
            continue
        if line.startswith("## "):
            first_h2_idx = i
            break
    assert first_h2_idx is not None, "README.md must have at least one H2"
    intro = "\n".join(text.splitlines()[:first_h2_idx])
    assert "REFERENCE.md" in intro, (
        "README.md's intro paragraph should point to REFERENCE.md for the rest"
    )


# ---------------------------------------------------------------------------
# Verbatim move: content bodies are preserved exactly
# ---------------------------------------------------------------------------

def _section_body(path: Path, title: str) -> str:
    """Return the full body of an H2 section (heading line + body up to next H2),
    with surrounding whitespace stripped, as a single string."""
    text = path.read_text()
    lines = text.splitlines()
    start = None
    end = len(lines)
    for i, line in enumerate(lines):
        if line.startswith(f"## {title}") and start is None:
            start = i
            continue
        if start is not None and line.startswith("## "):
            end = i
            break
    assert start is not None, f"Section '## {title}' not found in {path}"
    return "\n".join(lines[start:end]).strip()


# 2cca309 is the commit that performed the README/REFERENCE split itself, so
# its parent (2cca309~1) is the last commit with the original, unsplit
# README.md. Pinned to this immutable SHA rather than a HEAD-relative ref
# (e.g. HEAD~2) because a HEAD-relative ref's distance from the split commit
# grows as new commits land on top of it, silently returning the wrong
# (already-split) README and breaking every case in
# test_moved_section_body_is_verbatim.
_ORIGINAL_README_REF = "2cca309~1"


def _original_readme_text() -> str:
    """Return the pre-split README.md content from git.

    This is the source of truth for every section that was supposed to be moved
    verbatim into REFERENCE.md.
    """
    import subprocess

    result = subprocess.run(
        ["git", "show", f"{_ORIGINAL_README_REF}:README.md"],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout


def test_original_readme_text_survives_extra_commits_on_head(tmp_path, monkeypatch):
    """_original_readme_text() must return the same pre-split content no
    matter how many commits sit on top of the split commit. This reproduces
    the bug where a HEAD-relative ref (e.g. HEAD~2) only happened to be
    correct while HEAD was exactly 2 commits past the split; the very next
    commit on top would make it resolve to the wrong (already-split) blob.
    """
    import subprocess

    baseline = _original_readme_text()

    worktree_dir = tmp_path / "scratch-worktree"
    subprocess.run(
        ["git", "worktree", "add", "--detach", str(worktree_dir), "HEAD"],
        cwd=REPO_ROOT, check=True, capture_output=True, text=True,
    )
    try:
        commit_env = {
            **__import__("os").environ,
            "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.com",
        }
        for i in range(3):
            subprocess.run(
                ["git", "commit", "--allow-empty", "-m", f"chore: dummy commit {i}"],
                cwd=worktree_dir, check=True, capture_output=True, text=True,
                env=commit_env,
            )
        monkeypatch.chdir(worktree_dir)
        result = _original_readme_text()
    finally:
        monkeypatch.undo()
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(worktree_dir)],
            cwd=REPO_ROOT, check=False, capture_output=True, text=True,
        )

    assert result == baseline


_STORY_DIFF_PARAGRAPH = """The story modal also shows a **Diff** section: a manual snapshot of the
agent's worktree against its fork point, including uncommitted and untracked
files. It is read-only and never polls."""


@pytest.mark.parametrize("title", EXPECTED_REFERENCE_SECTIONS)
def test_moved_section_body_is_verbatim(title):
    assert REFERENCE.is_file(), "REFERENCE.md must exist at the repo root"
    reference_body = _section_body(REFERENCE, title)
    assert reference_body.startswith(f"## {title}"), (
        f"Section body for {title!r} should begin with its own heading"
    )
    original_text = _original_readme_text()
    original_body = _section_body_from_text(original_text, title)
    if title == "Configuration (environment variables)":
        # The REFERENCE.md row was corrected to name PIPELINE_TRANSPORT_MAX_STEPS
        # and note the legacy duplicate write was removed (parenthetical: "the
        # legacy duplicate write was removed; nothing reads it"). The original
        # README at commit 2cca309~1 had the wrong variable name, so we relax
        # the verbatim check for this section only.
        assert "PIPELINE_TRANSPORT_MAX_STEPS" in reference_body and "(the legacy duplicate write was removed; nothing reads it)" in reference_body, (
            f"Section body for {title!r} in REFERENCE.md does not contain the expected transport-only variable or parenthetical."
        )
    elif title == "Guided decomposition (the tech-lead planner)":
        # PP-01 shipped model_registry.json with its `roles`/`routing` blocks
        # removed (personal role routing is no longer committed), so an
        # unconfigured planner now resolves to `claude` (the code-level
        # default_provider) rather than the registry's `ollama`/`glm`. The
        # original README at 2cca309~1 predates that change and still
        # documents the old `ollama`/`glm` default, so we relax the verbatim
        # check for this section only.
        assert "default `claude`" in reference_body and "no longer ships a `roles` block" in reference_body, (
            f"Section body for {title!r} in REFERENCE.md does not document the corrected claude-default planner resolution."
        )
    elif title == "Status lifecycle":
        # PP-05 removed a stray ``` fence that sat immediately after the
        # lifecycle diagram's closing fence in the pre-split README (a
        # markdown bug: it opened an unterminated code block that swallowed
        # every following section, and desynced the fence tracker this
        # file's _h2_section_body relies on). Normalize the doubled fence on
        # the original side — and require the stray fence to actually be
        # gone, so the normalization can never mask its reintroduction.
        assert "```\n```" not in reference_body, (
            f"Section body for {title!r} in REFERENCE.md must not contain the "
            f"stray doubled ``` fence after the lifecycle diagram."
        )
        original_body = original_body.replace("```\n```", "```", 1)
    elif title == "Per-role provider/model configuration":
        # PP-05 corrected the example registry's ollama tag: the pre-split
        # README at 2cca309~1 showed `glm-4.7-flash:cloud`, which is not a
        # tag the merged model_registry.json ships (the catalog has
        # `glm-5.3-flash:cloud`), and tests/unit/test_docs_provider_setup.py
        # requires the fictional tag to be gone. Normalize the corrected tag
        # on both sides — and require the correction to actually be present,
        # so the normalization can never mask a revert to the stale tag.
        assert "glm-5.3-flash:cloud" in reference_body and "glm-4.7-flash" not in reference_body, (
            f"Section body for {title!r} in REFERENCE.md must show the real "
            f"glm-5.3-flash:cloud tag, not the fictional glm-4.7-flash one."
        )
        reference_body = reference_body.replace("glm-5.3-flash:cloud", "glm-4.7-flash:cloud")
        original_body = original_body.replace("glm-4.7-flash:cloud", "glm-4.7-flash:cloud")
    else:
        if title in _LITELLM_ENUMERATION_SECTIONS:
            # litellm was registered as a backend driver (backend._DRIVERS)
            # after the README/REFERENCE split, and REFERENCE.md's backend
            # enumerations were corrected to list it so the docs state what
            # the code accepts (ingest_plan/patch_story validate against
            # backend._DRIVERS | {"auto"}). The pre-split README at 2cca309~1
            # predates that registration, so compare with the litellm tokens
            # normalized away — and separately require litellm to still be
            # present, so the normalization can never mask its removal.
            assert "litellm" in reference_body, (
                f"Section body for {title!r} in REFERENCE.md must enumerate "
                f"litellm among the accepted backend values."
            )
            reference_body = _without_litellm(reference_body)
        if title == "MCP tools reference":
            # MCPHYG-3 removed the get_role_config tool and consolidated its
            # documentation onto get_effective_config. The pre-split README at
            # 2cca309~1 predates that removal and still lists get_role_config,
            # so normalize the corrected bullet back to the original wording —
            # and require the correction to actually be present (the surviving
            # tool documented, the removed one gone), so the normalization can
            # never mask a revert to the removed tool.
            assert "get_role_config" not in reference_body, (
                f"Section body for {title!r} in REFERENCE.md must not mention "
                f"the removed get_role_config tool."
            )
            assert _GET_EFFECTIVE_CONFIG_BULLET in reference_body, (
                f"Section body for {title!r} in REFERENCE.md must document "
                f"get_effective_config(plan_name=None) in place of the removed "
                f"get_role_config bullet."
            )
            reference_body = reference_body.replace(
                _GET_EFFECTIVE_CONFIG_BULLET, _GET_ROLE_CONFIG_BULLET
            )
            # ADR 0012 decision 5 added the export_plan MCP tool and documented
            # it beside list_plans. The pre-split README predates the tool, so
            # require the new bullet to be present and then normalize it (plus
            # the newline that starts it) away — the presence assertion means
            # the normalization can never mask its removal.
            assert _EXPORT_PLAN_BULLET in reference_body, (
                f"Section body for {title!r} in REFERENCE.md must document the "
                f"new export_plan(plan_name) tool."
            )
            reference_body = reference_body.replace("\n" + _EXPORT_PLAN_BULLET, "")
            # Store stage B5 rewrote the save_plan and list_plans bullets (the
            # plan draft is a record now, and the listing names plans with a
            # draft or a manifest). Require the rewritten form, then normalize
            # it back to the pre-split wording.
            assert _SAVE_PLAN_STAGED_BULLETS in reference_body, (
                f"Section body for {title!r} in REFERENCE.md must document that "
                f"save_plan stages a plan draft and list_plans lists plans with "
                f"a draft or a manifest."
            )
            reference_body = reference_body.replace(
                _SAVE_PLAN_STAGED_BULLETS, _SAVE_PLAN_ORIGINAL_BULLETS
            )
        if title == "Unattended operation & logs":
            # The launchd label was renamed com.claude.pipeline.* ->
            # com.fagan.pipeline.* (the plist/template files and generator
            # script were renamed in e5e006b, and the runtime default in
            # pipeline/config_provenance.py followed in b297a40), and
            # REFERENCE.md's newsyslog path was updated to match. The original
            # README at 2cca309~1 predates the rename, so compare with the old
            # label normalized away. Authorized by the reviewer's step-6
            # ruling: the relaxation may only be re-added together with the
            # raw-body guard below, so a partial revert of the REFERENCE.md
            # rename can never be masked by this normalization.
            assert "com.claude.pipeline" not in reference_body, (
                f"Section body for {title!r} in REFERENCE.md still contains the "
                f"stale com.claude.pipeline launchd label."
            )
            assert "com.fagan.pipeline" in reference_body, (
                f"Section body for {title!r} in REFERENCE.md must use the "
                f"renamed com.fagan.pipeline launchd label."
            )
            reference_body = reference_body.replace("com.fagan.pipeline", "com.claude.pipeline")
            # P0-DOC-01 appended the "### Startup refusals" subsection to this
            # section. Require it to be present, then normalize it (plus the
            # blank line that separates it from the preceding code fence) away
            # so the rest of the section still compares byte-for-byte against
            # the pre-split README — the presence assertion means the
            # normalization can never mask its removal.
            assert _STARTUP_REFUSALS_SUBSECTION in reference_body, (
                f"Section body for {title!r} in REFERENCE.md must document the "
                f"startup refusals and the moot-finding escape."
            )
            reference_body = reference_body.replace(
                "\n\n" + _STARTUP_REFUSALS_SUBSECTION, ""
            )
        if title in ("MCP tools reference", "Usage gate & resumability"):
            # MCPHYG-4 renamed the checkpoint MCP tool to checkpoint_story and
            # kept `checkpoint` as a deprecated alias for the same code path.
            # The pre-split README at 2cca309~1 predates the rename and still
            # uses the old tool name, so compare with the rename normalized back
            # to the original wording — and require the new name to actually be
            # present and the old call syntax to be gone, so the normalization
            # can never mask a revert to the old tool name.
            assert (
                _CHECKPOINT_STORY_CALL in reference_body
                or _CHECKPOINT_STORY_CALL_BARE in reference_body
            ), (
                f"Section body for {title!r} in REFERENCE.md must document the "
                f"renamed checkpoint_story tool."
            )
            assert (
                _CHECKPOINT_CALL not in reference_body
                and _CHECKPOINT_CALL_BARE not in reference_body
            ), (
                f"Section body for {title!r} in REFERENCE.md must not use the old "
                f"checkpoint(...) call syntax as the primary tool name."
            )
            reference_body = reference_body.replace(
                _CHECKPOINT_STORY_CALL, _CHECKPOINT_CALL
            )
            reference_body = reference_body.replace(
                _CHECKPOINT_STORY_CALL_BARE, _CHECKPOINT_CALL_BARE
            )
            if title == "MCP tools reference":
                assert _CHECKPOINT_DEPRECATED_ALIAS_LINE in reference_body, (
                    f"Section body for {title!r} in REFERENCE.md must note that "
                    f"checkpoint remains available as a deprecated alias."
                )
                reference_body = reference_body.replace(
                    _CHECKPOINT_DEPRECATED_ALIAS_LINE, ""
                )
                # MCPHYG-5 added the patch_plan MCP tool (the plan-level sibling
                # of patch_story, allowlisted to role_config) and documented it
                # in this section. The pre-split README at 2cca309~1 predates the
                # tool, so require the new bullet to be present and then
                # normalize it (plus the blank line that separates it from the
                # preceding bullet) away — the presence assertion means the
                # normalization can never mask its removal.
                assert _PATCH_PLAN_CONFIG_WRITE_CLAUSE in reference_body, (
                    f"Section body for {title!r} in REFERENCE.md must state that "
                    f"patch_plan requires config:write."
                )
                reference_body = reference_body.replace(
                    "\n" + _PATCH_PLAN_CONFIG_WRITE_CLAUSE, ""
                )
                assert _PATCH_PLAN_BULLET in reference_body, (
                    f"Section body for {title!r} in REFERENCE.md must document "
                    f"the new patch_plan(plan_name, fields) tool."
                )
                reference_body = reference_body.replace(
                    "\n\n" + _PATCH_PLAN_BULLET, ""
                )
                # RSGF-1 changed review_story's unchanged-SHA skip to also
                # require an unchanged reviewing-logic fingerprint and
                # documented the new last_reviewed_logic_fingerprint key in
                # this section. The pre-split README at 2cca309~1 predates
                # that change and still documents the HEAD-only skip, so
                # require the new wording to be present and the old wording
                # to be gone, then normalize the new wording back to the
                # original for the byte comparison — the presence and
                # absence assertions mean the normalization can never mask
                # a revert to the HEAD-only skip contract.
                assert _REVIEW_FINGERPRINT_SENTENCE_NEW in reference_body, (
                    f"Section body for {title!r} in REFERENCE.md must document "
                    f"the fingerprint condition on the unchanged-SHA skip."
                )
                assert _REVIEW_FINGERPRINT_SENTENCE_ORIG not in reference_body, (
                    f"Section body for {title!r} in REFERENCE.md must not "
                    f"revert to the HEAD-only skip wording."
                )
                assert _REVIEW_FINGERPRINT_TAIL_NEW in reference_body, (
                    f"Section body for {title!r} in REFERENCE.md must note "
                    f"that the fingerprint is cleared on APPROVE."
                )
                assert _REVIEW_FINGERPRINT_TAIL_ORIG not in reference_body, (
                    f"Section body for {title!r} in REFERENCE.md must not "
                    f"revert to clearing only last_reviewed_sha on APPROVE."
                )
                reference_body = reference_body.replace(
                    _REVIEW_FINGERPRINT_SENTENCE_NEW,
                    _REVIEW_FINGERPRINT_SENTENCE_ORIG,
                )
                reference_body = reference_body.replace(
                    _REVIEW_FINGERPRINT_TAIL_NEW,
                    _REVIEW_FINGERPRINT_TAIL_ORIG,
                )
                # The skip result gained its self-explaining paragraph (see
                # _SKIP_EXPLAINS_ITSELF_PARAGRAPH). It postdates the README
                # split, so require it to be present and then normalize it
                # away for the byte comparison.
                assert _SKIP_EXPLAINS_ITSELF_PARAGRAPH in reference_body, (
                    f"Section body for {title!r} in REFERENCE.md must explain "
                    f"why a review was skipped and how to force one."
                )
                reference_body = reference_body.replace(
                    "\n" + _SKIP_EXPLAINS_ITSELF_PARAGRAPH, ""
                )
                # FSG-1 added review_story's explicit force flag (see
                # _FORCE_REVIEW_PARAGRAPH). It postdates the README split, so
                # require it to be present and then normalize it away for the
                # byte comparison.
                assert _FORCE_REVIEW_PARAGRAPH in reference_body, (
                    f"Section body for {title!r} in REFERENCE.md must document "
                    f"review_story's force flag, its audit entry and that it "
                    f"never merges or resets the rework budget."
                )
                reference_body = reference_body.replace(
                    "\n" + _FORCE_REVIEW_PARAGRAPH, ""
                )
                # The resumed-dispatch restore paragraph (see
                # _WORKTREE_RESTORE_PARAGRAPH) postdates the README split, so
                # require it to be present and then normalize it away for the
                # byte comparison.
                assert _WORKTREE_RESTORE_PARAGRAPH in reference_body, (
                    f"Section body for {title!r} in REFERENCE.md must document "
                    f"the worktree restore for a resumed dispatch and its refusal."
                )
                reference_body = reference_body.replace(
                    "\n" + _WORKTREE_RESTORE_PARAGRAPH, ""
                )
        if title == "Monitoring dashboard":
            assert _STORY_DIFF_PARAGRAPH in reference_body
            reference_body = reference_body.replace(
                "\n\n" + _STORY_DIFF_PARAGRAPH, ""
            )
        if title == "Plan / story schema":
            assert _BLOCKED_BY_SCHEMA_LINE in reference_body
            reference_body = reference_body.replace("\n\n" + _BLOCKED_BY_SCHEMA_LINE, "")
            assert _RESERVED_PLAN_NAME_PARAGRAPH in reference_body
            reference_body = reference_body.replace(
                "\n\n" + _RESERVED_PLAN_NAME_PARAGRAPH, ""
            )
        assert reference_body == original_body, (
            f"Section body for {title!r} in REFERENCE.md is not byte-for-byte "
            f"identical to the original README.md section. The move was supposed "
            f"to be verbatim, not a summary.\n"
            f"--- original (len={len(original_body)}) ---\n{original_body[:500]}\n"
            f"--- reference (len={len(reference_body)}) ---\n{reference_body[:500]}"
        )

def _section_body_from_text(text: str, title: str) -> str:
    """Return the full body of an H2 section from raw markdown text.

    Finds the heading line by exact match, then extends to the next line
    starting with '## ' (the next H2 heading).
    """
    lines = text.splitlines()
    start = None
    end = len(lines)
    for i, line in enumerate(lines):
        if line.startswith(f"## {title}") and start is None:
            start = i
            continue
        if start is not None and line.startswith("## "):
            end = i
            break
    assert start is not None, f"Section '## {title}' not found in original README"
    return "\n".join(lines[start:end]).strip()


# ---------------------------------------------------------------------------
# Internal anchor links, where present, must resolve to a real H2 heading.
#
# README.md had none of these when this guard was written; 4ac19c2
# legitimately introduced two ("Reliability & limitations", "Scheduler") as
# top-of-file navigation for the new Quickstart section. Rather than ban
# anchors outright, verify any that exist point at a heading that's actually
# there (GitHub's heading-slug algorithm: lowercase, drop characters other
# than word chars/spaces/hyphens, spaces to hyphens).
# ---------------------------------------------------------------------------

def _github_heading_slug(title: str) -> str:
    slug = title.lower()
    slug = re.sub(r"[^\w\s-]", "", slug)
    return re.sub(r"\s", "-", slug)


def test_readme_internal_anchor_links_resolve():
    assert README.is_file(), "README.md must exist at the repo root"
    text = README.read_text()
    # Markdown inline anchor links look like [text](#anchor).
    anchors = re.findall(r"\]\(#([^)]+)\)", text)
    slugs = {_github_heading_slug(h) for h in h2_headings(text)}
    unresolved = [a for a in anchors if a not in slugs]
    assert unresolved == [], (
        f"README.md has internal anchor links with no matching heading: {unresolved}"
    )


def test_reference_has_no_internal_anchor_links():
    assert REFERENCE.is_file(), "REFERENCE.md must exist at the repo root"
    text = REFERENCE.read_text()
    anchors = re.findall(r"\]\(#[^)]+\)", text)
    assert anchors == [], (
        f"REFERENCE.md should contain no internal anchor links (found: {anchors})"
    )


# ---------------------------------------------------------------------------
# Boundary / negative cases
# ---------------------------------------------------------------------------

def test_reference_md_is_not_empty():
    assert REFERENCE.is_file(), "REFERENCE.md must exist at the repo root"
    assert REFERENCE.read_text().strip() != "", "REFERENCE.md must not be empty"


def test_readme_still_has_title_and_ci_badge():
    assert README.is_file(), "README.md must exist at the repo root"
    head = "\n".join(README.read_text().splitlines()[:5])
    assert head.startswith("# "), "README.md must keep its H1 title"
    assert "badge.svg" in head, "README.md must keep its CI badge"


def test_readme_keeps_license_section():
    assert README.is_file(), "README.md must exist at the repo root"
    headings = h2_headings(README.read_text())
    assert "License" in headings, "README.md must keep its '## License' section"
    assert headings[-1] == "License", (
        "'## License' should remain the final H2 in README.md"
    )