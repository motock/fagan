"""Persona helpers for the pipeline MCP server.

Reads persona .md files from AGENTS_DIR (a path constant imported from
pipeline_paths), extracts frontmatter, builds the dispatch prompt/spec for
a story, and decides whether a story's persona forces Claude dispatch
(security-engineer). AGENTS_DIR is patched by tests via the agents_dir
fixture, which now patches both p.AGENTS_DIR and pipeline_persona.AGENTS_DIR
(Option B - see PIPELINE_MCP_DECOMPOSITION_PLAN.md §4).
"""

import re
from pathlib import Path
from typing import Any

from . import checkpoint_drop
from .config import _LOCAL_SKIP_PERSONAS, DEFAULT_MODEL
from .context_sources import render_files_pointer
from .file_size_policy_dispatch import file_size_advisory_note
from .paths import AGENTS_DIR
from .persona_source import provenance_of, resolve_persona
from .rebase_conflict_feedback import conflict_round_is_current

_FRONTMATTER_RE = re.compile(r"^---\s*\n.*?\n---\s*\n", re.DOTALL)


def _persona_path(persona: str) -> Path:
    # Persona files are named lowercase-hyphenated (e.g. "security-engineer.md").
    # Normalize here so every caller matches regardless of the case the persona
    # string arrives in - callers like _persona_requires_claude already lowercase
    # for their own comparison, and this must agree or a mixed-case persona value
    # (e.g. "Security-Engineer") resolves the routing decision correctly but then
    # crashes loading the prompt body (masked on case-insensitive filesystems).
    return AGENTS_DIR / f"{persona.lower()}.md"


def _persona_body(persona: str) -> str:
    """Return a persona's system prompt for the bound namespace.

    The text comes from pipeline.persona_source: the shipped guidance and
    contract unless a provider supplies the guidance for this namespace.
    """
    return resolve_persona(persona)["body"]


_STORY_PERSONA_NAME_RE = re.compile(r"[a-z][a-z0-9-]{0,63}")

# Pipeline roles that are not story personas: code-reviewer is a read-only
# review gate, overlord and product-analyst are roles the pipeline runs itself.
_NON_STORY_PERSONAS = frozenset({"code-reviewer", "overlord", "product-analyst"})


def story_persona_names() -> tuple[str, ...]:
    """Sorted names a story's ``persona`` may take: the installed persona files,
    minus the pipeline roles. Empty when no persona files are installed."""
    if not AGENTS_DIR.is_dir():
        return ()
    names = {
        path.stem
        for path in AGENTS_DIR.glob("*.md")
        if path.is_file() and _STORY_PERSONA_NAME_RE.fullmatch(path.stem)
    }
    return tuple(sorted(names - _NON_STORY_PERSONAS))


def is_story_persona(persona: object) -> bool:
    """Whether a story's ``persona`` value is acceptable at ingest and patch time.

    Absent, None and "" mean a generic agent. Any other value must be a string
    whose lowercase form is a story persona name. With no persona files
    installed the check is skipped.
    """
    allowed = story_persona_names()
    if not allowed or persona is None or persona == "":
        return True
    return isinstance(persona, str) and persona.lower() in allowed


def _persona_default_model(persona: str) -> str | None:
    """Return the model declared in a persona's frontmatter, or None if unknown."""
    path = _persona_path(persona)
    if not path.exists():
        return None
    m = re.search(r'^model:\s*"?([\w.-]+)"?\s*$', path.read_text(), re.MULTILINE)
    return m.group(1) if m else None


# Tool allow-lists per persona; reviewers must not modify the tree.
_PERSONA_TOOLS = {
    "code-reviewer": "Bash,Read",
}


def _allowed_tools_for(persona: str | None) -> str:
    return _PERSONA_TOOLS.get(persona or "", "Bash,Edit,Write,Read")


def _with_files_pointers(context_block: str, pointers: list[dict[str, Any]]) -> str:
    """Append a bounded snapshot pointer per files-mode source to *context_block*.

    The pointer replaces the source's text, which is never rendered inline.
    """
    sections = [
        render_files_pointer(p["name"], p["path"], p["files"]) for p in pointers
    ]
    return "\n".join(part for part in [context_block, *sections] if part)


