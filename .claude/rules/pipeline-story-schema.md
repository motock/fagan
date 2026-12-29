# Pipeline story schema (`save_plan` / `ingest_plan`)

> Authoritative reference for the story shape `ingest_plan` actually reads. `save_plan`'s tool description shows only the epic-level shape and omits story-level fields; this is the verified shape (checked against `pipeline_mcp_server.py`).

## Plan / story shape

```json
{
  "repo_root": "/absolute/path/to/this/plan's/git/repo",
  "epics": [
    {
      "summary": "Epic name",
      "stories": [
        {
          "summary": "Story title — the unique key other stories reference as a dependency",
          "description": "Human-readable scope and rationale (Plane issue body; otherwise not stored in the manifest)",
          "agent_instructions": "The full implementation brief the agent receives: scope, approach, TDD expectation, negative/boundary cases. Populate richly.",
          "acceptance": [{"path": "tests/acceptance_foo.rs", "source": "// optional read-only fixture; the oracle grades whether the impl makes these pass"}],
          "dependencies": ["Exact summary text (or explicit key) of a prerequisite story in this same plan"],
          "persona": "software-engineer",
          "model": "sonnet",
          "risk": "low",
          "backend": "optional: claude | local | ollama | lmstudio | mlx | litellm | auto",
          "files": ["pipeline/foo.py", "REFERENCE.md"],
          "blocked_by": ["other-plan:STORY-KEY"],
          "key": "optional explicit story key; omit to auto-mint a UUID"
        }
      ]
    }
  ],
  "role_config": {"review": {"provider": "mlx", "model": "qwen"}}
}
```

## Field semantics