_REMOTE_STATE_CLOSING = (
    "The pipeline owns this branch's remote state and pushes the branch for "
    "you: never run git push, git pull, git merge, or git rebase against "
    "origin — just commit.\n\n"
    "When finished, commit your work and exit."
)

# A conflict round defers the rebase and the push to the conflict brief above,
# which the agent is told to follow; it never forbids the rebase.
_CONFLICT_ROUND_CLOSING = (
    "The pipeline owns this branch's remote state: never run git pull or "
    "git merge. This run was handed a rebase conflict: rebase onto the origin "
    "default branch exactly as the conflict instructions above say, and let "
    "those instructions decide whether to push. If a push is rejected, stop "
    "and report it rather than merging.\n\n"
    "When finished, commit your work and exit."
)


def _closing_instruction(story: dict[str, Any]) -> str:
    """The closing paragraph of the dispatch prompt, read from the story.

    The story is the source, not the ``review_feedback`` argument: a local
    backend resuming from its transcript passes None, and the handoff flag
    is still set at this point (dispatch_spawn clears it after launch).
    """
    if conflict_round_is_current(story):
        return _CONFLICT_ROUND_CLOSING
    return _REMOTE_STATE_CLOSING


def _test_scope_instruction(story: dict[str, Any]) -> str:
    resolution = story.get("test_scope_resolution")
    if not isinstance(resolution, dict) or resolution.get("test_scope") != "scoped":
        return ""
    from .test_scope_run import ci_failure_targets

    parts = []
    acceptance = [a["path"] for a in story.get("acceptance") or [] if a.get("path")]
    if acceptance:
        parts.append("the acceptance tests " + ", ".join(f"`{path}`" for path in acceptance))
    if story.get("ci_rework"):
        failed = ci_failure_targets(story.get("review_feedback"))
        if failed:
            parts.append("the tests that failed in CI " + ", ".join(f"`{node_id}`" for node_id in failed))
    if parts:
        run_only = f"Run only: {', '.join(parts)}, plus the test files you add or change."
    else:
        run_only = "Run only: the test files you add or change."
    return (
        "Test scope: this story runs with test_scope=scoped. Do NOT run the "
        "repository's full test suite; the full suite runs in remote CI after "
        "the PR opens, and any CI failure comes back to you as rework. This "
        f"overrides any instruction to run the full suite. {run_only} Run lint "
        "before committing.\n\n"
    )


def _verify_commands_instruction(story: dict[str, Any]) -> str:
    commands = story.get("verify_commands")
    if not commands:
        return ""
    listed = "\n".join(f"- `{command}`" for command in commands)
    return (
        "Before you finish, run each of these commands from the repository "
        "root; every one must exit 0. test_scope does not remove them.\n"
        f"{listed}\n\n"
    )


def _build_dispatch_command(
    story: dict[str, Any], story_key: str,
    plan_name: str | None = None,
    resume_journal: list[dict[str, Any]] | None = None,
    review_feedback: str | None = None,
    context_block: str = "",
) -> dict[str, Any]:
    """Build the backend-agnostic dispatch spec for a story: its prompt,
    persona system prompt, model tier, and tool allow-list. The chosen
    Backend (see backend.py) turns this into whatever it needs to actually
    run - a `claude` argv, an OpenHands invocation, etc.

    If resume_journal is given (a non-empty checkpoint journal from an
    interrupted run), the prompt is seeded with the steps already completed
    and committed plus the last checkpoint's next_hint, so the agent
    continues instead of redoing finished work.

    If plan_name is given, the prompt instructs the agent to call the
    checkpoint tool after each idempotent step, so a kill (e.g. the usage
    gate interrupting it) leaves it resumable rather than losing the run.

    persona_provenance records which text the persona ran with (see
    persona_source.provenance_of); it is None when the story names no persona.

    Raises FileNotFoundError if the story names a persona that does not exist.
    """
    persona = story.get("persona")
    checkpoint_instruction = ""
    if plan_name and checkpoint_drop.is_file_mode():
        checkpoint_instruction = (
            "After completing each meaningful, idempotent step, commit your work, "
            "then record a checkpoint: write a JSON object with the keys \"step\" "
            "(short id), \"summary\" (what you did) and \"next_hint\" (what to do "
            "next) to a temporary file named .agent_checkpoint.tmp in the worktree "
            "root and rename it to .agent_checkpoint, replacing any earlier one. "
            "Never add either file, or a .gitignore entry for them, to git.\n\n"
        )
    elif plan_name:
        checkpoint_instruction = (
            f"After completing each meaningful, idempotent step, call the "
            f'checkpoint tool (plan_name="{plan_name}", story_key="{story_key}", '
            f"step=<short id>, summary=<what you did>, next_hint=<what to do "
            f"next>) so your progress is resumable if you are interrupted.\n\n"
        )
    no_wakeup_instruction = (
        "You are running as a one-shot headless session: there is no external "
        "harness that will ever revisit a ScheduleWakeup or resume you after a "
        "background task finishes. Do not call ScheduleWakeup (it is disabled) "
        "and do not launch a long-running command in the background and end "
        "your turn to \"wait for it to notify you\" — that notification will "
        "never arrive, the command gets killed when this process exits, and "
        "your work is lost uncommitted. Run commands synchronously (wait for "
        "them to finish in this same turn) and do not end your turn until your "
        "work is committed.\n\n"
    )
    test_scope_instruction = _test_scope_instruction(story) + _verify_commands_instruction(story)
    file_size_instruction = file_size_advisory_note(story, "implementer")
    rework_instruction = ""
    if review_feedback:
        rework_attempts = story.get("rework_attempts", 0)
        if rework_attempts >= 2:
            rework_instruction = (
                f"This is rework round {rework_attempts}. A previous attempt "
                f"already redispatched on this same feedback and did not fully "
                f"resolve it -- read the feedback below carefully rather than "
                f"repeating the same partial fix. "
            )
        rework_instruction += (
            f"The code reviewer REQUESTED CHANGES on the previous attempt. "
            f"Address this feedback before finishing:\n{review_feedback}\n\n"
        )
    closing_instruction = _closing_instruction(story)
    # Reference data goes after the brief and before the rework instruction.
    context_section = f"{context_block}\n\n" if context_block else ""
    if resume_journal:
        completed = "\n".join(
            f"  - [{e['step']}] {e['summary']}" for e in resume_journal
        )
        next_hint = resume_journal[-1].get("next_hint") or "Your WIP is committed — see the completed steps above and git log/git diff, do not re-read the worktree. Run the test suite to see current state, then continue with the next concrete step toward the story goal."
        prompt = (
            f"You are RESUMING issue {story_key}: {story['summary']}\n\n"
            f"{story.get('agent_instructions', '')}\n\n"
            f"{context_section}"
            f"{test_scope_instruction}"
            f"{file_size_instruction}"
            f"This story was previously interrupted. The following steps are "
            f"already completed and committed — do not redo them:\n{completed}\n\n"
            f"Continue from here: {next_hint}\n\n"
            f"{rework_instruction}"
            f"{checkpoint_instruction}"
            f"{no_wakeup_instruction}"
            f"{closing_instruction}"
        )
    else:
        prompt = (
            f"You are completing issue {story_key}: {story['summary']}\n\n"
            f"{story.get('agent_instructions', '')}\n\n"
            f"{context_section}"
            f"{test_scope_instruction}"
            f"{file_size_instruction}"
            f"{rework_instruction}"
            f"{checkpoint_instruction}"
            f"{no_wakeup_instruction}"
            f"{closing_instruction}"
        )
    model = (
        story.get("model")
        or (_persona_default_model(persona) if persona else None)
        or DEFAULT_MODEL
    )
    resolved = resolve_persona(persona) if persona else None
    return {
        "prompt": prompt,
        "system": resolved["body"] if resolved else None,
        "model": model,
        "allowed_tools": _allowed_tools_for(persona),
        "persona_provenance": provenance_of(persona, resolved) if persona and resolved else None,
    }