- Only `summary` is required. `repo_root` is plan-level and required: `ingest_plan` rejects a non-existent directory and `advance_all_plans` scopes each plan to it.
- Fields reaching the agent and review gate: `agent_instructions` (the dispatch prompt), `acceptance` (`{path, source}` fixtures materialized into the worktree for the oracle; absent means the base harness with a "tests pass" bar), `persona`/`model`/`risk` (routing and merge gating), `dependencies`.
- `description`: Plane issue body only; the manifest and dispatch prompt ignore it.
- `backend` (optional): pins this story's provider regardless of `PIPELINE_BACKEND_DISPATCH`; `ingest_plan` rejects an unrecognized value.
- `tdd_split` (runtime, dispatcher-written — do NOT set by hand): `true` once the test-author phase succeeds; the oracle tamper check (`pipeline/ci.py:428-442`) reads it to keep a split story's acceptance fixture read-only, and re-ingest resets it. `[no-new-tests]`, not this, controls whether the phase runs.
- `files` (optional): repo-relative POSIX paths of the PRODUCTION files (docs included) the story may change; test files are never listed and always allowed. Absent means undeclared; empty means no production file may change. Entries must be non-empty `str` with no `/` prefix, no `\`, no `..`; duplicates rejected.
- `blocked_by` (optional): cross-plan prerequisites, `"<plan>:<story_key>"` strings (the key may contain colons). Absent or `null` is valid; a non-list or a malformed entry is rejected at `ingest_plan`, naming the story summary and the offending entry. The referenced plan/story need not exist yet; re-ingest refreshes it.
- `test_scope` (optional, story-level): `full` or `scoped`, a request below the plan-level `test_scope` (plan beats story beats `PIPELINE_TEST_SCOPE`); an org/team policy can refuse `scoped`. `ingest_plan` rejects any other value; re-ingest refreshes it and removes it when absent.
- `verify_commands` (optional, story-level): a list of 1 to 10 shell commands, each non-empty after strip, at most 500 characters, with no line break or NUL. Fagan's own agent loops end a run as done only after every command exits 0 (run from the worktree root, 600 seconds shared); the third failed done parks the story with `parked_reason` `verify command failed: <command>`. Every backend's prompt names them and says `test_scope` does not remove them; for Claude that is an instruction only. They are hashed into the plan-approval digest. `ingest_plan` rejects a malformed list naming the story and the entry's position; re-ingest refreshes it and removes it when absent.
- `key` (optional): an explicit story key that must be unique across plans. `ingest_plan` rejects a key matching (case-insensitively) another plan's story that is not done/merged or whose worktree still exists, since the branch (`agent/<key>`) and worktree path are keyed by the story key alone. Omitting `key` mints a UUID, which never collides. Choose a prefix no other plan has used, finished plans included: check `list_plans` before picking one. A finished story's key may be reused, but nothing is gained by it and every log, branch and worktree name then refers to two different stories.
- `role_config` (optional, plan-level — a sibling of `epics`): per-role provider/model overrides for `overlord`/`planner`/`dispatch`/`review`/`decompose`, e.g. `{"review": {"provider": "mlx", "model": "qwen"}}`. See the README's "Per-role provider/model configuration" and `model_registry.json` for the available providers/models.
- `test_scope` (optional, plan-level): `full` (default) or `scoped`. `scoped` asks the pipeline host to run only the story's acceptance paths and its own changed test files, leaving the full suite to remote CI; an org/team policy from `PIPELINE_SETTINGS_PLUGIN` can refuse it. `ingest_plan` rejects any other value; an absent value on re-ingest keeps the prior one.
- `preflight_override` (optional, plan-level): a non-empty reason string admitting non-Claude stories whose brief lacks a real `Preflight:` line; every use is notified as event `preflight_override`. `ingest_plan` rejects non-Claude stories with no such line and no override.
- `dispatch_lease_expires_at` / `dispatch_lease_owner_pid` (runtime, written by `pipeline/dispatch_lease.py` — do NOT set by hand): the lease stopping a released plan lock from double-dispatching a story (LOCKSTARVE-B2). The timestamp is ISO-8601 UTC (`now + PIPELINE_DISPATCH_LEASE_TTL_SECONDS`, default 1800); the pid is the claimer's `os.getpid()`, diagnostic only. Missing, malformed, or expired is re-claimable; a live lease is never stolen.

## Do not invent fields

There is no `id`, `title`, `acceptance_criteria`, or `depends_on` field. `ingest_plan` fails with a bare `'summary'` KeyError if `summary` is missing. `dependencies` reference stories by their exact `summary` (or explicit `key`), not an invented ID. `acceptance` is an array of `{path, source}` fixtures, not criteria strings; testable criteria go in `agent_instructions`. In doubt, read an existing file under `~/.claude/plans/*.json`.

## Writing `agent_instructions` — the single most influential field

Sparse stories leave the agent to guess. Populate: what to build, the approach, the TDD expectation (failing test first), testable success criteria (checkable, e.g. *"`cargo test -p storage` passes"*, *"rejects a zero-length key with `StoreError::Corrupted`"*), and the negative/boundary cases the tests must cover. Criteria live here, not in a separate field.

### Opting a story out of the test-author phase: `[no-new-tests]`

For local-family dispatch the test-author phase is always-on: it writes a NEW failing suite before the weak executor touches code. A behavior-preserving refactor has no new test to write, and forcing the phase to invent one produced an unsatisfiable structural-assertion oracle that parked mid-write (Mode 51). Place the literal token `[no-new-tests]` anywhere in `agent_instructions` to skip the phase; the story then falls open to monolithic dispatch against the existing suite. It is the exact bracketed string — "no new tests" in prose does NOT opt out — and use it only when the existing suite genuinely covers the change. It applies wherever it appears EXCEPT when its own sentence negotiates that use (e.g. "[no-new-tests] must NOT be used here"): that is a *mention*, not an invocation, so an author explaining the opt-out cannot trigger it.

## Name every gate command, and say which ones the pipeline does not run

An acceptance check must exercise what the change could break, not only that the edit was made. A story that upgrades a dependency lists the project's test and build commands in `verify_commands`.

The merge gate runs the repository's detected test command and, where enabled, remote CI. It does not run a second suite that lives in a sub-project (a console's `npm test` beside a Python `pytest`), and with the CI gate off nothing else does either. A brief that says "run the tests" lets such a suite go red on main unnoticed.

Measured 2026-11-22: two console stories merged on a green `pytest` with four header tests failing under `npm test`; a later story had to repair them.

**How to apply:** end every brief with a GATES line that lists each command literally, in the directory it runs from, and marks any the merge gate does not enforce: "the merge gate does not run this, so you must". For a multi-project repository, list every suite the change can affect.

## The brief must carry the literal artifact

Executors apply the brief literally; a capable model still cannot recover from an ambiguous instruction without burning a rework cycle. Write each edit as a contract, not a description:

- **Exact destination, resolved.** State the path relative to the repo root as it actually resolves, not the shorthand from the surrounding prose. If a destination is resolved against a different CWD, name that CWD and give the full relative path.
- **Literal before/after.** Put the exact current line and the exact new line in fenced blocks. Do not paraphrase either side.
- **A verify command and its expected output.** For every change, name the command that proves it and quote what it prints. If the preflight applied the change, embed the resulting diff or lines verbatim rather than deleting the scratch worktree and leaving the executor to re-derive it.
- **No escaped-pattern prose.** Give literal text; if a regex is genuinely required, give the exact pattern and the exact test that exercises it. Backslash-counting instructions have cost a rework cycle on a one-line correction.
- **All affected copies.** If code or config changes a value that docs, examples, tables, or tests restate, list every file and give the exact new literal in each; declare all of them in `files` (see below).
- **No placeholders.** "The appropriate path", "the relevant line", and "update the docs" are not instructions. A brief containing one is not ready to ingest.

## Declare `files` from where the code actually lives

`files` is a hard gate: a production path outside it is sent back before any LLM review, and a headless agent cannot ask for a path (`request_decision` is permission-denied), so a correct "the brief needs this file" stop counts as a crash and parks the story. Four parked this way in two days (2026-10-23/24, plan `external-context-sources-phase1/2`), always because the author wrote `files` from the brief instead of the code:

- **CL-14**: `pipeline/dispatch.py` was 999 lines against a 1000-line gate, so any addition forced a split into undeclared modules.
- **CL-20**: files mode must be wired where dispatch-phase sources are resolved (`pipeline/dispatch_context.py`), undeclared.
- **CL-23**: the brief named `server.py` and `dashboard_routes.py`, but `decompose_plan` had moved onto `PipelineService` in `pipeline/service.py`.
- **CL-24**: the org-level merge belongs in `pipeline/ingest.py` (`_merged_context`, where CL-22 put the repo-level merge); only `context_sources.py` was declared.

Before writing or ingesting `files`, for each story:

1. **Find where the behavior lives.** Grep the function or constant the story extends and its call sites; declare the file that owns it, not the one the brief names.
2. **Check headroom.** `wc -l` every declared `.py`: within ~50 of 1000 means the story cannot add code there — declare the sibling module it moves to (or delegates to) and say so in the brief. `scope_headroom` at ingest will warn once the parked-story recovery plan lands.
3. **Declare the wiring file.** Behavior added in one module and called from another declares both; see 'Grading the integration' below.
4. **State a decided scope when it is not obvious.** If the brief alone would make a reviewer read a declared file as out of scope, add 'SCOPE IS DECIDED, NOT A FINDING: ...' naming the files and why — the reviewer reads the brief, not the `files` list.
5. **Parallel stories on one file.** Concurrent stories adding to the same module (especially one insertion point, e.g. the end of `context_sources.py`) conflict at the merge gate, which cannot resolve conflicts: chain them with `dependencies` or give each a new module.
6. **Include the docs that restate the changed value.** Grep the old literal across `docs/`, config, and tests before writing `files`; every stale hit is declared and updated in the same story. The reviewer sees only the diff, never the plan, so a doc left on the old value reads as an incomplete change.
7. **Include the docs the brief says to edit, not only the code.** Every path after "Docs:", "gains", "append" or "add one sentence" is a production edit and belongs in `files` (REFERENCE.md, CHANGELOG.md, README.md, `docs/specs/*`, ADRs). Also declare the module that registers a new tool, route or CLI entry, even when the brief says "find where it lives": name the real file after grepping the sibling registrations.
8. **A story that edits a file the brief says to leave net-zero** (a file near 1000 lines) still declares it; the brief states the size cap.
9. **Combining stories (see agent-dispatch-story-sizing.md): `files` is the UNION of the originals' files, docs included.** Rebuilding `files` from the code alone silently drops the docs and wiring files (b5/c/c2, 2026-11-10: 8 of 10 b5 stories short, one parked on the scope gate with a correct `SCOPE-CONFLICT`). Adding docs also creates new concurrent overlaps, so rerun the overlap check and chain the stories it names.

**Mechanical check before every ingest of a drafted or combined plan:** run `.claude/rules/check_plan_files.py <plan.json> --repo <checkout>` (copy at `~/.claude/fagan-rules/`). It prints `DOC` (a doc the brief edits that `files` omits) and `OVERLAP` (concurrent stories sharing a declared file), both of which exit 1 and must be fixed, plus `NAMED` and `HEADROOM` lines to judge by hand. A `NAMED` path is either a read-only reference or a missing edit; decide each one. Run it against the MANIFEST (not a `.json` source whose briefs are blank, see pipeline-story-schema.md re-ingest notes) so the briefs it reads are the real ones.

Fixing it afterwards: `patch_story` cannot edit `files`. Update the plan and its brief, re-ingest (statuses and runtime state kept, authored fields refreshed — first confirm the manifest briefs match the plan), then rebase and push by hand. A stale verdict will not re-review until the flagged files change; that workaround is what `docs/plans/PARKED_STORY_RECOVERY_PLAN.md` removes.

## Grading the integration, not just the unit

A fixture that calls the changed function directly — never touching the call site, registration path, or wiring the story asks for — grades a path that bypasses the integration work. The oracle goes green as soon as the unit works in isolation, so the executor skips the ungraded wiring step however clearly `agent_instructions` states it, and the story ships dead code. Live on `harness-targeted-done-nudge` (2026-07-28): the fixture passed on `_no_tool_nudge(0)` alone while nothing graded the wiring.

Before writing an `acceptance` fixture, check: if `agent_instructions` requires a call-site change, a registration move, or wiring one piece into another, does the assertion fail when that wiring is missing — or does it pass with the piece sitting there unconnected? If it would pass half-done, exercise the real path instead: drive the actual entrypoint (`main()` or the route handler) with the unit mocked only at its external boundary, or assert against the production source/registry that the wiring landed. `pipeline.build_detect._isolation_only_acceptance_warning` runs a non-blocking heuristic on this at `ingest_plan`; treat its notification as a prompt to re-check the fixture.

## Cumulative artifacts: registries, dispatch tables, and prompt strings a chain of stories grows together

When several stories add in sequence to the SAME shared artifact — a registry dict, an `__all__` list, a system-prompt string, or a file several UI stories edit in turn — no story's tests may assert its exact total contents (set/list equality, a substring pinned to that story's additions, a total count, a byte-for-byte SHA-256). Assert only what THAT story added: membership (`"x" in registry`), a sorted/set comparison, or a structural relationship to a stable anchor (e.g. "this entry appears before the fixed closing sentence") — never the whole enumeration.

Three documented, independent occurrences, same root cause:

- `pipeline/triage.py` (`overlord-failure-triage`, 2026-08-18/20): a shared test pinned `triage.__all__ == [16 items in fixed order]`, so each of 8 later stories had to edit it; local-model success there was 33% vs. 75% on a sibling with one test file per story. See [[feedback_per_story_test_files_not_shared]].
- `app/chat.py`'s `SYSTEM_PROMPT` (`W2_CHAT_ENTRY_POINT_PLAN`, 2026-08-20): the story first filling `TOOLS` pinned the "Available tools: ..." sentence to its 3 tools, six later stories could not touch it, and 14 of the 23 registered tools ended up unnamed.
- `comms-ui-design-alignment` (2026-08-27): each UI story pinned a SHA-256 of the OTHER `static/` files it was told not to touch; three later siblings legitimately edited them, nothing re-pinned, and the final story parked on three permanently-red out-of-scope assertions.

**How to apply at plan-authoring time:**

- When 3+ stories are chained on a shared production artifact (chain them sequentially — see "Local (non-Claude) dispatch" below), scan their `agent_instructions` for "add an entry to X" and check whether the implied test asserts the OLD exact state or the growing state.
- State explicitly in `agent_instructions`, for every story in such a chain: *"`<artifact>` is cumulative — later sibling stories add more. Your tests must assert only what YOU add (membership / ordering relative to a fixed anchor), never the total contents, exact count, or exact full-string match."*
- An **insertion anchor** ("insert immediately before the exact sentence '...'") guides the *implementer*, not the *test*: anchor the implementation, assert only the delta.
- If an artifact is regenerable from the registry it enumerates, build it programmatically: the test asserts the generator once and no later story can leave it stale.
- A story's own "must not touch these other files" self-guard is legitimate scope discipline, but never pin a SHA-256 of a file a *later sibling* will edit; phrase it as a scope statement ("do not touch `static/index.html` here") and assert something narrower, e.g. a selector this story must not have introduced.

### CI enforces this: the pin-guard baseline

`tests/unit/test_pin_guard_baseline.py` scans every `tests/**/*.py` with `pipeline.pin_guard.scan_source` and fails CI on a NEW pin of any of three shapes: a sha256 literal, an exact enumeration of a cumulative name (`__all__`, `*_EXPORTS`, `*_TOOLS`, ...), or an exact count of one (`.mjs` tests are not scanned). Existing pins live in `tests/unit/pin_guard_baseline.json` (path -> line numbers), and the baseline only shrinks: removing or re-asserting a pin fails on the stale entry, so delete it in the same change. For an exception, add the line to the baseline, justify it in the PR, and re-measure shifted lines.

## A blanket "never modify existing tests" instruction breaks when the story legitimately changes a shape an old test pins exactly

Every agent is told not to modify existing tests (CLAUDE.md's "Protect existing tests") — right as a default, but a story meant to change a shape, a return value, or any contract an *existing* test pins via strict/exact equality collides with it. Neither phase may fix that test, so the story either ships with a legitimately-failing pre-existing test or (per CLAUDE.md Step 4) escalates via `request_decision` — which neither does in practice, since nothing in `agent_instructions` flagged the test.

`chat-security-hardening`'s "Stamp `decided_by=chat` on decisions recorded through the chat tool" (2026-08-20, PR #405) had no carve-out: the one-line implementation was correct first time but broke `test_chat_decision_tools.py::test_posts_to_decisions_endpoint_with_body` (strict dict equality, no `decided_by`), two rework cycles blew `REWORK_SUITE_REJECT_CAP` (3), and the story parked with zero commits. This applies to EVERY story: deleting a config key a survivor list requires (the executor restored `PIPELINE_LOCAL_NUM_CTX`, undoing its own deliverable) or inserting doc text a verbatim-body test pins (`test_readme_reference_split.py`) collides the same way, and 48% of gate-synthesized failures across 500 PRs sat in pre-existing files.

**How to apply at plan-authoring time:** do NOT grep for it — a grep for the touched key returned 22 files and missed the one that mattered. Run the impact check in `.claude/rules/local-dispatch-preflight.md` §1 ("Impact run"): apply a rough stand-in of the change in a scratch worktree, run the full suite, and treat every failure outside the story's new test files as a conflict. Highest-risk shapes: strict `==` on a dict/list/string, a survivor list, a verbatim body check, a hash pin, an exact count. For each conflict either:

- pre-authorize the exact reconciling edit by naming the file, the test, and the literal before/after text (mirroring `d914df45`'s "AUTHORIZED EDITS: make exactly these N edits, nothing else"), or
- name the conflicting test explicitly and instruct the agent to raise it via `request_decision` rather than guess.

A bare "do not modify existing tests" is safe only when the story genuinely adds new, non-conflicting behavior — verify that first.

## Lint-check hand-authored acceptance fixtures before ingesting

`acceptance` source bypasses every pipeline role: `test_author` writes only the "Tests to write" unit tests named in `agent_instructions`, and no review persona or `ingest_plan`-time check verifies fixture lint hygiene. A lint-violating fixture is a read-only oracle the agent is forbidden to touch, so CI's repo-wide lint gate fails every rework attempt with no way to fix it. Live 2026-08-05: 4 of 7 CI lint errors were four unused `fake, calls = _sequence_chat(...)` unpacks (ruff `RUF059`) in the author's own fixture, after a pytest dry run caught functional bugs but not lint.

Before `save_plan`/`ingest_plan` (or `patch_story` to edit `acceptance`), materialize any hand-authored fixture into a scratch copy of the repo (or throwaway worktree) and run BOTH its test and lint commands against it — pytest alone is not enough. Fix violations (e.g. prefix an unused unpacked variable with `_`) before the fixture is embedded. To correct one after dispatch, use `patch_story` on the plan's authoritative `acceptance` source (this also fixes `acceptance_digests`) and hand-fix the live worktree to match.

### Local (non-Claude) dispatch — hard-won rules

From live failures on weak/local executors; follow them whenever the backend is not `claude`. Story sizing (function count, file-size tiers, survivor lists) is covered by `.claude/rules/agent-dispatch-story-sizing.md`.

- **Rename-and-delegate over in-place re-indent.** A targeted edit *inside* a large function (~50+ lines) should become the rename-and-delegate shape (`foo` → a guard/setup wrapper calling a renamed `_foo_impl`), not a re-indent of the whole body through a truncated file-viewing tool; in-place re-indenting is the most reliable way to break a weak local executor. Name an existing example when one exists.
- **Move decorators, docstrings, and entry validation to the wrapper.** If the function carries a registrar decorator (`@mcp.tool()`, a route decorator, an event-handler registry), the decorator — plus docstring and any validation that ran as the function's first statements — must move to the wrapper `foo`, not stay on `_foo_impl`. Prescribe a criterion exercising the *registration path itself* (e.g. `mcp._tool_manager._tools["foo"].fn is foo`), not the bare attribute: Python's late name-binding makes the two diverge invisibly, so an attribute-only test passes even when the decorator silently deregistered the entrypoint.
- **Prefer anchored `str_replace` over line-number `replace_lines` on files >~1,000 lines.** A resumed run's transcript is trimmed to the context budget, so earlier `view_file` line numbers are often stale and can silently corrupt an unrelated span.
- **Cap a single local-dispatch story at two production files** (test files don't count). Three or more reliably costs a 20B-class model multiple step-cap resumes and rework cycles, each re-deriving context it already had. Split by file/concern instead ("add the detection function" as one story, "wire it into the gate" as a dependent follow-up) even when the combined work fits one PR by hand.

### Re-ingesting or combining an already-ingested plan (verified 2026-10/11)

A plan that has been ingested cannot be re-ingested from a bare source unless every story carries an explicit `key`:

- **Every story needs `key` on re-ingest.** Without one, `ingest_plan` refuses: "has no explicit `key` and plan is already ingested: re-ingesting would mint a duplicate story". Reuse the UUID keys already in the manifest. `save_plan` alone does not add keys.
- **Merge preserves, it does not delete.** A re-ingest without `overwrite` keeps epics/stories it did not produce verbatim, so removing or merging stories requires `overwrite=True`. `overwrite=True` also drops runtime state — only use it on an unstarted plan.
- **The manifest, not the source file, is the brief source of truth.** Some ingested plans have empty `agent_instructions` in their `.json` source while the manifest holds the real 2-8 KB briefs. A re-ingest copies the source fields over the manifest, so re-ingesting from such a source blanks every brief. Build the new source from the manifest's `agent_instructions` (and the source's `description`) before re-ingesting.
- **`files` is a hard gate, and it is optional in the other direction.** Absent means undeclared (safe, but a production path outside a declared list is still rejected); empty means no production file may change. Declare only paths the brief names literally; a guessed list parks the story.
- **`repo_url`, not `repo_root`, through a remote MCP endpoint.** A plan saved through the network transport is refused if it names `repo_root` or a `workspace`; it is cloned and its `repo_root` is replaced by the managed path.

### `.tdd_split_test_author_done` has two meanings — never write it as a shortcut

The marker file skips the always-on test-author phase, but the dispatch prompt also reads its presence as "the tech lead has already committed the tests" and splices the planner clause that forbids the executor from creating or editing test files. Writing the marker to skip a drifting test-author phase therefore makes the executor refuse to write the tests the brief asked for (observed live 2026-11-10). If you must skip the phase, remove the marker before the next dispatch and state explicitly in the brief that the test file must be created by the executor.

## Unblocking a parked story that has uncommitted work

A story that parks mid-attempt usually leaves finished work uncommitted in its worktree. The cheap recovery is to keep it, not to redo it.

**How to apply:** before writing the unblock note, look at the worktree (`git status`, the diff, and one run of the failing test). Then write a note that (1) says the work is in the worktree and must be kept, (2) names the ONE thing that stopped the attempt with the measured evidence (the failing test and its assertion, or the conflicted file), (3) gives the ruling as an exact edit, and (4) repeats the gates. Adding files or a note to an approved plan resets its approval: re-approve it and tell the plan's owner.

## A change that crosses repositories

A plan targets one repository and its agents see only that repository's
checkout. Nothing infers a dependency between repositories; the author states
it.

- Before writing a plan that changes an interface, a version or a shared
  contract, list the connected repositories and search each for code that
  depends on it.
- Write one plan per repository. Give the dependent repository's stories
  `blocked_by: ["<plan>:<story_key>"]` naming the story that makes the change.
- `blocked_by` releases when that story is merged. If the dependent repository
  consumes a published artifact (a package version, an image tag), merged is
  not published: say in the brief which version to wait for and how to check it.
- Copy the contract into the dependent story's brief literally: the exact
  signature, payload, version string or file path. A reference to "the new
  API in the other repository" is not an instruction the agent can follow.
- Read the other repository's default branch only as the state before the
  change; the brief carries the state after it.

## Authoring rules from run evidence

On 2026-11-28 and 2026-11-29, 40 core stories ran. Seven were approved by review or passed their own test run and then failed CI. Each failure traced to something the plan author could have put in the brief. Apply these before ingesting.

### Name the guard tests the change can trip

Repository-wide ratchet and inventory tests are not selected by a narrowed test run from the changed files. In this repository they are `tests/unit/test_seam_baseline.py`, `tests/unit/test_function_length_ceiling.py`, the protected and verdict-forming module lists, and the environment-variable coverage test. The brief names each one the change can trip and says the baseline must not be raised. A repository can list such tests in the `test_scope_always` setting so a `scoped` run includes them, but the brief still names them: the agent must know what to do when one fails. Example: three stories on 2026-11-29 passed their own run and failed CI on the seam baseline or the 150-line ceiling.

### For a story that moves or renames code, list the tests that read it indirectly

Before writing the brief, search the tests for the moved names inside strings: `inspect.getsource`, `read_text`, subprocess probe strings, and monkeypatch target strings. A grep for the import finds none of these. Put the file list in the brief with the rewrite each one expects. See also "A blanket \"never modify existing tests\" instruction breaks..." above. Example: a review function moved to a new module, and two tests that searched the old module's text failed in CI after review approved.

### For a failure, give the diagnosis and a fork

Do not write "fix the failing test". State the evidence (run id, test id, the assertion text) and the suspected cause with its line. Then give two branches: if the cause is in the test, do X; if it is in production code, stop and report, and do not loosen the test. Example: the three flaky-test stories of 2026-11-29. See also Step 9 in CLAUDE.md.

### Pre-authorise the exact existing-test edits

When the story deliberately changes wording or a value that a test pins, quote the old and new text in the brief and say that only those assertions may change. Anything else the agent edits is then visibly out of scope. Example: a reworded evidence line. The brief named the two assertions and the agent edited exactly those.

### Set `risk` from the path touched, not the size

Anything that changes what the merge gate, the review verdict, triage or the overlord decides is `risk: high`, even at twenty lines. Only `risk: high` gets the security pass and the human merge hold. Example: a 26-line change to the merge ruling path.

### Plan the activation

If the feature ships off, empty or behind a setting, the plan contains the step that turns it on (a setting write, a pin bump, a deploy), or the last story's brief says who does it and when. Merged is not live. Example: an always-run test list that defaulted to empty did nothing until the setting was written after deploy.

### Enforce a mechanical finding in code

If a check is deterministic (a module missing from a list, a file outside the declared set), the story makes the code act on it and records that it did. It does not hand the finding to a model and hope. Example: a known-answer scenario with the finding in the prompt still got `proceed` in one of three runs.