def _persona_requires_claude(story: dict[str, Any]) -> bool:
    """Whether story["persona"] (case-insensitive) is in _LOCAL_SKIP_PERSONAS.

    Shared by _route_dispatch_backend (auto-mode a-priori routing) and
    dispatch_story's explicit-mode override, so both apply the identical
    normalization to the same safety boundary instead of drifting apart.
    """
    persona = (story.get("persona") or "").lower()
    return persona in _LOCAL_SKIP_PERSONAS


# A repo-wide, unscoped lint/fix sweep (e.g. RUFF-016-ADOPTION: "run `ruff
# check . --fix` ... fix every remaining finding") is structurally unwinnable
# for local dispatch, independent of executor capability: the done-bar
# demands every finding fixed, but on a real ruff-default-ruleset-adoption
# baseline roughly 40% of the files with findings are test files (35/83,
# confirmed live 2026-07-25) - and _NEVER_TOUCH_TESTS_STEERING forbids the
# local executor from editing them. A story scoped to specific path(s)
# doesn't hit this bind, so only the unscoped ". "/repo-wide phrasing matches.
_UNWINNABLE_SCOPE_PATTERNS = (
    re.compile(r"ruff check \.(?:\s|$)", re.IGNORECASE),
    re.compile(r"eslint \.(?:\s|$)", re.IGNORECASE),
    re.compile(r"\b(?:fix|clean\s*up|resolve|address|sweep|eliminate)\b[^.]*\brepo[- ]wide\b|\brepo[- ]wide\b[^.]*\b(?:fix|clean\s*up|resolve|address|sweep|eliminate)\b", re.IGNORECASE),
    re.compile(r"\bacross the (?:entire |whole )?repo(?:sitory)?\b", re.IGNORECASE),
)

# Unbounded-remediation signals that must accompany the bare repo-root lint
# command (pattern 0) for it to indicate an imperative sweep. A plain mention
# of the repo lint gate ("run ruff check . and it must be green") is bounded
# and must not trip the override; only command + sweep signal in the same
# sentence does (2026-08-31 glm misrouting fix).
_SWEEP_REMEDIATION_PATTERN = re.compile(
    r"--fix|fix every|fix each|every remaining finding|all findings"
    r"|clean\s*up|repo-wide",
    re.IGNORECASE,
)

# Sentence splitter for the pattern-0 co-occurrence check in
# _story_has_unwinnable_local_scope. A dot preceded by whitespace belongs to
# the bare repo-root command itself ("ruff check ."), not to a sentence
# boundary, so the lookbehind keeps the command intact within its sentence.
_SENTENCE_SPLIT_PATTERN = re.compile(r"(?<!\s)[.!?]+\s*")


def _story_has_unwinnable_local_scope(story: dict[str, Any]) -> bool:
    """Whether story["agent_instructions"] describes a repo-wide, unscoped
    lint/fix sweep - a scope local dispatch cannot complete without either
    blowing past reasonable step budgets or violating the never-touch-tests
    rule. See _UNWINNABLE_SCOPE_PATTERNS for the concrete signals.

    Shared by _route_dispatch_backend and dispatch_story's explicit-mode
    override, mirroring _persona_requires_claude's dual call sites exactly.
    """
    text = story.get("agent_instructions") or ""
    command_pattern = _UNWINNABLE_SCOPE_PATTERNS[0]
    for sentence in _SENTENCE_SPLIT_PATTERN.split(text):
        if (command_pattern.search(sentence)
                and _SWEEP_REMEDIATION_PATTERN.search(sentence)):
            return True
    return any(
        pattern.search(text) for pattern in _UNWINNABLE_SCOPE_PATTERNS[1:]
    )


__all__ = [
    "_FRONTMATTER_RE",
    "_PERSONA_TOOLS",
    "_allowed_tools_for",
    "_build_dispatch_command",
    "_persona_body",
    "_persona_default_model",
    "_persona_path",
    "_persona_requires_claude",
    "_story_has_unwinnable_local_scope",
    "_with_files_pointers",
    "is_story_persona",
    "story_persona_names",
]