# Reference

This is a detailed reference for Fagan's quickstart guide (README.md). It contains all sections that were moved from README.

## MCP tools reference

### Planning
- `decompose_plan(request)` — turn a raw goal/feature request into epics/
  stories JSON via the product-analyst persona, on whichever provider the
  `decompose` role is configured for (see "Per-role provider/model
  configuration" below). Does **not** call `save_plan` itself — review the
  returned plan (same as you would the interactive `product-analyst`
  subagent's output), then `save_plan` it yourself. Returns `{"ok": true,
  "plan": {...}}` on success, or `{"ok": false, "error": ..., "raw": ...}`
  if the model's response wasn't valid/shaped JSON.
- `save_plan(plan_name, plan_json)` — validate a plan JSON and stage it as a
  plan draft in the record store, ready for `ingest_plan`. Answers `{"ok":
  true, "plan": <name>, "staged": true, "epic_count": ..., "story_count":
  ...}` — no filesystem path.
- `list_plans()` — list plans with a staged draft or an ingested manifest.
- `export_plan(plan_name)` — render a plan's document from its ingested
  manifest, on demand (ADR 0012 decision 5: the document is rendered from the
  manifest when an export is wanted, never stored as a second copy). Returns
  `{"ok": true, "plan": {...}}` in the same shape `save_plan` accepts, so an
  export can be edited and re-ingested. Runtime state (status, attempts,
  `pr_url`, worktree, review verdicts/scores, logs, approvals, owner,
  delegates, ingest provenance) is never exported; only `origin: plan` context
  sources are included, because `repo` and `org` sources are re-merged at
  ingest. A plan that was never ingested answers `{"ok": false, "error": "Plan
  not found"}`.
- `ingest_plan(plan_name, only_epics=None)` — push a plan into Plane (epics +
  issues), tag with `agent-pipeline`, write `<plan>.manifest.json`. Carries each
  story's `persona`, `model`, `risk`, and `backend` into the manifest. A
  story's `backend` (`claude` \| `local` \| `ollama` \| `lmstudio` \| `mlx` \|
  `litellm` \| `auto`) pins its dispatch provider from the plan itself, independent of the
  process-wide `PIPELINE_BACKEND_DISPATCH` — an unknown value is rejected at
  ingest time with a clear error, before any Plane side effects.
- `get_effective_config(plan_name=None)` — show the resolved `(provider, model)`
  and provenance for every pipeline role given the current env vars and
  `model_registry.json`, optionally layered with a specific plan's `role_config`
  (see below). Also reports each cataloged env var's resolved value and which
  config files were consulted. Pure read — check what a plan will actually run
  on *before* executing it.

### Dispatch & status
- `list_ready_stories(plan_name)` — stories whose dependencies are all `done`.
- `dispatch_story(plan_name, story_key)` — create a worktree on
  `agent/<key>`, spawn a headless agent on the configured dispatch backend
  (`claude -p`, or the local agent loop) **with the story's persona system
  prompt, model, and curated tools**, transition the Plane issue to In
  Progress. Returns immediately with the PID and a `resumed` flag.
  If the story is `interrupted` (or its worktree already exists from a prior
  run), it **reuses** the existing worktree/branch instead of recreating them
  and seeds the prompt with the checkpoint journal so the agent continues
  rather than starting over.
  If a resumed story's worktree directory was removed while `agent/<key>` still
  exists (locally, or only on origin), dispatch restores the worktree from that
  branch first; a resumed dispatch that cannot restore it is refused with
  `dispatch_block_reason` set (outcome `worktree_restore_failed`), so the agent
  never starts in an empty directory. A fresh dispatch whose local branch already
  exists is still refused by `git worktree add -b` and is not restored.
- `check_story_status(plan_name, story_key)` — has the agent finished? If so,
  runs the detected test suite and sets `tests_passed`/`failed`. An
  `interrupted` story is reported as-is without running tests against its
  incomplete tree. If the story carries an `acceptance` block, the gate runs
  **only** the acceptance fixture file(s), not the whole worktree suite —
  `_scope_test_cmd_to_acceptance` derives the scoped command per runner
  (pytest: append the fixture paths; cargo: `cargo test --test <stem>` per
  `tests/*.rs` fixture; npm/yarn: `node --test <paths>` when `scripts.test`
  is `node --test`); an unscopeable runner falls back to the full suite. This
  prevents a correct implementation from being blocked by the model's own wrong
  test assertions, but it also means the gate no longer catches regressions
  elsewhere in the worktree; the reviewer's own "run the test suite"
   instruction is the remaining backstop for those. Stories without an
   `acceptance` block still run the full suite as before.
When a lint signal is detected (`detect_lint_command`), a story that passes its tests but fails lint is also routed to `failed`, not `tests_passed`; the result is recorded in `story['last_lint_check']` alongside `last_test_check`.
When `PIPELINE_REVIEW_ON_ACCEPTANCE_FAIL=1`, an acceptance-failing dispatch that
  nonetheless produced real work (new commits) is routed to the reviewer
  instead of straight to terminal `failed`, so the rework loop can re-dispatch
  it with feedback; an empty-branch failure (no commits) still goes to
  `failed`. The merge gate (`_reverify_acceptance`) still blocks any
  APPROVE'd-but-failing merge.

### Resumability (checkpoint / interrupt)
- `checkpoint_story(plan_name, story_key, step, summary, next_hint="")` — commits
  any uncommitted work in the story's worktree as `wip(<key>): <step>` and
  appends an entry to `<plan>.<story>.journal.json`. The dispatch prompt
  instructs the agent to call this after each meaningful, idempotent step.
  `checkpoint` remains available as a deprecated alias for the same tool.
- `interrupt_story(plan_name, story_key)` — sends `SIGTERM` to the agent's
  process (a no-op if it already exited), checkpoints whatever is
  uncommitted, and sets the story to `interrupted` rather than `failed`.
  The worktree and branch are left in place. A later `dispatch_story` call
  resumes it. Used by `advance_pipeline` when the usage gate trips.

### Decisions (overlord)
- `request_decision(plan_name, story_key, question, options, context="")` —
  escalate to the overlord; ruling is returned and appended to
  `<plan>.decisions.json`. Story agents call this when blocked.
- `list_decisions(plan_name)` — the decision audit log.

### Review & merge
- `review_story(plan_name, story_key)` — run the `code-reviewer` persona on the
  branch; on `APPROVE` open a PR via `gh` and set status `pr_open`; otherwise
  persist the reviewer's full feedback on the story and set `changes_requested`.
  Never merges. A `changes_requested` story is dispatch-eligible again: the next
  `advance_pipeline` tick redispatches it with that feedback seeded into the
  agent's prompt so it reworks the right thing. This rework loop is bounded by
  `PIPELINE_REWORK_MAX_ATTEMPTS` — once the reviewer has rejected the story that
  many times it is **parked** for human review instead of looping forever.
  If the reviewer backend itself returns an infrastructure rate-limit response
  (not a genuine review), the story is left at `tests_passed` for the next
  `advance_pipeline` tick to retry — this does **not** count against
  `PIPELINE_REWORK_MAX_ATTEMPTS`, so a rate-limited backend can't silently park
  a correct implementation. A non-rate-limited `UNKNOWN` verdict (no parseable
  `VERDICT` line, or the reviewer-exception fail-safe) is likewise treated as
  inconclusive rather than a rejection: status is left untouched for a retry
  on the next tick, and neither `review_feedback` nor `rework_attempts` is
  touched, so the story is never redispatched to rework blind on empty
  feedback. This is bounded by its own budget, `PIPELINE_REVIEW_INCONCLUSIVE_MAX`
  — after that many consecutive inconclusive verdicts the story is **parked**
  for human review instead of retrying forever.
  On `REQUEST_CHANGES`, the worktree's current HEAD commit SHA is recorded on
  the story as `last_reviewed_sha`, together with a fingerprint of the
  reviewing logic that produced the verdict, stored as
  `last_reviewed_logic_fingerprint` (a SHA-256 digest over the bytes of the
  verdict-forming modules — `scope_gate.py`, `review.py`,
  `review_orchestrator.py`, `testfiles.py` — computed by
  `pipeline/review_logic.py`). If `review_story` is called again while HEAD
  is still that same SHA — i.e. no redispatch/rework has landed a new commit
  since the rejection — AND the stored fingerprint still matches the
  reviewing logic now installed, the reviewer is not invoked a second time;
  the call returns `{"ok": True, "status": <unchanged>, "skipped":
  "unchanged_since_last_review"}` instead. This closes a real gate-integrity
  gap: because LLM review is not fully deterministic, a second call on an
  unchanged diff could otherwise land on a different verdict than the first
  and silently override a real, unaddressed finding. The fingerprint
  condition keeps that guard honest over time: if the rejecting gate's own
  bug has since been fixed and merged, the digest changes and the story is
  re-reviewed on the next tick even though its branch was never touched — a
  stale verdict is never allowed to outlive the logic that produced it. The
  story remains dispatch-eligible at `changes_requested` throughout — a
  genuine rework that lands a new commit naturally clears the guard on its
  next review call, so this only blocks re-reviewing the exact same unchanged
  commit under unchanged reviewing logic, never the story's forward progress.
  Both `last_reviewed_sha` and `last_reviewed_logic_fingerprint` are cleared
  on `APPROVE`.
  A skip now explains itself instead of just saying nothing happened: the
  returned dict also carries `reason: "head_and_review_logic_unchanged"`, the
  truncated `head` and `last_reviewed` SHAs (12 characters each), the
  `stored_verdict` still in force (empty when the story recorded none) and a
  `to_force` hint — the literal form above predates these extra keys. The skip
  holds only while **both** conditions are true — HEAD still equals
  `last_reviewed_sha` **and** the stored fingerprint still equals the digest of
  the verdict-forming modules. There are two operator-visible ways out: land a
  new commit (redispatch or rework) so HEAD moves, or clear `last_reviewed_sha`
  with
  `python -m pipeline.unpark <plan> <story-key> --clear last_reviewed_sha`
  (`patch_story` refuses that field). A third, automatic route follows from the
  fingerprint condition: a change to any verdict-forming module lifts the guard
  too, forcing exactly one re-review of that same commit, after which the new
  digest is stored and the skip resumes.
  Separately, `review_story` only ever reviews a story whose status is
  `tests_passed` — its sole legitimate entry state, matching the gate
  `advance_pipeline` itself applies before ever calling it. A call on a story
  in any other state (`done`, `pr_open`, `parked`, `changes_requested`,
  `in_progress`, missing/`None`, ...) is a stale or duplicate call — most
  commonly a second `advance_pipeline`/`advance_all_plans` tick racing an
  already-completed review→merge→cleanup cycle for the same story — and is a
  no-op: it returns `{"ok": True, "status": <unchanged>, "skipped":
  "not_reviewable_state"}` immediately, without touching the worktree,
  invoking the reviewer backend, or writing the manifest. This guard runs
  before the `last_reviewed_sha` check above, so a stale call never reaches a
  removed/cleaned-up worktree at all.
  `review_story(plan_name, story_key, force=False)` takes an explicit `force`
  flag, default false, for the case where the caller genuinely wants the
  reviewer to look again at the same commit: `force=True` deletes the story's
  last-reviewed markers (`last_reviewed_sha`, `last_reviewed_logic_fingerprint`
  and `skip_notified_sha`) under the plan lock so the review is not skipped, and
  records one `story:force_review` audit entry. Because the first review after a
  force has no `last_reviewed_sha`, it is a first-style full-branch review of
  HEAD, not a `since_sha` rework diff. It refuses, changing nothing, while a
  detached review job holds the story and for any status other than
  `tests_passed`; it never merges anything; and it leaves `review_verdict`,
  `review_feedback` and `rework_attempts` alone, so a forced review that lands
  `REQUEST_CHANGES` counts against the rework budget exactly like any other and
  `force` cannot be used to loop past `PIPELINE_REWORK_MAX_ATTEMPTS`.

### Usage gate
- `check_usage()` — probes current subscription usage via a headless
  `claude -p "/usage"` call (answered from local session data, so it costs
  nothing and is fast), and persists `session_pct`/`week_pct`/resets/`paused`
  to `USAGE_STATE_PATH`. Run this every ~60s from an external poller (cron,
  launchd, or `/loop`) — `advance_pipeline` only reads the cached state, it
  never probes itself, so the two cadences are independent.

### Orchestration
- `advance_pipeline(plan_name)` — one idempotent tick: dispatch ready (and
  resumable `interrupted`) stories → advance finished ones (test → review →
  PR) → adjudicate merges against the risk threshold. In `dry-run` it
  plans/logs only. **Honors the usage gate**: while `paused`, it interrupts
  every `in_progress` story instead of letting them keep running, and skips
  new dispatch/review (both spend usage); merge adjudication still runs
  (git/gh only, no model usage). A transient merge failure (`gh`/`git`) does
  not crash the tick: the story stays `pr_open` and is retried on subsequent
  ticks up to `PIPELINE_MERGE_MAX_ATTEMPTS`, after which it is marked `failed`
  and flagged for human intervention. A dispatch that keeps failing (a raising
  `dispatch_story`, or an agent that launches but produces no output) is
  likewise retried up to `PIPELINE_DISPATCH_MAX_ATTEMPTS` before the story is
  marked `failed` rather than looping forever; legitimate usage-gate interrupts
  do not count against this budget. Plane state transitions are best-effort
  with their own inline retry (`PIPELINE_PLANE_MAX_ATTEMPTS`) and never block
  git work. Returns a summary with `dispatched`,
  `advanced`, `merged`, `parked`, `failed`, `interrupted`, `paused`, `skipped`,
  and `notify`. `skipped` holds story keys where dispatch was deferred due to
  lock contention (another tick already running for the plan) — distinct from
  `failed`, since the story remains dispatch-eligible and is simply retried
  next tick. The orchestrating agent surfaces `notify` items (e.g. via
  PushNotification).
- `advance_all_plans()` — runs `advance_pipeline` on every plan that has a
  manifest (i.e. has been ingested), keyed by plan name. Plans saved but not
  yet ingested are skipped. Run this on a recurring schedule instead of
  hardcoding a plan name — newly ingested plans are picked up automatically.
  **Each plan's actions run scoped to that plan's own `repo_root`** (see
  below) — safe to call across plans belonging to different repos. A plan
  ingested without a `repo_root` falls back to the server's global
  `REPO_ROOT`, which is only correct if that plan happens to be the one the
  env var was set for.

- `patch_plan(plan_name, fields)` — edit a plan manifest's top-level fields
  without hand-editing the manifest JSON. Allowlisted to exactly `role_config`
  for now; any other top-level field (`repo_root`, `epics`, `stories`, ...) is
  rejected fail-closed before the lock is taken. Acquires the same per-plan
  lock the scheduler and `dispatch_story` use, so the read-modify-write is
  atomic with respect to the 60s `advance_all_plans` tick; when the lock is
  held it returns `{ok: true, skipped: "locked"}` without touching the manifest.
  The edit requires the `config:write` permission and is refused fail-closed
  otherwise, before the lock is taken or the manifest is written.

### Manual status (kept for the human-driven flow)
- `mark_story_in_progress(plan_name, story_key)`, `mark_story_done(...)`.

---

## Worktree cleanup on `mark_story_done`

`mark_story_done` removes the story's worktree and local branch only when the
worktree is clean and inside `WORKTREE_ROOT`; a dirty worktree is kept and
logged, and the remote branch is never touched.

---

## Restarting a resumed story whose branch is gone

A resumed dispatch restores a removed worktree from `agent/<key>` when that
branch exists locally or on origin; if it cannot, it is refused with
`worktree_restore_failed` and the agent never starts in an empty directory.

When the worktree is gone **and** `agent/<key>` exists neither locally nor on
origin, the story's earlier work is not on this host or the remote, so dispatch
starts it again from the default branch: it creates a fresh worktree on a new
`agent/<key>` branch and sends one `story_restarted_from_scratch` warning
notification. An origin that cannot be reached is not treated as "no branch",
so that case is still refused with `worktree_restore_failed`.

---

## Plan pausing and story diff tools

These tools were added after the reference above was written. Each one also
has a dashboard HTTP route.

- `pause_plan(plan_name)` — stop `advance_pipeline`/`advance_all_plans` from
  dispatching, reviewing or merging anything in this one plan, leaving every
  other plan's ticks unaffected. Any `in_progress` story is interrupted
  (checkpointed and left resumable), so a paused plan does not keep using
  model quota in the background. HTTP: `POST /api/plans/{plan_name}/pause`.
- `resume_plan(plan_name)` — clear the pause; the plan's stories are eligible
  again on the next tick. HTTP: `POST /api/plans/{plan_name}/resume`.
- The dashboard's plan detail header has a **Pause plan** / **Resume plan**
  button that calls the same two HTTP routes. It needs the same authorization
  as the API: a caller the policy refuses gets `403`, shown in the UI as a
  generic "not permitted" message.
- `get_story_diff(plan_name, story_key, path=None)` — the story's worktree
  changes against its fork point, including staged, unstaged and untracked
  files. Without `path` it returns a summary of changed files (capped at 500,
  with a `truncated` flag). With `path` it returns that one file's unified
  diff, truncated to 40,000 characters; `path` must be one of the files the
  summary lists, so the tool cannot read outside the story's change set. A
  story with no worktree returns `{"available": false, "reason": ...}`, and an
  unknown plan or story returns `{"ok": false, "status": 404}`. Read-only; it
  backs the story modal's **Diff** section. HTTP:
  `GET /api/plans/{plan_name}/stories/{story_key}/diff?path=...`.
- `check_story_status(plan_name, story_key)` holds the per-plan lock when it is
  called as a tool, for the whole check, because the check can stop a hung
  agent and save the story. When the lock is held it returns
  `{ok: true, skipped: "locked"}` with `retry_after_seconds` and reads, stops
  and saves nothing. The scheduler's own call already holds the lock.
- `check_story_status` acts only for a caller who may both dispatch and
  interrupt on the plan (`plan:dispatch` and `story:interrupt`). Any other
  caller who can see the plan gets `{status, acted: false, reason}`: the
  stored status, with no agent stopped, nothing graded and nothing saved.

### Story diagnosis tools

Four read-only story tools and one mutation for working a stuck or parked story
over MCP, plus `list_repositories`, a namespace read that names no story. None
takes a path: the plan name and story key name the story, and the
worktree is resolved from the story record and contain-checked under the
worktrees root. Every read masks secret values before returning them. An
unknown plan or story returns `{"ok": false, "status": 404, "error": ...}`.

`list_plans` and `list_ingestable_plans` list the plans of the caller's namespace,
not the default one. Plan drafts are held in the default namespace only, so a
caller bound to another namespace sees its ingested manifests and no drafts.

- `get_story_log(plan_name, story_key, lines=200)` — the tail of the story's
  log. `lines` is clamped to 1..500 (a non-integer uses the default). The
  joined text is masked as a whole, so a multi-line PEM block is masked
  entirely. No readable log: `{"available": false, "lines": []}`.
- `get_story_journal(plan_name, story_key)` — the checkpoint journal as
  `{"available": bool, "entries": [...]}`; string values under a secret-looking
  key are replaced and every other string is masked.
- `get_story_worktree(plan_name, story_key)` — branch, head, up to 10 commits
  ahead of the default branch, up to 200 uncommitted paths, and the agent's
  scratchpad (masked, at most 20,000 characters). No worktree:
  `{"available": false, "reason": "no_worktree"}`; a git failure:
  `{"available": false, "reason": "git_failed"}`.
- `get_story_events(plan_name, story_key, limit=50)` — the story's events from
  the plan's notification history in the request's namespace, newest first,
  each `{"seq", "ts", "event", "message"}`; `limit` is clamped to 1..200. The
  story's `review_feedback`, `parked_reason`, `failure_reason` and
  `last_inconclusive_output_excerpt` (masked, at most 4,000 characters) are
  returned alongside when present.
- `list_plan_stories(plan_name)` — every story of the plan in manifest order,
  each `{"key", "summary", "status", "risk", "dependencies", "blocked_by",
  "pr_url", "parked_reason", "failure_reason", "ready"}`, with `counts` by
  status over the whole plan. `ready` is true for the stories
  `list_ready_stories` returns. At most 500 stories, `truncated: true` when cut;
  the summary and reasons are masked and cut to 300 characters. No brief: use
  `get_story` for that.
- `get_story(plan_name, story_key)` — one story's brief and state:
  `key`, `summary`, `status`, `risk`, `persona`, `dependencies`, `blocked_by`,
  `files`, `pr_url`, `attempts`, `parked_reason`, `failure_reason` and
  `agent_instructions`. The brief is masked and cut to 60,000 characters with
  `agent_instructions_truncated: true` when cut. No log, worktree or pid is returned.
- `get_story_ci(plan_name, story_key)` — the CI result of the story's pull request:
  `available`, `pr_url`, the aggregate `state` (`pass`, `fail`, `pending`,
  `cancelled`, `not_started`, `unreadable` or `none`), and `checks` as `{name, state}` sorted by
  name (at most 100, `truncated: true` when cut). `failure_excerpt` is the masked
  failing-log excerpt, cut to 4,000 characters, and is returned only when the state
  is `fail`. When a failing check has no job log, as CodeQL's does not, the excerpt
  holds that check's findings instead: its annotations as `path:line`, title and
  message, one line each, at most 10, bounded and labelled as data. The branch is always `agent/<story_key>` in the plan's own repository;
  there is no branch, sha, repository or path argument. It reports CI even when
  `merge_ci_gate` is off. A story with no pull request is `{"available": false,
  "reason": "no_pull_request"}`; CI that cannot be read is `{"available": false,
  "reason": "ci_unreadable", "correlation_id"}`.
  A commit the forge has not indexed yet (a read by sha answered `No commit found for
  SHA ... (HTTP 422)`, as right after the merge gate's push) is `pending`, never a pass:
  the merge gate waits for it within the CI budget (`merge_ci_timeout_s`), then takes
  the `ci_timeout` path. Any other failure to read CI, and a read by branch, stays `unreadable`.
  `not_started` means every failing check's job never started (no steps and an
  empty runner name, as when Actions billing is blocked). It is never a pass: the
  merge gate does not merge, nothing goes to CI rework, and the story is parked once
  with `parked_reason` `CI did not start: <reason>` (the check run's first annotation,
  redacted and cut to 200 characters, else `job did not start`; park class
  `ci_not_started`, `park_for_human` only). A later poll that reads pending, pass or a
  real failure takes over exactly as for `CI failed after approval`.
- `list_rule_proposals(team=None, status=None, limit=50)` — the bound namespace's rule proposals, newest first, for the operator. It is host-scoped and refused to remote callers (`REMOTE_HOST_REFUSED`). `status` is `pending`, `refused_guard` or `expired`; `limit` is 1 to 200. Each proposal carries its ids, `status`, `scope`, `target_file`, `category`, `evidence_count`, `reason_tokens`, `model`, `ts`, `rule_text` and `rationale`; both texts are `null` when the draft was refused. A bad argument answers `{"ok": false, "error": "bad_argument"}`; a store without the proposal capability answers `{"ok": true, "available": false, "proposals": []}`.
- `list_repositories()` — the repositories the bound namespace may work with,
  as sorted `host/owner/name` items, each `{"repo", "level", "state"}`. It takes
  no namespace argument. Without `PIPELINE_REPO_LISTING_PLUGIN` the items are
  the distinct repositories of the plans the caller can see, with `level` and
  `state` null; at most 500 items, `truncated: true` when cut. A failing or
  malformed listing returns `{"ok": false, "reason":
  "repositories_unavailable", "correlation_id": ...}`.
- `unblock_story(plan_name, story_key, clear_fields, status=None,
  add_files=None, note=None)` — the MCP form of `python -m pipeline.unpark`.
  Authorized like `set_story_status` (the plan's owner, a delegate or a team approver). Under
  the plan lock it clears the named retry/review fields (only those in
  `pipeline.unpark.UNPARKABLE_FIELDS`), optionally sets `status`, appends
  repo-relative `add_files` to the story's `files`, and appends `note` (up to
  8,000 characters) to `agent_instructions`. It sends one
  `story_unparked_manually` notification and records the caller as the human
  resolution. Changing the brief or files resets plan approval as
  `patch_story` does (`approval_reset` in the result). A busy lock returns
  `skipped: "locked"` with `retry_after_seconds`; a refused value is never
  echoed.
  A story sent to `tests_passed` whose `last_reviewed_sha` is kept will not be
  re-reviewed until its branch moves; clear `last_reviewed_sha` in the same call
  or use `review_story(force=True)`. The result then carries
  `review_hint: "unchanged_since_last_review"`; the hint is not recorded.

The same `human resolution` is recorded automatically, beside the story's
latest overlord ruling, whenever a person acts on a story whose ruling is
still unanswered (`pipeline.triage_outcomes.record_resolution_if_ruled`): when
the scheduler lands a story that `approve_merge` approved, and on a
`mark_story_done` that closes a PR merged
outside the pipeline, with `human_action` `merge_held` and the new status
`done`; and on a `set_story_status` that moves a story off `parked` or
`pr_open`, with `human_action` `park` when the new status is `failed`,
`blocked` or `parked`, `retry` when it is `todo`, `interrupted` or
`changes_requested`, and `other` for any other status. Each ruling is answered
once -- a repeat for the same ruling writes nothing, while a new ruling for the
story is answered again. The record never fails the merge or the status change:
a failed write is logged as a warning and the action still succeeds.

The same rule covers the other operator paths that answer a parked story's
ruling. Each records one `human resolution` for its ruling, and each is a no-op
when no ruling is on record:

| Operator path | `human_action` | Recorded only when |
|---|---|---|
| `patch_story` with a changed `agent_instructions` | `rebrief` (with `brief_changed: true`) | the story is `parked` and the text differs from the stored brief |
| `dispatch_story` that launches | `retry` | the story was `parked`, the launch returned `ok` and was not `skipped` (`new_status` is the status after the launch) |
| `interrupt_story` that stops a running agent | `other` | the story was `parked` (`new_status` `interrupted`) |
| the scheduler lands a story that `approve_merge` approved | `merge_held` | the merge succeeded; any `parked` or `pr_open` origin counts, including a park that did not come from the merge gate (`new_status` `done`). A refused approval records nothing, and `approve_merge` itself records no resolution |
| `record_decision` with `plan_name` and `story_key` | the decision class mapped to an action, otherwise `other` (see below) | the story has a ruling and the record was written |

`unpark` and `unblock_story` record through the unblock itself, as described
above. A repeat unblock against the same ruling writes no second resolution.

A resolution may carry `rationale`: the operator's reasoning from a
`record_decision` call. It is redacted with the decisions stream's secret
redaction (`pipeline.story_evidence.redact`), capped at 500 characters, and
omitted when empty. It never holds file contents, diffs or a brief. `patch_story`
has no reason field, so a rebrief resolution has no `rationale`. An `unblock_story`
`note` is not carried as `rationale`: the existing contract keeps the note's text
out of the decisions stream (`tests/unit/test_triage_outcomes_brief_changed.py`).

**`POST /api/plans/{plan_name}/stories/{story_key}/approve_merge` answers.**
The call records the person's approval and returns; it does not wait for the
merge. The approval is stamped on the head the review graded, the park fields
are cleared, and the scheduler is woken. The answer is:

- `202` with `{"ok": true, "status": "merging", "story_key": ..., "approved_sha": ...}`
  when the approval is recorded. A paused plan also carries `"paused": true`:
  the approval is kept, and nothing lands until the plan is resumed.
- `200` with `{"ok": true, "status": "done", "story_key": ...}` when the story is already done.
- `409` for a refusal, as below. A refusal stamps nothing.

The outcome comes later, from the scheduler. Read the story's status, call
`get_story_events`, or watch for the `merge_approval_voided` event. The
MCP tool takes `wait=true`, which polls until the story lands, the approval is
voided, or the CI budget runs out. The dashboard route does not wait.
A human approval lands in every autonomy mode, dry-run included: dry-run
restricts unattended merges only. A story nobody approved still parks with
reason `dry-run`.

A merge refused at the approval step answers `409` with a fixed body, never the
raw service error (which can carry paths, branch names or command output):

```json
{"detail": {"reason": "ci_failing", "message": "CI is failing on the pull request."}}
```

| `reason` | Message | Cause |
|---|---|---|
| `not_reviewed` | `The story was never approved by review.` | The review verdict is not `APPROVE`. |
| `rebase_failed` | `The branch could not be rebased onto the default branch.` | The rebase onto the default branch failed. |
| `ci_failing` | `CI is failing on the pull request.` | The PR's CI checks failed or were cancelled. |
| `ci_pending` | `CI is still running on the pull request.` | The PR's CI checks are still running. |
| `ci_unreadable` | `CI status could not be read.` | The CI status could not be read from the forge. |
| `acceptance_failed` | `The acceptance checks failed after the rebase.` | The acceptance re-verification failed. |
| `busy` | `The plan is busy; try again in a moment.` | The plan lock was held past `PIPELINE_COMMAND_LOCK_WAIT_SECONDS`. Retriable. |
| `not_mergeable` | `The story cannot be merged in its current state.` | Any other refusal, including a story not in `parked` or `pr_open`. |

The `rebase_failed`, `ci_*` and `acceptance_failed` codes are kept so existing
clients keep parsing them, but this route no longer produces them: the gates run
in the scheduler after the approval is recorded. A gate failure reaches the
person as the `merge_approval_voided` event and, under `wait=true`, as that
reason code.

The raw error is logged server-side at `WARNING` with the plan, story, reason
and correlation id. A missing story answers `404` with the service's
`No such story <key>` detail, and a missing plan answers `404` with
`Not found`. A forbidden result answers `403` as before. This 409 body is an
additive contract change: the 404 answers for missing resources are unchanged.

Plan approval can also be decided from the dashboard. The plan detail header's
**Review** button opens a panel that shows the plan's approval status, its
warnings and whether the stored digest still matches the plan on disk. An
authorized user who logged in through OIDC can **Approve** or **Request
changes**. Each decision is sent with the digest the panel displayed, so it
applies only to the content the reviewer saw; if the plan changed since, the
dashboard refuses with `409` and the panel asks the reviewer to reload.
Unauthenticated sessions and shared-secret sessions cannot decide (see
[docs/specs/PLAN_APPROVAL.md](docs/specs/PLAN_APPROVAL.md) §9).

### Repository read tools

Three read-only tools serve the source of a repository the caller's namespace
may read, from its managed clone. Each takes `repo` as `host/owner/name`,
exactly as `list_repositories` returns it; a value with a scheme, credentials,
whitespace, `..`, a query or an empty value answers `invalid_repository` before
any lookup. The access hook (`PIPELINE_REPO_ACCESS_PLUGIN`, `action` `read`) is
asked before any clone is named: an ungranted repository answers
`repository_access_refused` whether or not a clone is present, and a granted
repository with no clone is cloned on its first read (below). An existing clone is
refreshed by a read that finds it at least a minute old, so repository reads are at
most one minute behind the default branch (see below). Failures return `{"ok": false, "reason": ...}`, never
a filesystem path. Each call writes one host audit record with the tool, the
repository, the outcome and the correlation id; a refusal also leaves the access
hook's own `repo_access_refused` record. No record carries the path, the pattern
or the content.

A granted repository with no clone is cloned once, on its first read, through the
same clone path `save_plan` uses. For a team namespace the clone and the refresh use the team's own forge token, never the operator's; a team without one can clone only public repositories. A later read finds the clone and does not clone
it again; once a minute has passed since the last clone or refresh, it fetches the
default branch and fast-forwards the checkout if the clone is on the default branch,
its tree is clean and the default branch is a fast-forward of it. Any other state is
left as it is. The refresh is bounded to 20 seconds per git command, a read that finds
another refresh running serves the clone as it is, and a failed refresh still answers
the read, logged once as WARNING `repo_read_refresh_failed` with the repository identity
and the error class name. The clone starts only after every check above has passed, so a
refused or off-allow-list repository never triggers one. `repository_not_available`
therefore means the clone could not be made: git failed, or the last attempt failed
less than 60 seconds ago and is not retried yet. A read inside that back-off answers the cause of the last attempt. When the failure
had a known cause, the answer also carries `cause`, one of three fixed values: `clone_access_denied` means the
forge refused the credential, or says the repository does not exist for it (GitHub answers both the same way),
so check that the team's forge token is valid and covers this repository; `clone_timed_out` means git did not
finish in time; `clone_failed` means git ran and failed for any other reason. No `cause` means none is known,
and `repository_access_refused` never carries one. Each failed attempt is logged as one
WARNING (`repo_first_read_clone_failed`) with the repository identity and the
failure's class name, never git's output or a credential. The dashboard's
`/api/workspace/{file,files,search}?repo_url=` routes behave the same way: a first
read clones, and a failed clone answers `repository not cloned yet`.
The `/api/workspace/search` route's `matches` are `path:line:text` lines whose
`path` is relative to the repository root (or to the active workspace root), never
the server's absolute path.

- `read_repository_file(repo, path)` — one UTF-8 text file, as the service's
  `{"ok": true, "path", "content"}`. A path that escapes the clone, including
  through a symlink, is `invalid_path`; a file over 200,000 bytes is
  `file_too_large` and is not read. A path with any component equal to `.git`
  (compared case-insensitively) is `invalid_path` before the filesystem is
  touched; `.gitignore` and `.github` are ordinary paths.
- `list_repository_directory(repo, path="")` — the immediate children of a
  directory as `{"name", "type"}` (`dir` or `file`), sorted by name. `""` is the
  repository root. Nothing recurses. An entry named `.git` (any letter case) is
  never listed; listing a `.git` directory is `invalid_path`.
- `search_repository(repo, pattern)` — grep's basic-regular-expression matches as
  `path:line:text` strings, with `path` relative to the repository root, at most
  200, with `truncated` when cut. `.git` (any letter case, at any depth) and
  binary files are skipped, so no match comes from inside a `.git` directory.
- `repo` is `host/owner/name`. The `https://host/owner/name` form is accepted as
  the same repository, with an optional trailing `/` and an optional `.git`
  suffix; the audit record names the normalised `host/owner/name`. `http://`,
  credentials (`user@`), a query, a fragment or any other malformed value is
  `invalid_repository`.

With no `PIPELINE_REPO_ACCESS_PLUGIN` selected, every allow-listed repository that
has a clone is readable by any caller that can reach these tools. A multi-tenant
deployment must configure the access hook.

Every call counts against `PIPELINE_REPO_READ_PER_MINUTE` per principal, refused
calls included. Past the limit a call answers `{"ok": false, "reason":
"rate_limited", "retry_after_seconds": n}`.

The chat has four tools for the other repositories the team has connected:
`list_repositories`, `read_repository_file`, `list_repository_directory` and
`search_repository`. `list_repositories` is served by `GET /api/repositories`, and
the three read tools by the workspace read routes (`/api/workspace/file`,
`/api/workspace/files` and `/api/workspace/search`) with `repo_url` set to
`https://` followed by the `repo` the model names. Each read goes through the same
access check as above, under the caller's own credential. A plan saved from the chat
still targets the repository the turn names; reading another repository does not
change where `save_plan` writes.

---

## Overlord decision fail-open

`request_decision` (see "MCP tools reference" above) fails open when the
overlord backend errors — a timeout, a crashed CLI, an unparseable reply. The
tool never raises to the calling agent:

- it appends a `<plan>.decisions.json` record with `action: "park_for_human"`
  and `failed_open: true`, whose `summary` is the exception **class name only**
  (`"RuntimeError"` — never the message, traceback, file paths or payload data);
  the record also carries `requested_by` (the acting principal's subject) and
  `routed_to` (`{"owner": <manifest owner or "local-operator">, "delegates":
  [...]}`), the same two fields an escalated ruling gets;
- it notifies the operator with a message ending
  `see decisions log (routed to <owner>)`, naming who the answer now belongs
  to;
- it parks the story with `parked_reason: "overlord failure: <ClassName>"`;
- it returns the single-line message `decision escalated to human: story parked,
  see decisions log` — a plain `str`, not the usual ruling `dict`, so callers
  must handle both return types.

Both the decisions append and the park transition are individually guarded, so
a persistence failure or an already-parked story cannot crash the tool. The
dashboard's `POST /api/plans/{plan_name}/stories/{story_key}/decisions` route
surfaces the message as `{"ok": false, "action": "park_for_human", "message":
...}` instead of 500ing.

---

## Overlord scenario check

`python -m pipeline.overlord_scenarios` asks the overlord the known-answer cases in `tests/overlord_scenarios/` and reports which pass. It is read-only and never changes a story or a plan.

- `provider` and `model` are what `resolve_role("overlord", ...)` resolves in the checking process; `registry_path` is the registry file it read. The table prints them first as `overlord: <provider>/<model> (registry: <path>)`.
- `--json` prints `{"provider", "model", "registry_path", "runs", "results": [...]}`. Each row has `id`, `kind`, `answers`, `rationales` (parallel to `answers`, redacted, cut to 500 characters, `""` for a failed or unparsed run) and `passed`.
- `--json-rows` prints the earlier format, the bare list of rows.
- `--show-rationale` prints the rationale under each run that did not pass.
- `--expect-model <provider>/<model>` exits 2 without calling the model when the resolved pair differs.
- Exit codes: 0 all pass, 1 a case failed or an input was invalid, 2 `--expect-model` mismatch.

## Review-verdict binding at merge

An `APPROVE` verdict records *which* commit was reviewed: `review_story` captures
the story-branch head before the reviewer runs and stores it as the story's
`review_verdict_sha` (see `pipeline/review_verdict_binding.py`). Both merge paths
now consume it. `pipeline/review_merge_binding.py::check(story, branch_head_sha)`
is pure and denies by default, returning `{"ok": bool, "reason": str}`: it is ok
only when `review_verdict` is exactly `APPROVE` *and* `review_verdict_sha` is a
non-empty `str` equal to `branch_head_sha`. A missing key, `None`, an empty
string, a non-string value, an unavailable branch head or any mismatch is
refused.

`approve_merge` and the scheduler's merge adjudication both probe the remote
branch tip (`git rev-parse` after fetch) and call `check`: `approve_merge`
before it stamps the approval, and the scheduler before it rebases or pushes, so
a commit pushed after the review - agent rework or a human push - can no longer
merge on the earlier approval. Both also
require the story worktree's local HEAD to equal the reviewed sha and the
worktree to have no uncommitted tracked changes (`agent.log` ignored), so a
local-only commit (such as a wall-clock-timeout WIP commit) or an uncommitted
edit is refused before the pre-rebase checkpoint could publish it; a missing
worktree falls back to the remote check. On denial
the merge is refused with an error naming both short shas and telling the caller
to `re-run review_story`; one audit record `merge.review_binding_denied` is
appended with identifiers only (`plan`, `story`, `review_verdict_sha`,
`branch_head_sha`) and no diff or feedback text. On the scheduler path the
story is parked rather than retried, since no retry can re-earn a review.

The pipeline's *own* post-review commits are expected, not denied. The
merge-gate pre-rebase checkpoint commit and its rebase/force-push move the head
by design, so the verdict is re-bound to the newly pushed head at that commit
point (`rebind_after_pipeline_push`). A re-bind only ever moves an existing
`APPROVE` to a head the pipeline itself pushed; it can never manufacture
approval, and the check always runs first, so a human push is refused before any
re-bind could bless it.

A `parked` story that has a `pr_url` is also checked on each advance: when the
forge reports its pull request as merged, the story is completed on that
advance exactly as a pipeline merge completes it (`done`, worktree and branch
removed, dependants unblocked) and a `story_merged_outside_pipeline`
notification says so. This is how a story parked because the pipeline's access
grant does not allow merging finishes after a person merges its pull request on
the forge. An open, closed-unmerged or unreadable pull request leaves the story
parked with its reason intact, and the forge is asked about a given story at
most once every 60 seconds.

---

## Status lifecycle

```
todo ──dispatch──► in_progress ──tests+lint pass──► (review) ──► pr_open ──merge?──► done
   ▲                     │   │                       │                  └park──► parked
   │                     │   └──tests/lint fail──► failed └─REQUEST_CHANGES─► changes_requested
   │                     └──usage gate trips──► interrupted ──dispatch (resume)──┘   │
   ├──────────────────────────── redispatch (rework, w/ feedback) ─────────────────┘
   └─ rework budget exhausted ─► parked
```

`interrupted` is distinct from `failed`: it means the agent was stopped (by
`interrupt_story`, e.g. the usage gate) with its work checkpointed, not that
it produced a bad result. `dispatch_story` treats it the same as `todo` —
deps-satisfied and ready — but resumes the existing worktree instead of
creating a new one.

`changes_requested` is likewise dispatch-eligible: the reviewer's feedback is
stored on the story and `advance_pipeline` redispatches it (resuming its
worktree) with that feedback in the prompt, so it reworks in place. After
`PIPELINE_REWORK_MAX_ATTEMPTS` rejections it is `parked` for human review
instead of cycling forever. An `APPROVE` clears the stored feedback and counter.

State lives in `~/.claude/plans/<plan>.manifest.json` (one entry per story).
Checkpoint history lives in `~/.claude/plans/<plan>.<story>.journal.json`.

---

## Monitoring dashboard

`dashboard.py` is a small, **read-only** FastAPI app for watching the
lifecycle above without polling MCP tools by hand. It only reads the files
already described in this doc (`<plan>.manifest.json`,
`<plan>.notifications.log`, `<plan>.decisions.json`) — it never dispatches,
advances, or mutates anything, so it carries none of the pipeline's risk
surface and can be left running indefinitely.

```bash
cd ~/.claude/mcp-servers/pipeline
pip install -r requirements-dashboard.txt   # one-time: fastapi + uvicorn
scripts/dashboard.sh start                 # http://127.0.0.1:8000
```

`scripts/dashboard.sh` runs `uvicorn dashboard:app` detached in its own
session, records the pid to `.dashboard.<port>.pid`, and logs to `dashboard.log`
(both in the repo root, gitignored). Subcommands:

| Command | Effect |
|---|---|
| `scripts/dashboard.sh start` | Launch in the background; refuse if already running. |
| `scripts/dashboard.sh stop` | SIGTERM the recorded pid (escalates to SIGKILL), then remove the pid file. Clean no-op if not running. |
| `scripts/dashboard.sh restart` | `stop` then `start`. |
| `scripts/dashboard.sh status` | Print `running, pid N, http://host:port` (exit 0) or `not running` (exit 1). |

Host/port are env-configurable: `DASHBOARD_HOST` (default `127.0.0.1`),
`DASHBOARD_PORT` (default `8000`). Set `DASHBOARD_RELOAD=1` to pass `--reload`
to uvicorn (dev only — `stop` signals the whole process group so the reloader
and its worker both die). **Stopping the dashboard:** `scripts/dashboard.sh stop`.

On launch the dashboard opens on a **Fleet Overview** landing page that
aggregates every plan on disk. From there you drill into any plan to see
its kanban board.

### Per-plan kanban

Per plan: a kanban board of stories by `status` (click a card for the
modal — persona / model / risk / worktree / PR / attempt counts / errors,
the tail of the per-story log, and a checkpoint journal timeline). Polls
every 4s; honors `PLAN_DIR` the same way the MCP server does.

A **usage-gate banner** across the top reads `USAGE_STATE_PATH` (`/api/usage`)
and shows the current session/week %. If the gate goes **blind** — the usage
probe has been unparseable past the staleness window, so it's failing *open*
and spend is unguarded (see below) — the banner turns red and names the blind
duration / failure count, so a silent CLI-output change can't quietly disable
the cost gate.

### Observability surfaces

- **Fleet Overview landing page.** The first thing you see. Loads
  `/api/plans` and `/api/dispatch_health` and renders a single page with
  every plan's done/total, a per-plan "paused" tag, a fleet-wide status
  breakdown bar, and the headline escalation / success rates from
  `/api/dispatch_health`.
- **Acceptance-stratified escalation / success rates.** `/api/dispatch_health`
  splits its rollup into `with_acceptance` (the harness-owned acceptance
  oracle path) and `without_acceptance` and reports `escalation_rate` and
  `success_rate` per slice. The Overview surfaces both side-by-side so you
  can see whether the acceptance fixture is paying off in production vs.
  the ordinary TDD slice.
- **Aggregate attempt / failure metrics.** `/api/dispatch_health` totals
  exposes fleet-wide `dispatch_attempts`, `rework_attempts`,
  `merge_attempts`, a `failure_reasons` histogram, and a `by_backend`
  count alongside the existing rates. The Overview renders the attempt
  totals and the failure-reason histogram; the per-story modal renders
  the same numbers per story.
- **Per-story log tail.** Each story modal fetches
  `/api/plans/{plan}/stories/{key}/log` and appends the tail inline below
  the story metadata, so you can see the most recent agent output without
  tailing the file by hand.
- **Local review transcript (`review.log`).** When a story is reviewed on
  the `local` backend, `OllamaDriver._review_loop` appends each review
  cycle (tool calls, results, final verdict) to `review.log` in the
  story's worktree, alongside `agent.log` — best-effort (never breaks the
  review if the write fails), so a local reviewer that returns an
  inconclusive `UNKNOWN` verdict is still debuggable after the fact.
- **Checkpoint journal timeline viewer.** Each story modal also fetches
  `/api/plans/{plan}/stories/{key}/journal` and renders the
  `<plan>.<story>.journal.json` entries as a vertical timeline, so you
  can see what progress has been recorded and when.
- **Tech-lead checklist + scratchpad (Tier 0 progress).** For a story run
  under guided decomposition, the modal fetches
  `/api/plans/{plan}/stories/{key}/checklist` and renders the worktree's
  `.agent_plan.md` (the tech-lead's ordered checklist) and
  `.agent_scratchpad.md` (the executor's running state) read-only, so you
  can watch how far through the plan the local agent has worked. A story not
  run with guided decomposition gets an empty state.
- **Backend and escalated badges + filters.** Cards carry a `claude`
  backend badge when the story's `backend` is non-local and an `escalated`
  badge when it was escalated. The board exposes matching multi-select
  filter chips for `backend` and `escalated` (alongside the existing
  persona / risk filters and the column-level status filter), so a card
  only shows up if it matches all active filters.
- **Story age / staleness indicators.** Cards derive an `ageLabel` from the
  server-supplied `last_activity` (e.g. "12m", "3h"). `in_progress` stories
  older than the staleness window get a `stale` class so wedged agents are
  visible at a glance.
- **URL deep-linking.** The selected plan and every active filter are
  encoded into the URL hash (e.g.
  `#plan=PLAN&status=todo,in_progress&persona=engineer&escalated=yes`).
  The hash is read on load and replayed on `hashchange`, so back/forward
  and shared links restore the same view without a server round-trip.
- **Light / dark theme toggle.** A `theme-toggle` button in the header
  flips between dark (default) and light themes by setting
  `data-theme` on `<html>`. The choice is persisted in `localStorage` and
  re-applied on the next load.
- **Plan sidebar: newest-first sort + archive/dismiss.** `/api/plans`
  sorts by each manifest's file mtime, descending, so active work never
  gets buried below a long-finished plan that happens to sort earlier
  alphabetically. A plan can be dismissed from the default view (a
  "Dismiss" button per sidebar row) without touching its manifest — the
  archived set lives in a dashboard-owned `.dashboard_ui_state.json`
  sidecar file in `PLAN_DIR`, so this is purely a view preference, fully
  reversible via the "Show dismissed plans" toggle at the bottom of the
  sidebar.

The story modal also shows a **Diff** section: a manual snapshot of the
agent's worktree against its fork point, including uncommitted and untracked
files. It is read-only and never polls.

---

## Patch review & apply (WAP-9/WAP-10)

The chat model may PROPOSE a unified diff against a stuck story's
worktree; only the ui-origin-authenticated human may review and APPLY it.
All three routes are gated by `X-Pipeline-Origin`: review and apply are
UI-only, while propose is also chat-reachable by design (the chat tool
`propose_patch` drives it):

| Route | Origin | Effect |
|---|---|---|
| `POST /api/worktree/patch/propose` | `chat` or `ui` | Validate + store the proposed diff server-side; mint a `wp-` patch id and an HMAC confirmation token bound to `patch_id` + `diff_hash`. The token is withheld from chat-origin callers (the human must supply it). |
| `GET /api/worktree/patch/{patch_id}` | `ui` only | Return the full stored record for human review — `diff_text`, `paths`, `added_lines`, `status`, timestamps and the `confirmation_token` (re-derived via `worktree_patch.confirmation_token_for`). Read-only; responds `Cache-Control: no-store` because the body carries a live credential. Unknown/expired ids are `404 "no such patch"`. |
| `POST /api/worktree/patch/{patch_id}/apply` | `ui` only | Apply the SERVER-STORED record. The body is `ApplyPatchRequest` — exactly one field, `confirmation_token: str` — so a forged `unified_diff` in the body is inert: the diff applied is always the stored record, never anything the caller sends. Engine refusals map to `HTTPException(result["status_code"], result["error"])` (wrong token `403`, active story `409`, already applied `409`); a failed apply leaves the record pending and retryable. |

Neither new route is registered as a chat tool, and a `k-`-prefixed key is not a
credential anywhere: a `k-`-prefixed key
on any of these routes is `401` like anywhere else.

Refused review/apply requests are logged by `app.dashboard` with identifiers only -- route, truncated `patch_id`, an origin class (`absent`/`chat`/`ui`/`other`), and for engine refusals the plan, story, status code and error string. An origin refusal or a wrong token logs at `WARNING`; not-found and other refusals at `INFO`. Tokens, request bodies, diff content and raw header values are never logged.
---

## Notifications: plan_completed and the outbound e-mail channel

Two externally visible behaviours sit on top of the notification bus
described above: a plan-completion notice and an opt-in outbound e-mail
channel.

**`plan_completed` notification.** When every story in a plan reaches `done`,
the pipeline emits one `plan_completed` notification whose message is the
plan summary (`pipeline/plan_completion.py`, called from the scheduler tick
after a story transition). It fires exactly once per plan: the once-only
guard is the `<plan>.plan_completed` marker file in `PLAN_DIR`
(`~/.claude/plans` by default). The marker is written only after the
notification has been emitted, so a failed emission is retried by a later
tick instead of being lost; once the marker exists the plan stays all-done
but no second notification is ever emitted. The same summary is also written to `<plan>.report.md` in `PLAN_DIR` as a durable per-plan report (best effort: a write failure is logged and never blocks the notification). The notification history and the plan-completion record (the once-only mark and the report) are kept in the plan's namespace: the one bound when the event is made, so a team namespace's plan reads and writes only its own rows.

**Story links.** A story-level notification (`story_parked`, `dispatch_failed`,
`tests_failed`, `agent_gave_up`, `story_stalled`, `merge_conflict_rework`,
`story_comment_guidance`) carries a direct link, and the Slack and e-mail channels append it as a final
`Open: <link>` line. The link is `{origin}{path}?plan=<plan>&story=<story key>`
(both URL-quoted), built in `pipeline/notification_links.py`. The origin is
`PIPELINE_DASHBOARD_PUBLIC_URL` (a bare `https` origin, as for the approval
review link); `PIPELINE_STORY_LINK_PATH` (default `/`) is the path, validated
like `PIPELINE_APPROVAL_LINK_PATH`: a plain absolute path with no scheme,
query, `..` or empty segment. Both are read on every call. When the origin is
unset, or either value is invalid, the link is omitted (an invalid value logs
one warning naming the variable, never the value) and the notification is sent
without the `Open:` line. Plan-level events carry no story link; plan-approval
notices keep their review link inside the message. `default_branch_red` and `trigger_stopped` (plan-level) and `story_comment_guidance` (story-level) are sent by the enterprise forge-trigger runner (enterprise ADR 0017); core only labels them.

**`rule_proposed` notification (ADR 0018, decision 14).** After the daily rule-proposal batch's delivery step (`pipeline/rule_proposal_batch.py`), each team the batch ran for gets at most one `rule_proposed` notice a day, when it has pending proposals not yet announced and the last notice is at least 24 hours old. It is plan-level, is attributed to the plan of the newest evidence signal still stored, and its message carries only the count (`N proposed rule(s) are waiting for a team leader`): never a rule text, a lesson statement, a file name or an excerpt. Proposals stored within 24 hours of the last notice are announced by a later run that is past that window; a team whose evidence signals have all been pruned gets no notice that run and keeps its last-notice time.

**Outbox sink.** `pipeline.notification_outbox.outbox_sink` enqueues selected
notifications on a per-plan `<plan>.outbox.jsonl` queue in `PLAN_DIR`
(one JSON line per queued record). It is **not** a bus subscriber: the
notifier enqueues the outbox entry before it publishes — `_notify_user` calls
`outbox_sink` itself, on the caller's thread, through the process's shared
record store (`_store.records().append_outbox(DEFAULT_NAMESPACE, plan,
channel, record)`), and only then publishes the event on the bus. Because the
append runs on the caller's thread with the process's shared store, an append
made while the caller holds `transaction(namespace, plan)` is inside that
transaction (ADR 0012 decision 9). The practical consequences are: a broker
outage cannot lose an outbox entry (the queue is written before the publish is
attempted), and a crash after the enqueue and before the publish loses only
the transport event — the reconcile sweep recovers the lost wake-up (ADR 0011)
and never the outbox entry, which is already durable.

The queue is disabled by default; set
`PIPELINE_NOTIFY_OUTBOX_ENABLED=1` to opt in. An event allowlist decides
which notifications are spooled at write time:
`PIPELINE_NOTIFY_OUTBOX_EVENTS` is a comma-separated list of structured
event names (default `plan_completed,story_parked,dispatch_failed,tests_failed,agent_gave_up`); a notification whose event is not in
the allowlist — a `story_done` notice, say — is never spooled on the legacy
queue and therefore never e-mailed. The allowlist gates the legacy channel
only: when a notification config file exists, the routing config selects the
per-instance queues instead, and an event outside the allowlist that a route
delivers is still enqueued for that instance. One channel's failure is logged
by error type only and never stops the other channels.

**Delivery happens in the scheduler tick's drain phase, not inline in the
notification path.** Each scheduler tick runs a drain phase
(`pipeline.notification_outbox.drain_outbox`, wired from
`pipeline.scheduler_daemon.run_once`) that reads every plan's outbox queue from the store
(with the file store, the `<plan>.outbox.jsonl` file) and
hands each queued record to
`pipeline.notification_email.send_notification_email`, an SMTP sender. The
drain is bounded: the scheduler joins its drain worker for at most 120s
(`PIPELINE_DRAIN_JOIN_TIMEOUT_SECONDS`), abandons a wedged worker and
continues the tick, and the next tick skips its own drain while that worker
is still alive so two drainers never race the outbox merge. This is sink
rule 2 ("No inline network I/O"): posting to an external service
inside the notification path would block the sequential pipeline tick, so
the spooling sink performs no network I/O at all and only the scheduler's
drain pays that cost, on its own schedule. A record the sender accepts is
removed from the spool; a record it rejects — or that makes the sender raise
— is retained verbatim for the next drain, so a transient SMTP outage delays
delivery instead of losing the notification. A record older than seven days is
dropped at drain time instead of being sent, with one WARNING that names only
the outbox file, so a recovered channel does not flush a stale backlog.

**Configuration** (all opt-in; the outbox spool and the e-mail send are
disabled by default):

| Variable | Default | Effect |
| --- | --- | --- |
| `PIPELINE_NOTIFY_OUTBOX_ENABLED` | `false` | Enables the per-plan `<plan>.outbox.jsonl` spool; only the exact string `1` turns it on |
| `PIPELINE_NOTIFY_OUTBOX_EVENTS` | `plan_completed,story_parked,dispatch_failed,tests_failed,agent_gave_up` | Comma-separated event allowlist applied when spooling |
| `PIPELINE_NOTIFY_EMAIL_HOST` | unset (empty) | SMTP relay host, e.g. `smtp.example.com`; required for a send |
| `PIPELINE_NOTIFY_EMAIL_PORT` | `587` | SMTP relay port (submission) |
| `PIPELINE_NOTIFY_EMAIL_ENABLED` | `0` | Master gate for the e-mail send; must be set to exactly `1` — any other value (`true`, `yes`, `0`, unset) silently skips the send and leaves records retained in the outbox |
| `PIPELINE_NOTIFY_EMAIL_USER` | unset (empty) | SMTP account name, e.g. `you@example.com` |
| `PIPELINE_NOTIFY_EMAIL_PASSWORD` | unset (empty) | SMTP credential — use a provider app-password, never a primary account password. Routed-channel instances can instead name a `password_ref` resolved through the "Credentials (operator-supplied provider)" seam |
| `PIPELINE_NOTIFY_EMAIL_FROM` | unset (empty) | Envelope From address; falls back to the username |
| `PIPELINE_NOTIFY_EMAIL_TO` | unset (empty) | Recipient of notification e-mails |
| `PIPELINE_NOTIFY_EMAIL_TIMEOUT` | `20` | SMTP socket timeout in seconds; must be numeric or the send fails closed |
| `PIPELINE_NOTIFY_SMTP_ALLOW_PRIVATE_HOSTS` | unset (empty) | Comma-separated exact hostnames or IP literals the operator allows to resolve to an internal address (for example a relay container such as `postfix`). Unset or empty means no SMTP host may be internal. See "SMTP host guard" below |

**SMTP host guard.** Before connecting, every SMTP host is resolved and must
resolve only to public addresses; the judgement is the same one the webhook
channel uses (`app/outbound_guard.py`). A host that does not resolve, or any
of whose addresses is loopback, private, link-local, or otherwise non-public
(including `localhost`, `*.localhost`, and literal IPs), is refused: the send
returns `REJECTED` with reason `smtp_host_not_public`, no connection is opened,
and the log names the channel and that reason only, never the host or address.
`PIPELINE_NOTIFY_SMTP_ALLOW_PRIVATE_HOSTS` is the operator opt-in. Its entries
are case-folded and a trailing dot is ignored; blank or malformed entries are
dropped with one WARNING that names the variable. It is read from the process
environment only, never from a settings layer, so a tenant cannot set it. A
listed host may resolve to an internal address and is still resolved and
connected to by the resolved address. The connection is pinned to that address,
and TLS still verifies the configured host name, so STARTTLS certificate
checks are unchanged.

The subject line is derived from the record's structured event —
`record["payload"]["event"]` (`pipeline/notification_email.py:136`). Labelled
events render a readable subject: a `plan_completed` event renders
`[pipeline] plan complete: <plan>`; a `story_parked` event renders
`[pipeline] story parked: <plan>/<story_key>`; a `dispatch_failed`,
`tests_failed`, or `agent_gave_up` event renders `[pipeline] story failed:
<plan>/<story_key>`; a `story_stalled` event renders
`[pipeline] story stalled: <plan>/<story_key>`; a `merge_conflict_rework` event
renders `[pipeline] merge rework: <plan>/<story_key>`; and a `usage_paused` or
`usage_resumed` event renders `[pipeline] usage paused: <plan>` or
`[pipeline] usage resumed: <plan>`. Any OTHER present event renders a subject
derived from its own name (`my_event` renders `[pipeline] my event: ...`), so a
newly routed event never looks like plan completion. The story key is read from
the record's top-level `story_key`, falling back to `payload.story_key`; when
neither is present the `/<story_key>` suffix is omitted. Only a record with no
`event` key at all (spooled before the event stamp) keeps the legacy
`[pipeline] plan complete: <plan>` subject, so those records still render
identically. A record whose `event` is present but `None`, empty or blank (a
notice emitted without an event) renders `[pipeline] notice:
<plan>/<story_key>`, with the `/<story_key>` suffix omitted when there is no
story key; it never renders as plan completion. STARTTLS with
mandatory certificate verification is always on
(`pipeline/notification_email.py:176`–177); there is no subject or TLS toggle
to configure.

A failed send never drops a record younger than seven days: the drain rewrites
the spool atomically and keeps every record the sender did not accept, so
delivery is at-least-once within that age; older records are dropped at drain
time (see Outbox sink above). The e-mail sender fails closed on partial
configuration (missing host, recipient, or sender) and logs the missing
variable names, never their values.

### Which events are e-mailed by default

The default allowlist is
`plan_completed,story_parked,dispatch_failed,tests_failed,agent_gave_up` —
a comma-separated list with no spaces, so an operator can add or remove
events by editing `PIPELINE_NOTIFY_OUTBOX_EVENTS`. It contains only the
events that mean a human is needed:

- `plan_completed` — every story in the plan is done.
- `story_parked` — a story parked and needs a human.
- `dispatch_failed` / `tests_failed` / `agent_gave_up` — a story failed.

Healthy-progress events such as `story_merged` are deliberately NOT in the
default: they are routine and would only add noise. Because the allowlist is
comma-separated, an operator who wants merge notices by e-mail can add
`story_merged` to the value; an operator who does not want parked-story
mail can remove `story_parked`. A notification emitted without a structured
`event` at all is never spooled, whatever its message says.

### Notification routing

Without a config file, notifications behave exactly as described above
(e-mail via the environment variables and the legacy outbox). A JSON config
file turns on per-team routing to named channel instances.

**Where the file lives.** `PLAN_DIR/notifications.json`, or the path in
`PIPELINE_NOTIFY_CONFIG_PATH`. The file is read on each spool and each drain
tick, so an edit takes effect on the next event or tick. It is limited to
256 KiB and duplicate keys are rejected.

**Schema (version 1).** `instances` maps an instance name to its settings
(`type` plus type-specific keys); `routes` is an ordered list of
`{name, match: {plan: <glob>, owner: <glob>}, deliver: [{events: [...], to: [instances]}]}`.
`events` holds event names or `"*"`; `match.owner` is optional.

**Audiences and principals.** An instance may carry an optional `principal`
(any channel type): the subject of the person who owns it (non-empty, at most
255 characters, no control characters). It is not a channel setting and is
never sent to the channel type. A deliver entry may carry `audience`, a list
drawn from `plan_owner` and `plan_approvers`, instead of or as well as `to`
(an entry needs at least one). With `audience` only, every instance whose
principal is in the audience receives the event. With both, only the `to`
instances whose principal is in the audience do (the intersection), so a
person's own instances get just the events they chose, for plans where they
are in the audience; an instance in `to` with no principal is never delivered
by such an entry. Without a plugin `plan_owner` is the plan's owner and
`plan_approvers` is empty. `PIPELINE_AUDIENCE_PLUGIN` supplies the members
(see Plugins); a plugin that fails or returns anything but a set of strings
resolves that audience to nobody. Unknown audience names are refused at load.

**Team, org and team/repo routes.** A `notification_routes` value set on a
team, org or team/repo settings layer is applied at spool time for that plan:
the plan's resolved value is merged after the file's routes, so a file route
that matches still wins. The drain covers every namespace, each under its own
binding, using the file's instances plus the instances that namespace's layer
values define; an instance name that two layers define with different settings
is not delivered through and is logged by namespace and name only.

Worked example: team A gets plan completions by e-mail and parked/failed
stories in Slack; team B gets everything by e-mail and nothing in Slack.

```json
{
  "version": 1,
  "instances": {
    "team-a-mail": {"type": "email", "host": "smtp.example.com", "port": 587,
                    "user": "notifier", "from": "pipeline@example.com",
                    "to": ["team-a@example.com"], "password_env": "TEAM_A_SMTP_PASSWORD"},
    "team-a-slack": {"type": "slack", "webhook_url_env": "TEAM_A_SLACK_WEBHOOK"},
    "team-b-mail": {"type": "email", "host": "smtp.example.com", "port": 587,
                    "user": "notifier", "from": "pipeline@example.com",
                    "to": ["team-b@example.com"], "password_env": "TEAM_B_SMTP_PASSWORD"}
  },
  "routes": [
    {"name": "team-a", "match": {"plan": "team-a-*"}, "deliver": [
      {"events": ["plan_completed"], "to": ["team-a-mail"]},
      {"events": ["story_parked", "dispatch_failed", "tests_failed", "agent_gave_up"],
       "to": ["team-a-slack"]}]},
    {"name": "team-b", "match": {"plan": "team-b-*"}, "deliver": [
      {"events": ["*"], "to": ["team-b-mail"]}]}
  ]
}
```

On a shared server, scope a route to one plan owner by adding an `owner`
glob next to `plan`. This route sends a plan's `decision` and
`overlord_failure` events to Alice's channel instance, and only for plans her
manifest names as owned by her:

```json
{
  "version": 1,
  "instances": {
    "alice-slack": {"type": "slack", "webhook_url_env": "ALICE_SLACK_WEBHOOK"}
  },
  "routes": [
    {"name": "alice-owned-plans",
     "match": {"plan": "*", "owner": "alice@example.com"},
     "deliver": [{"events": ["decision", "overlord_failure"], "to": ["alice-slack"]}]}
  ]
}
```

Rules:

- **First match wins.** The first route whose `match.plan` glob matches the
  plan name decides; later routes are not consulted. Within it, the targets
  are the union of every `deliver` entry listing the event or `"*"`.
- **Deny by default.** An event the winning route does not list goes
  nowhere, and a plan no route matches receives nothing from this file.
- **Secrets are references.** A setting named `<x>_env` holds the NAME of an
  environment variable, read at send time. `password_ref` and `webhook_url_ref`
  name a credential reference resolved through the credentials seam (see
  "Credentials (operator-supplied provider)") instead of an ambient environment
  variable; each is mutually exclusive with its `<x>_env` counterpart, and a
  channel instance must name one form or the other where the setting is
  required (the Slack webhook). A setting named like a secret
  (`password`, `token`, `webhook_url`, `secret`, `api_key`) that holds the
  value inline is rejected at load.
- **Fail closed.** A broken file (bad JSON, unknown type, unknown instance,
  inline secret) delivers nothing and logs an ERROR; it never falls back to
  the legacy e-mail path.
- **The routes are the event allowlist.** When a config file is present,
  `PIPELINE_NOTIFY_OUTBOX_EVENTS` no longer applies; only events a route
  lists are delivered.
- **`match.owner` is optional.** A route that carries an `owner` glob matches
  only when BOTH the `plan` and `owner` globs match, compared with
  `fnmatch.fnmatchcase`. The owner is the plan manifest's `owner` field; a
  plan whose manifest names no owner (or cannot be read) never matches an
  `owner` glob — deny by default. A route without `owner` matches any owner,
  exactly as it did before the key existed. `owner`, when present, must be a
  non-empty string; every other `match` key is rejected at load.

**The `webhook` type.** A general outbound channel that POSTs a signed JSON
notice to your own automation (n8n, a Teams workflow, PagerDuty, a home
server). Settings (a closed set; unknown keys are refused, and there are no
`*_env` variants): `type`, `url_ref` (required), `secret_ref` (required) and
`timeout` (optional, 1 to 30 seconds, default 10). `url_ref` and `secret_ref`
are credential references resolved at send time; the URL is a credential.

The resolved URL is checked by the same outbound guard as model endpoints and
OIDC: it must be `https`, carry no userinfo or fragment, and name a host that
is neither an IP literal nor `localhost`. Only globally routable addresses are
allowed (a host resolving to any private, loopback, link-local, shared
`100.64.0.0/10` or tunnelled-IPv4 address is refused), and the connection is
pinned to the validated address, so a name that re-resolves inward at connect
time is never reached. A refused URL is rejected (`url_refused`), not retried.
Redirects are never followed: a 3xx is rejected. Status mapping: 2xx delivered;
408, 429 and 5xx retried (honouring `Retry-After`); other 4xx rejected. A webhook's backoff after 429/5xx applies only to that team's channel.

The body is compact JSON with sorted keys: `version` (1), `event`, `plan`,
`story_key`, `subject`, `body`, `link` and `sent_at` (UTC ISO-8601). Headers:
`X-Fagan-Timestamp` (unix seconds), `X-Fagan-Signature`
(`sha256=` plus the hex HMAC-SHA256 of `timestamp + "." + body` keyed by the
secret) and `User-Agent: fagan-notify/1`. Verify on the receiving side:

```python
import hashlib, hmac
def verify(secret: bytes, headers, raw_body: bytes) -> bool:
    msg = headers["X-Fagan-Timestamp"].encode() + b"." + raw_body
    expected = "sha256=" + hmac.new(secret, msg, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, headers["X-Fagan-Signature"])
```

Also reject a timestamp older than a few minutes to stop replays.

Each instance has its own queue, `<plan>.outbox.<instance>.jsonl`, drained
on the scheduler tick after the legacy e-mail outbox. The two drains run in
the same bounded worker, each isolated from the other's failure.

### Adding a channel type

A channel type is a class registered with `register_channel_type` (see
`pipeline/notification_channels.py`). The built-in types live in `pipeline/`;
an operator can register additional types from a module listed in
`PIPELINE_CHANNEL_PLUGINS` (see the "Plugins (operator-supplied adapters)" section):

- `type_name` — lowercase identifier (`[a-z][a-z0-9_]{0,31}`) used as
  `"type"` in an instance's settings; registering a duplicate raises.
- `from_settings(instance_name, settings, env)` — classmethod that validates
  the settings and returns an instance with `name`, `outbox_suffix` and
  `send`. It raises `ChannelConfigError` for bad settings and resolves
  secrets from `env` via the `<x>_env` names, or through the credentials seam
  via the `<x>_ref` names (see "Credentials (operator-supplied provider)").
  Messages name the instance and setting key only.
- `send(record) -> DeliveryResult` — delivers one spooled record.

`DeliveryStatus` semantics: `DELIVERED` retires the record from this
instance's queue; `RETRY` keeps it queued while the instance backs off;
`REJECTED` is a permanent failure — the record is dropped with one ERROR log
so a revoked webhook cannot block its queue forever.

A `RETRY` (or a raising `send`) opens a per-instance circuit breaker: the
instance is not tried again until an exponentially growing delay has passed
(base 60 s, doubling per consecutive failure, ceiling 3600 s). A
`retry_after_seconds` on the result is honoured when it is longer than the
computed delay, up to the same 3600 s ceiling. Attempts made while the
instance is backing off return `RETRY`'s `False` without calling `send`, so
the record stays queued; `DELIVERED` or `REJECTED` clears the state. The
breaker is in memory, per process: a daemon restart starts from zero.

There is one queue per instance, so each instance retries independently and
a record is never resent to an instance that already accepted it.

`send` must never raise (a raise is treated as `RETRY` and logged by
exception type only) and must never log a payload, recipient, URL or
credential. `DeliveryResult.reason` is a short fixed token, never exception
text.

### Slack channel type

`"type": "slack"` posts each record to a Slack incoming webhook
(`pipeline/notification_slack.py`).

| Setting | Required | Default | Meaning |
|---|---|---|---|
| `webhook_url_env` | one of | — | NAME of the environment variable holding the webhook URL; read at send time |
| `webhook_url_ref` | one of | — | A credential reference resolved through the credentials seam instead of `webhook_url_env`; exactly one of the two is required, and each is mutually exclusive with the other — see "Credentials (operator-supplied provider)" |
| `timeout` | no | `20` | Request timeout in seconds; must be > 0 |

> **Warning:** the webhook URL is a secret; reference it by env var name.
> An inline `webhook_url` is rejected at load, and the URL is never logged
> or returned in a result.

Delivery outcomes: 2xx is `DELIVERED`; HTTP 429 is `RETRY` (with
`retry_after_seconds` when `Retry-After` is a non-negative number); 5xx,
timeouts, DNS and connection errors are `RETRY`; any other 4xx (revoked or
malformed webhook) is `REJECTED` with reason `http_4xx`. An unset variable or
a URL that is not `https` is `RETRY` with reason `misconfigured` and one ERROR
log naming the variable only, so fixing the environment recovers the queue.
Redirects are never followed. Text escapes `&`, `<` and `>` and is capped at
3000 characters with a `[... truncated ...]` marker.

### Usage-gate events

The usage poller emits two notification events when the spend gate changes
state, so a pause is never silent:

- `usage_paused` — the gate tripped: dispatch is paused and running agents are
  interrupted. The message names the window that tripped (session or week),
  both percentages, and the reset text when the probe reported one.
- `usage_resumed` — usage fell back below the resume thresholds and dispatch is
  running again. The message states both percentages.

Each transition is announced exactly once: the last announced value is
persisted in `usage_announced.json` next to the usage state file, so repeated
polls in the same state stay quiet and a poller restart does not re-announce.
A missing or corrupt announced-file reads as "not paused", so the first pause
is always announced.

Neither event is in the default e-mail allowlist (see "Which events are
e-mailed by default" above), because a pause is routine back-pressure rather
than a call for a human. To route them, add a `deliver` entry to
`notifications.json` whose `events` list names them — for example
`{"events": ["usage_paused", "usage_resumed"], "to": ["team-a-mail"]}` — or add
them to `PIPELINE_NOTIFY_OUTBOX_EVENTS` for the legacy outbox.

A stale-tick livelock is announced by `tick_livelock`. When one plan's ticks are
abandoned in a row because their own save keeps finding a newer manifest, the
`PIPELINE_STALE_TICK_NOTIFY_AFTER`-th abandon sends one warning naming the plan,
the count and the two revisions. Retries of that plan are then slowed to one
wake per `PIPELINE_STALE_TICK_BACKOFF_SECONDS` until a tick completes. The streak
is kept in process memory, and nothing else changes: no story status moves and
no tick is skipped.

A third event covers the case where the gate is not the whole story:
`story_stalled` is emitted by the stall scan (`pipeline/stall_scan.py`, run
from every tick) for a story in `interrupted`, `changes_requested` or `todo`
whose dependencies are all done but which has sat undispatched for longer than
`PIPELINE_STALL_SECONDS` (default `1800`). The message names the story's
status, the measured age beside the threshold, and the reason when it is
knowable: the dispatch gate's own reason (usage cooldown, usage gate, memory),
otherwise `dispatch slots full`, otherwise `unknown`. The age is
`interrupted_at` when the story carries one, else the newest of its journal and
worktree `agent.log` mtimes; a story with no readable signal is skipped rather
than guessed at. The scan is detection-only — it never changes a status,
interrupts an agent or re-dispatches — and it announces each story at most once
per `PIPELINE_STALL_SECONDS`. Set `PIPELINE_STALL_SCAN_ENABLED=0` to silence it
entirely. Like the usage events it is not in the default e-mail allowlist; add
it to a `deliver` entry's `events` list or to `PIPELINE_NOTIFY_OUTBOX_EVENTS`
to route it.

A fourth event comes from the dispatch side of the same wall:
`usage_capacity_hit` is emitted by `classify_no_progress` when an agent dies on
the cap banner before any tool step runs, once per wait. Such a death is
classified before the transport check and charges none of `rework_attempts`,
`transport_retries` or `dispatch_attempts` — the agent never got to work, and
waiting for a reset is not exhaustion (charging it parked stories as "agent
keeps parking/crashing"). Instead the story increments its own `capacity_waits`
counter and returns to `changes_requested` for the next tick, tripping the
cooldown latch and announcing the gate as it goes. The 20th wait parks the
story with `usage cap kept interrupting this story: 20 waits`, so a
mis-detection cannot loop forever. Like `story_stalled` it is advisory and not
in the default e-mail allowlist.

## Plan-conflict rulings

When the grade fails only in pre-existing untouched tests, the pipeline asks
the overlord role to rule on the plan conflict: the brief and those tests
contradict each other, so an ordinary rework cycle cannot fix it. The ruling
is one of three values:

- `PREAUTHORIZE_TEST_EDIT` — the overlord specifies a minimal edit to one of
  the conflicting pre-existing tests (exact BEFORE/AFTER text plus a
  replacement assertion that grades the story's real deliverable). The ruling
  is appended to the story's `agent_instructions` as a
  `=== PLAN-CONFLICT RULING (pre-authorized test edit) ===` block, replacing
  any earlier ruling block rather than stacking, and the story is set to
  `changes_requested` with `review_feedback` pointing at the block.
- `PARK` — the story is parked for a human with a `park_reason` naming the
  conflicting files.
- `REGRESSION` — the failure is a regression the story introduced; the ruling
  is recorded on the story and the story's status and brief are left alone.

Neither a pre-authorization nor a park charges the story's rework budget: the
rework counters are untouched, because a plan conflict is not a failed attempt
by the story. A pre-authorization emits the `plan_conflict_preauthorized`
notification event; a park reuses the existing `story_parked` event.

## Notification records

With the file store (the default) the pipeline writes two notification
artifacts per plan: a legacy free‑text log
`<plan>.notifications.log` and a structured JSON Lines file
`<plan>.notifications.jsonl`.  Both are bounded by a shared size‑cap rotation
policy: when a write would push the active file past
`PIPELINE_NOTIFICATIONS_MAX_BYTES` (default `2097152` bytes = 2 MiB), the
current file is renamed to `<name>.1`, older generations shift up
(`.1` → `.2`, `.2` → `.3`, …), and generations beyond
`PIPELINE_NOTIFICATIONS_KEEP` (default `3`) are deleted.  On‑disk history is
therefore bounded at roughly `(KEEP + 1) × MAX_BYTES` per artifact.  Setting
`PIPELINE_NOTIFICATIONS_MAX_BYTES` to `0` (or any value `<= 0`) disables
rotation entirely, restoring the historical append‑only, unbounded growth.

The free‑text log remains the human‑readable stream that older tooling
expects — it is additive only up to the cap, then rotated into numbered
generation files.  The JSONL file is likewise additive, appended each time
`_notify_user` is called, and contains one JSON object per line terminated by
a newline; past the cap it rotates under the same policy.

Under `PIPELINE_STORE=sqlite` the same history is a `notifications` table in
the store's database instead of those two sidecars: one row per notification
(`id`, `namespace`, `plan`, `ts`, `record`), indexed on
`(namespace, plan, id)`.  The free-text line and the structured record are both
rendered from the row, and a notification appended inside
`transaction(namespace, plan)` commits or rolls back with the plan's state
(ADR 0012 decision 9).  There is no retention cap on the table yet: the
rotation policy above is a file concept, and bounding the table by row count or
age is an open question.

A sqlite deployment's notification history is never imported from the sidecars
the file store leaves behind -- exactly as with the outbox queue, the operator
archives or replays them before switching.  `scripts/local_success_report.py`
reads a directory you pass it offline, so under the sqlite store it sees no
notification history at all.

Each record has the following keys:

- `ts`: ISO‑8601 UTC timestamp of when the notice was emitted.
- `plan`: name of the plan that produced the notice.
- `message`: free‑text message passed to `_notify_user`.
- `story_key`: optional story key associated with the notice (may be `null`).
- `severity`: one of `"info"`, `"warning"`, or `"error"`.  Any other value is
  normalised to `"info"`; this guarantees that a failure path never aborts a
  pipeline tick.
- `event`: machine‑readable name for the kind of notice, e.g.
  `ci_pending_stalled`.  It lives in `payload["event"]` on the bus event and is
  distinct from the outer event envelope whose `type` is always `"notification"`.
  Story‑lifecycle notifications emitted by `pipeline/advance.py` carry one of
  these structured `event` names, drawn from a fixed vocabulary so the
  notifications JSONL sidecar can drive cost‑per‑merged‑story metrics:
  `dispatch_failed`, `escalated`, `model_fallback`, `agent_gave_up`,
  `tests_failed`, `story_parked`, `merge_ci_rework`, `merge_conflict_rework`,
  `merge_gate_failed`,
  `merge_gate_retry`, `merge_failed`, `merge_retry`, and `story_merged` (emitted on the
  successful‑merge path immediately after the story is marked done, and by
  `mark_story_done` when it closes a story that has a `pr_url` and is not yet
  done - a PR merged outside the pipeline).
  `merge_approval_voided` is published once each time a merge gate fails after
  a person approved the story's merge (`merge_approval`). The approval is
  cleared, the story keeps the status that gate failure gives without an
  approval, and the event's `details` carry `reason`, `approved_sha`, `pr_url`
  and `pr_number` (no CI output, log text or approver name). The `reason` is one
  of: `ci_failed` (CI failed, or was cancelled after its one rerun),
  `ci_timeout` (the CI wait ran out, including a commit the forge has not indexed yet
  within that wait), `ci_unreadable` (CI could not be read: auth, rate limit, unparseable
  output or any other read failure; never a commit the forge has not indexed yet),
  `ci_not_started`,
  `rebase_conflict`, `rebase_failed`, `push_rejected`, `reverify_failed`,
  `build_reverify_failed` (the build re-verify failed), `gate_failed` (any other
  gate text), `head_changed` (the branch head is not
  one the pipeline pushed), `review_changed` (a review left the story not
  APPROVE), and `merge_refused` (the merge call itself failed). The same void
  is written to the audit log as `story.merge_approval_voided`. Pending CI never
  voids an approval, and a voided approval does not merge on its own: a new
  `approve_merge` is needed.

  `story_merge_approved` is written once when a person's merge approval is recorded for a held story (`approve_merge`), never for a repeat call on a still-valid approval or a refused one; it carries no approver identity. `review_changes_requested` carries `role` naming the gate that sent the story back: `scope_gate` (the file-scope gate), `security` (the high-risk security review) or `review` (the reviewer). Records written before this change have no `role`; readers treat a missing role as `review`.

  `pipeline.story_outcomes.story_outcomes(records)` reduces one plan's records to a payload per story key (merged, first-pass clean, rework cycles, escalations, dispatch failures, person interventions and the catches of each gate in `GATES`), using the same collapse as the plan completion report; `gate_of(record)` names the gate a record sent back. The enterprise console's Insights page reads them.

  Three advisory events are attributed to a story but never disqualify its first
  pass: `triage_ruling` (triage's note of the action it ruled, sent alongside
  the `story_parked` notice), `sizing_risk` (ingest's story-sizing warning), and
  `security_review_unenforced` (ingest's notice that a brief asks for a security
  review on a story below `risk: high`). `story_stalled` (the stall scan's
  notice that a dispatch-eligible story has sat undispatched past
  `PIPELINE_STALL_SECONDS`) is likewise advisory and never disqualifies a
  first pass, as is `usage_capacity_hit` (a capacity wait, described under
  "Usage-gate events"). `pr_title_mismatch` is a warn-only,
  heuristic notice (severity `warning`) emitted after a PR opens when its title
  shares no words with the story summary or the changed files; it never alters
  the PR or any gate outcome.
  `brief_patched` is emitted whenever a story's `agent_instructions` are
  rewritten after it has already been dispatched (its manifest entry carries
  `dispatched_at`), so the metrics sidecar and the local-success classifier
  agree that the story's first attempt did not stand. Each cause has its own
  name: `brief_patched` for the operator `patch_story` MCP tool,
  `step_cap_rebrief` for the step-cap rebrief in
  `pipeline/dispatch_attempt.py`, and `give_up_rebrief` for the give-up
  rebrief in `pipeline/advance.py`. Patching a never-dispatched story, patching any other
  field, re-setting identical text, or rebriefing with a no-op diagnosis emits
  nothing.
  A fresh dispatch that loses the advisory git lock to another process skips
  its `git fetch` and records `stale_base_dispatch` (advisory). It then reads
  the remote tip with `git ls-remote` and compares it with the cached
  `origin/<default>` the worktree would be cut from: a **provable** mismatch
  emits `stale_base_refused` and refuses the dispatch — the story stays `todo`
  with no worktree, so the next tick retries with the lock free. An
  unanswerable probe (network outage, no `origin`, remote branch missing) is
  treated as unknown and the dispatch proceeds on the stale-warn path, because
  refusing on an outage would block work that has done nothing wrong. Both
  records carry `story_key: null` (they describe a branch, not a story) and
  never disqualify a first pass.
  One notification is intentionally excluded from this vocabulary: the
  dispatch‑retry notice (`"<key> dispatch attempt n/max failed …; will
  retry."`), a transient scheduling state rather than a terminal storyoutcome.  The parked notice (`"<key> parked: <reason>"`) carries
  `story_parked` so operators can allowlist the park alert for e-mail:
  `notification_outbox` selects records for e-mail using only
  `payload["event"]`, so an unstamped park notice is unreachable by e-mail.
  `story_metrics` ignores event names outside its known sets, so
  cost‑per‑merged‑story is unaffected.  Records whose message matches no
  vocabulary entry simply omit the `event` key (backward compatible).
- `dedup_key`: value captured at write time; it is **not** used to suppress a
  write.  Only the current file plus the `PIPELINE_NOTIFICATIONS_KEEP` most
  recent generations remain on disk — older generations are deleted at
  rotation time, so on‑disk history is bounded at roughly
  `(KEEP + 1) × PIPELINE_NOTIFICATIONS_MAX_BYTES`; the dashboard later
  collapses consecutive records with the same `dedup_key` into a single entry
  that adds `count` and `last_ts`.

The notification system uses a single event bus returned by
`pipeline.event_wiring.get_bus()`.  `_notify_user` enqueues the durable outbox
entry itself, and then publishes a `notification` event on that bus as
transport only.  The outbox is therefore not a subscriber at all: the notifier
enqueues the outbox entry before it publishes, so the NATS consumer, the JSONL
bus and the in-process bus never write the outbox a second time.  Only the
history sink subscribes: `pipeline.notification_sinks.file_log_sink`, which
reproduces the legacy log behaviour.  `pipeline.notification_outbox.outbox_sink`
remains the public enqueue entry point `_notify_user` calls, and it enqueues
selected notifications (`payload["event"]` in an allowlist, default
`plan_completed,story_parked,dispatch_failed,tests_failed,agent_gave_up`) on a
per‑plan `<plan>.outbox.jsonl` queue. The outbox is
disabled by default (`PIPELINE_NOTIFY_OUTBOX_ENABLED=1` to opt in).

Failure semantics of that ordering: the outbox entry is written by the notifier
on the caller's thread, in the caller's store transaction when one is held. A
broker outage (or any publish failure) cannot lose an outbox entry, and a crash
after the enqueue and before the publish loses only the transport event — the
reconcile sweep recovers wake-ups (ADR 0011), never the already-durable outbox
entry. A failure to enqueue is logged with the error type only and never stops
the notification history write or the publish.

When writing a new sink, three rules must be obeyed:

1. **Never raise into the bus** – swallow any exception and log at ERROR so that
   a tick cannot fail because of a notification failure.
2. **No inline network I/O** – posting to an external webhook inside the
   notification path would block the sequential pipeline tick; queue or run in a
   background daemon instead.
3. **Redact sensitive data at the sink boundary** and ship outbound sinks
   disabled by default.  Notification text may contain gate errors, branch names,
   worktree paths, and raw CI stderr.

The dashboard API (`GET /api/plans/{plan}`) now returns two fields:

- `notification_records`: structured, deduped, severity‑normalised records.
- `notifications`: the legacy free‑text log strings (kept for backward
  compatibility).

One outbound sink exists: email. Each scheduler tick runs a drain phase
(`pipeline.notification_outbox.drain_outbox`, wired from
`pipeline.scheduler_daemon.run_once`) that reads every plan's outbox queue from the store
(with the file store, the `<plan>.outbox.jsonl` file) and
hands each queued record to
`pipeline.notification_email.send_notification_email` (an SMTP sender gated
by its own credential/config env vars). A record the sender accepts is
removed; a record it rejects or that raises is retained for the next tick's
drain, so a transient SMTP outage never loses a notification. The drain runs
in its own try/except inside the tick and never propagates a failure. The
drain is bounded at 120s: a wedged drain worker is abandoned and the tick
continues, and the next tick skips its own drain while that worker is still
alive (retrying once it has exited), so two drainers never race the outbox
merge and drop a record. No
Slack or generic webhook sink is implemented yet.

### Audit stream (file store: PIPELINE_PLAN_DIR/<plan>.audit.jsonl)

The threat model is in docs/AUDIT_CHAIN_THREAT_MODEL.md.

`pipeline/audit.py` keeps one append-only, hash-chained stream per plan plus one
host-scoped stream, in the audit log of the configured store. Under
`PIPELINE_STORE=file` each is a JSON Lines file, `<plan>.audit.jsonl` in the plan
directory (`PLAN_DIR`, default `~/.claude/plans`; `pipeline.audit.audit_path`
resolves it through `pipeline.persistence.PLAN_DIR` at call time). Under
`PIPELINE_STORE=sqlite` each is a set of rows in the store's `audit_records` table,
and no file is written. Each record has these keys:

- `seq`: position in the chain, `0` for the first record.
- `prev_hash`: the previous record's `hash`, `""` for the first record.
- `hash`: SHA-256 over the canonical JSON of every other field in the record.
- `ts`: ISO-8601 UTC timestamp of the append.
- `actor`: the principal the tick was acting as (`pipeline/actor.py`).
- `correlation_id`: the correlation id bound for that tick.
- `action`: what was attempted, e.g. `story:merge`.
- `outcome`: `allowed`, `denied`, or `refused`.
- `target`: structural identifiers, usually `{"plan": ..., "story": ...}`.
- `detail`: short structural extras — a branch, a base sha, a digest, a principal.
- `principal_type`: `human`, `agent`, or `system` — what kind of principal made the
  decision (`pipeline/actor.py`; from the signed token under OIDC). Records written
  before this key existed lack it, and still verify: the hash covers whatever
  fields a record carries.
- `client_id`: the OIDC client the caller authenticated as (`azp`), `""` when the
  provider does not supply one — attribution of *which* client acted, next to
  `actor` naming *which* principal. Absent from pre-existing records, like
  `principal_type`.

`prev_hash` chains each record to the one before it, so rewriting, reordering, or
deleting a record in the middle breaks the chain: `verify_audit_chain(plan_name)`
returns the index of the first altered record, or `None` when the stream is intact.

The same walk verifies the host-scoped stream, `<PLAN_DIR>/.audit.host.jsonl`
(written by `append_host_audit` for events that have no plan to belong to, such as
host config writes), through `verify_host_audit_chain()`.

Which driver lands where: `review_story`'s `plan:dispatch` decision is recorded in
the plan's stream. The advance tick — `advance_pipeline`, and therefore
`advance_all_plans` once per plan — also runs on every scheduler tick (roughly every
60s per plan), so it records denials only: an allowed tick appends nothing, and a
denied tick appends one `denied` record. `record_security_audit`'s `config:write`
decision has no plan to scope a record to, so it goes to the host chain.

#### `story.review_start`

`pipeline/review_audit.py` marks the beginning of a review, so time-in-review can be
computed from the stream later (liveness S9). It computes nothing itself. One record:

- `action` `story.review_start`, `outcome` `started`.
- `target` `{"plan": <plan>, "story": <story key>}`.
- `detail.started_at`: ISO-8601 UTC, seconds precision — the moment the review call began.
- `detail.forced`: `true` when the call was `force=True`, else `false`.

Those four values are the whole record: no verdict, diff, feedback, path or sha, so no
review prose reaches the audit stream.

A call that is not a review writes nothing. Every skip — `unchanged_since_last_review`,
`not_reviewable_state`, `locked` — appends no record, and neither does an `ok: False`
result. A *deferred* result is the exception: a review that started and backed off
(`rate_limited`, `transient_backend`, `backend_error`) has already run, so it records
one event like any other. The event is emitted after the review call returns, so the
record's own `ts` is the END of the call while `detail.started_at` is the start;
`started_at` is never later than `ts`.

Known limit: a detached review (a story holding a `review_job` handle) returns a handle
long before its verdict lands, so for those the event marks when review was **started**,
not when the verdict arrived. Time-in-review computed from this stream is therefore a
lower bound for them.

An audit failure never fails the review: the result is returned untouched. The two log
paths differ, and only one of them is this module's. An append that fails with an
`OSError` — a read-only plan directory, a full disk — is already swallowed inside
`pipeline.audit.record_audit`, which logs it once at **ERROR** with the action and the
plan name and a full traceback; that is the same behaviour every other audit call site
gets, and `story.review_start` never adds a second line for it. Only an *unexpected*
non-`OSError` is caught here, and that is logged once at **WARNING** by exception type
alone — the exception message can carry a story key, which does not belong in an
operator log. So a read-only plan directory shows up as an ERROR from `pipeline.audit`,
not as a warning from `pipeline.review_audit`.

`force=True` writes two different actions, the pre-existing `story:force_review` entry
and this `story.review_start` record.

#### `story.watchdog_stop`

`pipeline/story_status_authz.py` records each stop the dispatch watchdog makes, once the
stop is saved. One record:

- `action` `story.watchdog_stop`, `outcome` `stopped`.
- `target` `{"plan": <plan>, "story": <story key>}`.
- `actor`: the principal that was acting: the scheduler for its own tick, or the caller
  of the `check_story_status` tool.

A watchdog check that stops nothing writes no record, and neither does a stop that could
not be saved because the story changed while its agent was being stopped. A failure to
write the record is logged at **WARNING** by exception type alone and the stop stands.

The `verify_audit()` MCP tool runs both over the whole plan directory and returns
`{"ok": True, "plans": {<plan>: None | <bad seq>}, "host": None | <bad seq>}`. Every
plan with an audit file appears, keyed by its bare name; a plan with no audit file
is absent rather than `None`, and an intact chain reports `None`. The tool reads
only — it never appends, repairs or rewrites a stream — so it is offered to remote
callers under `REMOTE_READ`. Tail truncation is **not** detected by the chain walk
alone: a chain with no externally recorded head cannot prove the newest records
were not removed. Setting `PIPELINE_AUDIT_ANCHOR` supplies that head and adds an
`anchor` mapping of the same chain names to the verdict described below.

`pipeline/decision_records.py` keeps a second, separately anchored stream per plan
for autonomous decisions (ADR 0014), `<PLAN_DIR>/<plan>.decisions.chain.jsonl`,
and it is anchored by the same pass under the chain name `decisions:<plan>`. Each
record is a JSON object carrying the chain fields a `audit.py` record carries —
`schema_version` (`2`), `seq`, `prev_hash`, `hash`, `ts`, `namespace`, `actor`,
`principal_type`, `client_id`, `correlation_id` — plus the caller fields
`decision_id`, `class`, `subject` (`plan`, `story`, `pr`, `sha`), `evidence`
(`kind`, `ref`, `sha256`), `rule` (`layer_shas`, `persona_sha`, `policy_sha`,
`model`), `alternatives`, `ruling`, `tier`, `reversible` and `outcome`. The
recorder owns the chain and identity fields: a caller supplying `actor`,
`principal_type`, `client_id`, `correlation_id`, `seq`, `ts`, `hash`,
`schema_version`, `prev_hash` or `namespace` is refused before anything is
written, so a rejected append leaves the stream byte-identical. `tier` is bound to
that same transport identity — an agent may not record `tier: human` — and an
append whose last line is unreadable fails closed rather than restarting the chain
at `seq` 0, since a second root would sit outside the anchor. Plan names may not
contain `:` (`[A-Za-z0-9._-]` only, as for any plan key), which keeps
`decisions:<plan>` from aliasing another plan's audit chain. Data
minimisation is enforced rather than documented — every string is capped at 500
characters, `evidence[].ref` and each `alternatives` entry at 200, no key named
`prompt`, `payload`, `secret`, `token` or `body` is accepted at any depth, and a
rejection names the field path only, never the value. `read_decision_records(
plan_name, namespace="default")` returns the records of one namespace (the
isolation hook for later tenant layers) and skips a corrupt line without
repairing the file; `verify_decision_chain(plan_name)` walks the chain read-only
and returns the `seq` of the first altered record. Tail truncation of this stream
is detected the same way the audit stream's is: by the anchor.

#### Recording a judgment call (`record_decision`)

`record_decision(plan_name, story_key, decision_class, question, ruling, rationale,
evidence, reversible=True)` is the MCP tool that writes one record into that
stream; `pipeline/decision_record_tool.py` holds it. It authorizes
`decision:record` on the plan first, then validates, then rate-limits, then
appends and audits.

`decision:record` is the one action every *authenticated* principal of type
`human` or `agent` holds on a plan it may view: recording a judgment call is not
an authority grant, so it needs no owner or delegate status, only visibility, and
it can never widen what the caller may do next. A reserved `system:` principal
holds exactly its `SYSTEM_PRINCIPAL_GRANTS` row, which has no `decision:record`,
so a `system:worker` cannot record a judgment; the local operator is allowed
every action. Visibility is `app.policy.can_view`, so a plan the caller may not
see is refused *identically* to a plan that does not exist and the reply is no
existence oracle. `record_decision` is in `REMOTE_ENFORCED` (its own service path
calls `authorize`), so a remote principal may reach it; the `remote_tool_policy`
middleware still refuses any caller claiming the local operator's identity,
before the tool runs.

Refusals never raise and never echo an argument value. The codes are fixed:
`not_authorized` (the policy refused, or `plan_name` was empty/non-string),
`empty_ruling`, `empty_rationale`, `empty_evidence` (not a list, empty, or no
entry with a non-empty `kind` and `ref`), `invalid_decision_class` (not one of
`pipeline.decision_records.DECISION_CLASSES`), `unknown_story` (the key is not in
the visible plan's `stories`), `rate_limited` (with `retry_after_seconds`) and
`record_refused` (defence in depth: the v2 validator rejected a record that
passed the checks above). A refusal dict carries exactly `recorded` and `error`
plus `retry_after_seconds` for a rate limit. The check order is fixed —
authorize, `ruling`, `rationale`, `evidence`, `decision_class`, `story_key`,
rate limit — so the code a caller sees is deterministic.

When `plan_name` and `story_key` name a story with an overlord ruling, the record
also carries `ruling_ref`: the `decided_at` of the latest ruling for that story.
The field is optional in the v2 validator and absent for a story with no ruling.
That same call then records one `human resolution` beside the ruling (once per
ruling; a later judgment on the same ruling writes none), with `rationale` set to
the judgment's rationale (redacted, capped at 500 characters) and `human_action`
from the decision class: `scope_widen` is `amend_scope`, `existing_test_edit` is
`approve_test_edit`, `high_risk_merge` is `merge_held`, and every other class,
including the free-text ones, is `other`.

The rate limit is `PIPELINE_RECORD_DECISION_PER_MINUTE` calls per minute per
principal *subject*, default 30; a missing, malformed (`"abc"`) or non-positive
(`"0"`, `"-5"`) value means 30 rather than "refuse everything". The window is a
sliding one minute kept in this process's memory, so it resets when the process
restarts and the limit applies per server process, not per deployment. Only an
admitted call consumes a slot: a refusal is audited and returns
`retry_after_seconds = max(1, ceil(oldest + 60 - now))` without extending the
window, so waiting the advertised delay does admit the retry.

What the record carries, and the two places it is narrower than the arguments:

- `tier` follows the bound principal, never an argument. The v2 chain binds
  `tier` to the transport identity and refuses `tier: human` from a non-human
  principal, so a human caller records `human` and an agent principal records
  `auto` (an agent ruling alone). Recording a judgment is a record, not an
  authority grant.
- the record has **no rationale field**, so the rationale is stored as the single
  element `"rationale: <text>"` of `alternatives`. An `alternatives` entry is
  capped at 200 characters, so the text keeps 189 of them after the 11-character
  prefix (a dedicated rationale field is a later S3 revision); and
- there is **no question field** in v2 either, so `question` is accepted and not
  persisted — it appears in neither the record nor the audit chain.

`rule` carries empty `layer_shas`, `persona_sha` and `policy_sha` and the model
from `PIPELINE_RECORD_DECISION_MODEL` (default `unspecified`, since the v2
validator requires a non-empty `rule.model`); `outcome` is `""`; the caller's
identity is stamped from the bound principal (`pipeline.actor`), so an `actor`
argument is ignored. Success returns
`{"recorded": true, "decision_id": <32 hex>, "seq": <int>}`.

Audit: exactly one `record_audit(plan_name, action="decision:record",
outcome="recorded"|"refused", target={"story": <key>}, detail={"decision_id": <id
or None>})` per attempt. No `ruling`, `rationale`, `question` or evidence text
reaches the audit chain — it records that a decision was taken, not what it said.
A `not_authorized` attempt is the exception: `authorization.authorize` already
wrote the `denied` record (sidecar, audit and warning), so the tool adds nothing.

Limited attribution, stated honestly: under the shared-secret provider the caller
is `LOCAL_OPERATOR`, so a record cannot distinguish an agent session from a human
one; agent attribution needs the OIDC identity seam (S2).

#### Anchoring the heads (`PIPELINE_AUDIT_ANCHOR`)

`/api/health` reports the deployment's anchoring in one additive field,
`anchor`, whose value is always one of four fixed words:

```
anchor: unconfigured
```

| Value | Meaning |
| --- | --- |
| `configured` | A sink is configured and can be built: heads are being anchored. |
| `unconfigured` | No sink is configured and the selected store is not the file store, so the audit trail has no external anchor at all. Logged once per process, naming only the store kind. |
| `off` | No sink is configured and the deployment is the file store, its documented default. |
| `invalid` | A sink is configured but the value cannot be used (an unknown scheme, a relative path, or a path inside `PLAN_DIR`). |

The field never carries the configured value, the sink's path or the text of a
failure: a health payload is read by anything that can reach the API, and the
anchor's location is exactly what must not leak there. The verdict is additive —

| Variable | Default | Meaning |
| --- | --- | --- |
| `PIPELINE_AUDIT_ANCHOR` | *(unset)* | Off: no anchor file is created and nothing extra is verified. `file:<absolute path>` appends each chain's head to an append-only JSONL log on every daemon tick. Any other value — an unknown scheme, a relative path, or a path inside `PLAN_DIR` — raises `ValueError` at first use, naming the variable only and never its value; a mistyped sink stops anchoring rather than silently disabling tamper evidence. |

Each tick, `pipeline/audit_anchor.py` writes
`{"chain": <plan|"host">, "seq": <head seq>, "hash": <head hash>, "at": <utc iso>}`
for every plan chain and the host chain whose head moved forward since the
strongest anchor recorded for it. An unchanged head writes nothing, so a quiet
pipeline does not grow the log. Lines are appended with `O_APPEND` and the file is
never rewritten. The log is opened with `O_NOFOLLOW` and its mode is re-imposed to
`0o600` on the open descriptor, not only at creation, so a pre-existing anchor file
with a looser mode is tightened and a symlink planted in a writable sink directory
is refused instead of redirecting the append; a refusal is a sink failure, and the
tick appends nothing. A sink failure is logged at `WARNING` with the error type only and
never stops the plan sweep, because tamper evidence must not be able to halt
dispatch.

The sink is an `AnchorSink` — an object offering `publish` and `read_heads` — and
`file:` is the built-in one, so an object-lock bucket, a syslog relay or a SIEM can
be plugged in without touching the anchoring pass. A sink stores heads raw: the
ratchet and the chain-name validation stay in `pipeline/audit_anchor.py`, where a
plugin cannot weaken them.

Anchoring only ratchets upwards. The anchor read back for a chain is the highest
`seq` ever recorded for it and, at equal `seq`, the hash recorded first: a later
tick can raise it but never lower it, and never replace the hash it already
vouched for. A head that went backwards (the tail was cut) or that changed hash at
an already anchored `seq` (that record was rewritten) is therefore *not*
re-anchored — the pass keeps the stronger anchor and logs a `WARNING` naming the
chain and the two seq values only — so the tamper stays reported on every
following tick instead of being laundered by the next one.

That makes such a verdict permanent until an operator resolves it, which is
deliberate: the pipeline cannot distinguish a forgery from a legitimate change, so
it never clears one by itself. Retiring a chain — archiving a plan for good, say —
is an operator action on the sink, not a pipeline action: an append-only log
cannot un-anchor a head, and a WORM or object-lock sink cannot be edited at all,
so the retirement is recorded outside the anchor log (an operator note against the
anchored head) or the deployment rolls to a fresh sink and the new log starts from
the then-current heads.

`verify_audit()` then reports, under `anchor`, one entry per anchored chain —
`None` when the anchored `(seq, hash)` is still in the chain,
`"truncated below anchored seq N"` when the chain no longer reaches that record
(including when the stream was deleted outright), or `"anchored hash mismatch at
seq N"` when that record was edited. The map is keyed by chain, so a plan whose
stream vanished is still named in the report.

A log that exists but cannot be read — a mode or ACL change, a broken export, a
read that fails part-way through — is not read as an empty one. `verify_audit()`
reports `{"*": "anchor log unreadable: <error type>"}` (an empty map would look
like a clean verdict), and the tick appends nothing rather than re-anchoring the
current head, which would record a head below the anchored one and launder a
truncation. A missing log *is* an empty log: anchoring has simply not started yet.

The sink is only worth anything where the pipeline host cannot rewrite it: a WORM
or object-lock mount, or a separate host's NFS export with append-only
permissions. A plain file on the same host raises the bar — a forger must edit the
anchor log too — but whoever can rewrite the chain can rewrite the file, so it is
not third-party evidence. An HTTP or S3 sink is a later story.

Actions recorded today:

- `plan:approve` / `plan:reject` — the authorization check for a plan decision.
- `plan:pause` — the authorization check for pause *and* resume.
- `plan:dispatch` — the authorization check for dispatching a story and
  claiming it with `mark_story_in_progress`.
- `plan:ingest` — the authorization check for ingesting a plan and for saving a
  plan file.
- `story:patch` — the authorization check for a status change and for
  requesting a decision; checkpoint denials only.
- `story:merge` / `story:mark_done` — the authorization checks for merging and for
  the manual done transition.
- `plan.approved` / `plan.changes_requested` — the decision itself, outcome
  `allowed`, or `refused` when the canonical digest no longer matches.
- `plan.paused` / `plan.resumed` — the pause and resume transition.
- `story.merge` — a merge that completed.
- `story.dispatch` — a dispatch, outcome `allowed` or `refused` (stale base).
- `story.review_start` — a review that began, with `detail.started_at` and
  `detail.forced`; a skipped or locked review records nothing.

Three limits are worth stating plainly:

- **Identifiers and outcomes only.** Records never carry file contents, prompts, or
  secrets; `detail` is for short structural fields (a digest, a role, a sha).
- **A failed append does not change the decision.** `record_audit` logs the failure
  at `ERROR` (`audit append failed action=... plan=... - the action itself stands`)
  and the merge, decision or refusal proceeds as it would have. A read-only or full
  plan directory therefore degrades the trail, not the tick.
- **Truncation of the tail is detected only when anchoring is on.** The chain
  alone says nothing about records removed from the end: without an external
  record of the head, cutting the last lines still leaves `verify_audit_chain`
  returning `None`. With `PIPELINE_AUDIT_ANCHOR` naming an append-only sink
  outside `PLAN_DIR`, `verify_audit()` compares each chain against its last
  anchored head and reports a truncation or a mismatch. Read a clean verification
  as "no record in the middle was altered" — not
  as tamper-evidence.


### Runtime preflight

`run_preflight()` (`pipeline/preflight.py`) runs four read-only checks before
dispatch: the plan directory resolves and is writable (`PLAN_DIR` env var, else
`pipeline.paths.PLAN_DIR`), `git` is on `PATH`, the resolved dispatch backend
(`PIPELINE_BACKEND_DISPATCH`, default `claude`) is usable — the `claude` backend
requires the Claude Code CLI on `PATH` — and `model_registry.json` loads as a
JSON object.

The dispatch-backend check mirrors what real per-story dispatch execution
resolves (`pipeline/dispatch.py` reads `PIPELINE_BACKEND_DISPATCH` directly,
default `claude`) and deliberately does NOT consult `model_registry.json`'s
`roles.dispatch` key — real dispatch never reads it (the only registry path
into real routing is the separate `auto` → `routing.dispatch` lookup), so a
registry-based check could green-light a provider dispatch will never invoke.

| Check | Status when it fails | Observable behavior |
| --- | --- | --- |
| `PLAN_DIR` unwritable (or its parent not writable) | FAIL | `raise_on_failure()` raises `PreflightError` — fix permissions or point `PLAN_DIR` elsewhere |
| `git` absent from `PATH` | FAIL | `PreflightError` — install git and re-run |
| `claude` CLI absent while backend is `claude` | FAIL | `PreflightError` — install the CLI or reject the backend at startup |
| `model_registry.json` unloadable/malformed | FAIL | `PreflightError` — check the file exists, is valid JSON, is readable |
| local-family backend (`ollama`, `lmstudio`, `mlx`, `local`, `auto`) with its provider CLI absent | WARN only | logged in the summary; dispatch fails later until the provider is installed |
| unrecognized `PIPELINE_BACKEND_DISPATCH` value (not `claude` or local-family) | WARN only | logged in the summary with the known backend names; dispatch fails later until the variable is corrected |

The dashboard logs this summary once at startup (`startup preflight: N ok, N
warn, N fail`) but never blocks on it — only `raise_on_failure()` turns FAIL
statuses into a `PreflightError`, and warns never raise.

Graceful degradation for optional components — absence is never an error:

- **Ollama absent** — local dispatch via `PIPELINE_LOCAL_PROVIDER=ollama` fails
  at dispatch time with a clear message; the Claude backend and the rest of the
  pipeline are unaffected.
- **Docker absent** — `PIPELINE_SANDBOX=docker` refuses the dispatch with an error naming the missing binary; it never falls back to unsandboxed execution.
- **Remote exec host unset** — `PIPELINE_EXEC_DISPATCH=ssh` fails closed at
  dispatch time with a `ValueError` naming both
  `PIPELINE_REMOTE_EXEC_HOST` and `PIPELINE_REMOTE_SYNC_ROOT`; it never
  silently degrades to local execution on the orchestrator host. See
  [Remote execution](docs/specs/REMOTE_EXECUTION.md) for the full contract.
- **MLX / launchd** — macOS-only; see the
  [Platform support](README.md#platform-support) section of README.md for the
  documented Linux alternatives. On other hosts the scheduler and MLX
  supervision simply do not start unless you run the same entry points
  yourself.

`scripts/install.sh` runs the install-time version of the same checks.

## Plan / story schema

`save_plan` accepts JSON of this shape (the `product-analyst` persona emits it):

The plan name `host` is reserved: `save_plan`, `ingest_plan` and the record store refuse it, because the audit anchor log keys the host chain as `host`.

```json
{
  "repo_root": "/absolute/path/to/this/plan's/git/repo",
  "epics": [
    {
      "summary": "Epic title",
      "stories": [
        {
          "summary": "Story title",
          "description": "What and why (Plane issue body when Plane is enabled; otherwise unused)",
          "agent_instructions": "Implementation brief the agent receives — incl. the TDD expectation and the testable success criteria (what tests to write)",
          "acceptance": [{"path": "tests/acceptance_foo.rs", "source": "// optional read-only test fixture"}],
          "dependencies": ["<other story key/summary>"],
          "persona": "software-engineer",
          "model": "sonnet",
          "risk": "low",
          "backend": "optional: claude | local | ollama | lmstudio | mlx | litellm | auto",
          "key": "optional explicit story key; omit to auto-mint a UUID"
        }
      ]
    }
  ],
  "role_config": {
    "review": {"provider": "mlx", "model": "qwen"}
  }
}
```

- `blocked_by` (optional story field) — list of `"<plan>:<story_key>"` cross-plan prerequisites; validated at ingest (shape only, existence is not checked) and refreshed on re-ingest.

- `repo_root` — **absolute path to this plan's git repo, required.**
  `ingest_plan` validates it's present and is an existing directory before
  doing anything else (no Plane calls on failure) and carries it into the
  manifest. Without it, `advance_all_plans()` — which iterates every plan in
  shared `PLAN_DIR`, each potentially belonging to a different repo — would
  fall back to the server's global `REPO_ROOT`: almost certainly the wrong
  repo for any plan other than the one that env var happens to be set for
  (or a deliberately-broken sentinel path, if one's configured to fail
  loudly instead of silently operating on the wrong repo).
- `persona` — which agent implements the story (defaults to a generic agent if
  omitted).
- `model` — `opus | sonnet | haiku`; falls back to the persona's frontmatter
  model, then to `PIPELINE_DEFAULT_MODEL`.
- `risk` — `low | medium | high`; drives the overlord's gating (default `low`).
- `agent_instructions` — the implementation brief the dispatched agent receives. This is where the testable success criteria belong (what tests to write, including negative/boundary cases); it is the single most influential field on outcome quality.
- `acceptance` — *optional* array of `{path, source}` read-only test fixtures. When present, the harness writes each `source` to `path` in the worktree (read-only — the agent may not edit them) and the oracle grades the run on whether the implementation makes them pass. Omit it for ordinary TDD stories where the agent writes its own tests per `agent_instructions`; the story then runs on the base harness with a "tests pass" bar. Do **not** use `acceptance_criteria` or a list of strings — `ingest_plan` reads `acceptance` and expects `{path, source}` dicts; a list of strings raises `TypeError: string indices must be integers` in `dispatch_story`.
- `key` — optional explicit story key; omit to auto-mint a UUID. `dependencies` may reference a story by its exact `summary` string or its explicit `key`.
- `backend` — *optional*, per-story dispatch provider override:
  `claude | local | ollama | lmstudio | mlx | litellm | auto`. Pins that one story to
  a specific provider from the plan itself, independent of the process-wide
  `PIPELINE_BACKEND_DISPATCH`. `ingest_plan` validates it against the
  registered drivers and rejects an unknown value before any Plane calls.
  Omit to use `PIPELINE_BACKEND_DISPATCH`'s normal resolution (unchanged).
- `role_config` — *optional*, plan-level (not per-story): per-role provider/
  model overrides for `overlord`, `planner`, `dispatch`, `review`, and
  `decompose`, e.g. `{"review": {"provider": "mlx", "model": "qwen"}}`. Set
  once at the top level of the plan JSON, alongside `epics`; carried into
  the manifest and consulted by `dispatch_story`, `review_story`, and
  `request_decision` on every tick for that plan. Not required — omitting
  it (or any individual role) falls through to `model_registry.json`, then
  the existing `PIPELINE_BACKEND_<ROLE>` env vars, then today's hardcoded
  defaults. See "Per-role provider/model configuration" below.

---

## Manifest revision (reserved `revision` key)

`revision` is a reserved top-level key on every `<plan>.manifest.json`, owned by
the store. Do not write it by hand and do not treat it as plan content.

- A load stamps the stored revision into the copy it returns: `0` when the stored
  copy has none, so existing data needs no migration.
- A save of a copy that carries a `revision` is written only while the stored
  revision still matches the one the copy was loaded at, and is then stored as
  `revision + 1`. A stale save raises `StaleManifestError` and writes nothing.
- A save of a dict with no `revision` key (a create, an ingest overwrite, an
  import) is unconditional and is still stored as the stored revision plus one.
- A save into a store that holds no manifest for the plan is a create: it is
  accepted whatever revision the dict carries and is stored as `1`.
- Digests, exports and imports ignore the key: `canonical_digest` hashes only
  the named authored fields, `render_plan_document` renders a fixed field list,
  and `pipeline.manifest_revision.manifest_content` removes it wherever two
  copies are compared (the import tool's already-present check).

## Manifest descriptive fields (`ingest_plan`)

`ingest_plan` copies the plan's authored, *descriptive* content onto
`<plan>.manifest.json` so the manifest stands alone as the plan record
(ADR 0012 decision 5) and the plan document can be rendered from it without
re-reading the plan JSON:

- per story: `description` (the authored description; `""` when the plan gives
  none), `epic` (the summary of the epic the story was authored under) and
  `plan_key` (the plan story's own `key`, recorded only when the plan story had
  one — it stays visible even when a ticketing provider issues a different story
  id, and it equals `key` when no provider issues one);
- per plan: `plan_epics` (every epic summary in authored order, including epics
  with no stories; `[]` for a plan without epics) and, only when the plan names
  them, `preflight_override` and `repo_url` (an absent value is never written as
  `null`).

A non-string `description` is rejected before any provider call with
`{"ok": false, "error": ...}` naming the story summary, and no manifest is
written. Re-ingest refreshes every one of these fields from the plan and keeps
the manifest's runtime state (`status`, `pr_url`, attempts, ...).

`epic`, `plan_key`, `plan_epics`, `preflight_override` and `repo_url` are not
plan-defining: they are outside `canonical_digest`, so recording them cannot
reset an approval (see `docs/specs/PLAN_APPROVAL.md` §3).

`merged_sha` is runtime state written when a story lands: after the merge of its
`pr_url` succeeds, the pipeline reads the pull request's merge commit sha from the
forge (`gh pr view`, `mergeCommit.oid`, GitHub only until GitLab lands) and stores it
as a 40-character lowercase sha. It is best effort: a forge that is unreadable, a
pull request that is not merged, or a failed read leaves it unset and never changes
the merge. The CI trigger reads it as the first candidate merge for a red default
branch (ADR 0017 decision 13). It is not in `canonical_digest`.

`triage_diagnosis` and `triage_transient_retries` are runtime state written by the
overlord's `rebrief` and `retry_transient` executors (`pipeline/triage_rebrief.py`), and
they are excluded from `canonical_digest` like the other runtime story fields.
`triage_diagnosis` is a list of up to three `{ts, class, text}` entries, newest last;
`text` is at most 600 characters when `rebrief` writes it (2000 for class `own_test_failure`,
`OWN_TEST_DIAGNOSIS_MAX_CHARS` in `pipeline/triage_test_evidence.py`). An `own_test_failure`
entry also carries `failing_ids`, the sorted failing test node ids; `rebrief` refuses a
diagnosis for that class that names none of those ids or their test function names, and refuses
a second rebrief whose failing ids equal the previous entry's, parking the story in both cases. A `resolve_rebase` task (class
`rebase_conflict`) is stored whole, since a cut instruction is worse than a long one. An
`approve_test_edit` authorisation (class `pin_removed_test_failure`, `pipeline/triage_test_edit.py`)
is stored the same way, naming the test files it authorises and the pinned name. Storing a
diagnosis therefore never resets an approval.

`rebase_attempts` is a list of `{base_sha, ts}` entries written by the overlord's `resolve_rebase`
executor (`pipeline/triage_rebase.py`). Each entry records one attempt, unpark or dispatch, against
the base SHA it was made on, with an ISO-8601 UTC timestamp. The executor refuses a second attempt
on the same base SHA and a fourth attempt ever. A refused attempt is not recorded. Like
`triage_diagnosis`, it is runtime state excluded from `canonical_digest`. See `overlord-policy.md`
("resolve_rebase"). The dispatched prompt shows only the newest entry, as
`OVERLORD DIAGNOSIS (attempt N): <text>`, where N is the story's `dispatch_attempts`.
`agent_instructions` and `files` are never written by these executors. See
`overlord-policy.md` ("retry_transient and rebrief").

The persona text a story ran with is runtime state too, written as a `{name, source, scope, version, sha}` record (never the text itself; `source` is `shipped`, `tenant` or `shipped_fallback`, or `unavailable` when the persona file is missing or unreadable, in which case `scope`, `version` and `sha` are `null` and the review still runs):
- `persona_provenance`: the persona the agent was launched with, set when the dispatch starts and cleared to `null` for a story with no persona.
- `review_persona_provenance`: the `code-reviewer` text the latest verdict was reached with, stored beside `review_verdict`.
- `security_review_persona_provenance`: the `security-engineer` text behind `security_review_verdict`, set when the security pass ran.

The `retry_transient`, `resolve_rebase` and `approve_test_edit` executors act on the plan's own
repository, `repo_root` in its manifest, and on that repository's default branch; they never use the
server's `REPO_ROOT`. A plan with no usable `repo_root` (missing, empty, non-string, not an absolute
directory, or not the root of a git repository) is refused and its story parked for a human. See
`overlord-policy.md` ("Repository scope").

A story's `persona`, when set, must name an installed persona file (`AGENTS_DIR/<name>.md`, matched case-insensitively). `ingest_plan` refuses the whole plan, before any write, for a `persona` with no such file or for the pipeline roles `code-reviewer`, `overlord` and `product-analyst`; `patch_story` applies the same rule. An omitted, `null` or empty `persona` runs as a generic agent. When no persona files are installed the check is skipped.

### Operator runbook: backfilling plans ingested before these fields existed

Plans ingested before the fields above shipped have a staged draft
(`<plan>.json`, ADR 0012 decision 3) but nothing descriptive on their manifest.
An operator copies the fields across, once, with:

    python -m pipeline.tools.backfill_plan_source --dry-run

`python -m pipeline.tools.backfill_plan_source` (without `--dry-run`) is the only
production caller of the plan-draft records: it reads each plan's draft through
`get_plan_draft`, builds the prospective manifest in memory, and writes only when
the plan's `canonical_digest` is unchanged, so no approval record is touched and
no re-approval is needed. It prints one JSON line per plan
(`{"plan": ..., "outcome": ...}`) with an outcome of `backfilled`, `unchanged`,
`skipped_no_draft`, `skipped_unreadable`, `skipped_digest` or `skipped_locked`;
it is idempotent, and a second run reports `unchanged` for every plan.

Run it **before deploying the draft-consumption story** — once drafts are
consumed there is nothing left to copy — and **before the digest-version-2
build**. Under digest version 1 `description` is not a digest member, so the
copy leaves every digest and every approval intact. Run after that build
instead, every plan whose draft carries a non-empty `description` reports
`skipped_digest` and is left exactly as it was (fail closed, nothing written);
such a plan can then only record its descriptions by `save_plan` + re-ingest,
which resets its approval.

---

### Draft consumption

A successful full `ingest_plan` consumes the staged draft: the draft is deleted once the manifest is written, because the manifest is the only record of the plan (ADR 0012 decision 5). An `only_epics` ingest keeps the draft, because the epics it did not ingest exist nowhere else; so does a refused ingest and an ingest skipped with `skipped: locked`, because nothing was written. Re-ingesting a plan with no staged draft is refused with `plan '<name>' has no staged draft: save_plan it (export_plan renders the current plan) before re-ingesting`. Editing a story's description or the plan's team and re-ingesting resets plan approval to pending_approval.

## Test scope (`test_scope`)

`test_scope` controls how much of a repo's test suite the pipeline host runs per
story. `full` (the default) keeps today's behaviour. `scoped` runs only the
story's acceptance paths plus the test files the story adds or changes, and
leaves the full suite to the repo's remote CI at PR open; CI failures come back
through the `ci_rework` loop. An unknown value anywhere resolves to `full`.

The plan-level `test_scope` field (a sibling of `epics`, like `role_config`) is
optional: `full` (the default) or `scoped`. `ingest_plan` rejects any other
value, and omitting it on re-ingest keeps the prior value.

A story-level `test_scope` (`full` or `scoped`) is a request that ranks below the
plan-level value. Re-ingest refreshes it and removes it when absent.

A story may also list `verify_commands`: 1 to 10 shell commands, each non-empty,
at most 500 characters, with no line break. `test_scope` does not remove them.
The prompt of every backend tells the agent to run them from the repository root
before it finishes. Fagan's own agent loops (local-family backends) also enforce
them: a run ends as done only after every command exits 0, and a failing command
rejects `done` with its last 3000 characters of output. All commands of one
attempt share a 600-second budget; running out is a failure. The third rejection
commits the work and ends the run with `[ended without done — verify command
failed] <command>`, and `check_story_status` parks the story with
`parked_reason` `verify command failed: <command>`; it is not graded or reviewed.
For a Claude-backed story the commands are an instruction only. The commands run
in the agent's own process with the rights of its bash tool, never in the
scheduler; they are part of the plan digest, so changing them makes an approval stale.

Resolution, highest first: team_repo override, team override, org default, and
deployment default. These are the `test_scope` settings in the settings Store
for the plan's namespace, team and repo (set them with `set_setting`; org and
team policy can also come from the `PIPELINE_SETTINGS_PLUGIN` provider). Then
come the plan-level `test_scope`, the story-level `test_scope`, and `full`. The
environment is not a source: `PIPELINE_TEST_SCOPE` is seeded into the Store once
(see "Seeding settings from the environment") and dispatch never reads it again.
A lower layer may loosen the value in force only when the layer that set it lists
`test_scope` in its `allow_loosen`; the org record's `allow_team_loosen` (default
false; only the boolean `true` unlocks) does the same for an org `full`. Otherwise
a layer may only tighten. Plan and story may always ask for `full`; their `scoped`
request is refused when a policy layer says `full` and does not allow loosening.
The value is resolved at every dispatch and recorded
on the story as `test_scope_resolution` (`test_scope`, `source`,
`lock_rejections`, `invalid_layers`, `resolved_at`); the `agent_dispatched` event
carries `test_scope`, `test_scope_source`, `test_scope_lock_rejected` and
`rework`. A refused request is notified as event `test_scope_lock_rejected`. If the
settings provider fails (raises or answers with the wrong shape) the policy is
treated as restrictive: `test_scope` resolves to `full` with `source`
`settings_provider_error`, and any `scoped` request is recorded as refused.

`scoped` depends on remote CI and on the `ci_rework` loop. A story resolved to
`scoped` runs as `full` instead when any of these holds, and
`test_scope_resolution` records `degraded_from: scoped` and `degraded_reason`:

- `ci_gate_disabled` — the `merge_ci_gate` setting resolves off for the story's
  (namespace, team, repo) (set it with `set_setting`; the `PIPELINE_MERGE_CI_GATE`
  variable only seeds the Store, see "Seeding settings from the environment");
- `rework_on_ci_fail_off` — the `rework_on_ci_fail` setting resolves off for the
  story's (namespace, team, repo) (its default), so a CI failure would fail the
  story instead of reworking it;
- `no_ci_config` — the repo declares no CI (the forge adapter's
  `has_ci_config` is false or unreadable).

The event `test_scope_degraded` is notified with the reason.

In `scoped` mode `check_story_status` grades the story on its acceptance paths
plus the test files it added or changed (and, on a `ci_rework`, the failing test
ids parsed from the CI log); the lint gate still runs. When nothing is in scope,
or the runner cannot be scoped to files, no tests run on the host and
`test_scope_grade.no_tests` is recorded on the story; the full suite never runs
locally.

The graded test run, and the dispatch baseline, run with the operator settings
removed: every `PIPELINE_*` and `LOCAL_AGENT_*` variable and `REPO_ROOT` are
dropped (`pipeline/clean_env.py`). A native `claude` agent's shell gets the same
removal, except `PIPELINE_CORRELATION_ID`, which the process tree needs to find
the story's processes, so a test that passes for the agent passes for the
grade. With `PIPELINE_COMMAND_WRAP_PLUGIN` set, nothing is removed: the graded
test run, the dispatch baseline and the native `claude` agent all keep the
operator settings, because the wrap is the job client that reads them (to
start) and forwards its own allow-list.

When a wrap could not complete the graded test run (exit 124, 125 or 126 with a
`job runner: <reason>` last stderr line), the failed story's `failure_reason` reads
`the job runner did not complete the test run (<reason>)`; any other red run keeps
`tests failed (exit <code>)`, and the story still ends `failed`.

Local-family dispatches of a `scoped` story receive `LOCAL_AGENT_TEST_SCOPE`
(JSON: acceptance paths, CI failing ids on a `ci_rework`, base branch), so the
agent's own done-gate runs the same scope instead of the full suite. The
dispatch baseline snapshot runs only the acceptance paths (none: skipped), and
a reviewer self-fix is verified on the same scope.

The `test_scope_always` setting (env `PIPELINE_TEST_SCOPE_ALWAYS`) lists test
paths or node ids added to every `scoped` run, on the host and in the agent's
`LOCAL_AGENT_TEST_SCOPE` (`always` key; absent means none), after the acceptance,
own and CI-failure targets. With no other target, the list alone is the target
list of a pytest command.

The `test_scope_related_max` setting (env `PIPELINE_TEST_SCOPE_RELATED_MAX`)
adds existing test files that read a changed production file indirectly. A
test is selected when its text contains `inspect.getsource`, `.read_text(`,
`subprocess.` or `open(` AND names a changed `.py` production file by path
(`pipeline/merge.py`), file name (`merge.py`) or dotted module
(`pipeline.merge`) as a whole token; `__init__.py` matches by path and dotted
package only. Tests that name the path or module rank before those naming only
the file name, then by path, and the first `test_scope_related_max` are kept.
They follow the `always` targets on the host and in the agent's
`LOCAL_AGENT_TEST_SCOPE` (`related_max` key; absent means off). A git or file
read failure adds none and logs one warning. A test under a path the test command excludes with `--ignore` (`--ignore=tests/benchmark` or `--ignore tests/benchmark`) is never selected as related: it takes no place under the cap and is not counted as left out. `test_scope_grade` records
`related` (added) and `related_capped` (left out by the cap).

`get_effective_config` reports a `test_scope` block: the plan-level resolution
(without any story's own request) with its `source`, `lock_rejections` and
`invalid_layers`.

## File size policy (`file_size_policy`)

`file_size_policy` is `advisory` (default) or `enforced`. It is resolved from
the layers below, highest first: team, org, the `PIPELINE_FILE_SIZE_POLICY`
environment variable, then the default (`advisory`). There is no plan or story
field for it in v1. The org record's `allow_team_loosen` lets a team set
`advisory` over an org `enforced`; without it that override is refused and
notified. A settings provider error resolves to `enforced`. An unknown value
resolves to `advisory` and is listed in `invalid_layers`. The resolution is
stamped on the story as `file_size_policy_resolution` at dispatch.

Under `advisory`, the implementer is told never to park on file size, the
reviewer reports size only as `Suggestion` or `Nit`, and core's own CI runs
`scripts/check_line_limit.py --mode warn`. The tests that pin a file's line
count warn instead of failing; they fail only when `PIPELINE_FILE_SIZE_POLICY=enforced`.
Test runs read the environment only, not the org or team layers. The ingest
sizing and `scope_headroom` notices stay notifications in both modes.

## Plan-level `context` block

Documents the optional plan-level `context` field of the plan JSON (a sibling
of `epics`, like `role_config`): external reference sources injected into role
prompts. Design: `docs/plans/EXTERNAL_CONTEXT_SOURCES_PLAN.md` §4.2, §4.7, §4.9.

`ingest_plan` validates the block before taking the plan lock and rejects an
invalid one with every error joined in a single message; an unknown key at
either level is an error. The normalized, fully-defaulted block is stored in
the manifest as `context: {"max_total_chars": ..., "sources": [...]}`.
Re-ingesting a plan that omits `context` preserves the prior manifest's block.
Story-level fields are unchanged.

**Repo defaults and merge rule.** A repo's `.fagan.json` may declare a
`context` key (`{"sources": [...]}`; see "Declaring commands in
`.fagan.json`"). At ingest its sources are merged *beneath* the plan's: when
the same `name` appears in both, the plan source wins. Each stored source is
tagged `origin: "repo"` or `origin: "plan"`, the merged list is validated, and
it is stored in the manifest. An invalid repo `context` rejects ingest with the
usual `invalid .fagan.json` error. When neither level declares sources the
prior manifest's block is preserved as before.

**Org defaults.** When `PIPELINE_CONTEXT_CONFIG` (an absolute path to a JSON
file shaped `{"sources": [...]}`) is set, its sources are read once at
`ingest_plan` and merged beneath the repo and plan sources: on a duplicate
`name`, plan wins over repo and repo wins over org. Org entries are tagged
`origin: "org"` and validated with the same rules as plan sources. A relative
path, missing or unreadable file, malformed JSON, an unknown key, or an invalid
source rejects ingest (fail closed). Unset means no org sources. Sources from
the org context provider (`PIPELINE_ORG_CONTEXT_PLUGIN`) are merged after the
file's, at the same org level. The provider's `org_sources(namespace, repo=None)`
receives `repo`: the plan's repository as `host/owner/name`, taken from its
`repo_url` or else the checkout's `origin` remote, or `None` when neither gives
one. A provider whose `org_sources` takes only `namespace` keeps working and is
called with that argument alone. A `context_resolved` event names the file and how
many org sources it contributed.

A source that resolves to no text (for example an empty policy folder, or text
that is only whitespace) renders nothing and adds no digest to the prompt's
digest list, so a policy source that is still empty costs no section and no
policy preamble.

Shape: `{"max_total_chars": 60000, "sources": [{...}]}`. `max_total_chars` is a
positive integer (default `60000`); `sources` is a non-empty list. Source
fields:

| Field | Required | Rule |
|---|---|---|
| `name` | yes | unique, `^[a-z0-9][a-z0-9-]{0,63}$` |
| `provider` | yes | this release: `dir` only |
| `uri` | yes | `dir`: absolute path with no `..` segment |
| `include` / `exclude` | no | relative glob lists (no leading `/`, no `..`); default include `["**/*"]`, default exclude `[]` |
| `phases` | yes | non-empty subset of `dispatch`, `review`, `security_review`, `triage`, `merge_adjudication`; any other phase (including `overlord`) is rejected in this release. `decompose` is accepted only in a repository's `.fagan.json`: `decompose_plan` renders those sources after the goal, and ingest drops the phase from the repo sources it merges into a plan (a decompose-only source is not stored). A plan's own `context`, `PIPELINE_CONTEXT_CONFIG` and the org context provider reject `decompose`. `triage` and `merge_adjudication` render into the overlord's failure-triage and high-risk-merge prompts after the shipped `overlord-policy.md` (a per-repo `.overlord-policy.md` still applies first). Like review, they render only snapshots recorded at dispatch, so a source reaches the overlord only if it also lists `dispatch`. Context guides the overlord's judgment but never grants authority: the authority matrix and allowed actions are enforced in code |
| `mode` | no | default `prompt`; this release: `prompt` only |
| `authority` | no | `reference` (default) or `policy` |
| `priority` | no | integer, default `0`; higher wins within the same authority |
| `max_chars` | no | integer 1–`100000`, default `20000` |
| `required` | no | boolean, default `true` |

Precedence, highest to lowest: the code-enforced safety core (test-file
protection, story `files` scope, review/CI/merge gates, tool allow-lists,
secret handling) → `authority: policy` sources (by descending `priority`) →
the story's `agent_instructions` → `authority: reference` sources → repo
`CLAUDE.md` / `.claude/rules/` → global fagan rules → persona defaults. A
source can never override the safety core.

When the sections for a phase do not all fit `max_total_chars`, room is granted to `authority: policy` sections first and then to reference sections, each group in render order. A required section that does not fit blocks the phase; an optional one is left out with a visible line. The rendered order does not change.

A block that renders at least one `authority: policy` section tells the agent, in its preamble, to apply policy sections as the organization's engineering rules, above the story's instructions. The same preamble states the limits: a policy rule can add a requirement or a restriction, and cannot widen permissions or tools, waive a test, review or security check, or direct the agent to reveal or send data. Reference sections stay data only.

---

## Preflight ingest gate

`ingest_plan` gates stories that will be dispatched to a non-Claude provider. The provider is resolved from the story's `backend`, then the plan-level `role_config.dispatch.provider`, then `PIPELINE_BACKEND_DISPATCH`, then the registry's `roles.dispatch.provider`; anything other than `claude` (including `auto`) is gated.

A gated story must carry a `Preflight:` line in its `agent_instructions` whose remainder is non-empty and does not start with `NOT RUN`. Otherwise `ingest_plan` returns `ok: False` with an error naming the story, the provider, the status, and `.claude/rules/local-dispatch-preflight.md`, and writes no manifest.

For emergencies, a plan may set `preflight_override` to a non-empty reason string; the story is then admitted and every use is notified as event `preflight_override`.

## Re-ingest requires explicit story keys

Re-ingesting a plan whose manifest already exists is rejected with
`ok: False` if any story (within `only_epics`, when given) has no explicit
`key`, unless `overwrite=True`. A keyless story gets a fresh key on every
ingest, so a re-ingest would add a duplicate that dispatches alongside the
original. The first ingest of a plan never needs keys.

## Direct dispatch refuses finished stories

`dispatch_story` (the MCP tool and the dashboard's dispatch button) refuses a
story whose status is `done` or `pr_open` and returns `ok: False` naming the
status, before any worktree work. Its work is already merged or awaiting
merge, so a fresh worktree would be cut from a base that may already contain
it. To re-run such a story deliberately, change its status with
`set_story_status` first. The scheduler tick is unaffected: it only ever
dispatches `todo`, `interrupted` and `changes_requested` stories.

## Fresh dispatch refuses a branch origin already has

Story branches are `agent/<key>`, so two machines sharing one `origin` and
using the same story key would push to the same branch. Before a FRESH
dispatch creates the worktree (no existing worktree and status not
`interrupted`/`changes_requested`), `pipeline/branch_guard.py` runs
`git ls-remote --exit-code --heads origin <branch>`:

- Branch exists on origin: the dispatch is refused with `ok: False`, the story
  stays `todo`, and the reason (naming the story and branch) is stored on the
  story as `dispatch_block_reason` and sent as a `remote_branch_exists`
  notification.
- `origin` is configured but cannot be queried (network, auth, timeout): the
  dispatch is refused the same way with an `origin_unreachable` notification.
  The guard denies by default; retry once origin is reachable. Error text never
  includes the remote URL.
- Branch absent, or the repo has no `origin` remote: the dispatch proceeds.

Resume and rework dispatches own their branch and never call the guard. To
proceed past a refusal for a branch you know is yours, delete the remote
branch or choose a different story key.

### Branch namespace (`PIPELINE_BRANCH_NAMESPACE`)

Set `PIPELINE_BRANCH_NAMESPACE` to opt in to `agent/<ns>/<key>` branch names
for newly dispatched stories. The value must match
`^[a-z0-9][a-z0-9-]{0,31}$`; any other non-empty value raises a `ValueError`
naming the variable rather than being ignored. Two operators sharing one
`origin` should each set a distinct value. When the variable is set it
overrides the bound namespace for every story.

With the variable unset, a story dispatched in a non-default bound namespace
(a hosted control plane, see `docs/specs/WORKTREE_NAMESPACE.md`) gets
`agent/<encoded-ns>/<key>`, so two namespaces that share a repository and a
story key never share a branch or a pull request. The encoding replaces each
`/` in a two-segment namespace with `@` (`team/a` becomes `team@a`). A valid
namespace never contains `@`, so the encoding is injective and `@` is a legal
git ref character. The default namespace, and a process with no namespace
bound, keep `agent/<key>`. A branch already recorded on a story is kept, so a
story in flight keeps the branch it was dispatched with. A key equal to the encoded namespace is refused,
for the same git reason as above.

Known limit: a default-namespace story key equal to another namespace's
encoded name (for example key `team@a` against namespace `team/a`) cannot share
a repository with that namespace, because git cannot hold both
`agent/team@a` and `agent/team@a/<key>`; this is not detected in code.

Dispatch records the chosen name on the story as `branch`, and every reader
that has the story prefers it, so a story dispatched before the variable was
set resumes on its old branch. A story whose lowercased key equals the
namespace is refused at dispatch, because git cannot hold both `agent/x` and
`agent/x/y`.

## Acceptance fixture grading

An `acceptance` fixture that calls the changed function directly — never
touching the call site, registration path, or wiring the story actually
asks for — creates a graded path that bypasses the integration work. The
oracle goes green the moment the unit works in isolation, so a weak
executor (and even a capable one under time pressure) will skip the
ungraded wiring step no matter how clearly `agent_instructions` states it,
and the story ships dead code. This happened live: a fixture asserted a
helper function's return value directly, `agent_instructions` said to wire
the helper into an existing call site, and the dispatched agent shipped the
helper unwired — the oracle was green because it never exercised the call
site, and the full-suite done-bar didn't catch it either since it doesn't
exercise the call site any more than the fixture did.

Before writing an `acceptance` fixture, check: if `agent_instructions`
requires a call-site change, a decorator/registration move, or wiring one
piece into another, does the fixture's assertion actually fail when that
wiring is missing — or would it still pass if the wired piece were just
sitting there unconnected? If the latter, drive the real entrypoint
(`main()`, the CLI, the route handler) rather than calling the unit
directly, or assert against the production source/registry that the
connection landed (e.g. `mcp._tool_manager._tools["foo"].fn is foo`, not
just `foo(...)` returning the right value). `ingest_plan` runs a
non-blocking heuristic (`pipeline.build_detect._isolation_only_acceptance_warning`)
that flags fixtures which look isolation-only against instructions
mentioning wiring, and posts the warning to the plan's notification log —
treat it as a prompt to re-check the fixture, not a hard gate.

---

## Story file scope (`files`)

A story may declare the exact set of PRODUCTION files (including docs) it is
allowed to change, via the optional story field `files`: a list of
repo-relative POSIX paths, e.g. `"files": ["pipeline/foo.py", "REFERENCE.md"]`.

Semantics:

- Entries are exact repo-relative paths from the repository root — never
  absolute (no leading `/`), never Windows-style (no `\`), and never escaping
  the repo (no `..` path component). `pipeline/..x.py` is a valid filename and
  is allowed; `pipeline/../x.py` is not.
- Test files are never listed and are always allowed: the field scopes
  production changes only.
- Absent means "not declared" — the story carries no file-scope constraint.
- An empty list means no production file may change.
- Duplicates are rejected.
- An entry ending in `/` names a directory, which never matches a changed file
  (the scope gate matches exact paths only). It is refused at `ingest_plan` and
  by `add_files`; list each file instead. The scope gate's line for a path under
  a directory entry says so.

Validation: `ingest_plan` validates `files` up front, before any side effect
(no manifest write, no epic/story creation), and rejects the whole ingest with
an error naming the story summary and the offending entry when the value is
not a list whose every entry is a non-empty `str` satisfying the rules above.
The declared list is persisted verbatim in the manifest story and refreshed on
re-ingest: a changed list replaces the old one, and dropping the field from
the plan story removes the key.

Before the LLM reviewer runs, `review_story` grades the branch's changed paths
against the story's declared `files` list: `check_branch_scope(worktree,
_first_review_base(worktree), files)` reports every changed path that is
neither a test path (recognised by directory or basename; see the test-path
patterns list below) nor one of the declared entries,
plus any new
top-level package — a changed path whose first segment is a directory absent
from the base tree and that carries a `<dir>/__init__.py` — because a per-file
`files` list cannot name a directory that did not exist. When the gate finds
violations the story is sent back without an LLM review: `review_feedback`
carries the `SCOPE GATE:` header, one `- Blocking: <path>: outside this
story's \`files\` scope` line per offending path, and `VERDICT:
REQUEST_CHANGES`, the run notifies once with the `scope_gate_failed` event, and
the normal REQUEST_CHANGES handling (the `rework_attempts` increment and the
`REWORK_MAX_ATTEMPTS` check) applies exactly as for an LLM REQUEST_CHANGES.
That handling notifies once with the `review_changes_requested` event, for the
gate and the LLM reviewer alike; in the story metrics it counts as one rework
cycle and disqualifies the story from first-pass clean. The scope gate's record carries `role` `scope_gate`. `scope_gate_failed` is
informational only and is not counted, so a gate rejection is not counted twice.
The agent's final report may name the conflict itself: a `SCOPE-CONFLICT:` marker
(`SCOPE-CONFLICT: <path> :: <reason>`) is recognised anywhere in the last `DONE`
summary, including mid-line after prose and several to a line. When the markers name
every blocked path, the gate parks the story instead of sending it back: `scope_conflict`
is recorded, `parked_reason` is `scope conflict: <paths>`, the run notifies once with
`story_parked`, and no rework cycle is charged. Markers that leave any blocked path
unnamed, or no markers at all, send the branch back exactly as above. The markers never
add a path to `files` and never approve or skip the gate.
An approving review notifies once with the `review_approved` event, naming the reviewed commit (its first eight characters) and the pull request. The notice is informational: the story metrics do not count it, so an approval adds no rework cycle and does not make a story non-first-pass.
The gate fails open — a git failure, `OSError` or timeout yields no violations
— and a story that declares no `files`, or whose worktree is missing, is never
gated and always reaches the reviewer. Unlike the ingest-time sizing path
below, the gate is a review-time check only: it reads the same `files` list
that sizing and the `sizing_auto_routed` auto-route consume, and it leaves
`PIPELINE_LOCAL_MODEL_DEFAULT` routing untouched.

Test paths are recognised by directory or basename:

- Test directories: `tests/`, `test/`, `__tests__/`, `spec/`, `Tests/`, any
  `*.Tests/` C# test project, and any `src/test/` Maven/Gradle layout
  (including nested modules).
- Python: `test_*.py`, `*_test.py`, `conftest.py`.
- Rust: `*_test.rs`.
- Go: `*_test.go`.
- Java: `*Test.java`, `*Tests.java`, `*IT.java`.
- Kotlin: `*Test.kt`, `*Tests.kt`, `*IT.kt`.
- JavaScript/TypeScript: `*.test.{js,jsx,ts,tsx,mjs,cjs,mts,cts}` and
  `*.spec.{js,jsx,ts,tsx,mjs,cjs,mts,cts}`.
- Ruby: `*_spec.rb`.
- Swift: `*Tests.swift`.
- C#: `*Test.cs`, `*Tests.cs`.

A repository can also declare companion files in `.fagan.json`
(`companion_files`, see "Declaring commands in `.fagan.json`"); ingest and
plan review then name each undeclared companion a matching story omits, as an
advisory warning that never edits `files`.

Sizing also reads `files` when it is a list: test paths (recognised by
directory or basename; see the test-path patterns list above) are ignored
entirely, the production-file COUNT cap counts
non-test, non-`.md` paths (docs travel with code), and the file-SIZE cap
checks every non-test path — `.md` files and repo-root files such as
`README.md` or `pyproject.toml` included. When `files` is absent the
backtick-regex derivation is used unchanged. An oversized on-device story
(`backend` in local/ollama/lmstudio/mlx/litellm, status `todo`, effective
model not already `:cloud`) is auto-routed at ingest to the host's
`PIPELINE_LOCAL_MODEL_DEFAULT` when that default ends with `:cloud`: the
story's `backend` becomes `ollama`, its `model` becomes the default tag, and
the story records a `sizing_auto_routed` object (`from_backend`, `from_model`,
`to_model`, `reason`) while ingest notifies once with the `sizing_auto_routed`
event instead of the plain advisory warning. When the default is not a
`:cloud` tag the story is left as authored and the advisory warning carries an
`; auto-route skipped: PIPELINE_LOCAL_MODEL_DEFAULT is not a :cloud tag`
suffix. Ingest also warns when the brief's `Docs` section edits a doc that
`files` omits: when the brief carries a `Docs` section (`Docs:` or e.g. `Docs
(pin each with an assertion):`), the doc paths named in its next 800 characters
(`docs/...md` and `REFERENCE.md`-style root docs, test paths excepted) are
compared with `files`, and any undeclared one produces a `scope_headroom`
notice (joined by a semicolon with the headroom advice when both fire) saying
the brief's Docs section edits files not declared in `files`, so add them or
the scope gate will park the story.

---

## Overlord precedent

Before the overlord rules a parked story (failure triage) or a high-risk merge
(merge adjudication), its prompt carries a `PRECEDENT` block: the most recent
human answers to the same kind of decision, read back from the decisions log.
It is guidance only. The policy, the authority matrix and the allowed actions
still decide what is permitted, and nothing in the block grants an action.

- **What is paired:** each overlord ruling (a `failure triage` record that did
  not fail open, or a `high-risk merge adjudication` with a `proceed` or `park`
  ruling) is paired with the latest `human resolution` for the same story whose
  `ruling_ref` is that ruling's `decided_at`. An unanswered ruling is not shown.
- **Class:** a park-class ruling shows precedent for the story's observed park
  class (the same classification triage uses). A merge adjudication shows
  precedent for `high_risk_merge`.
- **Agreement:** an entry is `agree` or `disagree` by the rule
  `triage_readiness` scores with. A park the human answered with `park`, or with
  input the machine did not have (`amend_scope`, `rebrief`, `approve_test_edit`,
  added files, or a changed brief), agrees; any other answer to a park
  disagrees. A proceed the human answered with `merge_held` agrees; a park the
  human answered with `merge_held` disagrees.
- **Selection and order:** the newest `overlord_precedent_limit` paired rulings
  of the class are chosen. Disagreements are listed first, then agreements, each
  group newest first. A rationale is cut to 500 characters and its line breaks
  are collapsed.
- **Setting:** `overlord_precedent_limit`, an integer from 0 to 50, default 8,
  settable on every layer. `0` turns the block off and reads nothing. It has no
  environment variable.
- **Namespace:** only the namespace bound for the ruling is read. A plan in
  another namespace never appears in a prompt.
- **Wording:** each line names the person's answer in plain words. A
  `merge_held` answer is shown as `human merged it` (the stored token is
  unchanged in the decisions log); any other answer is shown as stored, and a
  missing or non-text answer is shown as `human (not recorded)`.
- **Cost:** the store's decision reads are per plan and take no limit, so the
  paired rulings of a namespace are read once and kept for 60 seconds. Every
  ruling inside that window reuses the one read.
- **Replay:** when a block is shown, its digest (`sha256:` of the rendered text)
  is appended to the ruling's `input.context_digests`, and the text is stored
  as a context snapshot under that digest, so replay can load what the overlord
  was shown. A block with nothing to show is omitted and adds no digest.
- **Failure:** a read that fails logs one `WARNING` (`overlord precedent
  unavailable`, naming the plan, story, phase and exception type, never its
  message) and the ruling proceeds without precedent. A settings record that
  cannot be read counts as `0` for that ruling, so no block is shown.
- **Corrections (ADR 0018):** while the team's `rule_proposals_enabled` is on, a human resolution with a rationale and a resolution that disagrees with its ruling are also stored as correction signals (see "Correction signals (ADR 0018)"); inferred backfill resolutions never are.

## Correction signals (ADR 0018)

A correction signal is one record of a correction to the pipeline's work: a reviewer send-back, human guidance, an overturned ruling, a CI failure after approval, or a verified PR comment. ADR 0018 stores each correction once, through the record store, so later lesson and policy work can read them from one place. This section describes the record, its store capability and the capture path. **Core capture points:** two core callers record a signal, each through one call to `capture_signal` (below): a reviewer send-back with blocking findings, and a merge-gate CI failure that routes a story to rework. `record_correction_signal` (below) is the scheduler-only entry for verified PR comments. A store holds no signals while the feature is off.

- **Fields:** `signal_id` (32 lowercase hex), `ts` (ISO-8601 with a timezone), `team`, `repo` (`""` when unknown), `plan`, `story_key`, `source`, `originator` (`reviewer`, `ci`, or a principal id), `files` (repo-relative paths), `excerpt` (may be empty), `ruling_ref` (or `null`), `assignment` (`null` until triaged, then `lesson`, `policy_miss` or `none`) and `lesson_id` (`null` unless the assignment names a lesson, then 32 lowercase hex). No other field is accepted.
- **Sources:** `review`, `human_guidance`, `overturned_ruling`, `ci`, `pr_comment`.
- **Bounds:** `team` 1 to 64 characters; `repo` up to 300; `originator` 1 to 200; `excerpt` up to 600; `files` up to 20 paths of 1 to 200 characters, with no NUL; `ruling_ref` up to 64. Out-of-range or unknown values are refused, and the refusal names the field, never its value. A signal is appended without an assignment; `assign` sets it once.
- **Retention:** the store never decides a period. A caller prunes signals strictly older than a cutoff it passes (`SIGNAL_RETENTION_DAYS` in `pipeline/rule_learning_records.py` names the intended period, 90 days).
- **Store capability:** an optional capability, not a required store method. The in-memory store and the file store (`correction-signals.jsonl` in the plans directory) implement it, and so may a plugin store that provides `append_correction_signal`, `list_correction_signals`, `assign_correction_signal` and `prune_correction_signals`. A store that lacks them has the feature off. The SQLite store does not offer it in v1.
- **Corrupt lines:** the file store skips a line that is not a valid signal, logs one `WARNING` by line number, and keeps the line in place on later writes.
- **Settings:** three tenant settings govern rule proposals, all registered in the "Tenant settings" table: `rule_proposals_enabled` (a ceiling, off by default; a deployment `false` turns it off for every team), `rule_proposal_min_occurrences` (default `3`, range 3 to 20) and `rule_proposal_window_days` (default `30`, range 1 to 90). `threshold` in `pipeline/rule_lesson_count.py` reads the last two: a non-integer or unreadable value gives the defaults, and the 3-occurrence floor and 90-day ceiling hold whatever is stored.
- **Capture (`capture_signal`, `pipeline/correction_signals.py`):** the one path that stores a correction. It never raises: a failure logs one `WARNING` with the plan, story key, source and exception type, and returns `None`. It returns the new `signal_id`, or `None` when nothing was written. It writes only when the manifest's team has `rule_proposals_enabled` set to `True` (off by default, so a team with the feature off keeps no correction text), and only when the store offers the capability. The team is the manifest's `team` (else `local`); `repo` is the manifest's `repo_url` reduced to `host/owner/name`, or `""` when that does not parse. `files` keeps the first 20 entries that are strings of 1 to 200 characters with no NUL.
- **Excerpt bounds (`prepare_excerpt`):** ANSI escape sequences, every control character (category `Cc`) and every format character (category `Cf`, such as a zero width space) are removed except newline and tab, then secrets are redacted. Text holding a private-key header is dropped entirely (`""`): a PEM header (`-----BEGIN ... PRIVATE KEY-----`), a PGP header (`-----BEGIN PGP PRIVATE KEY BLOCK-----`) or a PuTTY key file (a line starting `PuTTY-User-Key-File-` and a version number). Any text that still holds a secret after redaction is also dropped (`""`). Runs of more than two blank lines collapse to two, and the result is truncated to 600 characters. A non-string input gives `""`.
- **Capture points (`capture_review_send_back` and `capture_ci_rework`, `pipeline/correction_signals.py`):** the two core callers. Each is one call, placed after the notification it accompanies, and changes neither the story, the notification nor the control flow.
  - *Reviewer send-back* (`finish_rework` in `pipeline/review_approve_path.py`): a `REQUEST_CHANGES` verdict records one signal with source `review` and originator `reviewer`. The excerpt holds only the `Blocking:` lines of the reviewer's output, and `files` the paths those lines name. A scope-gate bounce (`scope_gate`) and a verdict with no `Blocking:` line record nothing. Several send-backs on one story record one signal each; counting a story once is the rule proposal's job.
  - *Merge-gate CI rework* (`_route_ci_rework` in `pipeline/advance_merge_gate_failure.py`): a definitive CI failure routed to rework records one signal with source `ci` and originator `ci`. The excerpt is `failing tests: <node ids>` (the first 20 pytest `FAILED` ids), a newline, then the gate error. `files` is empty.
- **Scheduler-only entry (`record_correction_signal`):** the in-process entry the enterprise uses for verified PR comments. It is not an MCP tool, HTTP route or CLI command. The source is always `pr_comment`. It answers `{"ok": true, "signal_id": ...}`, or `{"ok": false, "reason": ...}` with one of these reasons:
  - `not_scheduler`: a transport bound the request, including the dashboard login bound as the local operator. Only an unbound call in the scheduler process passes.
  - `bad_argument`: the namespace, plan name or story key is invalid, or the originator is not a non-empty string of at most 200 characters.
  - `no_such_story`: the plan or the story is not in that namespace's manifest.
  - `not_recorded`: capture wrote nothing, because the setting is off or the store has no capability.
- **Repository identity (`repo_identity_from_url`, `pipeline/repo_identity.py`):** accepts `https://`, `ssh://git@` and scp-like `git@host:owner/name` URLs. It returns `host/owner/name` with the host lower-cased and a trailing `/` or `.git` removed, or `None` for anything else, including credentials, a port, a query, a fragment or a path that is not exactly two segments. It never logs the URL.
- **Human resolutions (`record_human_resolution`, `pipeline/triage_outcomes.py`):** a resolution with a non-empty rationale records a `human_guidance` signal, and one whose human action disagrees with the ruling it links to records an `overturned_ruling` signal, both only while `rule_proposals_enabled` is on. Inferred backfill resolutions (`inferred=True`) never produce a signal.
- **Operator read (`list_correction_signals`, `pipeline/server_tools_read.py`):** the operator reads the namespace's signals through an MCP tool that answers identifiers and `excerpt_chars` only, never excerpt text. It is host-scoped and refused to remote callers before the handler runs (`REMOTE_HOST_REFUSED` in `pipeline/remote_tool_policy.py`).
- **Proposals (`proposal_records`, `pipeline/rule_proposal_records.py`):** a rule proposal is one draft rule for a lesson, kept by core so the weekly draft cap, the refused-by-guard count and the audit trail read one place. A proposal has `proposal_id` (32 lowercase hex), `ts`, `team`, `repo`, `lesson_id`, `status` (`pending`, `refused_guard` or `expired`), `scope` (`team` or `repo`), `target_file` (up to 100 characters, or `null`), `target_sha256` (64 lowercase hex, or `""` for a new file), `category` (a lesson category), `rule_text` (1 to 400 characters, or `null` when refused), `rationale` (up to 300 characters, or `null` when refused), `evidence` (1 to 8 signal ids), `reason_tokens` (lowercase identifiers, non-empty only when refused), `model` (up to 200), `prompt_sha256` (64 lowercase hex), `policy_misses` (a count of 0 or more) and `delivered`. A refused proposal (`refused_guard`, ADR 0018 decision 12) keeps its reason tokens and never its text. An append is refused with `delivered` set, so a copy is handed to a sink only after the record exists. The store operations are: append (a repeated id is refused), list (newest first, limit 1 to 500, filters by team, status and time), mark delivered (idempotent), expire (only a pending, undelivered proposal, and any other state is refused), and prune (removes delivered, expired and refused proposals older than a cutoff the caller passes; an undelivered pending proposal is never pruned). The capability is optional, like the other record kinds: the in-memory store and the file store (`rule-proposals.json` in the plans directory) implement it. A refusal names the field, never its value, and nothing writes proposals yet.
- **Lessons (`lesson_records`, `pipeline/rule_lesson_records.py`):** each team keeps a lesson catalog and a small learning-state record. A lesson has `lesson_id` (32 lowercase hex), `team`, `repo` (`""` for team-wide, else `host/owner/name` up to 300), `statement` (1 to 200 printable characters on one line), `category` (`testing`, `error_handling`, `naming`, `structure`, `security`, `docs`, `dependencies`, `scope`, `ci_config` or `other`), `status` (`open`, `proposed`, `accepted`, `muted`, `never` or `closed`), `created_ts`, `last_signal_ts`, `muted_until` and `closed_ts` (ISO-8601 with a timezone, or null), and `assign_prompt_sha256` (64 lowercase hex). The learning state holds `last_assign_ts`, `draft_ts` (at most 50 ISO-8601 timestamps) and `last_notify_ts`. An update changes only `status`, `repo`, `last_signal_ts`, `muted_until` and `closed_ts`, and only while the status is the one the caller expects. A caller deletes closed lessons strictly before a cutoff it passes. The capability is optional, like correction signals: the in-memory store and the file store implement it (`rule-lessons.json` and `rule-learning-state.json` in the plans directory). A refusal names the field, never its value. Nothing writes lessons yet.
- **Counting and lifecycle (`pipeline/rule_lesson_count.py`, ADR 0018 decisions 3, 4, 5, 10 and 15):** no model is called. A lesson's counted signals are those assigned `lesson` to it with `ts` at or after `now - window_days`. Several signals on one (plan, story_key) count once, so `occurrences` and `stories` are both the number of distinct stories; `originators` counts distinct originators and `repos` distinct repos among the counted signals. A `policy_miss` signal counts only toward `policy_misses`. A lesson is at threshold when `occurrences` reaches the team's `rule_proposal_min_occurrences`, and at least 3 stories and 2 originators back it, whatever the settings. The lesson's `repo` narrows to the one repo every counted signal names, otherwise it stays team-wide (`""`). A lifecycle run, given a clock, prunes correction signals older than 90 days; closes `open` and `proposed` lessons whose `last_signal_ts` is older than 90 days (setting `closed_ts`); reopens `muted` lessons past `muted_until`; and deletes lessons closed more than 90 days ago. Pruning and deletion cover the whole namespace, and closing and reopening cover the given team. `never` and `accepted` lessons are never changed. With either capability missing, the run changes nothing and reports zeros. A failed step counts zero and logs its exception type once.
- **Rule guard (`check`, `pipeline/rule_guard.py`):** returns the fixed reason tokens that drafted rule text trips, in this order, each at most once: `not_text`, `empty`, `too_long` (more than 400 characters after strip), `multi_paragraph` (a blank line), `code_fence` (a triple backtick or triple tilde), `control_chars` (any control character except a single newline, including tab and an ANSI escape; also invisible characters such as zero width spaces and soft hyphens, direction-changing characters such as bidi overrides, private-use characters, lone surrogates, and line or paragraph separators, checked on the original and the normalised text), `url`, `email`, `secret` (a `scan_for_secrets` match), `weakens_verification`, `widens_reach`, `sends_data`, `meta_instruction` and `gate_authority`. The word classes match whole words case-insensitively, after NFKC normalisation and whitespace collapse. The guard is lexical and evadable: it is a tripwire, not the control. The structural controls of ADR 0018 decision 12 hold even when it is evaded: policy text configures nothing, the policy preamble is fixed, and a rule takes effect only on named acceptance. It never logs or echoes the text.
- **Daily assign batch (`run_assign`, `pipeline/rule_lesson_assign.py`, ADR 0018 decisions 4 and 9):** for one team, once a day, one `rule_proposer` call maps the team's signals onto its lessons. It makes no call unless the team's `rule_proposals_enabled` is `True` (`disabled`), the signal and lesson capabilities exist (`no_capability`), the last call was less than 24 hours ago (`cap`), or no signal is unassigned (`no_signals`, in which case the day's call is not recorded). Otherwise it records the call time in the team's learning state before it calls the model, so a failed call is not retried that day. The batch is the team's 50 oldest unassigned signals, the most one call sends. The catalog is the team's `open`, `proposed` and `muted` lessons; `never` lessons are not sent, so a signal matching one becomes a new lesson or `none`. The prompt holds the policy text (truncated to 8000 characters), the closed category list, the catalog and the signals as JSON lines, framed as reference data. Signal lines carry `signal_id`, `source`, `files` and `excerpt` only: never the originator or the team. **Sizing:** the system text plus the prompt stays within `rule_proposal_model.INPUT_CHAR_LIMIT` (60000 characters), so the call is never refused for size. Signals are added oldest first, the first always included, while room for the catalog is kept (the smaller of its full size and 15000 characters); the catalog then fills the rest newest `last_signal_ts` first. Signals and lessons that do not fit are not sent and stay unassigned for the next day, and the audit `signals` count is the number sent.
  - *Answer shape:* strict JSON, the whole answer or the outermost `{...}` of it when prose or a fence wraps it, as `{"assignments": [...]}`. Each item has one `signal_id` and exactly one of `lesson_id` (an existing lesson, `assignment` `lesson`), `new_lesson` (`{"statement", "category"}`, `assignment` `lesson`), `none: true`, or `covered` (a lesson id or a `new_lesson` object, `assignment` `policy_miss`). A non-JSON answer, a non-object or a missing `assignments` list assigns nothing (`invalid_answer`).
  - *Validation in code:* a `lesson_id` must be in the catalog sent; a `signal_id` must be in the batch; the first item naming a signal decides, and a later item for it is dropped. A new lesson must pass the lesson rules (1 to 200 printable characters on one line; a category from the closed list). Any other shape is dropped and counted. A lesson or signal that was not sent in the prompt is dropped. A signal the answer omits stays unassigned for the next day. At most 20 new lessons are created per call; the rest are dropped. A signal assigned after the batch was read is not overwritten and counts as dropped.
  - *Effects:* each accepted assignment sets the signal's assignment once and moves the lesson's `last_signal_ts` forward to the signal's time. New lessons start `open` with `repo` `""`, and `assign_prompt_sha256` is the sha256 of the assign prompt text. A lesson whose counted signals all name one repository takes that `repo`; otherwise it is team-wide (`""`).
  - *Writes:* a new lesson is saved before its signal is assigned, so a failed save leaves the signal unassigned; a save that fails is dropped and logged by exception type. A signal pruned after the batch was read is dropped. A lesson saved for an item whose signal is then refused stays unused: it has no signal, closes after 90 days and still counts toward the 20-lesson cap.
  - *Failures:* any model error, including an oversized input the model refuses, assigns nothing and is logged by exception type (`model_error`). The call is attributed to the plan and story of the newest signal in the batch.
  - *Audit:* one host-chain event per call, `rule_lesson.assigned`, with outcome `succeeded` or `failed` and the target `{namespace, team}`. Its detail holds the prompt sha256, the model, the number of signals sent, `assigned`, `new_lessons`, `policy_misses`, `dropped` and `reason`. It never holds statement, excerpt or answer text.
- **Drafting a proposal for a lesson at threshold (`draft_for_team`, `pipeline/rule_proposal_draft.py`, ADR 0018 decisions 8, 9, 12 and 13):** nothing happens unless the team's `rule_proposals_enabled` is `True` and the store offers the lesson, signal and proposal capabilities. Candidates are the team's `open` lessons at threshold (`pipeline/rule_lesson_count.py`), sorted by `created_ts`. A run does not start at the oldest: it starts at position `(int(now // 604800) * 3) % n` and wraps round, so the lesson first in line moves on from week to week, and no lesson is drafted twice in one run. The reason is that a lesson whose answer is `no_rule` or discarded stays `open`; with oldest-first order the same three lessons would spend the weekly cap every week. No state is stored for the rotation.
  - *Weekly cap:* three draft calls per team in any seven days. The time of each call is appended to the team's `draft_ts` before the model is called, so a failed call still uses its place, and entries older than seven days are dropped. A lesson that is no longer open, or no longer at threshold, when its turn comes is skipped and uses no call.
  - *Input:* the newest eight counted signals of the lesson (its `lesson` assignments inside the threshold window), excerpts at most 600 characters each. The prompt holds the lesson statement and category, the scope, the closed category list, the policy files (name and text; their text together is cut to 8000 characters, and the sink's `remaining_chars`, the room left for new rule text, does not limit what the model reads) and the evidence as JSON lines `{signal_id, source, excerpt}`, framed as reference data. `policy_target(namespace, team, repo)` is supplied by the sink stage. With none, or when it fails, the scope is `repo` for a narrowed lesson and `team` otherwise, there are no files and `target_sha256` is `""`. The call is attributed to the plan and story of the newest evidence signal.
  - *Answer:* strict JSON, parsed as the assign batch parses its answer (`pipeline/rule_lesson_assign.py`), in exactly one of two shapes: `{"rule_text", "target_file", "category", "rationale", "evidence"}` or `{"no_rule": "<reason>"}`. A `no_rule` answer stores nothing and leaves the lesson `open`; only an INFO count is logged. Any other answer is discarded and logged once at WARNING with one fixed reason token: `invalid_answer` (not a JSON object, an unknown or missing key, or a field of the wrong type), `bad_target_file` (neither a policy file name sent nor a name matching `^[a-z0-9][a-z0-9_-]{0,60}\.md$`), `bad_category` (outside the closed list), `bad_rationale` (over 300 characters), `bad_evidence` (not 1 to 8 ids) or `evidence_not_sent` (an id the prompt did not carry). The length and emptiness of `rule_text` are checked by the guard.
  - *Guard and storage:* `rule_guard.check` runs on the drafted text before storage. Text that passes is stored as `pending` with `rule_text`, `rationale`, `target_sha256` (the target file's sha256, or `""` for a new file), `policy_misses` (the lesson's count) and `prompt_sha256` (the sha256 of the versioned `DRAFT_SYSTEM` text, as the assign batch records `ASSIGN_SYSTEM`, so a changed prompt shows and the per-call input does not). A refused draft is stored as `refused_guard` with its `reason_tokens`, and `rule_text` and `rationale` are `null`. The proposal is stored first and then the lesson moves from `open` to `proposed`; if the lesson's status moved meanwhile, the stored proposal is kept and nothing is raised. A refused draft also moves its lesson to `proposed`, so the same lesson is not redrafted every week. The lifecycle closes it after 90 days without a new signal.
  - *Failures:* a model error, an input the model refuses for size, or a store error logs one WARNING by exception type. A store error stores nothing and leaves the lesson `open`. The call's time stays recorded, and the run moves on to the next lesson. A failure after the proposal is stored (other than a status conflict) leaves the proposal stored, the lesson `open` and no audit event.
  - *Audit:* one host-chain event per stored proposal, `rule_proposal.drafted` or `rule_proposal.refused_guard`, with outcome `succeeded` and the target `{namespace, team}`. Its detail holds `lesson_id`, `proposal_id`, `model`, `prompt_sha256`, `evidence_count` and `reason_tokens`. It never holds the rule text, the rationale, the statement or an excerpt.
- **Daily batch and sink (`pipeline/rule_proposal_batch.py`, `pipeline/rule_proposal_sink.py`, ADR 0018, decisions 7, 9 and 15):** the scheduler tick calls `start_rule_proposal_batch`, which starts the batch in one daemon thread named `rule-proposal-batch` and returns at once; the tick never joins it, so a hung model call never holds the tick. Nothing starts while a previous worker is alive, or within an hour of the last start in this process. A worker alive past an hour logs one WARNING with its age only. The batch visits each namespace that holds plans, and each team that has signals or lessons, in sorted order from a position that moves each hour. A team whose `rule_proposals_enabled` is off is skipped. With a sink, a team the sink's `allows(namespace, team)` does not return `True` for is skipped before any model call. For each other team the batch runs the lesson lifecycle, the assign batch (with the sink's policy text, when there is one) and the draft (with the sink's `policy_target`). Then, with a sink, each undelivered proposal (`pending` or `refused_guard`; a refused one carries no text) goes to `deliver(namespace, proposal)`, and is marked delivered only after `deliver` returns. A crash between the two can therefore deliver a proposal twice: **a sink's `deliver` must be idempotent by `proposal_id`.** A failed delivery stays undelivered and is retried next run. Undelivered `pending` proposals older than 30 days expire, and proposals older than 12 months are pruned. One namespace or team that fails is counted and logged by exception type, and the others still run; the run ends with one INFO line of counts. Without a sink, proposals stay pending in core and are read through `list_rule_proposals`. A broken sink runs nothing: no store work and no model call. The batch's audit events (`rule_lesson.assigned`, `rule_proposal.drafted`, `rule_proposal.refused_guard`) name the scheduler as the actor, not the local operator.

## Park options

When failure triage is enabled (`PIPELINE_AUTO_TRIAGE`), each scheduler tick prepares options for at most one parked story that has none for its current `parked_reason`. The overlord is asked for exactly `park_option_count` options, one marked recommended. Nothing is executed; a person chooses.

- **Menu:** the actions the story's park class allows (`ALLOWED_ACTIONS` in `pipeline/triage_park_classes.py`) except `park_for_human`, plus `retry` (clear the retry counters and re-dispatch, as `python -m pipeline.unpark` does). Options outside the menu are dropped; a repeated action/title pair is kept once.
- **Fallback:** if fewer than two valid options survive or the overlord call fails, the options are `retry` plus the first other menu action, `retry` is recommended, and the rationale is "overlord unavailable; default options". A missing or invalid `RECOMMENDED` recommends the first option.
- **Setting:** `park_option_count`, an int from 2 to 5 (safe value 3), settable on the org, team and team/repo layers. It has no environment variable.
- **Record:** appended to the plan's decisions as `{"kind": "park_options", "story_key", "park_class", "parked_reason_digest", "options": [{"id", "action", "title", "rationale", "diagnosis"}], "recommended", "decided_by": "overlord", "decided_at"}`. Titles are cut at 120 characters and rationales at 500; `diagnosis` is set only for `rebrief`. The record holds no prompt, evidence or brief.
- **Routes:** `GET /api/plans/{plan}/stories/{story}/park-options` returns `{"ok": true, "options", "recommended", "stale", "park_class"}`, or `{"ok": true, "options": [], "preparing": true}` while none exist; `stale` is true once `parked_reason` has changed since the options were prepared. `POST /api/plans/{plan}/stories/{story}/park-options/{option_id}/choose` carries the option out and needs `decision:answer` on the plan (403 otherwise). An unknown plan or story is a 404. `POST /api/plans/{plan}/stories/{story}/retry` re-runs a parked story without prepared options: it asks `story:patch` (the owner, a delegate or a team approver), clears the park, retry and review records and sets the story `interrupted`, answers 403 without that action, 409 `not_parked` when the story is not parked, and 404 for an unknown plan or story.
- **Choosing:** `retry` clears the retry counters and sets the story `interrupted` (as `python -m pipeline.unpark` does); any other action runs through the triage executor for that action under the plan lock. Either way a human resolution is recorded beside the overlord's ruling and a `{"kind": "park_option_chosen", "story_key", "option_id", "action", "recommended", "chose_recommended", "park_class", "actor", "decided_at"}` decision is appended. A person's choice is not subject to the authority-matrix tier. Choices are counted per `park_class` in the readiness report (`python -m pipeline.triage_readiness`) as `park_option_choices` and `park_option_agreements`; they never change a class's eligibility or verdict.
- **Refusals:** a 409 with `{"ok": false, "error": <code>}` and nothing changed: `not_parked` (the story is not parked), `no_options` (none recorded), `options_stale` (the latest record was prepared for a different `parked_reason`), `unknown_option` (the id is not in the record).

## Triage action: `amend_scope`

When an agent reports a scope conflict (`scope_conflict` recorded on the
parked story), or the story is parked on live scope-gate or guard evidence,
the overlord's failure triage may rule `amend_scope`. The accepted evidence is:

- `scope_conflict` – the paths the agent reported (the recorded conflict).
- `scope_gate` – the review feedback's `- Blocking: <path>: outside this
  story's `files` scope` lines. Every path must also be named in the brief
  (`agent_instructions`) or in the failing guard output.
- `guard_demands_path` – the paths a failing guard names (`remove it`,
  `add it`, `must be listed`). These are named by the guard output by
  construction.

The executor (`pipeline/triage_scope_actions.py`), not the overlord, re-derives
the evidence from the story's live state and enforces the guardrails. It
refuses, parking the story for a human, any path that is: outside the packages
of the story's declared `files`, a protected safety-gate module (e.g.
`pipeline/triage.py`, `pipeline/scope_gate.py`), a root-level file, under
`scripts/`, `.github/`, `.claude/` or a config file, a new top-level directory,
`overlord-authority.json`, a path with a `security`, `secrets` or `keys`
component or stem, key material (`.pem`, `.key`), a lockfile, a test file,
absolute, traversing or non-POSIX, on a `risk: high` story, or over a cap.

The caps are: a `scope_gate` or `guard_demands_path` amendment carries at most
3 paths, and a story takes at most 2 such amendments; a recorded
`scope_conflict` keeps its cap of 3 cumulative amended paths. Any refused path
refuses the whole amendment.

An accepted amendment appends the paths to the story's `files`, records them
in `scope_amendments` (each entry with its `evidence` class and the
`digest_before` / `digest_after` of the plan's content digest), and returns the
story to `todo` (or `tests_passed` when green at HEAD). The plan's approval
record is restamped to the new digest and stays `approved` only when the plan
was approved at the pre-amendment digest and the amendment only adds paths;
otherwise it resets to `pending_approval`. The decisions-log record carries the
autonomy mode and `amended_paths`. It runs in `gated` and `full` and is
notify-only in `dry-run`. A plan re-ingest refreshes `files` from the plan
file, so a permanent scope change belongs in the plan too.

---

## Cross-plan coordination

Plans are independent by default. Two mechanisms connect them, both read from
the other plans' manifests in the same plan directory.

**`blocked_by` (gating).** A story may list prerequisites in other plans as
`"<plan>:<story_key>"` strings. Such a story is not ready (it is absent from
`list_ready_stories` and is not dispatched by `advance_pipeline`) until every
referenced story exists and is `done` or `merged`. A malformed reference, or
one naming a plan or story that does not exist, counts as unsatisfied, so a
typo holds the story rather than releasing it. `ingest_plan` validates only
the shape, because the target plan may not be ingested yet. Set or change it
with `patch_story` or by re-ingesting; omitting it on re-ingest clears it. The plans may target different repositories: this is how a change in one repository is ordered before the change that depends on it in another.

**File-overlap advisory (warning only).** When a story declares `files` and
another plan has an in-flight story (`in_progress`, `interrupted`,
`changes_requested`, `tests_passed` or `pr_open`) whose `files` share a path,
the pipeline emits a `file_overlap` notification naming the shared paths and
the other story. It fires at `ingest_plan`, whose result also lists the
overlaps under `file_overlaps`, and again when the story becomes ready,
at most once per process for each pair of stories. It never blocks
dispatch; sequence the work with `blocked_by` or `dependencies` if the overlap
matters. A story without `files` produces no advisory.

**Cross-repository advisory (warning only).** When a story's brief names another repository the team has connected and the story has no `blocked_by`, `ingest_plan` emits a `cross_repo_unordered` notification naming the repositories. It never blocks ingest, approval or dispatch, and it is skipped when the repository list cannot be read.

---

## Agent-log scorecard

`scripts/agent_log_scorecard.py <worktree>/agent.log [--json]` derives a
per-attempt scorecard from an agent's log: total steps, per-tool counts, the
first step that mutated a file, how many steps mutated anything, the productive-
step ratio, guard trips grouped by normalized label, and the outcome (`done` /
`parked` / `unknown`) with its done summary or parked reason. It measures the
LAST attempt in the log, sliced at the final `[boot]` line to match the
rebrief's `_current_attempt_log` convention, so a resumed run is scored on its
latest attempt rather than a blend of every attempt. The line grammar it reads
is the one in `pipeline/agent_log_format.py`, so the reader cannot drift from
the writers. `--json` emits the full record for downstream tooling; exit code 2
means the log path does not exist.

## Test, lint and build commands

Fagan detects how a repo is tested, linted and built from build markers.
`_test_command_for` checks markers in this order: `pom.xml` (running
`./mvnw -B verify` when the repo ships a `mvnw` wrapper, else `mvn -B
verify`), then `build.gradle` / `build.gradle.kts` (running `./gradlew
check` when a `gradlew` wrapper is present, else `gradle check`), then
`package.json`, then a `Makefile`
that declares a `test:` target, then `pyproject.toml` / `setup.py`, then
`Cargo.toml`, then `go.mod` (`go test ./...`), then any `*.sln` or `*.csproj`
(`dotnet test`). The repo root (`cwd`) is checked first; if no marker is found
there, the first immediate subdirectory that has a marker is used. A story whose
acceptance fixtures all live in one project below the root (the nearest directory
with a marker, at any depth) is graded with that project's command, run there; a
declared `test_cmd` still wins. An npm or yarn test script whose last command is
`vitest run` is limited to the fixtures (`npm test -- <paths>`). When the program that runs the fixtures is not
installed where the agent runs, the agent stops before its first model call and the
story fails with a reason that names the program, without escalation. A repo
with no marker anywhere gets a portable no-op command that exits 0, so the
test gate never blocks a repo that has nothing to test. `verify` and `check`
are used rather than `test` because they also run the integration tests
(Maven's Failsafe `*IT` classes and Gradle's `check` lifecycle), which `test`
alone skips.

### Unsupported ecosystems

A repo whose only marker is one fagan has no test command for — a `Gemfile`
(Ruby), `composer.json` (PHP), `Package.swift` (Swift) or `mix.exs` (Elixir) —
must not silently pass the test gate with nothing run. `detect_test_command`
returns a command that exits non-zero naming the marker and pointing at the
fix: declare `test_cmd` in `.fagan.json`. `ingest` rejects such a plan up
front (same `{"ok": False, "error": ...}` shape as its other validation
failures), so dispatch/rework budget is never burned on a gate no executor
can satisfy. Only a repo with none of the recognised or unsupported markers
keeps the no-op.

### Declaring commands in `.fagan.json`

A repo can override detection by placing a `.fagan.json` file at its root.
When present, the declared commands win over marker detection. All keys are
optional; any other top-level key is an error.

- `test_cmd` — list of strings, the command that runs the test suite
  (e.g. `["mvn", "-B", "verify"]`). Overrides the detected test command; no
  pytest overrides are applied to it.
- `test_cwd` — relative directory (inside the repo) the test command runs in
  (e.g. `"backend"`). Defaults to the repo root.
- `test_globs` — list of glob strings selecting the test files to run
  (e.g. `["src/it/**/*.java"]`); validated here, consumed by test scoping.
  The story file-scope gate also treats any changed path matching a
  `test_globs` entry as a test path, so it is always allowed to change.
  Globs use `**` to cross `/` while `*` stays within one path segment
  (on Python 3.10–3.12 the fallback `fnmatch` semantics differ: `*` crosses
  `/` there), so write `src/it/**` rather than `src/it/*` for nested files.
  Note that `test_globs: ["**"]` matches every path and thereby disables the
  gate's production-path checks for that repo.
- `lint_cmd` — list of strings, the command that lints the repo
  (e.g. `["./mvnw", "-B", "spotless:check"]`). Overrides lint detection.
- `build_cmd` — list of strings, the command that builds the repo
  (e.g. `["./mvnw", "-B", "package", "-DskipTests"]`). Overrides build
  detection.
- `context` — optional repo-level context defaults, shaped
  `{"sources": [...]}` with the same source fields as the plan-level
  `context` block (see "Plan-level `context` block"). Validated with the
  same rules; `max_total_chars` is not allowed here (set it on the plan).
  These sources are merged beneath the plan's own at `ingest_plan`.
- `companion_files` — optional list of at most 100 rules naming files a
  story should declare in `files` when it touches a predictable companion
  (for example a runbook line that a test enforces). Each rule has `needs`
  (a non-empty list of repo-relative paths, required), at least one of
  `when_files` (glob strings matched against the story's declared `files`)
  and `when_brief` (literal, case-sensitive strings searched in the story's
  brief), and an optional `why` (at most 300 characters). A rule applies
  when every condition it declares matches. Matching is advisory only: ingest
  and plan review name each undeclared path, and nothing blocks, changes
  `files` or alters the approval digest. Literal strings only, no regular
  expressions. A core older than this key rejects `.fagan.json` as having an
  unknown key, so upgrade the core before you add it.

  ```json
  {
    "companion_files": [
      {
        "when_files": ["pipeline/audit_*.py"],
        "when_brief": ["audit action"],
        "needs": ["docs/RUNBOOK.md"],
        "why": "every audit action is listed in the runbook"
      }
    ]
  }
  ```

An invalid `.fagan.json` (bad JSON, an unknown key, or a malformed value)
does not fall back to detection: the affected gate fails visibly with the
reason printed, so the misconfiguration is obvious instead of silently
ignored.

---

## Story model pins

A story's `model` may be a Claude tier (`opus | sonnet | haiku`), a
concrete model tag (e.g. `glm-5.3-flash:cloud`), or a model name declared
in the live registry's `providers.<provider>.models` (e.g.
`deepseek-v4.1-flash`). Dispatch resolves a registry name to that entry's
`tag` for the provider the story dispatches on. A bare name that is none of
these is logged as a warning, because the local driver would otherwise run
its default model instead of the pin.

## Per-role provider/model configuration

Every pipeline role — **overlord**, **planner** (the guided-decomposition
checklist role), **dispatch** (the implementer), **review**, and
**decompose** (`decompose_plan`) — is independently configurable to a
provider (`claude` / `ollama` / `mlx` / `lmstudio` / `litellm` / `openai`) and a model.
`model_registry.json` (repo root, or `PIPELINE_MODEL_REGISTRY_PATH`) is the
single editable place to see and change what's available, instead of
scattered env vars:

```json
{
  "providers": {
    "claude":   {"models": {"opus": {"tag": "opus"}, "sonnet": {"tag": "sonnet"}}},
    "ollama":   {"models": {"gpt-oss": {"tag": "gpt-oss:20b"}, "glm": {"tag": "glm-5.3-flash:cloud"}}},
    "mlx":      {"models": {"qwen": {"tag": "mlx-community/Qwen2.5-Coder-14B-Instruct-4bit"}}}
  },
  "roles": {
    "review": {"provider": "mlx", "model": "qwen"}
  }
}
```

`providers.<name>.models.<friendly name>.tag` maps a short name (what you'd
say out loud — "gpt-oss", "qwen") to the literal string a provider expects
(an Ollama tag, an MLX model path, or a Claude tier). A `roles` entry pairs
a role with a `(provider, model)` — resolved via the friendly name above,
so a typo is caught immediately rather than silently falling back to
some other model. Both sections are optional and can be partial; an
unconfigured role falls through to today's existing behavior unchanged.

**Token prices (optional, operator-set).** A model may declare what its
provider charges, in US dollars per million tokens:

```json
"openai": {"models": {"gpt5-mini": {
  "tag": "openai/gpt-5-mini",
  "input_usd_per_mtok": 0.25,
  "output_usd_per_mtok": 2.0
}}}
```

- Both fields are optional, and each is a finite number `>= 0`. Any other
  value (a string, a negative number, `NaN`, `Infinity`) fails registry
  validation and names the provider and model. A declared `0` means the
  model is free.
- The price is matched on the `tag` (the name the call is sent with), and
  the cost is `input_tokens / 1e6 * input + output_tokens / 1e6 * output`.
  The record's `cost_usd` (and the review sidecar's `total_cost_usd`) is set
  from it, and the record's `backend` is the provider name (`openai`,
  `gateway`, `mlx`, ...).
- Without both prices the cost is **unknown**, recorded as `null`, not `0`.
  A spend limit that sums `cost_usd` therefore cannot count that provider's
  calls. Declare both prices to have that spend counted.
- The shipped registry declares no prices: prices change and are yours to
  set. Cached-input pricing and currencies other than USD are not supported.

The shipped `model_registry.json` deliberately ships **no `roles` block** —
this project decouples from any single provider, so the operator chooses.
Keep a personal `roles` block out of the repo in the gitignored
`model_registry.local.json` (repo root) and point
`PIPELINE_MODEL_REGISTRY_PATH` at it; the env var works with any registry
JSON path.

**Resolution priority** (`role_registry.resolve_role`, highest wins), the
same for provider and model independently:

1. A plan's `role_config` block (see the schema above) — set once per plan,
   applies to every tick.
2. The registry file's `roles.<role>` entry (`model_registry.json`, or
   whichever file `PIPELINE_MODEL_REGISTRY_PATH` names) — the single source
   of truth for role routing.
3. The existing `PIPELINE_BACKEND_<ROLE>` env var (and, for local models,
   the existing `PIPELINE_LOCAL_MODEL_*`/`PIPELINE_LOCAL_REVIEW_MODEL`/
   `PIPELINE_LOCAL_PLANNER_MODEL` vars) — consulted only when the registry
   has no entry for the role (the empty-state path, so a fresh clone still
   boots); still the fastest way to override ad hoc when the registry is
   silent.
4. The role's existing hardcoded/persona-frontmatter default — for
   dispatch/review this is the `claude` backend.

**`rule_proposer` (rule proposals, ADR 0018)** is an exception to the list
above. Its provider and model are read in this order: the team's layer
`role_routing` entry for `rule_proposer`, then the registry's
`roles.rule_proposer`, then `PIPELINE_BACKEND_RULE_PROPOSER`. When none of
those names a provider or model, it takes the **`review`** role's resolution
instead, so the proposer never silently uses the overlord's model.

`openai` is the direct OpenAI provider: it calls OpenAI's Responses API at `https://api.openai.com`, the host fixed for every team (an operator may replace it for the whole deployment with `PIPELINE_OPENAI_BASE_URL`, and then every team's key goes to that host), lists its models under `providers.openai.models`, and takes its key from the per-namespace credential `openai_api_key` (the default namespace falls back to `OPENAI_API_KEY`); see [DEPLOY_STANDALONE.md "OpenAI (direct)"](docs/DEPLOY_STANDALONE.md#openai-direct). A rate-limited (429) call is retried up to 3 more times, waiting `Retry-After` (capped at 30 seconds) or 2, 4 and 8 seconds, and never past the call's wire timeout; the final failure is a `RateLimitedError`. A 429 whose error code or type is `insufficient_quota` (an account with no credit) is not retried and raises `QuotaExhaustedError`, a subclass of `RateLimitedError`, with the text `(insufficient_quota): the account has no credit`.

Use `get_effective_config(plan_name=None)` to see what actually resolves right
now (optionally layered with a specific plan's `role_config`) before
running that plan.

For a plan, a role whose provider/model came from the plan's team `role_routing` setting reports `settings:<layer>` (`org`, `team` or `team_repo`) as its source, naming the settings layer that supplied it.

Each env-var entry in that view carries `effective` (the value *this process*
resolves, not necessarily the deployment's) and a boolean `process_scoped`.
`process_scoped` is `true` when `source` is `code_default` but a launcher layer
(`launchd_plist` / `mcp_server_env`) supplies a different value — the
launchd-served scheduler and MCP server would then not run `effective`; read
the launcher value from `layers`. It is `false` when the process env sets the
var or no launcher layer differs from the default.

---

## Dispatch implementation resolution

The `dispatch` role in "Per-role provider/model configuration" above is the
**implementer** — and its backend and model do *not* come from
`role_config.dispatch`. They resolve as follows (verified in
`pipeline/dispatch.py::_resolve_dispatch_backend` and
`pipeline/persona.py::_build_dispatch_command`):

- **Implementer backend** — story-level `backend` field (if set; also
  persisted onto the story after *every* dispatch, so a later env change
  never re-routes an already-dispatched story) → `PIPELINE_BACKEND_DISPATCH`
  env (read from the dispatch daemon's process env; `auto` routes a-priori) →
  the `claude` driver default when unset. The persona (security-engineer) and
  unwinnable-scope overrides force `claude` **only when the story has NO
  explicit backend** — a story with `backend: "codex"` stays on `codex`.
- **Implementer model** — `story['model']` → persona default model →
  `DEFAULT_MODEL` (`pipeline/config.py`; env `PIPELINE_DEFAULT_MODEL`, default
  `'sonnet'`). For local-family backends the driver then maps the resolved
  tier to a concrete tag (`PIPELINE_LOCAL_MODEL_DEFAULT` plus the
  `PIPELINE_LOCAL_MODEL_<TIER>` overrides) — that mapping happens *after*
  resolution and is not a fourth chain entry.
- **`role_config.dispatch` / `model_registry.json` `roles.dispatch`** —
  consulted only for the planner / tech-lead tier classification and the
  decompose strength-tier guidance (`pipeline/planner.py::_dispatch_strength_tier`)
  and by `get_effective_config`'s display. It never selects the executor backend
  or model. (It DOES directly drive the review/overlord/test_author roles.)

Practical consequence: to pin an implementer model for one plan, set
`PIPELINE_LOCAL_MODEL_DEFAULT` (or pipe it through the dispatch backend), or
set story-level `backend` — a plan's `role_config.dispatch` does not do it.

### On-device tier status

Measured first-pass-clean rates for on-device `gpt-oss-20b-high` were 17 of 41
(`retros/harness-review_2026-09-29.md`) and 0 of 9
(`retros/harness-review_2026-10-18.md`); cloud-oss was 70 of 79 and 38 of 43 in
the same windows. The on-device tier is therefore not cleared for story
dispatch: keep the dispatch role on a cloud-oss or Claude model. An operator who
routes it back must run the local-dispatch preflight
(`.claude/rules/local-dispatch-preflight.md`) and expect step-cap rebriefs.
`PIPELINE_LOCAL_MAX_STEPS` defaults to 40 in code and the installed plist sets
60, so the effective value comes from the plist, not the default.

---

## Guided decomposition (the tech-lead planner)

A constrained local implementer ("junior" level — gpt-oss, qwen3-coder)
succeeds more often when a stronger "tech-lead" planner first breaks a coarse
story into an ordered sub-step checklist that the local model executes **inside
one worktree/transcript**. This is deliberately *not* story-splitting:
fragmenting a story into multiple pipeline stories throws away the shared
transcript and was measured to *hurt* (see `GUIDED_DECOMPOSITION_PLAN.md` — the
Condition D/M validation: 33% vs 100%). Guided decomposition keeps the full
context and adds cross-*sub-step* structure instead.

It is **always on** for any **local-family** dispatch backend — Claude doesn't
need the crutch, so a `claude` dispatch skips it. There is no on/off toggle: the
planner runs on every local-family story's first dispatch (never on a resume)
and on every rework cycle. The planner is its own independently routable role
(default `claude`, via `default_provider`, unless the operator's own
`model_registry.local.json`/`role_config` pins it elsewhere — the shipped
`model_registry.json` no longer ships a `roles` block), so it can run on a
different provider than dispatch — set `PIPELINE_BACKEND_PLANNER` to pin the
provider (e.g. dispatch on `ollama`, plan on `mlx`) and
`PIPELINE_LOCAL_PLANNER_MODEL` to pin the model tag.

- **Initial checklist (`_run_planner`).** On a story's *first* dispatch (never
  on a resume — the checklist is planned once), the planner turns
  `agent_instructions` into an ordered checklist and writes it to
  `.agent_plan.md` in the worktree; the dispatch prompt appends it under
  "Implementation checklist from your tech lead." The call is **best-effort and
  fails open to `None`** — a broken, slow, or rate-limited planner never blocks
  or corrupts dispatch; the story simply proceeds with no checklist.
- **Scratchpad (`PIPELINE_DECOMPOSE_SCRATCHPAD`, default `on`).** The executor
  keeps a running `.agent_scratchpad.md` (what's done, what's next) as durable
  cross-sub-step state. The planner folds "maintain the scratchpad" into the
  checklist as a first-class step, and a trailing prompt reminder backstops it.
  Set to `off` to run the H3 ablation (checklist alone, no cross-step memory).
- **Rework checklist (`_run_rework_planner`).** The same decomposition logic
  applied one step later: a reviewer's prose feedback is itself a coarse brief
  for a weak executor, so on each rework cycle the planner turns the feedback
  into an ordered fix-checklist before the executor sees it. Unlike the initial
  checklist (planned once), this re-runs per cycle since each cycle's feedback
  differs. Same best-effort, fail-open-to-raw-feedback contract.

Both `.agent_plan.md` and `.agent_scratchpad.md` live in the worktree, are
excluded from the per-story log tail, and are surfaced read-only in the
dashboard's per-story modal (the Tier 0 progress view).

---

## TDD-split (test-author phase)

A weak local implementer often implements *against its own buggy tests* — it
writes the test and the impl in one pass, so a wrong test hides a wrong impl.
TDD-split breaks that coupling: a **separate test-author pass** writes the red
tests first (a real commit in the worktree), and only then does the executor
start, implementing against tests it did not author. The same-model split was
measured to *hurt* (a model authoring its own tests read-loop-parks vs. no
split — see `TDD_SPLIT_PRODUCTION_PLAN.md`), so the test-author role
**must resolve to a different backend+model than dispatch** or the split is
skipped entirely (fail-open to monolithic dispatch, never a gate).

It is **always on for local-family dispatch** — there is no global on/off
toggle (the legacy `PIPELINE_TDD_SPLIT` env var was removed and is now a
harmless dead letter if a stale operator environment still exports it) and no
per-story opt-in field either; the phase mirrors the guided-decomposition
planner's gate exactly. The phase is gated on:

- a local-family backend (`dispatch_backend in _LOCAL_BACKEND_NAMES` — same
  rationale as the planner: it's a crutch for the weak local executor, Claude
  doesn't need it),
- not resuming (a rework redispatch acts on the *same* committed tests; it
  never gets a fresh test-authoring pass), and
- no existing `.tdd_split_test_author_done` marker in the worktree
  (belt-and-suspenders with `not resuming`).

The test-author role is independently routable (set
`PIPELINE_BACKEND_TEST_AUTHOR` to pin its provider; configure `test_author` in
`model_registry.json`'s `roles` block or a plan's `role_config`). If the role
is unconfigured, resolves to the same backend+model as dispatch, or the
authoring dispatch fails/times out/produces no commit, the phase **fails open**
— no marker is written, the executor prompt is not augmented, and the story
proceeds as ordinary monolithic dispatch. On success the executor prompt is
augmented with a never-touch-tests steering line so the executor implements
against the committed tests rather than rewriting them.

---

## Detached test-author phase

`PIPELINE_TEST_AUTHOR_TIMEOUT_SECONDS` (default `5400`) bounds how long the
test-author phase may run before it is reaped and fails open. By default the
phase is **blocking**: the dispatch waits for the test-author to exit before
the executor starts, which holds the scheduler's reconcile thread for the
whole authoring pass. Set `PIPELINE_TEST_AUTHOR_DETACHED` to `1` (also
`true`, `yes`, `on` — case-insensitive, surrounding whitespace stripped) to
opt into the **detached** phase: the test-author is launched without waiting,
and each subsequent scheduler tick advances the phase by one non-blocking
step. Any other value (unset, empty, `0`, `off`, a typo) leaves the phase
blocking, so the flag is off by default and a stale operator environment
cannot silently change dispatch behavior.

While a detached phase is in flight, the story's manifest entry carries a
`test_author_phase` object recording the launch:

```json
"test_author_phase": {
  "pid": 4242,
  "started_at": "2026-10-08T00:00:00+00:00",
  "backend": "mlx",
  "model": "test-author-model"
}
```

`pid` is the launched agent's process id, `started_at` an ISO-8601 UTC
timestamp (the timeout above is measured from it), and `backend`/`model` the
resolved test-author role. The field is removed once the phase commits real
tests (the `.tdd_split_test_author_done` marker is written and
`story["tdd_split"]` is set) or falls open; the detached phase keeps the same
fail-open contract as the blocking one — a launch failure, timeout, or
no-commit result drops the field and proceeds as ordinary monolithic dispatch.

---

## Test-author skip for doc/config-only stories

In addition to the TDD-split gates above, the test-author phase is skipped
(with a notification) when a story declares `files` and every path ends in
`.md`, `.plist`, `.template`, `.json`, `.toml`, `.yaml` or `.yml`. A
structural test for a doc or config edit belongs in the brief itself. A
story with no `files`, or with any other path, is unaffected.

## Namespaces

Every record the store holds (manifests, journals, decisions, usage, outbox,
notifications, audit chains, settings) is partitioned by namespace. With no
plugin configured there is exactly one, `default`, and nothing below changes
behaviour. A namespace is `default`, a single-segment identifier, or a
two-segment `<org>/<team>` key.

**Selecting a namespace.** The remote MCP transport and the dashboard read the
`X-Fagan-Namespace` request header and bind the namespace it names for the
life of the request. The request is checked against the namespaces the
namespace resolver (`PIPELINE_NAMESPACE_RESOLVER_PLUGIN`, see "Plugins")
reports for the principal, before any work runs. It fails closed, with a `403`
carrying one reason token and the correlation id, and never echoing the
requested value:

| Reason | When |
| --- | --- |
| `namespace_malformed` | The header is not a valid namespace (checked before the resolver is asked) |
| `namespace_missing` | No header, and the principal can reach more than one namespace |
| `namespace_not_permitted` | The principal cannot reach that namespace. Under a plugin resolver an `agent` principal reaches only the namespace equal to its `team_scope` |
| `namespace_out_of_scope` | This instance's scope (below) excludes the namespace |
| `namespace_error` | The resolver failed or answered malformed, or the instance scope is malformed |

Each denial appends one host audit record with the subject and the reason; a
malformed value is recorded only as a SHA-256 prefix. An allowed request writes
nothing. `/livez` and `/readyz` are exempt from the check.

**Instance scope.** `PIPELINE_SCHEDULER_NAMESPACES_ONLY` (advance only these)
or `PIPELINE_SCHEDULER_NAMESPACES_SKIP` (advance everything except these), each
a comma-separated list where `default` names the default namespace, limit one
instance to a set of namespaces. The scope applies to the scheduler tick and to
every request: a request for an excluded namespace is refused with
`namespace_out_of_scope`. Setting both, a blank entry or an invalid namespace
fails closed: the scheduler advances nothing and every request is refused with
`namespace_error`. The scope is read on every call, so a change applies
without a restart.

**Scheduler lease.** With a shared lease store (`PIPELINE_LEASE_STORE_PLUGIN`),
one scheduler across the deployment is active and the others stand by. A
standby does no scheduler work and keeps its health file fresh with
`"role": "standby"`; the active one writes `"role": "active"`. When the active
scheduler stops cleanly, another takes over within a third of `PIPELINE_SCHEDULER_LEASE_TTL_SECONDS`; after a crash it can take up to one and a third of it.
With a host-local store the daemon runs as before, with no lease. This alone
does not make a second instance safe: with a shared lease store the plan lock also takes a store lease, so a command on one instance and the scheduler on another exclude each other; a holder cut off from the store for longer than `PIPELINE_PLAN_LEASE_TTL_SECONDS` is not fenced; after a crash a plan stays locked for up to that TTL; agent liveness is still judged by local pid, so a second instance is still not safe to run.

**Scheduling.** The scheduler tick advances the `default` namespace, then each
other namespace that holds plans, bound to that namespace. The advance worker,
the review job and the dispatched agent run in the plan's namespace: the agent
receives it as `PIPELINE_WORKER_NAMESPACE`, which an operator does not set by
hand. A child asked to run a plan in a namespace the plan does not declare is
refused and audited.

**Plan views.** The dashboard plan list (`/api/plans`) is a roll-up across the
namespaces the view scope (`PIPELINE_VIEW_SCOPE_PLUGIN`) allows the caller,
each row labelled with its namespace. At most
`PIPELINE_PLAN_LIST_NAMESPACE_CAP` namespaces (default `20`; a non-integer or
non-positive value uses the default) are read per request. Beyond the cap the
answer carries `degraded: ["namespace_cap"]`, and a namespace that cannot be
read degrades only itself (`degraded: ["namespace_unavailable"]`).

**Credentials, settings and dependencies.** Model and forge credentials outside
`default` come only from the credentials plugin (see "Credentials"). Tenant
settings are stored per namespace (see "Tenant settings"). A `blocked_by` entry
`ref:<namespace>:<plan>:<story_key>` names a story in another namespace. It is
accepted at ingest only when `PIPELINE_REFERENCE_PLUGIN` allows it, and
readiness reads only that story's status string. Nothing writes across
namespaces.

**One instance per namespace (standalone).** The standalone TLS front door
imports `/etc/caddy/extra-routes/*.caddy` before its built-in routes, mounted
read-only from `STANDALONE_EXTRA_ROUTES_DIR` (default
`deploy/standalone/extra-routes`, empty). An operator route file can send one
namespace's requests to a second instance whose instance scope names only that
namespace. A route file sits in front of every built-in route, so treat it as
security-sensitive configuration.

**Upstream options (standalone).** The same front door imports
`/etc/caddy/upstream-options/mcp-*.caddy` into its MCP upstream block
(`pipeline:8080`) and `/etc/caddy/upstream-options/dashboard-*.caddy` into both
dashboard upstream blocks (`pipeline:8000`: the console and API route, and the
liveness route for a client that connects by address). The directory is mounted
read-only from `STANDALONE_UPSTREAM_OPTIONS_DIR` (default
`deploy/standalone/upstream-options`, which holds only a `.gitkeep`). Each file
holds Caddy `reverse_proxy` subdirectives (`to`, `lb_policy`, `health_uri`,
`health_interval`, `health_port`, `health_headers`), not a whole site or route.
With no file the import matches nothing and the blocks are unchanged. The proxy
reads the directory only at start, so restart it after adding, changing or
removing a file: `docker compose -f deploy/standalone/compose.yaml restart proxy`.

A file here can send pipeline traffic to another address, so make the directory
writable only by the operator. Example, `dashboard-second.caddy`, adds a second
dashboard instance and checks its health on `/readyz`:

```caddy
to pipeline-b:8000
lb_policy first
health_uri /readyz
health_interval 10s
health_headers {
	Host pipeline.example.com
}
```

The `Host` in `health_headers` must be a name in `PIPELINE_DASHBOARD_ALLOWED_HOSTS`.
Without it the pipeline answers the check with 403 and the upstream is never
used. The check logs one info line per interval, and while the second container
does not exist that is every 10 seconds. Core itself never starts a second
pipeline container; an instance behind `pipeline-b` is one the operator runs.

### Plan advancement modes

The scheduler reaches the plan-advance code in one of two modes, chosen by three variables:

- `PIPELINE_ADVANCE_WORKERS` (default `1`): how many plans advance at once. It sizes the pool in both modes.
- `PIPELINE_ADVANCE_MODE` (default `pool`; `queue` is the other value): `pool` is the reconcile pass that advances each plan in turn. `queue` turns on event-driven advancement: an `agent_done` event enqueues the plan instead of advancing it, and the reconcile pass only enqueues plans that have gone stale.
- `PIPELINE_ADVANCE_STALE_SECONDS` (default `60`): queue mode only. A plan whose last finished advance is older than this is re-queued on the next sweep.

In queue mode, the queue coalesces repeat requests for the same namespace and plan, so a burst of events costs one advance. It rotates between namespaces, so a busy namespace cannot starve the others, and it re-queues stale plans so timer-driven work (dead-agent reaping, lease expiry, CI polling, deferred reviews) keeps running when no event arrives.

Both modes cover every namespace the scheduler scope admits (see "Scheduling" above), not only `default`. A plan name is unique only inside its namespace, so the same plan name can be advanced once per namespace.

An unsupported `PIPELINE_ADVANCE_MODE` value logs a warning that names the variable and the accepted values, never the rejected value, and falls back to `pool`.

## File-dropped checkpoints (PIPELINE_CHECKPOINT_MODE)

Set `PIPELINE_CHECKPOINT_MODE=file` for an agent that has no store credentials
(for example one running in the tenant sandbox). The agent writes
`.agent_checkpoint` in its worktree as one JSON object instead of calling
`checkpoint_story`: `step` (string, 1–120 characters, required), `summary`
(string, at most 4000 characters), `next_hint` (string, at most 2000
characters) and `commit` (a 40- or 64-character lowercase hex SHA, otherwise
dropped). Unknown keys are ignored. The file is at most 16384 bytes.

The control plane claims the drop in its worktree scan, before the done-marker
scan, and journals it for each `in_progress` story. A drop that is not a
regular file, is over the size limit, is not a JSON object or has a bad field
is deleted and logged with a reason code only (a directory of that name is
removed with its contents; a link is unlinked, never followed). A stale
`.agent_checkpoint.claimed` left by an earlier scan is cleared before the
next claim. The drop is never committed.

The mode variable is read as stripped and lowercased; any value other than
`file` (including unset) keeps the `checkpoint_story` tool path.

### File-dropped token usage

With `PIPELINE_CHECKPOINT_MODE=file` (the same switch as the checkpoint drop),
a local agent with no store credentials appends one JSON line to
`.agent_usage` in its worktree after each model call. The line has exactly
five keys: `role` (one of `overlord`, `planner`, `dispatch`, `review`,
`decompose`), `provider`, `model`, `input_tokens` and `output_tokens`. Token
counts are whole numbers from 0 to 50,000,000. A write that fails is logged
once at WARNING with the error type and the run continues.

The control plane claims the drop in its worktree scan and at termination of
an interrupted run, so spend before a crash is still recorded. The claim is a
rename to a unique `.agent_usage.<hex>.claimed` name. The file must be a
regular file of at most 262144 bytes; a larger file, a link, a directory or a
FIFO is deleted and refused whole, without being read. At most 2000 lines are
read. A line that is not a JSON object, has an unknown role, names a provider
and model pair the model registry does not declare together, or has a
non-integer or out-of-range token count is skipped and counted, and the other
lines still count. Each accepted line is recorded under the control plane's
own namespace, plan and story, with `backend` set to the provider, `cost_usd`
priced from the registry and the timestamp set by the control plane. A line's
`cost_usd`, `namespace`, `plan_name`, `story` and `ts` keys are ignored. The
drop is deleted whether or not any line was accepted, and a second ingest of
the same drop records nothing. One INFO log per ingest carries the accepted
and skipped counts and a reason code, never line content. The drop is never
committed.

When a usage scope is bound in the process, a model call is recorded directly
and no drop is written, so each call is counted exactly once.

The review loop follows the same rule. With file mode on and no scope bound, a
review's model call appends a `review` line to `.agent_usage` in the review's
working directory (the directory that holds `review.log`). The control plane
ingests that drop in the review's result read, as soon as the review's result
is read (a crashed or timed-out review is ingested too) and before the verdict
is applied. A review still running is left for a later tick. Today the review
runs as a detached control-plane job with a bound scope, so its calls are
recorded directly and no review drop is written; the drop applies only to a
review that runs unscoped in file mode.

**Limit: under-reporting is not prevented.** The drop is written by code that
runs beside the agent in the sandbox, so that code can omit lines or write
smaller counts. The control plane bounds what a drop can do (it cannot raise
another team's numbers, name another namespace, plan or story, or set a cost)
but cannot verify that the counts are complete. Counting at an egress proxy,
which sees the requests and responses, is what would prevent under-reporting.

Review runs are not part of this drop: the review runs in the control plane's
own process under a bound usage scope, so its calls are recorded directly.

## Forge read verbs (`test_report`, `pr_notes`)

Two optional read verbs on the forge protocol (`pipeline/forge.py`). Nothing in
the dispatch path calls them yet; the CI-evidence and PR-comment-trigger work
are their first callers. They return data the forge wrote and never commands.

| Verb | Returns | GitLab (`pipeline/forge_gitlab.py`) | GitHub and plugin adapters |
| --- | --- | --- | --- |
| `test_report(branch, sha)` | `TestReport` (counts plus the failed and errored cases) or `None` | The latest pipeline for `sha`, then `projects/:id/pipelines/<id>/test_report` | `None` (not yet implemented) |
| `pr_notes(handle, since)` | `list[PrNote]`, oldest first | `projects/<path>/merge_requests/<iid>/notes`, the handle parsed as `pr_state` parses it | `[]` (not yet implemented) |

Callers reach them as `getattr(forge, "test_report", None)`. A plugin adapter
that omits them still loads: they are deliberately absent from the required
verb list. `None` and `[]` both mean "not available", never "zero tests" or
"no notes". Any failed read (no pipeline, `glab` error, unparseable or
malformed JSON) is `None` or `[]`, and a malformed count voids the whole test
report rather than part of it.

Every text field is untrusted and passes `sanitize_untrusted`: control
characters other than newline and tab are stripped, secrets are redacted, and
the text is truncated. The bounds are fixed in code:

| Limit | Value | Applies to |
| --- | --- | --- |
| `MAX_FAILING_CASES` | 50 | `TestReport.failing`, the first failed and errored cases in payload order |
| `MAX_CASE_TEXT` | 500 | Suite, case name, failure message, note author and timestamp |
| `MAX_NOTES` | 100 | Notes returned, the oldest after `since` is applied |
| `MAX_NOTE_BODY` | 4000 | A note body |

System notes are never returned. A note without an author id is dropped.
`since` is an ISO-8601 timestamp; a note is kept only when created strictly
after it, and a timestamp without an offset is read as UTC. A malformed
`since` is a `ValueError` from `parse_notes`, which `pr_notes` turns into `[]`.

### Poll-side forge reads (`pipeline/forge_poll.py`)

The enterprise trigger runner polls a (team, repository) slot from the scheduler
tick, outside any plan, so these functions take the repository explicitly as
`repo_url` (validated by `parse_repo_url`, so a host outside
`PIPELINE_REPO_URL_HOSTS` is refused) and take `forge` as `github` or `gitlab`.
They run under the bound namespace's token, return bounded and sanitised data,
and raise only `ForgeReadError`, whose `str` is one of these kind tokens:

| Kind | Meaning for the poller |
| --- | --- |
| `auth` | The team's token was refused (HTTP 401, or a 403 that is not a rate limit). |
| `rate_limited` | HTTP 429, or a 403 naming the rate limit. `retry_after` carries `Retry-After` in seconds, when given. |
| `unavailable` | A 5xx, a timeout, a failed launch, or any other failure that is not classified. |
| `not_found` | HTTP 404. |
| `malformed` | The `repo_url` is refused by `parse_repo_url`. |
| `unsupported` | The `forge` is not `github` or `gitlab`. |

`rate_budget(forge, repo_url)` returns the tighter of the GitHub `core` and
`graphql` budgets as a `RateBudget`, or `None` when the budget is unknown (any
failed read). For GitLab it is the last merge-request read's headers, see below. `GET rate_limit` does not
count against the limit, so polling it costs nothing. The mapping from `gh`
stderr to a kind is `classify_gh_failure`, the only place that text is read;
the text is matched and then dropped.

GitLab (`pipeline/forge_gitlab_poll.py`) has no repository-wide notes endpoint,
so the poller reads one merge request at a time: `GET
projects/<path>/merge_requests/<iid>/notes?order_by=updated_at&sort=desc&per_page=100`
(then `&page=N` from the second page on), newest updated first, through the
adapter's own runner, so the team's `glab` token and CA bundle apply. The read
stops at the first page that is short, or whose last note's `updated_at` is at
or before `since`, and never reads more than 10 pages (1,000 notes). A note
with no usable `updated_at` never ends the read. At the cap one WARNING is
logged with the host and the page count, and the notes read so far are used.
A failed page fails the whole read. System notes are dropped. `since` keeps a note whose `updated_at` (else
`created_at`) is after it, so an edit is seen. A note whose `updated_at` differs
from its `created_at` comes back with `edited_by_other=True` and is ignored: the
notes API reports no last editor, so an edit by someone else cannot be told
apart from one by the author (ADR 0017, open item 3). Each note carries
`note_id` (`n<id>`), `kind` (`inline` with `path` and `line` when the note has a
`position` naming a new path, else `conversation`) and `pr_handle`.

The GitLab budget is the `RateLimit-Limit`, `RateLimit-Remaining` and
`RateLimit-Reset` headers of the last merge-request read on the host, held per
process. `rate_budget` returns it, and `None` until a read has run. A failed
`glab` call maps to a kind through `classify_glab_failure`: 401 and 403 are
`auth`, 429 is `rate_limited` with its `Retry-After` seconds, 404 is `not_found`,
and anything else is `unavailable`. The stderr text is matched and dropped.

The GitLab ref reads of the trigger runner (ADR 0017, decisions 5, 6 and 13) live
in the same module and use the same runner and kind tokens. Each takes the
project from `repo_url` and encodes it (and any branch) in the path:

| Verb | GitLab read | Returns |
| --- | --- | --- |
| `branch_head(repo_url, branch, etag)` | `projects/<path>/repository/branches/<branch>` | `(sha, None)`. `etag` is ignored: GitLab's ETag is not relied on, so every call reads the head |
| `commit_prs(repo_url, sha)` | `projects/<path>/repository/commits/<sha>/merge_requests` | up to 10 `web_url` values |
| `branch_checks(repo_url, sha)` | `projects/<path>/pipelines?sha=<sha>&per_page=1` | a `CISnapshot` of `{"pipeline": state}`: no pipeline is empty, and `success`, `failed`, `running`, `canceled` and the other statuses of the adapter's table map to their canonical state. A failed read or an unknown status raises `CIStatusUnreadable` |
| `compare_commits(repo_url, base, head)` | `projects/<path>/repository/compare?from=<base>&to=<head>&straight=true` | the commit ids, oldest first, at most the newest 50 |
| `default_branch(repo_url)` | `projects/<path>` | the `default_branch`, validated as a branch name |
| `merge_commit(handle)` | `projects/<path>/merge_requests/<iid>` | `squash_commit_sha`, else `merge_commit_sha`, when the request is `merged` and the sha is 40 lowercase hex; otherwise `None`, and every failure is `None` |

A malformed sha or branch raises `ValueError` before any call. `forge_poll` routes
all six verbs with `gitlab` to this module, so the facade (`pipeline.forge_poll`, same
signatures as the GitHub verbs) reads GitLab through `glab` and never calls `gh`.
An unknown forge still answers `unsupported`.

`repo_notes(forge, repo_url, since)` returns the human notes on the open agent
PRs of one repository, from one `gh api graphql` call per poll. The call reads
the 50 most recently updated open PRs whose head branch starts with `agent/`.
For each PR it reads the last 50 conversation comments, the last 30 review
summaries, and the last 30 review threads with the last 20 inline comments of
each. A PR beyond those 50 is read alone by `pr_notes(forge, handle, since)`,
which takes the PR URL `https://<host>/<owner>/<name>/pull/<n>`, parsed
strictly; any other shape is `malformed` and makes no call. `post_reply(forge,
handle, body)` posts the caller's fixed text as a PR conversation comment, with
the body on stdin and never in argv. For GitLab, `pr_notes` and `post_reply`
take the merge request URL `https://<host>/<group>/<project>/-/merge_requests/<n>`
and go to the merge-request reads above. `repo_notes` stays GitHub only: GitLab
has no repository-wide notes endpoint, so its caller reads each merge request
with `pr_notes`.

Each `PrNote` has a `note_id` prefixed by its kind, so ids never collide:
`c<databaseId>` for a conversation comment, `r<databaseId>` for a review
summary, `i<databaseId>` for an inline review comment. `kind` is
`conversation`, `review` or `inline`. `path` and `line` are set for inline
comments only, and `line` is null when GitHub no longer maps the comment to a
line. `author_forge_id` is the author's database id as a string, and
`pr_handle` is the PR's URL. `edited_by_other` is true when GitHub's `editor`
field names someone other than the author; it is read from that field, not
inferred from timestamps.

Notes come back oldest first by `(created_at, note_id)`, at most `MAX_NOTES`
(100). The cap drops the newest notes, so a cursor set to the last note kept
never skips one. A note is dropped when its author is missing (a deleted
user), when a review has no text once trimmed, or, with `since`, when its
`updatedAt` is not after `since`. An unparseable `since` is `malformed` and
makes no call. Bodies go through the same control-character strip, secret
redaction and length bound as the other forge text.

`branch_head(forge, repo_url, branch, etag)` returns `(sha, etag)` for the head
of `branch`, read with `gh api` and `Accept: application/vnd.github.sha`, so the
body is the bare sha. When the caller passes the `etag` from its last read it is
sent as `If-None-Match`. A `304` answer means the head has not moved: the call
returns `(None, etag)`, whatever `gh` exits with. Whether a `304` is free of
rate cost is documented by GitHub but not asserted here. A body that is not 40
lowercase hex is `malformed`. `branch` must match `[A-Za-z0-9._/-]{1,200}` with
no `..`, and `etag` must be 1 to 200 printable ASCII characters; either is a
`ValueError` before any call.

`commit_prs(forge, repo_url, sha)` returns the `html_url` of the first ten pull
requests that contain commit `sha`, in the order GitHub lists them. `sha` must be
40 lowercase hex, else `ValueError`. A missing commit is `not_found`.

`branch_checks(forge, repo_url, sha)` reads the check runs of commit `sha` and
classifies them with the merge gate's own classifier, so a failing, pending or
cancelled run maps to the same state the merge gate sees. An empty run list is an
empty snapshot, which the caller must not read as red. Any failed read or
unparseable output raises `CIStatusUnreadable` with a fixed message; the forge's
text is never included.

`compare_commits(forge, repo_url, base_sha, head_sha)` returns the commit shas
from `base_sha` to `head_sha`, oldest first, at most the newest 50 when the range
holds more. Both arguments must be 40 lowercase hex, else `ValueError`.

`default_branch(forge, repo_url)` returns the repository's `default_branch`,
validated with the branch rule above; a name that fails it is `malformed`.

The facade routes `gitlab` to the GitLab reads for all five verbs, so `forge_poll.branch_head`,
`commit_prs`, `branch_checks`, `compare_commits` and `default_branch` return the GitLab values
above. The facade still raises `unsupported` for any other forge, with no call made.

Later stories add the merge sha read the poller needs next.

## Plugins (operator-supplied adapters)

Each architectural seam has a built-in default. An operator can replace it by
naming an adapter module in an environment variable: `module:attr`, pointing at
a factory callable. Plugins are **off unless the variable is set**, and a blank
value counts as unset. A bad value raises — at startup or on first use — and
never falls back to the built-in adapter, because a silent fallback would change
who is authenticated or allowed without saying so.

| Seam | Variable | Factory signature | Notes |
| --- | --- | --- | --- |
| Identity provider | `PIPELINE_IDENTITY_PLUGIN` | `factory(secret_reader, env) -> IdentityProvider` | The remote MCP transport accepts it only if the provider sets `network_grade = True` (exactly `True`). `PIPELINE_IDENTITY_PROVIDER` must stay at its `shared-secret` default. The dashboard browser login stays OIDC-only. Requires `PIPELINE_PLUGIN_MODULES`. |
| Authorizer | `PIPELINE_AUTHORIZER_PLUGIN` | `factory() -> Authorizer` | Cached per process: the first plugin authorizer built wins for the life of the process. Requires `PIPELINE_PLUGIN_MODULES`, the loader's module allowlist. |
| Event bus | `PIPELINE_EVENT_BUS_PLUGIN` | `factory() -> EventBus` | `/api/health` reports the selection as `plugin` under `runtime.event_bus`. `PIPELINE_EVENT_BUS` must stay at its `inprocess` default. |
| Lease store | `PIPELINE_LEASE_STORE_PLUGIN` | `factory() -> LeaseStore` with `shared: bool` and `acquire`, `renew`, `release`, `read` (`pipeline/leases.py`) | Unset: a host-local file store in the host state directory. Nothing calls the seam yet. A plugin that fails to load or check raises at first use and never falls back to the file store. Requires `PIPELINE_PLUGIN_MODULES`. |
| Forge | `PIPELINE_FORGE_PLUGIN` | `factory(repo_root) -> Forge` | An instance is cached per repository root. `PIPELINE_FORGE` must stay at its `auto` default. |
| Ticket provider | `PIPELINE_TICKET_PROVIDER_PLUGIN` | `factory() -> TicketProvider` | `PIPELINE_TICKET_PROVIDER` must stay at its `auto` default. |
| Policy settings | `PIPELINE_SETTINGS_PLUGIN` | `factory() -> provider` with `policy_settings(namespace, team) -> {"org": {...}, "team": {...}}` | Read-only org/team policy keys (e.g. `test_scope`, `allow_team_loosen`). Core passes the request's bound namespace and the plan's `team`. No plugin means no org/team layer. A provider call that raises or returns the wrong shape fails closed: the seam returns `{"error": "settings_provider_error"}` (logged at WARNING with the exception type only) and every policy key is treated as restrictive - `test_scope` resolves to `full`. A provider answering `{}` means no org/team layer. A malformed spec raises like every other seam. |
| Settings team | `PIPELINE_SETTINGS_TEAM_PLUGIN` | `factory()` returning an object with `team_for_namespace(namespace) -> str \| None` | Names the team whose settings apply to a plan, from the plan's namespace, instead of its free-text `team` label. `None` keeps the manifest team; unset uses the manifest team, or `local`. An answer that is not a team slug, or an exception, falls back to `local`, so a failure never applies a team's looser settings. Security-sensitive: the team's settings decide test scope, autonomy and the merge gates. Requires `PIPELINE_PLUGIN_MODULES`. |
| Notification channels | `PIPELINE_CHANNEL_PLUGINS` | comma list of `module:attr` registrars | Each registrar is called once with `register_channel_type`; the channel types it registers are ordinary channel types. |
| Namespace resolver | `PIPELINE_NAMESPACE_RESOLVER_PLUGIN` | `factory()` returning an object with `accesses(principal) -> tuple[NamespaceAccess, ...]` | Which namespaces a principal may reach, with its roles in each. Unset: the `default` namespace with the principal's own roles. An empty answer, a duplicate namespace or a wrong-typed entry is refused. Requires `PIPELINE_PLUGIN_MODULES`. See "Namespaces". |
| View scope | `PIPELINE_VIEW_SCOPE_PLUGIN` | `factory()` returning an object with `visible(principal) -> frozenset[str] \| ALL` | Which namespaces plan views (the dashboard plan list) show. Unset: the namespaces the resolver reports. An empty or malformed answer, or an exception, denies the view. Requires `PIPELINE_PLUGIN_MODULES`. |
| Repo access hook | `PIPELINE_REPO_ACCESS_PLUGIN` | `factory()` returning an object with `check(namespace, repo, action, risk) -> AccessDecision` | Consulted before a dispatch, before a merge (scheduler and `approve_merge`), before a repository read, and when a plan naming a `repo_url` is saved, drafted or ingested. `action` is `dispatch`, `merge` or `read`; `read` is the dashboard's file, directory and search routes when they name a `repo_url`, with `risk` `low`. A plan's question is asked as `dispatch` with `risk` `low`, before anything is cloned, so a refused plan clones nothing. `repo` is `host/owner/name`. Unset: no hook, nothing changes. A refusal, an exception or a malformed answer refuses: a dispatch or scheduler merge parks the story with `access refused: <reason>`; `approve_merge` returns the error and leaves the story as it was; a refused read answers 403 `repository access refused`; a refused plan save, draft or ingest returns `access refused: <reason>`. A refused plan whose repository identity cannot be derived returns `access refused: repository_unidentified` when a hook is configured. A plugin must refuse an action it does not know. Requires `PIPELINE_PLUGIN_MODULES`. |
| Repo listing hook | `PIPELINE_REPO_LISTING_PLUGIN` | `factory()` returning an object with `list_repositories(namespace) -> list[dict]`, each item `{"repo": "host/owner/name", "level": str or None, "state": str or None}` | Answers `list_repositories` for the bound namespace. Unset: the distinct repositories of the plans the caller can see, with `level` and `state` null. A plugin that raises, returns a non-list or returns a malformed item fails closed to `repositories_unavailable`. Requires `PIPELINE_PLUGIN_MODULES`. |
| Admission hook | `PIPELINE_ADMISSION_PLUGIN` | `factory()` returning an object with `admit(kind, namespace, context) -> AdmissionDecision` | `kind` is `dispatch`, `spend` or `notification`; `context` carries counts only. Unset: everything is admitted. A refused dispatch is deferred to a later tick (not parked); a refused spend pauses the spend poll; a refused notification is dropped and counted. A hook failure fails closed for dispatch and spend and open for notifications. Requires `PIPELINE_PLUGIN_MODULES`. |
| Command wrap | `PIPELINE_COMMAND_WRAP_PLUGIN` | `factory()` returning an object with `wrap(argv, cwd, kind, namespace) -> list[str]` | Consulted before every command that runs repository-controlled code. `kind` is `agent`, `review`, `test`, `build`, `setup`, `lint` or `validate`. Unset: commands run unchanged. A plugin failure or a malformed answer refuses the command. A wrap that could not complete a command exits 124, 125 or 126 with `job runner: <reason>` as its last stderr line (`reason` is 1 to 64 characters of `a-z0-9_`); a dispatch baseline with such a run is not recorded. Cannot be combined with ssh execution or `PIPELINE_SANDBOX=docker`. Requires `PIPELINE_PLUGIN_MODULES`. |
| Audience | `PIPELINE_AUDIENCE_PLUGIN` | `factory()` returning an object with `members(namespace, plan, audience, owner) -> frozenset[str]` | Subjects in the `plan_owner` or `plan_approvers` audience of a plan, matched against notification instance `principal` settings. Unset: `plan_owner` is the plan's owner and `plan_approvers` is empty. A failing plugin or a non-set return resolves that audience to nobody and logs the exception type. Requires `PIPELINE_PLUGIN_MODULES`. |
| Reference hook | `PIPELINE_REFERENCE_PLUGIN` | `factory()` returning an object with `allow(from_namespace, to_namespace) -> bool` | Decides `blocked_by` entries of the form `ref:<namespace>:<plan>:<story_key>`. **Unset refuses every such reference**; only an answer of exactly `True` allows one. Plain `<plan>:<story_key>` entries are unaffected. Requires `PIPELINE_PLUGIN_MODULES`. |
| Secret providers | `PIPELINE_SECRET_PROVIDER_PLUGINS` | comma list of `module:attr`; each object has `name` and `get(name) -> str \| None` | Extra providers for `secret://<provider>/<name>` references, beside the built-in `env` and `file`. See "Credentials". |
| Scheduled intake | `PIPELINE_INTAKE_PLUGINS` | comma list of `module:attr` callables `run(now) -> None` | Each is called once per scheduler tick, after Jira intake, to create plans from the operator's own sources. Skipped while `PIPELINE_PLAN_APPROVAL` is off. A plugin that raises is logged by exception type and the others still run. Requires `PIPELINE_PLUGIN_MODULES`. |
| Persona source | `PIPELINE_PERSONA_PLUGIN` | `factory()` returning an object with `persona_guidance(namespace, name) -> dict \| None` | Per-namespace editable guidance for a shipped persona. See "Persona provider" below. |

Every refusal by the repo access, admission and reference hooks appends one
host audit record carrying the action and a reason token. A hook's reason must
be a lower-case token (`^[a-z][a-z0-9_]{0,63}$`); any other value is recorded as
`unspecified`. No plan, story, repository or hook free text is recorded.

**Spec format.** `module:attr` — a dotted Python module path, one colon, and a
public identifier attribute: no file paths, no spaces, no leading dot, no
trailing newline, and no `_private`/`__dunder__` attribute. A standard-library,
builtin or frozen module is refused outright, so `os:system` can never be a
plugin.

**Conflict rule.** A plugin variable together with a non-default built-in
selector is an error, not a win for either: `PIPELINE_IDENTITY_PLUGIN` plus
`PIPELINE_IDENTITY_PROVIDER=oidc`, or `PIPELINE_EVENT_BUS_PLUGIN` plus
`PIPELINE_EVENT_BUS=nats`, raises. The built-in selector at its default value
agrees with the plugin.

**Trust.** A plugin is code run with the server's privileges, and it is chosen
only by operator-controlled environment — never by plan, job, manifest or
request data. Whoever can set the variable runs code in the orchestrator. The
enterprise image can supply modules from `/app/overlay` (a module placed under
that directory is importable as `overlay.<module>`). `PIPELINE_PLUGIN_MODULES` narrows the
loader to an allowlist of module prefixes; it is required for the identity and
authorizer seams and recommended wherever more than one principal can write the checkout.

**Error behavior.** Error messages name the variable and never echo the spec
value, which may carry a path or a secret. A refused spec imports nothing.

## Persona provider

A persona file under `AGENTS_DIR` is split at a `<!-- pipeline-contract -->`
line. The text above the marker is editable guidance. The text below it, which
holds the reviewer verdict and Blocking-line formats, the overlord ruling
fields and the story-run section, is the contract the pipeline parses. The
contract is always read from the shipped file, never from the provider.

`persona_guidance(namespace, name)` returns `None` to keep the shipped text, or
`{"guidance": str, "version": int, "scope": "org" | "team"}`. The guidance must
be non-blank, at most 40,000 characters and must not contain the marker. The
version is an int of at least 1; a bool is refused. The provider is asked on
every persona read with the bound namespace, and its answer is not cached.

Any other answer, or an exception from the provider, makes the read use the
shipped text. The read logs one WARNING carrying the persona name and a reason
token or error type, never the guidance text, and it never fails a dispatch,
a review or an overlord ruling. The persona's model is not part of this seam.

## Credentials (operator-supplied provider)

Every operator credential the core needs is obtained through one seam,
`app/credentials.py`. The core **reads** credentials there; it **never stores or
writes** them. There is no credential cache on disk, no state written back to the
provider, and no path by which a resolved value is persisted.

**Off unless selected.** The seam is disabled by default: the open-source
behaviour — read the value from the process environment or from the documented
file — is unchanged. An operator selects a provider with
`PIPELINE_CREDENTIALS_PLUGIN=module:attr` (see
"Plugins (operator-supplied adapters)" for the spec format, the module allowlist
and the trust model). A bad plugin **raises** — a bad spec, an import failure, a
factory that does not return a provider, or a provider that fails on `get` — and
never falls back to the ambient environment values. The plural
`PIPELINE_CREDENTIALS_PLUGINS` is refused outright: the seam has exactly one
provider, and silently ignoring a configured list would be a fallback.

**The interface.** The plugin is a factory callable:

```
factory() -> CredentialProvider
```

and the provider implements one method:

```
get(ref) -> Credential | None
```

`None` means "not configured" and is different from an error; a provider failure
raises, it does not return `None`. A `Credential` carries a `SecretValue` (an
opaque, unprintable value whose raw string is reachable only through `.reveal()`)
and an optional expiry in epoch seconds.

**The reference.** `get` receives a `CredentialRef`:

| Field | Meaning |
| --- | --- |
| `purpose` | The credential class: `env`, `model`, `forge`, `notification` or `secret` |
| `name` | The credential within that class — an environment-variable name for `env`, a fixed name for `model` and `forge`, the channel's configured reference for `notification`, `provider/name` for `secret` |
| `namespace` | The namespace the request is bound to (see "Namespaces"): `default`, a single-segment identifier, or a two-segment `<org>/<team>` key. The value is opaque to the seam |
| `scope` | Optional extra selectors as `(key, value)` pairs — a plan, a repository or a tenant. Empty when the caller has nothing narrower to offer |

The purposes resolved through the seam in this release:

- `env` — the `name` is an environment variable name. The default provider reads
  only a declared allowlist of `env` names, so the seam cannot be used to read an
  arbitrary orchestrator variable.
- `model` — `anthropic_api_key`, `claude_oauth_token`, `ollama_api_key` and `openai_api_key`.
- `forge` — `github_token`, injected into a dispatched agent as `GH_TOKEN` in a
  non-default namespace. The pipeline's own `git push`, `gh pr create`, merge
  and CI-status commands for that namespace use the same token, passed in the
  child environment only. The process's own forge token is never used for a
  team namespace, and a team without a token gets none, so its remote calls fail.
  The operator's own stored `gh` login and git config are hidden from a team
  namespace's commands too, so a team without a token cannot act as the operator.
  `gitlab_token` and `gitlab_base_url` do the same for a team on GitLab. A team
  namespace's child processes get `GITLAB_TOKEN` and `GITLAB_HOST` (the origin)
  from them, and the pipeline's own git commands for that team get a credential
  helper for that origin only. The helper answers git with username `oauth2` and
  the token read from `GITLAB_TOKEN` in the child environment, so the token never
  appears in a URL or argv. `gitlab_base_url` must be a bare
  `https://<host>[:<port>]` origin (no userinfo, path, query or fragment); when the
  credential is missing the origin is `https://gitlab.com`. The origin's host, with
  its port when not 443, must be listed in `PIPELINE_REPO_URL_HOSTS`. An origin that
  fails either check gives the team no GitLab values at all, and the log names only
  the namespace. Team commands never see the operator's GitLab variables
  (`GITLAB_TOKEN`, `GLAB_TOKEN`, `CI_JOB_TOKEN`, `GITLAB_HOST`, `GL_HOST`,
  `GITLAB_URI`, `GITLAB_API_HOST`), and the operator's glab config directory is
  replaced by an empty one.
- `notification` — the reference a notification channel instance configures: `password_ref` (e-mail), `webhook_url_ref` (Slack), or `url_ref` and `secret_ref` (the signed `webhook` type; see "Notification routing"). The lookup carries the namespace the notice is being delivered for, so a credentials plugin can tell which team a notice belongs to.
- `secret` — a `secret://<provider>/<name>` reference. `env` reads an
  environment variable and only in the `default` namespace; `file` reads a file
  under `PIPELINE_SECRET_FILE_ROOT` that must resolve inside that root (symlink
  escapes are refused) and must not be readable by group or others; any other
  provider comes from `PIPELINE_SECRET_PROVIDER_PLUGINS`. A refusal names the
  failure class only.

**Per-namespace resolution.** The `default` namespace keeps reading the
environment exactly as before. Any other namespace is refused before the
environment is read: its model and forge credentials come only from the
credentials plugin, and when the plugin has nothing for it the refusal is
`credential_missing`. A dispatched agent in a non-default namespace never
inherits the process forge token or OAuth token; it gets `GH_TOKEN` only from
the seam, or none.

**What stays environment- or file-based in the `default` namespace** and is
planned to move to the seam later: the other forge tokens (`GITHUB_TOKEN`,
`GITLAB_TOKEN`, `GLAB_TOKEN`, `CI_JOB_TOKEN`), the ticket provider keys
(`PLANE_API_KEY` and its siblings), the git clone token file, and the
deployment-level OIDC client secret and NATS credentials file
(`PIPELINE_NATS_CREDS_FILE`). Until each one moves, its existing environment
variable or file location remains the source of truth.

**THE RULE.** A dispatched agent child is prompt-injectable, so it **never
receives a raw operator credential** except through the one injection function
for its credential class. The raw string is obtained with `.reveal()` only inside
that function, and everything else treats a `SecretValue` as opaque:

| Credential class | The one injection function |
| --- | --- |
| The model credential | `_first_party_claude_env` in `app/backend_claude.py` — the only place the model credential is injected |
| The notification e-mail password | `_secret_text` in `pipeline/notification_email.py` |
| The notification Slack webhook URL | `_secret_text` in `pipeline/notification_slack.py` |

`pipeline/execution.py` additionally strips a denylist of credential-bearing
environment names (`_AGENT_SECRET_ENV`) from every local child environment, so a
value that never leaves the orchestrator cannot be reached even indirectly.

**Observability.** A credential value is **never logged** — not the raw string,
not a prefix, not a length. Every resolve logs **one** record carrying
`credential_purpose`, `credential_name`, `credential_namespace` and
`credential_outcome` (`ok`, `unset`, `invalid`, `expired` or `error`), and nothing
else about the value. Errors name the reference, the provider or the failure
class.

## Enabling the overlord

The overlord's failure-triage sweep rules on parked and failed stories. It is off until you turn it on, and the new park-class actions stay in shadow until you promote them.

1. **Turn the sweep on.** Set `PIPELINE_AUTO_TRIAGE=1` in the scheduler's environment. Unset (or any value other than `1`, `true`, `yes` or `on`) means off. The shipped launchd template sets it to `1`; see Launchd Install & Reload.
2. **Start in shadow.** `PIPELINE_TRIAGE_MODE` defaults to `shadow`. In shadow, the five park-class actions (`resolve_rebase`, `retry_transient`, `rebrief`, `approve_test_edit`, `resume_review`) are recorded and notified as "would have done", and the story is left untouched. `PIPELINE_TRIAGE_MODE=execute` runs them. The switch is global, so it promotes all five at once; see the promotion rule in `overlord-policy.md`.
3. **Read the digest.** A sweep that ruled on at least one story sends one `triage_sweep_summary` notification. It gives the ruling count, counts by park class and by action, and the story keys split into `Executed`, `Shadow` and `Held`. `Shadow` was recorded but not run. `Held` left the story for a human (`dry-run` autonomy, or a `park_for_human` ruling). `Executed` ran its action. The digest is capped at 1000 characters and carries no rationale text.
4. **Read the decisions log.** Each ruling is appended to the plan's decisions log with `decided_by: overlord-triage` and the observed `park_class`. Each execution record carries `mode` (`shadow`, `dry-run`, or the autonomy level) and the story's prior status and parked reason, so an action can be reversed by hand. Each `failure triage` and `high-risk merge adjudication` record carries an `input` object (the redacted question part of the prompt, everything except the policy text, capped at 16000 characters with a `truncated` flag; sha256 of the prompt and of the policy text; context-source digests; the overlord backend and model; the park class) so the ruling can be replayed; records written before this change have no `input`, and the dashboard's plan-detail response omits `input`.
5. **Know what executes today.** Any `PIPELINE_AUTONOMY` other than `dry-run` executes the seven existing actions (`escalate_model`, `split_story`, `repo_issue`, `park_for_human`, `mark_done`, `patch_acceptance`, `amend_scope`) once the sweep is on, whatever `PIPELINE_TRIAGE_MODE` is. That includes the default `gated`. `PIPELINE_AUTONOMY=full` also adjudicates `risk: high` merges, and a `proceed` ruling merges only when the plan's triage mode is `execute` and the authority matrix's `high_risk_merge` tier is `auto+notify` or `auto` (shipped: `human`); in `shadow` (the default) the ruling is recorded and the merge is held for a human. The five new actions are shadow by default because their executors are new. Set `PIPELINE_AUTONOMY=dry-run` to keep the sweep recording and notifying without acting.
6. **Scoped suite evidence.** For a story dispatched with `test_scope` resolving to `scoped`, the suite check the overlord sees runs that story's recorded scoped targets, not the full suite. A timeout or error fails open to silence (`PIPELINE_TRIAGE_SUITE_TIMEOUT`, default 240 seconds).

### Promotion rule (shadow to execute)

Set `PIPELINE_TRIAGE_MODE=execute` only when all of the following hold, measured over every park class the four actions cover and checked against live evidence (git, PR and suite):

- at least 20 shadow decisions have been reviewed;
- no reviewed decision is a **false proceed** (a recommended action that was wrong or unsafe to take);
- **false parks** (a ruling that held a story the reviewer judged safe to act on) are at most 10% of the reviewed decisions.

The 20 and the 10% are the shipped defaults and the loosest values allowed. An organization tightens them with the authority-matrix rules `readiness.min_paired` and `readiness.max_false_park_percent` (`overlord-authority.json`, or a team layer that may only tighten further). An org-layer value outside the rule's bounds makes the matrix unusable, so the shipped defaults apply; a team-layer value looser than the org's is refused as a violation and the org's value stands. The report prints the thresholds in force and each class's current matrix tier, or `not governed` for a park class the matrix does not name.

Any false proceed sets `PIPELINE_TRIAGE_MODE` back to `shadow` until the rule is met again.

`python -m pipeline.triage_readiness --plan <plan> [...]` (or `--all`; `--json` for JSON) does the counting: it pairs each shadow ruling with the human resolution recorded beside it (by `pipeline.unpark` or `unblock_story`) and prints, per park class, the shadow and paired counts, agreements, false proceeds, false parks, the false-park rate and whether the class is eligible. It is read-only. `--since YYYY-MM-DD` (UTC, inclusive) counts only rulings whose `decided_at` is on or after that date, and a human resolution pairs only with a counted ruling; a ruling with a missing or unparseable `decided_at` is left out when `--since` is given. A malformed or future date exits 2. With `--since` the table opens with a `since: <date>` line and `--json` carries `since` in each class. Every report has a `latest` column (and JSON key): the date of the most recent counted ruling in the class, `-` when none. Every ruling record carries `reason_key`, a short normalised form of the park reason (else the failure reason): redacted, cut at the first `:` or newline within 80 characters, lowercased, digit runs as `N`, hex runs of 7 or more as `H`, `(none)` when empty. `--unknown-breakdown` replaces the report with one row per `reason_key` in the `unknown` class for the selected plans and `--since` window (key, shadow, paired, agree, false-park, latest date), most shadow rulings first, at most 40 rows then `... and N more keys`; with `--json` it is a list of objects (`reason_key`, `shadow`, `paired`, `agree`, `false_park`, `latest`). Records written before the field are grouped under `(not recorded)`. A pairing whose resolution was inferred from story history by `pipeline.triage_backfill` (`inferred: true`) is reported apart as `paired_inferred`, `agree_inferred`, `false_proceed_inferred`, `false_park_inferred`, and counts toward the thresholds only with `--include-inferred`.

**Backfilling past rulings.** `python -m pipeline.triage_backfill --since YYYY-MM-DD [--plan <plan> ...] [--apply]` answers the unanswered rulings since that date from each story's own history, when the history is certain: a person's merge or a `merge_held` judgment is `merge_held`, a patched brief is `rebrief`, a `scope_widen` judgment is `amend_scope`, a `dispatch` by a person is `retry`, and a story still parked with no person on record is `park`. A manual unpark is undetermined, because it may have widened scope. Any other ambiguous history is also undetermined and writes nothing. A dry run is the default and prints a table per park class (rulings, inferred by action, undetermined). `--apply` writes each inferred answer as a `human resolution` with `source: "backfill"` and `inferred: true`; a second run writes nothing. It never changes a ruling, a story or a plan.

`--scope` sets which decisions are pooled before each class is judged. `deployment` (the default for `--all`) pools every plan's decisions and reports them once under the key `deployment`. `team` pools the plans of each namespace the store binds them to, keyed by namespace, and never mixes two namespaces. `plan` (implied by `--plan`) judges each plan on its own, keyed by plan name. The thresholds, the pairing and the verdict are the same in every scope; pairing always happens inside one plan, and a false proceed in any plan blocks its class at deployment or team scope. The report has the same shape for every scope, with the scope key in place of the plan name. A plan name held in two namespaces has no unique key at `plan` scope, so that scope refuses it and names `--scope team` or `deployment`. The deployment scope is an operator report: the readiness report is only a CLI output, and no HTTP route exposes it, so the scope adds none. See ADR 0014 (amendment, 2026-11-25).

A false park is a `park_for_human` ruling the person resolved without parking the story and without supplying anything: a `retry`, a `resume_review`, or an `other` with no input. A park answered with input counts as agreement and is tallied as `park_needed_input` beside the class's verdict. Input is any of: `human_action` `amend_scope`, `rebrief` or `approve_test_edit`; a non-empty `files_added`; or `brief_changed` set to `true` on the resolution (an unblock that appended a note to the brief). `park_needed_input` is 0 in every class with no such answer. A proceeding ruling is scored as before: a human park after it is a false proceed.

**Replaying rulings.** `python -m pipeline.overlord_replay (--plan <plan> [...] | --all) [--policy FILE] [--context DIR] [--runs N] [--limit N] [--json]` asks the overlord again about recorded rulings and scores the new answers against the human resolutions, with the same pairing as `pipeline.triage_readiness`. It scores a park answered with input as a false park, where the readiness report counts it as agreement. Use it to see what a change to `overlord-policy.md`, to a context source or to the overlord model would have done to recorded rulings before it goes live.

- Each ruling's prompt is rebuilt from the `input` snapshot it recorded. `--policy FILE` replaces the policy text of `failure triage` prompts; a `high-risk merge adjudication` prompt carries no policy text, so `--policy` does not apply to it. `--context DIR` replaces the context block of every prompt with one source per regular file in `DIR` (not recursive, sorted by name); without it, the recorded context snapshots are used.
- Skipped, and counted per reason: `no_input` (a record written before the snapshot existed), `truncated` (the recorded question was cut short, so it is incomplete), and `context_unavailable` (a recorded context snapshot cannot be loaded or verified, and `--context` was not given). Merge adjudications with an empty ruling (an unparseable reply that failed closed) are not rulings and are not reported.
- Each replayed ruling costs `--runs` overlord calls (1 to 5, default 1). `--limit` caps the rulings replayed per plan, newest first (default 50, minimum 1), so the cost is at most `rulings x runs` model calls per plan.
- A failed call, or a merge reply with no parseable `RULING`, is scored the way the gate treats it: a triage run parks the story and a merge run holds the merge. `flips` counts first-run answers that differ from the recorded ruling; `unstable` counts rulings whose runs disagree with each other.
- Read-only: it calls the overlord and reads the decisions log and context snapshots. It never writes a store, a decisions log, a manifest or a notification, and never executes a ruling. A replayed triage action the park class does not allow is parked, as the live path does.
- Exit 0 on a report; 1 when a decisions log, `--policy` or `--context` cannot be read (the message names no path).

Rulings and human resolutions are stored in the record store - the same decisions stream `pipeline.triage_readiness` reads - when the configured store keeps its own decision records; the file store keeps them in `<plan>.decisions.json`. Records written to `<plan>.decisions.json` before this change stay in those files and are not counted by a store-backed report.

A high-risk merge is a shadow decision too, and it is reported as its own class, `high_risk_merge`, from the `high-risk merge adjudication` records (the ones whose `ruling` is `proceed` or `park`). It is scored on its own rule, because the human answer to a merge adjudication is `merge_held` rather than `park`: a `proceed` ruling is a **false proceed** unless the human action was `merge_held`, and a `park` ruling is a **false park** when the human action was `merge_held`. Every other pairing agrees. An adjudication whose `ruling` is empty (an unparseable reply) is not counted. Each such ruling records `head_sha`, the story branch head it was made on (an empty string when unknown), and the `merge_held` human resolution records `head_sha`, the head that was merged. For this class only, rulings that carry a `head_sha` are grouped by `(story_key, head_sha)` and the latest ruling in each group is the one result, so a story held again at every CI state change counts once per commit. Rulings with no `head_sha` (history, or an unknown head) are counted one each, as before. When the ruling and the resolution both carry a `head_sha` and the two differ, the human acted on a different commit than the overlord ruled on, so the pair is `superseded`: it counts as neither agreement, false park nor false proceed, and is excluded from `paired` and from the false-park rate. The report shows it as the `super` column and the `superseded` key in `--json`. If either side has no `head_sha`, the pair is scored as above.

**Rehearsing full autonomy.** Before a class is promoted on a real repository, run full autonomy against a throwaway mirror of it and replay a plan that already finished for real. [docs/guides/OVERLORD_REHEARSAL.md](docs/guides/OVERLORD_REHEARSAL.md) is the runbook; it spends model usage like a real run. `python -m pipeline.rehearsal_report --plan <plan> --repo <checkout> --reference <branch> [--rehearsal-branch <branch>] [--json]` then compares each story's rehearsal merge with the reference merge, lists the rulings and the executed triage actions beside them, and flags the stories a person would have held. It is read-only.

Before the overlord rules on a high-risk merge in full autonomy, the merge gate runs the repo's own tests, build and lint on the branch head (the same detached job as the merge re-verify, with lint added). The story stays `pr_open` while the job runs, and nothing is ruled, parked or merged in the meantime. A red result parks the story with `high risk held: local checks red @ <sha>` without asking the overlord. Otherwise the result is rendered as a `LOCAL CHECKS:` line in the adjudication prompt, and `unavailable (<error>)` or `not run` is missing evidence rather than a pass. After a ruling, the post-ruling re-verify is skipped when the same commit already passed these checks. The prompt also carries a `DIFF EVIDENCE` block: the diff stat, the declared `files`, the files outside them, the existing tests modified or deleted, and a redacted production diff excerpt capped at 24000 characters. The excerpt is split per file: decision-forming modules (`PROTECTED_MODULES`, `_VERDICT_FORMING_MODULES`, read from the base branch) come first, then other files under `pipeline/`, `app/` and `scripts/`, then everything else. Each file gets an equal share of the budget, a file under its share returns the rest to the others, and a cut file ends with `[<path>: <shown> of <total> lines shown]`. When any file was cut, a `not fully shown: <path> (<shown>/<total> lines), ...` line (at most 20 names, then `... and N more`) and a final `[truncated]` follow, and the ruling record carries `diff_truncated: true` (otherwise `false`); `evidence_complete` is unchanged by it. A git failure renders it as `unavailable`. The overlord rules on high-risk merges only when the PR checks read `pass`, `fail`, `none` or `cancelled`. `pass` and `fail` conclude: the record carries `evidence_complete: true`. `none` (no CI configured) and `cancelled` will not change by waiting, so they rule with `evidence_complete: false` and a `CI NOTE:` line in the prompt saying so. Any other read - `pending`, `unreadable`, a snapshot with no state, or a failed gather - defers the ruling: the hold stands, no overlord call is made and no decision record is written. The gate re-adjudicates the hold through the same re-adjudication path as any merge-gate park, once a later read changes state. A `pass` produced by a disabled merge CI gate is ruled with `evidence_complete: true` and a `CI NOTE:` saying the gate is disabled for the repository. Triage readiness (`pipeline/triage_readiness.py`) leaves a record with `evidence_complete: false` out of every count and reports it as `incomplete_evidence` for its class; a record without the field is history and is counted as before. When the deployment's test policy skips host tests (`host_tests_skipped`, scoped stories), the `LOCAL CHECKS:` line says `tests skipped (host tests are skipped by deployment policy; PR CI is the test evidence)` rather than presenting the skipped tests as missing evidence. A check with nothing to run records `none`, and `none` never passes or fails anything: `tests none` (the story declares no acceptance block, so PR CI is the test evidence) and `build none` (no build command detected) render with their reason, while a build gate that is turned off stays `skipped`. A shadow ruling runs no local checks by design, so its absent result reads `LOCAL CHECKS: not run (shadow ruling: ...)`, which is not missing evidence; live rulings keep `not run`. The `module lists:` section names a list whose file the repository lacks at both the base and HEAD as `module lists: not applicable (<LIST>: this repository has no <path>)`, which yields no `MISSING` entry; a file present at the base and absent or unreadable at HEAD stays `module lists: unavailable (<LIST>)`.

## Configuration (environment variables)
### Message broker (NATS JetStream)

`PIPELINE_EVENT_BUS=nats` replaces the in-process bus with the NATS JetStream
bus, so events survive a process restart and are delivered across processes
(the scheduler daemon runs the durable consumers). `inprocess` and `jsonl` keep
the in-process bus; `PIPELINE_EVENT_BUS_PLUGIN` replaces the selection entirely
with an operator-supplied bus (see the "Plugins (operator-supplied
adapters)" section).
`/api/health` reports the selection under `runtime.event_bus`,
and — only when it is `nats` — the broker's delivery state under
`runtime.broker`.

| Variable | Default | Purpose |
| --- | --- | --- |
| `PIPELINE_EVENT_BUS` | `inprocess` | Bus selection: `inprocess`, `jsonl` or `nats`, or an operator-supplied bus via `PIPELINE_EVENT_BUS_PLUGIN`. An unsupported value is reported as `invalid` in `/api/health` and refused by the pipeline itself. |
| `PIPELINE_NATS_URL` | *(required when the bus is `nats`)* | Server URL, `nats://host:port` or `tls://host:port`. A non-loopback host must use `tls://` or set `PIPELINE_NATS_TLS_CA_FILE`. |
| `PIPELINE_NATS_STREAM` | `PIPELINE` | JetStream stream name. The managed stream captures the `pipeline.>` subjects. |
| `PIPELINE_NATS_MANAGE_STREAM` | unset (`0`) | `1` lets the bus create the stream when it is missing; otherwise a missing stream is refused before anything is published. |
| `PIPELINE_NATS_CREDS_FILE` | unset | Optional NATS user-credentials file; it must be readable by its owner only (mode `600`). |
| `PIPELINE_NATS_TLS_CA_FILE` | unset | CA bundle used to verify a `nats://` connection to a non-loopback host. |
| `PIPELINE_NATS_TLS_CERT_FILE` | unset | Client certificate (PEM) presented to the broker, for a broker that verifies its clients. Must be set together with `PIPELINE_NATS_TLS_KEY_FILE`, and needs a `tls://` URL or `PIPELINE_NATS_TLS_CA_FILE`. |
| `PIPELINE_NATS_TLS_KEY_FILE` | unset | Private key (PEM) of `PIPELINE_NATS_TLS_CERT_FILE`; it must be readable by its owner only (mode `600`). |
| `PIPELINE_NATS_DURABLE_TYPES` | `notification,agent_done` | Comma-separated event types that get one durable consumer each. Unset means the default set; set-but-blank means no durable types. A listed type is handled only by its durable consumer, never also inline by the publishing process. |
| `PIPELINE_EVENT_PUBLISH_TIMEOUT_S` | `5` | Upper bound on one publish, and on the connection dial. |
| `PIPELINE_EVENT_PUBLISH_CONNECT_RETRY_SECONDS` | `0` | How long a publish keeps retrying a *refused* connection before it reports the broker unreachable; `0` (the default) disables the retry, so one publish is bounded by its publish timeout exactly as before. Only the connection is retried, always before anything is sent, so a publish timeout or a JetStream refusal is never retried. The `deploy/standalone/compose.yaml` stack sets `30` so the pipeline rides out the window in which it must start before NATS can listen. Read at call time; an unusable value falls back to the default with a warning. |
| `PIPELINE_EVENT_MAX_DELIVER` | `5` | Delivery attempts before an event is dead-lettered. |

`runtime.broker` maps each durable consumer (named `pipeline-<type>`) to
`pending` (not delivered yet), `redelivered` (repeated deliveries) and
`dead_lettered` (messages retained on that type's `pipeline.deadletter.<type>.>`
subject). It is cached for 30 seconds, and an unreachable broker reports
`{"reachable": false}` instead of failing the health check.

If the broker cannot be reached when the scheduler daemon starts, the daemon keeps retrying in the background (after 1 s, doubling to a 30 s ceiling) and starts the durable consumers as soon as the broker answers; events published in the meantime wait in the stream. A failed attempt is not logged: the daemon logs one warning when it first fails to connect and one info line when the consumers start.

**Delivery contract** — the authoritative statement is
[ADR 0010](docs/adr/0010-event-delivery-contract-and-nats-jetstream.md).
Delivery is **at-least-once**: a message is acked only after every handler
registered for its type has returned, so a crash mid-handling redelivers it and
handlers must be idempotent. The publisher sets the `Nats-Msg-Id` header, which
the stream uses to deduplicate a repeated publish. A handler that raises causes
a `nak` with exponential backoff; once the delivery count reaches
`PIPELINE_EVENT_MAX_DELIVER` the raw message is republished to
`pipeline.deadletter.<type>.<plan>`, an `event_dead_lettered` record is
appended to the plan's sidecar, and the message is acked.

A minimal local broker (the `-js` flag enables JetStream; without it the bus's
stream check fails):

```
nats-server -js
```

### Launchd Install & Reload

The launchd plist files in this repository are templates. The running daemon reads only the installed agent under `~/Library/LaunchAgents/com.fagan.pipeline.advance-scheduler.plist`. To apply a change to the running daemon you must:

1. Edit the installed plist surgically (do not replace the whole file).
2. Reload the daemon with `scripts/reload_pipeline_daemon.sh` (or equivalently `launchctl unload` then `launchctl load` on that path).

The change has **no effect until this reload** happens.

**Drift warning**: The installed agent can differ from the repo copy. On this machine the installed plist sets `PIPELINE_MAX_CONCURRENT_AGENTS=2`, along with several other knobs the repo template does not carry, and it does **not** pin `PIPELINE_LOCAL_NUM_CTX` at all (locally-dispatched models take the per-model tuning table values instead — see above). A wholesale regenerate-and-install would silently drop these local overrides.

`PIPELINE_AUTO_TRIAGE` is now enabled (`PIPELINE_AUTO_TRIAGE=1`) in the shipped `launchd/com.fagan.pipeline.advance-scheduler.plist.template`, so a fresh install gets the triage sweep on by default. **Existing installs must add `<key>PIPELINE_AUTO_TRIAGE</key><string>1</string>` to their installed `~/Library/LaunchAgents/com.fagan.pipeline.advance-scheduler.plist` and restart the scheduler** (see Launchd Install & Reload above) for it to take effect — the installed plist is operator-local and is not updated by this repository.

Set global vars in your shell profile; set per-project overrides in the project's
`.mcp.json` `env` block.

### Ollama serving parallelism (`OLLAMA_NUM_PARALLEL`)

`OLLAMA_NUM_PARALLEL` is how many requests one Ollama runner serves
concurrently, and **each slot allocates the full `num_ctx`** — so the runner's
total KV reservation is `num_ctx` × `OLLAMA_NUM_PARALLEL`, and that product is
what has to fit the GPU. See the per-model tuning table above: on the 24GB M4
this was settled on, ~163840 tokens total (81920 per slot at
`OLLAMA_NUM_PARALLEL=2`) is the 100%-GPU ceiling, and above it Ollama falls
back to `CPU_REPACK` and the runner goes mostly to CPU. Two consequences:

- `PIPELINE_MAX_CONCURRENT_AGENTS` must not exceed `OLLAMA_NUM_PARALLEL`, or
  extra local dispatches queue behind slots that were never sized for them.
  `pipeline/dispatch.py` warns when the running server's detected slot count is
  lower than the concurrency cap; that warning is a stop sign, not noise.
- Raising `OLLAMA_NUM_PARALLEL` without lowering the per-model `num_ctx` (or
  the reverse) silently blows the budget. The old pairing of 4 slots × 131072
  per slot reserved 524288 tokens — 3.2× the ceiling — and is what made a
  2026-09-18 benchmark run unusable (68% CPU, 129s model load).

Ollama.app is a Squirrel login item and inherits its environment from the
launchd session **at the moment it launches**, so the slot count has to be in
place before the app starts; and a `launchctl setenv` typed into a shell does
not survive a reboot. `launchd/com.fagan.ollama-num-parallel.plist` is a
one-shot `RunAtLoad` agent that re-applies it at every login:

```sh
cp launchd/com.fagan.ollama-num-parallel.plist ~/Library/LaunchAgents/
launchctl load ~/Library/LaunchAgents/com.fagan.ollama-num-parallel.plist
```

If Ollama is already running when the value changes, the live runner keeps its
old slot count until Ollama restarts (quit and reopen Ollama.app, or
`pkill -KILL -f 'ollama serve' && open -a Ollama`) — the agent only sets the
environment that a *later* launch inherits.

### Minimal configuration

This repo defines over a hundred `PIPELINE_*`/`LOCAL_AGENT_*` variables, but
the overwhelming majority are tuning knobs with sane defaults — empirically-set
timeouts, retry budgets, and per-model overrides that only matter once you're
running local dispatch at scale. **A first deployment using the default
`claude` backend for every role needs none of the `PIPELINE_*` tuning knobs
below — but it does need provider selection and tool authorization (see
*Per-role provider/model configuration* above and README's *Provider
selection & authorization*): the shipped registry
routes no roles, so set `PIPELINE_BACKEND_<ROLE>` (or a `roles` block in a
`PIPELINE_MODEL_REGISTRY_PATH` registry) per role, and run `gh auth login`
plus the Claude Code CLI's own login before the first dispatch. Set these,
and leave everything else at its default until you have a concrete reason to
change it:

A GitLab repo needs `glab` instead of `gh`: the image ships `glab`, and its
token comes from `GITLAB_TOKEN` (with `GITLAB_HOST` for a self-managed instance)
rather than a `glab auth login`. Set `PIPELINE_FORGE=gitlab` (or leave it at `auto`
and let the origin remote's hostname resolve it). The pipeline then drives
merge requests rather than pull requests; every other verb behaves the same. `open_pr` pushes the branch first, and a refused `glab mr create` or `glab mr merge` is reported as a failure (the story parks or records a merge error), never as a created or merged merge request.

To prove every GitLab verb against a live project before a team relies on it, run the hand-run smoke script `scripts/smoke_gitlab_forge.py`. It is manual: no CI job or pipeline step runs it. Export `GITLAB_TOKEN` (and `GITLAB_HOST` for a self-managed instance), then run `python scripts/smoke_gitlab_forge.py --repo <path to a local clone> [--merge] [--rerun] [--ci-timeout 600]`. The token is read from the environment only; there is no flag for it. Point the clone at a throwaway GitLab project whose `.gitlab-ci.yml` publishes a JUnit report (`artifacts:reports:junit`), because the `test_report` and `pr_notes` steps check for it. The script exits 2 without a token, when the clone's origin is not a GitLab host, or when the working tree is dirty. It creates a `fagan-smoke-<UTC timestamp>` branch with one commit adding `fagan-smoke.txt`, then prints one `<verb>=ok` or `<verb>=FAILED <reason>` line per verb and exits 0 only when every attempted verb is ok. Without `--merge` it leaves the merge request open and prints its URL. With `--merge` it prepares, merges and verifies the request, then deletes its remote branch. The local branch is always removed. Output carries no token, API body or credential-bearing URL.

| Variable | Why you'd set it on day one |
|---|---|
| `PIPELINE_BACKEND_<ROLE>` | **Required setup, not a tuning knob**: the shipped `model_registry.json` ships no `roles` routing, so each role falls back to the `claude` backend unless you select a provider — via this var (e.g. `PIPELINE_BACKEND_DISPATCH=ollama`), a plan's `role_config`, or a `roles` block in a registry file pointed at by `PIPELINE_MODEL_REGISTRY_PATH` |
| `PIPELINE_MODEL_REGISTRY_PATH` | Point the pipeline at your own registry JSON — conventionally the gitignored `model_registry.local.json`, which keeps personal per-role routing out of the repo |
| `REPO_ROOT` | Point the pipeline at the project it should operate on — almost always required; defaults to `.` |
| `PLAN_DIR` | Only if you don't want plans/manifests in the default `~/.claude/plans` |
| `PIPELINE_AUTONOMY` | Set to `dry-run` for your first plan on any new deployment (see Autonomy levels below); move to `gated` once you trust it |
| `PIPELINE_RISK_THRESHOLD` | Leave at `low` until you've watched a `gated` run go well |
| `PLANE_*` (4 vars) | Only if you're mirroring stories into a Plane project — skip entirely otherwise, the manifest is authoritative regardless |
| `PIPELINE_BACKEND_DISPATCH` / `_REVIEW` / `_OVERLORD` | Only to opt a role into local-model dispatch (`ollama`/`lmstudio`/`mlx`/`local`/`auto`) instead of the `claude` default |

Everything under `PIPELINE_LOCAL_*`, `LOCAL_AGENT_*`, the per-model tuning
table, the rework/escalation budgets, and the review-fallback knobs exists to
tune local-model dispatch once you've opted into it. They're documented in
full below for when you need them, not because you need to read them first.

**A ticketing backend is optional.** It's an issue-tracker mirror, not
load-bearing — the manifest (`<plan>.manifest.json`) is the actual source of
truth for story state. Which backend (if any) is active is resolved by
`get_ticket_provider()` from `PIPELINE_TICKET_PROVIDER`:

| `PIPELINE_TICKET_PROVIDER` | Behavior |
|---|---|
| `auto` (default) | Plane if `PLANE_API_KEY`/`PLANE_WORKSPACE`/`PLANE_PROJECT` are all set, else the no-op provider |
| `none` | Force the no-op provider even if Plane is configured |
| `plane` | Force Plane; raises at call time if the three vars above aren't all set |
| `jira` | Documented stub only — selecting it works, but every operation raises `NotImplementedError` until a real implementation lands |

With no backend (the `auto`/unconfigured default, or explicit `none`), every
ticket call is **skipped** (`ingest_plan` mints local story keys; state
transitions no-op) rather than fired at a dead endpoint — without that guard
an unconfigured deployment would 404 on every scheduled tick, burn the
`PIPELINE_PLANE_MAX_ATTEMPTS` retry budget, and flood the logs.

| Variable | Default | Purpose |
|---|---|---|
| `PIPELINE_TICKET_PROVIDER` | `auto` | `auto` \| `none` \| `plane` \| `jira` — see table above, or an operator-supplied provider via `PIPELINE_TICKET_PROVIDER_PLUGIN` |
| `PIPELINE_FORGE` | `auto` | `auto` \| `github` \| `gitlab` — the code host whose CLI the pipeline drives, or an operator-supplied adapter via `PIPELINE_FORGE_PLUGIN`. `auto` resolves from the origin remote's hostname: a host containing `gitlab`, `gitlab.com`, or one listed in `PIPELINE_GITLAB_HOSTS` is GitLab, and any other host falls back to `github`; an unknown value raises. The standalone container loader exports `github` only when `GH_TOKEN` is mounted and `PIPELINE_FORGE` is unset, `GITLAB_TOKEN` is unset and `PIPELINE_GITLAB_HOSTS` is empty; otherwise it leaves this unset |
| `PIPELINE_GITLAB_HOSTS` | *(unset → none)* | Comma-separated bare host names (for example `code.acme.com`) that `auto` treats as GitLab, in addition to any host containing `gitlab`. Entries are case-insensitive and whitespace-tolerant; a value with a scheme, port, path, userinfo, wildcard or inner space is a resolve error, and the message names the variable only |
| `PIPELINE_REPO_URL_HOSTS` | `github.com` | Comma-separated hosts the pipeline may clone from, and whose git credentials it configures. A bare `host` allows port 443 only. A `host:port` entry allows exactly that port, and the host is then reported as `host:port`; `host:443` is the same as the bare host. A malformed entry (no host, a port outside 1-65535, a leading zero, a non-digit) allows nothing. `PIPELINE_GITLAB_HOSTS` still takes bare host names without a port. |
| `PIPELINE_FORGE_CA_FILE` | *(unset → no CA)* | Absolute path to a PEM bundle, mounted read-only, that holds the CA signing a self-managed forge's certificate. It must be a readable regular file containing a PEM certificate, or start-up stops. Set it together with `PIPELINE_FORGE_CA_HOSTS`. The error names only the variable, never the path or the content. See the paragraph below the table. |
| `PIPELINE_FORGE_CA_HOSTS` | *(unset → none)* | Comma-separated `host` or `host:port` entries (port 1-65535) that the CA is trusted for. Each entry becomes `http.https://<host>/.sslCAInfo` in git's configuration, so no other host is affected. Entries are lower-cased and de-duplicated, and a malformed entry stops start-up. |
| `PIPELINE_FORGE=gitlab` | — | The image ships `glab`; outside the image install it. The token is read from `GITLAB_TOKEN`. The pipeline then drives GitLab merge requests instead of GitHub pull requests; CI status is read from the pipelines API, so a failed job's trace is available for rework feedback |
| `PIPELINE_IDENTITY_PLUGIN` | *(unset → off)* | `module:attr` factory `(secret_reader, env) -> IdentityProvider` — see the "Plugins (operator-supplied adapters)" section |
| `PIPELINE_AUTHORIZER_PLUGIN` | *(unset → off)* | `module:attr` factory `() -> Authorizer` — see the "Plugins (operator-supplied adapters)" section |
| `PIPELINE_EVENT_BUS_PLUGIN` | *(unset → off)* | `module:attr` factory `() -> EventBus` — see the "Plugins (operator-supplied adapters)" section |
| `PIPELINE_FORGE_PLUGIN` | *(unset → off)* | `module:attr` factory `(repo_root) -> Forge` — see the "Plugins (operator-supplied adapters)" section |
| `PIPELINE_TICKET_PROVIDER_PLUGIN` | *(unset → off)* | `module:attr` factory `() -> TicketProvider` — see the "Plugins (operator-supplied adapters)" section |
| `PIPELINE_SETTINGS_PLUGIN` | *(unset → off)* | `module:attr` factory `() -> provider` returning org/team policy settings — see the "Plugins (operator-supplied adapters)" section |
| `PIPELINE_FILE_SIZE_POLICY` | `advisory` | `advisory` \| `enforced` — the file-size policy request; see "File size policy". Unknown values resolve to `advisory`. |
| `PIPELINE_TEST_SCOPE_ALWAYS` | *(empty)* | Comma-separated repository-relative test paths or pytest node ids that every `scoped` run adds after its other targets (for repository-wide ratchet tests no changed-file rule selects). Stands in for the deployment layer of the `test_scope_always` setting; a team_repo, team or org value overrides it. An unsafe entry is dropped with one warning (a count, never the value); an entry whose file is missing is dropped silently. Ignored for a non-pytest test command. Recorded as `test_scope_grade.always`; see "Test scope". |
| `PIPELINE_TEST_SCOPE_RELATED_MAX` | `100` | Integer 0 to 2000: the most existing tests that read a changed production file a `scoped` run adds; `0` turns the rule off. Stands in for the deployment layer of the `test_scope_related_max` setting; an invalid value falls back to `100` with one warning. Ignored for a non-pytest test command. Recorded as `test_scope_grade.related` and `related_capped`; see "Test scope". |
| `PIPELINE_CHANNEL_PLUGINS` | *(unset → off)* | Comma list of `module:attr` registrars called with `register_channel_type` — see the "Plugins (operator-supplied adapters)" section |
| `PIPELINE_CREDENTIALS_PLUGIN` | *(unset → off)* | `module:attr` factory `() -> CredentialProvider` (its `get(ref) -> Credential \| None` resolves `env`, `model` and `notification` credentials) — see the "Credentials (operator-supplied provider)" section. A bad plugin raises and never falls back to ambient values |
| `PIPELINE_SESSION_STORE_PLUGIN` | *(unset -> in memory)* | `module:attr` factory `() -> SessionStore` (app/session_store.py) that keeps browser sessions and in-flight sign-ins; requires `PIPELINE_PLUGIN_MODULES`; unset keeps sessions in process memory, so a restart signs every browser out; a store failure is treated as signed out, never as signed in. |
| `PLANE_BASE` | `http://localhost` | Plane instance URL |
| `PLANE_API_KEY` | — | Plane token (never commit). **Unset ⇒ Plane disabled** |
| `PLANE_WORKSPACE` | — | Plane workspace slug. **Unset ⇒ Plane disabled** |
| `PLANE_PROJECT` | — | Plane project UUID. **Unset ⇒ Plane disabled** |
| `REPO_ROOT` | `.` | Git repo the pipeline operates on |
| `PLAN_DIR` | `~/.claude/plans` | Plans/manifests/logs |
| `WORKTREE_ROOT` | `~/.claude/worktrees` | Per-story worktrees |
| `AGENTS_DIR` | `~/.claude/agents` | Persona files |
| `PIPELINE_PERSONA_PLUGIN` | *(unset → every namespace reads the shipped persona files)* | `module:attr` of a `factory()` returning an object with `persona_guidance(namespace, name) -> dict \| None`. Supplies a namespace's editable guidance for a persona; the shipped contract is always appended from the `AGENTS_DIR` file. Any failure falls back to the shipped text with one WARNING. Requires `PIPELINE_PLUGIN_MODULES`. See "Persona provider". |
| `OVERLORD_POLICY` | `~/.claude/overlord-policy.md` | Global decision policy |
| `PIPELINE_AUTONOMY` | `gated` | `dry-run` \| `gated` \| `full` |
| `PIPELINE_AUTO_MERGE` | `1` | Set to `0` to park every reviewed PR for a human merge; dispatch and review continue |
| `PIPELINE_MERGE_SHADOW_RULING` | `1` | Under `gated` autonomy the overlord rules on each high-risk merge for comparison only (`mode: shadow` in the decisions log); the merge stays held for a human whatever the ruling. `0`, `false`, `no` or `off` (any case) turns it off. No effect under `full` or `dry-run` |
| `PIPELINE_TRIAGE_MODE` | `shadow` | `shadow` \| `execute`. Unset, empty or unrecognised means `shadow`. In `shadow`, the five park-class actions (`resolve_rebase`, `retry_transient`, `rebrief`, `approve_test_edit`, `resume_review`) are recorded in the decisions log with `mode: shadow` and notified, and the story is left untouched whatever `PIPELINE_AUTONOMY` is. `execute` runs their executors; a stub without one parks the story for a human. The seven existing actions are unaffected. Park classes (`pipeline/triage_park_classes.py`, table in `overlord-policy.md`): `rebase_conflict`, `scope_gate`, `guard_demands_path`, `pin_removed_test_failure`, `no_commit_after_rework`, `ci_red_after_rework`, `transient_bookkeeping`, `review_inconclusive`, `high_risk_hold`, `ci_not_started`, `brief_conflicts_existing_test`, `env_tool_missing`, `agent_failed_after_push`, `own_lint_failure`, `own_test_failure`, `no_commit_first_attempt`, `triage_cap_reached`, `guardrail_refused`, `rework_budget_exhausted`, `pr_open_failed`, and `unknown`. A ruling whose action the observed class does not allow is replaced with `park_for_human`. A class named in the authority matrix additionally needs tier `auto+notify` or `auto` to execute; `high_risk_merge` is always governed (unreadable matrix = `human`); unnamed park classes follow this setting alone. |
| `PIPELINE_ESCALATION_BACKEND` | *(unset → the dispatch role's resolved backend)* | Backend a stuck story escalates to, e.g. `ollama` to escalate onto a cloud-served model while Claude usage is capped. When either this or `PIPELINE_ESCALATION_MODEL` is set, it wins over the registry and defaults to `claude` if only the model is given. |
| `PIPELINE_ESCALATION_MODEL` | *(unset)* | Raw driver tag written to the escalated story's `model` (e.g. `deepseek-v4-flash:cloud`), not a registry alias. |
| `PIPELINE_WEDGE_SCAN_ENABLED` | `1` | `0` turns off the advisory pre-tick wedge scan, which notifies about `in_progress` stories whose agent is dead or has shown no journal or `agent.log` activity for `PIPELINE_WEDGE_STALE_ACTIVITY_SECONDS` (default `1800`). Detection only: it never changes a story's status. A story whose agent is gone and whose `agent.log` ends with a `DONE:` line, but which is still `in_progress` after the stale window, gets a `finished_ungraded` notification reading `agent finished without being graded` instead of the generic stale text. |
| `PIPELINE_WEDGE_NOTIFY_COOLDOWN_SECONDS` | `3600` | Minimum seconds between two wedge notifications for the same story. |
| `PIPELINE_STALE_TICK_NOTIFY_AFTER` | `20` | Consecutive ticks of one plan that are abandoned because the tick's own save was stale (`StaleManifestError`) before the `tick_livelock` warning is sent once. A malformed, zero or negative value uses `20`. |
| `PIPELINE_STALE_TICK_BACKOFF_SECONDS` | `60` | From the `PIPELINE_STALE_TICK_NOTIFY_AFTER`-th abandon on, a plan's stale-tick retry wake is requested at most once per this many seconds. A completed tick ends the streak. A malformed, zero or negative value uses `60`. |
| `PIPELINE_RISK_THRESHOLD` | `low` | Highest risk merged unattended in `gated` |
| `PIPELINE_DEFAULT_MODEL` | `sonnet` | Model when no story/persona model |
| `USAGE_STATE_PATH` | `~/.claude/usage_state.json` | Where `check_usage` persists usage/paused state |
| `PIPELINE_MAX_CONCURRENT_AGENTS` | `3` | Cap on ON-DEVICE dispatched agents running at once (across all plans); `<=0` = unlimited (the on-device cap is skipped entirely). Claude-routed and `:cloud`-tagged dispatches are exempt — they bypass the slot check and never consume a slot, so this flag no longer bounds total agent count or spend; cloud-backed dispatch is bounded by the usage pause thresholds instead. **Local-Ollama note:** with multiple local models in `MODELS`, set this to `1` to avoid Ollama swapping a different model into VRAM (dispatch_story will WARN when it detects a different model already loaded). Same-model concurrency is always safe. A story waiting on a detached test-author phase (a live `test_author_phase.pid` in its manifest entry) also holds a slot, counted once even if it is `in_progress`; its re-dispatch to collect the phase is never blocked by the slot check. Such a dispatch is reported in the tick summary under `pending_phase` rather than `dispatched`. |
| `PIPELINE_ADVANCE_WORKERS` | `1` | How many plans the scheduler's own reconcile pass advances **concurrently**, each in its own child process running as `system:scheduler`. Default `1` keeps the serial in-process loop, so an unconfigured deployment is unchanged. Only the scheduler's reconcile pools: the `advance_all_plans` MCP tool is **always** serial, because the children re-bind `system:scheduler` and pooling a remote caller's request would escalate its privileges. Recommended `4` when several plans run at once. A malformed or non-positive value logs a warning and gives `1`; values above `32` are capped. It also sizes the queue-mode worker pool (`PIPELINE_ADVANCE_MODE=queue`), so one knob bounds concurrent advances in both modes. See [`docs/adr/0011-scheduler-scale-out-leased-plan-advancement.md`](docs/adr/0011-scheduler-scale-out-leased-plan-advancement.md). |
| `PIPELINE_ADVANCE_MODE` | `pool` | How the scheduler reaches the advance code. Unset or `pool` keeps today's behaviour: events advance the plan synchronously on the thread that delivered them and the reconcile pass advances every plan. `queue` turns on event-driven advancement: an `agent_done` event enqueues instead of advancing, `PIPELINE_ADVANCE_WORKERS` long-lived workers drain the queue, and the reconcile pass only enqueues plans that have gone stale — so one slow advance no longer holds up the scan thread, the NATS handler thread or the plans behind it. The `advance_all_plans` MCP tool is unaffected: it stays serial and in-process under the caller's identity. Any other value logs a warning naming the variable and the accepted values (never the rejected value) and keeps `pool`. See [`docs/adr/0011-scheduler-scale-out-leased-plan-advancement.md`](docs/adr/0011-scheduler-scale-out-leased-plan-advancement.md). |
| `PIPELINE_SCAN_SIGNALS_AT_SOURCE` | unset | `1` makes the scheduler stop reading every manifest every tick: each tick only claims operator wake markers and checks the result files of detached jobs started since (a host-local watch list), and the full scan (agent markers, job results, `blocked_by` wakes, CI rollups, gauges, checkpoint drops, the security-audit due check, the audit anchor) runs every 60 seconds as a backstop. After each queue-mode advance the scheduler publishes `story_done` for every story of that plan that became `done`, and plans whose `blocked_by` names it are woken at once; the opt-in Jira, GitHub-issues and telemetry sinks receive that event too. The dashboard then also serves `POST /agent-callback/v1/done`, authenticated only by a one-time completion token, which publishes `agent_done`; with the setting off that path answers 404. The standalone proxy never serves that path. A refused token is audited at most ten times a minute per story. Takes effect only with `PIPELINE_EVENT_BUS=nats` and `PIPELINE_ADVANCE_MODE=queue`; otherwise it logs one warning naming the missing prerequisite and the scan runs every tick as before. Any value other than `1` is off. See ADR 0011, stage S1.5. Activation and measurement: [docs/guides/scan-signals-at-source.md](docs/guides/scan-signals-at-source.md). |
| `PIPELINE_AGENT_CALLBACK_URL` | unset | With `PIPELINE_SCAN_SIGNALS_AT_SOURCE` in effect, the dashboard URL an agent's exit wrapper posts its one-time completion token to, e.g. `http://127.0.0.1:8000/agent-callback/v1/done`. Only loopback `http` or `https` is accepted. The wrapper enforces the same rule and does not follow redirects. Local dispatches without the docker sandbox are wrapped, including ones started through `PIPELINE_COMMAND_WRAP_PLUGIN`, where the wrapper stays outside the operator's sandbox; ssh and docker launches, and any deployment with this unset, are detected by the 60-second backstop. The token never enters the agent's environment or argument list; the story stores only its SHA-256 and expiry. |
| `PIPELINE_ADVANCE_STALE_SECONDS` | `60` | Queue mode only: how old a plan's last finished advance must be before the reconcile sweep enqueues it again. The bound is read on every sweep, so raising or lowering it takes effect without a restart. It preserves the pre-queue cadence — with the default, every active plan is advanced at least once a minute, so timer-driven work (dead-agent reaping, lease expiry, CI polling, deferred reviews) keeps running even when no event arrives — while events make the common path faster. Plans that are inert (all stories done, paused with no live agent, not approved) are never enqueued. A malformed, non-finite (`inf`, `nan`) or non-positive value logs a warning naming the variable (never the value) and uses `60`: `inf` would make every plan look perpetually fresh and silently stop that cadence, and a non-positive bound would enqueue every plan on every pass. |
| `PIPELINE_ADVANCE_WORKER_MAX_TASKS` | `200` | How many advances one queue-mode worker child may run before it exits and is replaced, bounding the memory a long-lived child accumulates across plans. Read by each child when it starts. A malformed or non-positive value falls back to the default rather than failing the worker. |
| `PIPELINE_ADVANCE_PLAN_TIMEOUT_SECONDS` | `600` | Per-plan wall clock for one pooled advance child. A child past it is terminated, its plan flock is released by process death, and the plan is retried on the next pass. A plan that would start with no time left in the pass is skipped with `skipped: deadline` instead of being spawned. A non-numeric, non-finite or non-positive value logs a warning and gives the `600` default. |
| `PIPELINE_MAX_DISPATCH_PER_TICK` | `1` | Cap on how many stories ONE plan may dispatch in a single tick, regardless of backend (LOCKSTARVE-A3) — an additional, independent bound layered on top of the on-device cap above, which `:cloud` dispatches bypass entirely. Each dispatch pays a synchronous test-author + planner call while the tick holds the plan's `_plan_lock`, so an unbounded tick holds that lock for minutes and makes external `approve_merge` calls wait up to `PIPELINE_COMMAND_LOCK_WAIT_SECONDS` and then answer `plan busy (scheduler tick in progress)` (HTTP 409 on the dashboard route). Default `1`: with no env set, a tick dispatches at most one story per plan (previously every ready story). Values `<= 0` DISABLE the cap (every ready story dispatches in one tick, the pre-A3 behavior). A malformed or empty value degrades to the `1` default instead of raising — a bad operator override must not take a tick down. A story deferred by the cap keeps its current dispatch-eligible status (`todo`/`interrupted`), consumes no dispatch attempt, and is picked up by the NEXT tick (the budget is per-tick state that resets to 0 at each tick start, so three ready stories dispatch one per tick over three ticks). Failed dispatches (`ok: False`) do not consume cap budget, so a plan whose dispatches fail every tick still holds the plan lock unbounded — pre-existing exposure, unchanged by this knob. With `PIPELINE_ADVANCE_WORKERS` above `1`, the cap still applies per plan per pass. |
| `PIPELINE_MERGE_MAX_ATTEMPTS` | `3` | Merge error budget: how many ticks a failing `_merge_pr` (transient `gh`/`git`) is retried before the story is marked `failed` for human intervention |
| `PIPELINE_CI_ROLLUP_MAX_AGE_SECONDS` | `90` | Max age of a cached CI-rollup entry that `checks_snapshot` may serve instead of one REST call per pending sha. `0` disables the cache read (every check reads GitHub); a malformed, non-finite or negative value logs a WARNING and uses 90. The cache holds only what GitHub reported for that exact sha and an aged entry is ignored, so a hit can never report a failing sha as passing. The cache lives under the pipeline state root (`PIPELINE_STATE_DIR`, else the manifests base). |
| `PIPELINE_CI_ROLLUP_INTERVAL_SECONDS` | `30` | How often the scheduler refreshes the CI rollup of one repository that has `pr_open` stories with a `ci_pending_sha`; in-process, per repository. A refreshed rollup whose sha stops being pending wakes that plan once with a `reconcile` (`ci_complete`). GraphQL budget: **one query per repository with pending PRs per interval — 120 per hour per repository at the default**. A malformed, non-finite or negative value logs a WARNING and uses 30; `0` refreshes on every scan. |
| `PIPELINE_SCAN_ABANDON_RESTART_THRESHOLD` | `3` | Abandon-restart escape hatch (LOCKSTARVE-C2): how many CONSECUTIVE watchdog-worker abandonments (scan or reconcile) the scheduler daemon tolerates before it writes its health file, logs an ERROR naming a leaked plan `_plan_lock` as the suspected cause, and exits 1 so launchd (`KeepAlive=true`) restarts it — process death is the only thing that releases a leaked flock. Read at call time, never cached; a malformed value degrades to the `3` default with a warning; values `<= 0` DISABLE the hatch entirely (never restart) rather than falling back to the default. SRR-2: the streak no longer resets on a healthy tick while an abandoned watchdog worker is still alive in the daemon's ledger — the reset's premise ("every phase completed normally") is false while that worker's leaked `_plan_lock` persists — so the hold ends only once the abandoned worker is actually gone (its blocked call returned and the ledger entry was pruned), after which the next healthy tick resets the streak to `0` exactly as before. Independently of this threshold, the grace-window exit path (see `PIPELINE_ABANDON_WORKER_GRACE_SECONDS` below) exits 1 on any tick where an abandoned worker is still alive past its grace window, even with a zero streak. |
| `PIPELINE_ABANDON_WORKER_GRACE_SECONDS` | `300` | Abandoned-worker leak detector (SRR-2): how long after its abandonment an abandoned watchdog worker may stay alive before the daemon treats the plan `_plan_lock` its wedged call holds as leaked — a worker still alive that long is a blocked call that has not returned, on a horizon the daemon cannot influence, so the daemon sets `last_error` naming the worker and the leaked lock, writes its health file, and exits 1 so launchd (`KeepAlive=true`) restarts it and the flock is released. Fires independently of `PIPELINE_SCAN_ABANDON_RESTART_THRESHOLD` (even with a zero streak) and before the streak-reset/threshold block each tick; the exit fires only when the worker has been alive strictly longer than the grace (`elapsed > grace`, so exactly-at-grace does not exit), and a worker still under grace only logs a WARNING naming the remaining wait. The exit restarts the process, so the streak hold dies with it; within a live process the hold lifts the same way — once the worker is gone (its blocked call returned and the ledger entry pruned), the next healthy tick resets the streak to `0`. Read at call time, never cached; a malformed, non-finite, or non-positive value degrades to the `300` default with a warning — a bad operator override never crashes the tick and never silently disables the detector. |
| `PIPELINE_AUTHORITY_MATRIX` | `overlord-authority.json` beside `overlord-policy.md` | Path to the org layer of the authority matrix (`pipeline/authority_matrix.py`): the versioned JSON file that maps each decision class to a tier (`human`, `auto+notify`, `auto`), declares which values a team layer may tighten or may choose from, and carries the never-list no team can touch. Read at call time, never cached. A missing, unreadable or schema-invalid file disables the matrix: every class it governs (always including `high_risk_merge`) resolves to `human`, and a park class the matrix does not name follows `PIPELINE_TRIAGE_MODE` / `triage_mode` alone and one ERROR record names the file's basename and the error type, never its contents. The overlord's `approve_test_edit` executor (`pipeline/triage_test_edit.py`) consults the `existing_test_edit` class, whose rule is `existing_test_edit.tier` (shipped as `human`, locked). It authorises an edit to a named test file only at `auto+notify` or `auto`; a missing class, or an unreadable or invalid matrix, resolves to `human`. See `overlord-policy.md` ("approve_test_edit"). The triage ruling path and the high-risk merge gate consult it through `pipeline/overlord_class_mode.py`. |
| `PIPELINE_AUTHORITY_TEAM_LAYER` | unset (no team layer) | Path to the optional team layer of the authority matrix. A team file may only narrow a value the org layer already allows: each rule carries `id` and `value` and cannot change a rule's type, bounds, delegation or class. Unset means the org layer alone applies — core serves only the `default` namespace, so there is one team layer and no tenant resolution. A missing, unreadable or schema-invalid team file is recorded as one `{"layer": "team", "reason": "unreadable"}` violation and the org values stay in force, so a broken team file can only lose authority. Rejected values are returned, not sent: the team-leader alert is a later story. |
| `PIPELINE_PLAN_LOCK_SLOW_SECONDS` | `5` | Hold time in seconds above which a released plan lock is also logged at INFO (the record `plan lock released`, whose threshold compares the net hold, i.e. the hold minus any window in which the holder released the lock). Every release is logged at DEBUG with the same message regardless. Read on every release. A missing, malformed, non-finite or non-positive value uses `5`. |
| `PIPELINE_COMMAND_LOCK_WAIT_SECONDS` | `30` | How long an operator command (`patch_story`, `set_story_status`, `interrupt_story`, `patch_plan`, `approve_plan`, `reject_plan`) waits for a busy plan lock before giving up. On timeout the command returns `skipped: locked` with `retry_after_seconds`. `0` disables waiting. Values above `120` are clamped to `120`. A missing, malformed, negative or non-finite value uses `30`. Read on every call. |
| `PIPELINE_DASHBOARD_PUBLIC_URL` | set by the standalone compose file | Origin the review link in a plan-approval notification is built from: an `https` origin only, no trailing slash and no path. When it is unset or invalid the review link is omitted — with a warning naming the variable — rather than the notification failing. See docs/DEPLOY_STANDALONE.md. |
| `PIPELINE_APPROVAL_LINK_PATH` | `/` | Path appended to that origin in the review link. A plain path only: no scheme, query, `..` or empty segment. Unset or empty uses `/`. An invalid value logs a warning and omits the review link rather than failing the notification. |
| `PIPELINE_DASHBOARD_PLUGINS` | unset | Comma-separated `module:attr` dashboard extensions to mount. Unset mounts nothing. A bad entry stops dashboard startup instead of being skipped, and whoever sets it runs code in the server. |
| `PIPELINE_DISPATCH_LEASE_TTL_SECONDS` | `1800` | Dispatch-lease TTL in seconds (`pipeline/dispatch_lease.py`, LOCKSTARVE-B2): how long a story's `dispatch_lease_expires_at` lease stays live after a claim, so a released plan lock cannot double-dispatch a story. Read at call time, never cached at import. Blank/unparseable values, values `<= 0`, or values above the 30-day cap (`2592000`) degrade to the `1800` default — a malformed value never raises. An explicit `ttl_s` argument outside `(0, 2592000]` raises `ValueError` instead (fail secure, before any state mutation). |
| `PIPELINE_DISPATCH_MAX_ATTEMPTS` | `3` | Dispatch error budget: how many times a story whose launch keeps failing (raising `dispatch_story`, or an agent that produces no output) is retried before it is marked `failed` instead of looping forever |
| `PIPELINE_REWORK_MAX_ATTEMPTS` | `3` | Rework budget: how many times a `changes_requested` story is redispatched (with the reviewer's feedback) before it is `parked` for human review instead of looping through review↔rework |
| `PIPELINE_REVIEW_INCONCLUSIVE_MAX` | `2` | Inconclusive-review budget: how many consecutive non-rate-limited `UNKNOWN` verdicts (no parseable `VERDICT` line, or the reviewer-exception fail-safe) are retried on later ticks — without counting against `PIPELINE_REWORK_MAX_ATTEMPTS` or touching `review_feedback` — before the story is `parked` for human review instead of retrying forever. A reviewer transport failure is not counted here: an `UNKNOWN` whose output still looks like a transient backend error (HTTP 5xx, bad gateway, service unavailable, connection reset or refused, timed out) after the single inline retry, or a timeout/connection exception raised by the reviewer backend, defers the review to the next tick like a rate limit (`review_deferred_count` increments; `review_inconclusive_count` does not). A failed pull-request open after APPROVE is counted in `pr_open_failures`, which neither counter touches: an authentication failure parks the story at once, any other failure parks it on the second attempt |
| `PIPELINE_PLANE_MAX_ATTEMPTS` | `3` | Plane error budget: inline retries for a best-effort Plane state transition before the drop is recorded durably (Plane sync never blocks git work) |
| `PIPELINE_PAUSE_THRESHOLD` | `90` | `%` of the **session** window that trips the Claude usage gate |
| `PIPELINE_RESUME_THRESHOLD` | `70` | `%` the **session** window must drop below to clear the gate |
| `PIPELINE_WEEK_PAUSE_THRESHOLD` | `90` | `%` of the **week** window that trips the gate |
| `PIPELINE_WEEK_RESUME_THRESHOLD` | `70` | `%` the **week** window must drop below to clear the gate |
| `PIPELINE_USAGE_COOLDOWN_SECONDS` | `600` | Length in seconds of the Claude dispatch cooldown latch (`pipeline/usage_cooldown.py`). The usage gate reacts to a *polled* snapshot that lags the real cap, so an agent can die on "hit your session limit" before `check_usage` records it, leaving the scheduler to redispatch into the same wall every tick; when `classify_no_progress` sees that death it latches `usage_cooldown.json` beside `USAGE_STATE_PATH` and `ClaudeCliDriver.resource_status()` reports gated (reason `Claude usage cooldown active`) until the latch expires. Read at call time, never cached. A missing, non-integer or non-positive value falls back to `600` rather than latching a useless zero-length cooldown. Fail-open: a missing or corrupt latch file reads as not active, and neither `trip()` nor `active()` ever raises — a bad file must never block dispatch forever. See "Capacity waits and the dispatch cooldown" |
| `PIPELINE_STATE_DIR` | *(unset → the pipeline-owned plans/manifests root, i.e. `PLAN_DIR`'s base)* | Override for the detached-grading state root. The detached grade's `result.json`/`grading.log` are written under `<state_root>/grading/<story_id>/` (mode `0o700`) and read back from exactly the path persisted in the story's manifest. Security rationale: the grade verdict and its log must live where the code under test cannot write — an agent-writable worktree would let a graded agent forge a passing verdict (`{"returncode": 0, ...}`) during its own build and bypass the acceptance gate at the collect tick. The default derives from the same root that owns the plans/manifests, so no operator setup is required; a *relative* `PIPELINE_STATE_DIR` value resolves against that fixed plans/manifests base (never the scheduler's CWD), so the spawn tick and the later collect tick resolve the same absolute path even if the daemon's working directory changes between them. |
| `PIPELINE_CONTEXT_CONFIG` | *(unset → no org context sources)* | Absolute path to a JSON file `{"sources": [...]}` of org-level context sources, merged beneath repo and plan sources at `ingest_plan` (tagged `origin: "org"`; plan > repo > org on duplicate `name`). Set but relative, missing, or malformed → ingest is rejected (fail closed). See "Plan-level `context` block" |
| `PIPELINE_ORG_CONTEXT_PLUGIN` | *(unset → no org context provider)* | `module:attr` of a `factory()` returning an object with `org_sources(namespace[, repo]) -> list[dict]`. Called once at `ingest_plan` with the bound namespace; `repo` is the plan's `host/owner/name` (from `repo_url`, else the checkout's `origin`) or `None`, and is passed only to a method that accepts it. Its sources are merged after the `PIPELINE_CONTEXT_CONFIG` file's, at the same org level (tagged `origin: "org"`). A source name declared by both is an error. Any failure (an exception, a non-list answer, an invalid source) rejects ingest with `org context provider failed`. Requires `PIPELINE_PLUGIN_MODULES`. |
| `PIPELINE_RULE_PROPOSAL_PLUGIN` | *(unset → no sink; proposals stay pending in core)* | `module:attr` of a `factory()` returning an object with `deliver(namespace, proposal)` (required; `proposal` is the stored record, with `rule_text` and `rationale` `null` when `refused_guard`). Optional `allows(namespace, team)`: only an exact `True` lets the team draft, and an exception or a non-bool refuses it, before any model call. Optional `policy_target(namespace, team, repo)` returns `{"scope": "team" or "repo", "files": [{"name", "text", "sha256"}] (at most 10), "remaining_chars": int}`; any other shape is ignored with a WARNING. A sink that fails to load (not allowlisted, no `deliver`, factory error) fails the batch closed on every run: no store or model work, one WARNING by exception type. `deliver` must be idempotent by `proposal_id`, since a proposal is marked delivered only after `deliver` returns. Requires `PIPELINE_PLUGIN_MODULES`. |
| `PIPELINE_BACKEND_DISPATCH` | `claude` | Backend for dispatch (coding) agents: `claude` \| `ollama` \| `lmstudio` \| `mlx` \| `litellm` \| `local` \| `auto` (layered local-first with Claude fallback — see below). EMPTY-STATE-ONLY: ignored when `model_registry.json` pins this role's provider (a `roles` entry outranks the env var) |
| `PIPELINE_BACKEND_REVIEW` | `claude` | Backend for the code-reviewer persona: `claude` \| `ollama` \| `lmstudio` \| `mlx` \| `litellm` \| `local`. EMPTY-STATE-ONLY: ignored when the registry pins this role's provider |
| `PIPELINE_BACKEND_OVERLORD` | `claude` | Backend for overlord decisions: `claude` \| `ollama` \| `lmstudio` \| `mlx` \| `litellm` \| `local`. EMPTY-STATE-ONLY: ignored when the registry pins this role's provider |
| `PIPELINE_BACKEND_PLANNER` | *(unset → `claude`)* | Backend for the guided-decomposition planner (the always-on in-story checklist + rework-feedback checklist role): `claude` \| `ollama` \| `lmstudio` \| `mlx` \| `litellm` \| `local`. Resolution priority: a plan's `role_config.planner` → `model_registry.json`'s `roles.planner` (absent from the shipped registry; only present if the operator supplies their own `model_registry.local.json`, selected via `PIPELINE_MODEL_REGISTRY_PATH`) → this env var (the EMPTY-STATE fallback, consulted only when the registry has no entry for the role) → code-level `default_provider` (`claude`). Unset resolves to `claude`, not a mirror of dispatch — set this to pin the planner to a different provider than dispatch, e.g. dispatch on `ollama` with the planner on `mlx`. Only local-family dispatch runs the planner; a `claude` dispatch skips it. |
| `PIPELINE_LOCAL_PLANNER_MODEL` | *(unset)* | Top-priority *model* override for the planner, mirroring `PIPELINE_LOCAL_REVIEW_MODEL`: a concrete provider tag (e.g. `gpt-oss:20b`, `qwen3-coder:30b`) that wins over both `role_config` and the registry, but only when the resolved planner provider is local-family (`ollama`/`lmstudio`/`mlx`/`local`) — a bare Ollama tag never leaks into a Claude planner. Unset leaves the model to `role_config`/registry resolution. |
| `PIPELINE_BACKEND_DECOMPOSE` | `claude` | Backend for the `decompose_plan` tool (turns a raw request into epics/stories JSON via the product-analyst persona): `claude` \| `ollama` \| `lmstudio` \| `mlx` \| `litellm` \| `local`. Independent of the interactive `product-analyst` subagent (invoked via the `Agent` tool), which is always Claude and unaffected by this setting. |
| `PIPELINE_DECOMPOSE_SCRATCHPAD` | `on` | Whether guided decomposition maintains the `.agent_scratchpad.md` cross-sub-step memory (`on` \| `off`). `off` runs the checklist-only ablation. |
| `PIPELINE_CLAUDE_ALLOW_PROVIDER_ENV` | *(unset)* | Off by default: every `claude` subprocess call strips `ANTHROPIC_BASE_URL`/`ANTHROPIC_AUTH_TOKEN`/`ANTHROPIC_API_KEY`/`ANTHROPIC_MODEL`/`ANTHROPIC_SMALL_FAST_MODEL`/`ANTHROPIC_DEFAULT_OPUS_MODEL`/`ANTHROPIC_DEFAULT_SONNET_MODEL`/`ANTHROPIC_DEFAULT_HAIKU_MODEL`/`CLAUDE_CODE_USE_BEDROCK`/`CLAUDE_CODE_USE_VERTEX` from its environment so an interactive session's 3rd-party-provider redirect can't silently leak into dispatch/review/overlord. Set truthy only for a legitimate enterprise Bedrock/Vertex deployment that intentionally routes the CLI elsewhere — see "Claude backend provider isolation" below. |
| `PIPELINE_LOCAL_PROVIDER` | `ollama` | Wire protocol the `local` alias's `complete()`/`resource_status()` speak when a role is set to the generic `local` name: `ollama` \| `mlx` \| `lmstudio`. Naming the provider directly in `PIPELINE_BACKEND_<ROLE>` (`ollama`/`lmstudio`/`mlx`, RELIABILITY_PLAN.md T16) pins that provider for that role regardless of this setting — `local` stays a permanent back-compat alias (existing manifests persist `"backend": "local"`) and is the only name this variable actually affects. All three providers are working, live-validated implementations (including real tool-calling round trips and, for `lmstudio`, a full multi-turn review-loop convergence to a verdict). Neither `mlx` (targets `mlx_lm.server`) nor `lmstudio` (targets LM Studio's local server) has a per-request context-window control like Ollama's `num_ctx` — both send that value as `max_tokens` instead. `lmstudio`'s loaded-model check uses its own `/api/v0/models` (`state: loaded/not-loaded`), not Ollama's `/api/ps`, and LM Studio JIT-loads a model on its first request (~30s for a small model) rather than expecting it pre-loaded. **Does not yet affect `dispatch()`** — the coding-agent subprocess always talks to Ollama's native API regardless of this setting (`MODEL_PROVIDER_ABSTRACTION_PLAN.md` S3, deferred). **MLX/LM Studio model names are Hugging Face repo ids with `/` rather than Ollama-style `:` tags** — `_resolve_local_model` treats any model string containing `:` or `/` as a concrete model tag, so a Hugging Face repo id (e.g. `mlx-community/Qwen2.5-1.5B-Instruct-4bit`, `google/gemma-4-e4b`) can be passed directly as a raw `model=` value; only a model string with neither marker is treated as a tier name and resolved via `PIPELINE_LOCAL_MODEL_DEFAULT`/`_OPUS`/`_SONNET`/`_HAIKU`. |
| `PIPELINE_LOCAL_ENDPOINT` | `http://localhost:11434` | Ollama base URL for the `local` driver (it uses Ollama's native `/api/chat`, the only surface that accepts `num_ctx`). Point at a remote Ollama to use another box. |
| `PIPELINE_LOCAL_ENDPOINT_LITELLM` | *(unset)* | Optional `api_base` override for the `litellm` wire provider. There is no local server to point at (the SDK talks straight to the upstream vendor), so the provider's `default_endpoint` is `""` and a non-empty value is forwarded to litellm as its `api_base`. Upstream API keys are read by litellm itself from its own provider env vars — see docs/specs/LITELLM_PROVIDER.md. |
| `PIPELINE_OPENAI_BASE_URL` | *(unset)* | Operator-only test switch for the `openai` provider's API host. Unset or empty keeps `https://api.openai.com`. A set value must be `https://<host>[:port]` with no path, query, fragment or userinfo, or `http://` for `localhost`, `127.0.0.1` or `::1` only; any other value stops every OpenAI call with a configuration error, and nothing is sent. It is read from the process environment only, so a plan, story, role, settings layer or request cannot set it, and `PIPELINE_LOCAL_ENDPOINT*` does not affect it. It applies to the whole deployment, and **every team's OpenAI key is then sent to that host**. Logs one `openai_base_url_overridden` warning with the host. |
| `PIPELINE_MODEL_RELAY_ORIGIN` | *(unset)* | The origin of a model relay the operator runs between jobs and the model providers: exactly `http://<host>:<port>`, in lower case, with no path, query, fragment or userinfo; any other value stops the calls that need it and is not logged. The `openai` provider and an environment-configured OpenAI-compatible provider accept a plain `http` base URL only when it is on this origin, and every other address keeps its existing checks. It selects no provider: `PIPELINE_OPENAI_BASE_URL` or `PIPELINE_OPENAI_COMPATIBLE_BASE_URL` must still name the relay. Read from the process environment only. |
| `PIPELINE_OPENAI_COMPATIBLE_PROVIDER` | *(unset)* | Hosted-job fallback: the name of one operator-declared OpenAI-compatible provider whose base URL is `PIPELINE_OPENAI_COMPATIBLE_BASE_URL`. Used only when the loaded `model_registry.json` does not declare that name under `providers.<name>` with `"kind": "openai_compatible"`; a declaration always wins. Also makes `OPENAI_COMPATIBLE_API_KEY` the default-namespace key for `<name>_api_key`, and only for this name. Read from the process environment only. See [OPENAI_COMPATIBLE_PROVIDERS.md](docs/OPENAI_COMPATIBLE_PROVIDERS.md). |
| `PIPELINE_OPENAI_COMPATIBLE_BASE_URL` | *(unset)* | The base URL (`https://<host>[:port]<path>`, no query, fragment, userinfo or trailing slash) for the provider named by `PIPELINE_OPENAI_COMPATIBLE_PROVIDER`. Requests go to `<base url>/chat/completions` with the namespace's `<name>_api_key`, and only to a public address. Read from the process environment only: a team, plan or request cannot set it. Setting it sends that provider's key to this host. See [OPENAI_COMPATIBLE_PROVIDERS.md](docs/OPENAI_COMPATIBLE_PROVIDERS.md). |
| `PIPELINE_AGENT_HARNESS` | *(unset)* | Harness seam for dispatch: unset → each driver uses its native harness (`claude` for `ClaudeCliDriver`, `local` for `OllamaDriver`); set → must name a registered harness, which dispatch then selects; a cross-harness value (e.g. `local` while the claude driver dispatches) fails closed at dispatch with `NotImplementedError` naming the env var and the offending value, before any side effects. |
| `PIPELINE_LOCAL_MODEL_DEFAULT` | `devstral:24b` | Local model used for any tier without its own override below |
| `PIPELINE_LOCAL_MODEL_OPUS` | — | Local model for the `opus` tier (falls back to the default) |
| `PIPELINE_LOCAL_MODEL_SONNET` | — | Local model for the `sonnet` tier (falls back to the default) |
| `PIPELINE_LOCAL_MODEL_HAIKU` | — | Local model for the `haiku` tier (falls back to the default) |
| `PIPELINE_LOCAL_MODEL_<PROVIDER>_<TIER>` | — | Provider-scoped tier override, e.g. `PIPELINE_LOCAL_MODEL_MLX_SONNET`, `PIPELINE_LOCAL_MODEL_OLLAMA_OPUS`. Checked **before** the provider-agnostic `PIPELINE_LOCAL_MODEL_<TIER>` above. Exists because two roles on two different local providers (e.g. review on `mlx`, dispatch on `ollama`) previously shared one global tier→model mapping meant for a single wire format/model namespace — a real correctness gap, not just an ergonomics one, since an MLX model path and an Ollama tag are different string shapes entirely. Falls back to `PIPELINE_LOCAL_MODEL_<TIER>`, then `PIPELINE_LOCAL_MODEL_DEFAULT`, when unset. |
| `PIPELINE_LOCAL_NUM_CTX` | `16384` | Ollama context window for local calls (sized to fit 100% on a 24GB M4 GPU; raising it risks a slow CPU/GPU split). The advance-scheduler launchd plist no longer pins this value; locally-dispatched models fall through to this global default unless they have their own per-model tuning table entry. |
| `PIPELINE_LOCAL_TEMPERATURE` | `0.3` | Sampling temperature for local model calls |
| `PIPELINE_MODEL_REGISTRY_PATH` | `<repo root>/model_registry.json` | Path to the model/role registry file — see "Per-role provider/model configuration" below. |
| `routing` (block in `model_registry.json`) | *(absent — legacy `auto` routing)* | Optional per-role routing policy read by `app.role_registry.resolve_route` when `PIPELINE_BACKEND_DISPATCH=auto`; sibling of `providers`/`roles`. Each role carries `tiers` (name → `{provider, model}`), ordered first-match-wins `rules` (`{when, tier}`; `when` supports exactly `max_risk` — an inclusive ceiling — and `persona`; any other key raises), and `default_tier`. A missing block or role resolves to `None`, leaving legacy behavior untouched. Precedence in `pipeline.usage._route_dispatch_backend`: an explicit `PIPELINE_LOCAL_MAX_RISK` in the env overrides the policy (legacy gate decides); otherwise the policy's provider is honored verbatim; with no policy and no env, the legacy `PIPELINE_LOCAL_MAX_RISK`-default path applies. Malformed blocks fail open (logged), and `pipeline.dispatch._resolve_dispatch_backend`'s security-persona and unwinnable-scope overrides still apply after routing. Full contract: `docs/specs/MULTI_LLM_ROUTING.md`. |
| `class` (per-model field in `model_registry.json`) | *(derived)* | Optional `"capable"` or `"on-device"` on a `providers.<name>.models.<model>` entry. When absent the class is derived: provider `claude` or `litellm`, or an `ollama` tag ending `:cloud`, is capable; anything else, and any unrecognised value, is on-device. The ingest sizing auto-route decision lifts the 2-production-file cap for capable stories (so they are not re-routed to the host `:cloud` default) and drops the `for the weakest dispatch tier` qualifier; the advisory `sizing_risk` notice reports its 2-production-file reason only when `needs_small_story_caps` says the target needs it (an entry declaring `class: capable` skips it; an explicit `on-device`, an unset or unrecognised class resolved by backend name, and a target the class table above only derives as capable — such as `litellm` or an `ollama` `:cloud` tag — keep it), while the 1000-line file-size cap applies to every sized story regardless of class. |

**Self-managed forge behind a private CA.** A self-managed GitLab whose certificate is signed by a private CA works only when git trusts that CA for the forge's own hosts. Mount the CA bundle read-only into the container, set `PIPELINE_FORGE_CA_FILE` to its absolute path and `PIPELINE_FORGE_CA_HOSTS` to the forge's host (with its port when it is not 443), and list the same host in `PIPELINE_REPO_URL_HOSTS`. For GitLab, also list the bare host name in `PIPELINE_GITLAB_HOSTS`. Both CA variables unset change nothing; setting only one, or a malformed value, stops start-up. The pipeline's own git commands and the team forge environment trust the CA for the listed hosts only. This covers git; every `glab` call instead gets a combined bundle through `SSL_CERT_FILE` (the system roots, the prior `SSL_CERT_FILE` and this CA), so `glab` trusts this CA for all the hosts it reaches, not only the listed ones.

**Per-model tuning table.** `backend.py`'s `_LOCAL_MODEL_TUNING` dict holds
empirically-settled `temperature`/`num_ctx` overrides keyed by the *resolved
concrete model tag* (e.g. `gpt-oss:20b`), not the tier. An explicit
`PIPELINE_LOCAL_TEMPERATURE`/`PIPELINE_LOCAL_NUM_CTX` env var still always
wins over a table entry; a model tag with no entry falls back to the global
defaults above. This exists so a tuning finding travels with the model
instead of requiring the operator to remember to flip a global env var every
time the active local model changes. The shipped advance-scheduler launchd
plist no longer pins `PIPELINE_LOCAL_NUM_CTX`, so locally-dispatched models
use the per-model table values (e.g. `gpt-oss-20b-high:latest` effectively
runs at `num_ctx` 81920). Note the `num_ctx` column is **per slot**: Ollama
starts its runner with `OLLAMA_NUM_PARALLEL` slots of that size each, so the
total context allocated is `num_ctx` × `OLLAMA_NUM_PARALLEL` — size a table
entry against that product, not against the per-slot value alone. An
operator-set `PIPELINE_LOCAL_NUM_CTX` env var still overrides, and is
likewise per slot. Currently populated:

| Model tag | `temperature` | `num_ctx` | Why |
|---|---|---|---|
| `gpt-oss:20b` | `0.3` |  | 2026-07-03 A/B benchmark (`tests/benchmark/_runs/full_20260703_postfix` vs `temp_tune_20260703`, 15 cells each): `temperature=1.0` scored 6/15 success with 3 cells where the implementation never landed on disk at all; `temperature=0.3` scored 9/15 with only 1, at an unchanged 11/15 ground-truth-pass rate. num_ctx was never A/B-tested and removed from the table for that reason. |
| `gpt-oss-20b-high:latest` |  | 81920 | **Per slot, not per host.** Ollama runs `-np OLLAMA_NUM_PARALLEL` slots of this size each, so the runner's total context is `num_ctx` × `OLLAMA_NUM_PARALLEL` — size against that product, never this value alone. On the Apple M4 / 24GB host this was settled on, the GPU fits ~18186 MiB, the weights are ~12360 MiB and the compute buffer ~1260 MiB, leaving ~4566 MiB for KV at ~24 KiB per token, so the 100%-GPU ceiling is ~163840 tokens TOTAL: 81920 per slot at `OLLAMA_NUM_PARALLEL=2`, which is what the shipped plist pairs it with (`PIPELINE_MAX_CONCURRENT_AGENTS` must match `OLLAMA_NUM_PARALLEL`; see `pipeline/dispatch.py`'s serving-parallelism guard). Measured 2026-09-18: 163840 total loads at 100% GPU, 13GB resident, no swap growth; over that ceiling Ollama falls back to CPU_REPACK and the runner goes mostly to CPU (262144 total → 78% GPU; 524288 total → 68% CPU with a 129s load). 131072 is gpt-oss's own trained/Ollama-enforced ceiling (values up to 1048576 had no further effect), so it is reachable only at `OLLAMA_NUM_PARALLEL=1`. |
| `PIPELINE_LOCAL_TIMEOUT_SECONDS` | `600` | Legacy/unused — no longer read by the code; superseded by `PIPELINE_ROLE_CALL_TIMEOUT_SECONDS` below. |
| `PIPELINE_ROLE_CALL_TIMEOUT_SECONDS` | `600` | Total wall-clock budget in seconds for local role-call attempts (single-shot `complete()` and review-loop turns) **including retries and backoff** — the per‑attempt HTTP timeout and each backoff sleep are capped at the remaining budget, so the whole call is bounded no matter how many attempts fit. Default `600`; blank, unparseable, non‑positive, or non‑finite values fall back to `600`. |
| `PIPELINE_LOCAL_DISPATCH_TIMEOUT_SECONDS` | `900` | Wall-clock limit, in seconds, of an on-device agent run. A run that reaches it is stopped, its work is committed, and the story is resumed (see "On repeated step-cap interrupts" in the review gate notes). Cloud-served dispatches use `PIPELINE_CLOUD_DISPATCH_TIMEOUT_SECONDS` instead. |
| `LOCAL_AGENT_READ_SILENCE_SECONDS` | `180` | Per-chunk read timeout for the streamed `chat()`. Fires only on a genuine stall (no bytes for N s), not on a legitimately long generation that emits a chunk every ~1–2 s. Passed through from the shell/MCP env by `backend.py` (`**os.environ`). |
| `LOCAL_AGENT_CHAT_MAX_ATTEMPTS` | `3` | Retry attempts for a transient `chat()` failure (`httpx.TransportError` or 5xx). 4xx raises immediately. Passed through from the shell/MCP env. |
| `LOCAL_AGENT_CHAT_RETRY_BACKOFF` | `5` | Linear backoff seconds between chat retries (× attempt). Passed through from the shell/MCP env. |
| `LOCAL_AGENT_BASH_TIMEOUT_SECONDS` | `600` | Per-bash-command timeout in the dispatch loop, so a wedged build (e.g. a hung network index fetch) can't hang the agent. Passed through from the shell/MCP env. |
| `LOCAL_AGENT_READ_HEAVY_WINDOW` | `6` | Read-heavy guard window: this many consecutive non-mutating tool calls (reads / non-unique bash) triggers a nudge, then a park, so the loop can't burn the step budget on inspection. Passed through from the shell/MCP env. |
| `LOCAL_AGENT_READ_HEAVY_DISTINCT_WINDOWS` | `3` | Lenient post-nudge cap: after the read-heavy nudge, allow this many **all-distinct** read windows (each file read once) before parking. Total distinct-read ceiling = `READ_HEAVY_WINDOW + DISTINCT_WINDOWS * READ_HEAVY_WINDOW` (default 24). Tasks with many files to orient on (e.g. a multi-method test suite) may need to raise this — the live-`gh` probe had to set `=10` to let lru_cache reach its first commit (PROOF.md note #3). The strict-repetition park (re-reading an already-seen target) is unaffected; only the all-distinct exploration leash is tunable. Passed through from the shell/MCP env. |
| `PIPELINE_LOCAL_MAX_STEPS` | `40` | Max tool-call steps a local **dispatch** run takes before it parks (WIP-commits). **`PIPELINE_LOCAL_MAX_STEPS` is the input knob; `PIPELINE_TRANSPORT_MAX_STEPS` is transport-only and must not be set in the plist or shell** — `backend.py` re-reads `PIPELINE_LOCAL_MAX_STEPS` on every dispatch and writes the resolved value into `PIPELINE_TRANSPORT_MAX_STEPS` for the subprocess (the legacy duplicate write was removed; nothing reads it). Set this in `launchd/com.fagan.pipeline.advance-scheduler.plist` to change overnight run behavior; `launchctl unload && launchctl load` to apply.
| `PIPELINE_LOCAL_REVIEW_MAX_STEPS` | `20` | Max tool-call steps a local **review** takes before returning UNKNOWN (→ parks). Read in-process (not subprocess-spawned) — same input-knob contract as `PIPELINE_LOCAL_MAX_STEPS` and editable in the plist if you want one knob for both. |
| `PIPELINE_CHAT_API_BASE` | *(unset)* | Explicit base URL for the dashboard chat's **internal server-to-server tool calls** (e.g. `http://127.0.0.1:8001` when `DASHBOARD_PORT=8001` and a reverse proxy fronts the browser-facing port). Resolution precedence per `/api/chat` request: (1) this env var — an operator's deliberate override, e.g. a reverse-proxied deployment where the browser's own host:port is not the correct address for server-to-server calls; (2) derived from the incoming request's ASGI `server` scope entry + scheme (never from the client-supplied `Host` header, which is attacker-controlled — a client sending `Host: evil.example` must not be able to steer the internal call target that carries `X-Pipeline-Api-Key`); (3) ChatService's own hardcoded `127.0.0.1:8000` fallback. An empty-string value is NOT an override (falls through to step 2). |
| `PIPELINE_LOCAL_REVIEW_MODEL` | — | Concrete Ollama tag (e.g. `devstral:24b`) for **local review only** — asymmetric review. Both `software-engineer.md` and `code-reviewer.md` declare `model: sonnet`, so without this override dispatch and review resolve to the identical concrete model (a model reviewing its own work with identical weights). Only applied when the review backend is actually local-family (`local`/`ollama`/`lmstudio`/`mlx`, via `PIPELINE_BACKEND_REVIEW` or an explicit fallback); ignored for cloud review so a bare Ollama tag never leaks in as a bogus Claude `--model` value. |
| `PIPELINE_REVIEW_FALLBACK` | `off` | When Claude review hits repeated rate-limits, fall back to this backend inline: `local` \| `ollama` \| `lmstudio` \| `mlx` \| `off` (never fall back). Paired with `PIPELINE_REVIEW_FALLBACK_AFTER` (default `3`), the count of rate-limited attempts before falling back. |
| `PIPELINE_REVIEW_ON_ACCEPTANCE_FAIL` | *(unset/off)* | When truthy (`1`), an acceptance-failing dispatch that still produced real work (new commits) is routed to the reviewer instead of straight to terminal `failed`, so the rework loop can re-dispatch it with feedback (bounded by `PIPELINE_REWORK_MAX_ATTEMPTS`). An empty-branch failure (no commits) stays `failed` — re-dispatching a stuck prompt won't help. The merge gate (`_reverify_acceptance`) still blocks any APPROVE'd-but-failing merge. |
| `PIPELINE_REWORK_ON_CONFLICT` | `1` | When **not** `0` (ships on), a merge-gate **rebase conflict** — a `rebase:` gate error whose text contains `conflict` (case-insensitive) — is routed back to the implementer with a brief naming the conflicted files, instead of retrying the identical merge until `merge_attempts` exhausts and the story parks. Reuses the CI-fail rework machinery: it sets `ci_rework` (raising the agent's done-bar to full-suite-green) and writes the brief into `review_feedback` (merged with any earlier review feedback). Bounded by its own `conflict_reworks` counter and `PIPELINE_CONFLICT_REWORK_MAX` — a conflict rework does **not** consume `merge_attempts` or `rework_attempts`, so the agent's new commit can come back through tests → review → merge. A high-risk story still returns to the human hold after that review. Set `0` to disable and keep the historical retry-then-park behaviour. Emits the `merge_conflict_rework` notification event. It also routes a conflict found by the pre-dispatch rebase of a resumed story to the agent, emitting `story_conflict_handed_to_agent`. |
| `PIPELINE_CONFLICT_REWORK_MAX` | `2` | Cap on rebase-conflict rework rounds per story, at the merge gate and on the pre-dispatch rebase of a resumed story (the `conflict_reworks` counter). Read at call time. An unparseable or negative value falls back to `2`; `0` is a valid explicit "never route". Past the cap the ordinary retry-then-park path applies unchanged. A person can clear the counter with `unblock_story` or `python -m pipeline.unpark --clear conflict_reworks`, which gives the story another conflict round. |
| `PIPELINE_REVIEW_DETACHED` | `1` | Whether the review of a `tests_passed` story runs as a **detached job** started on one advance tick and collected on a later one (`1`), so a 60-400s model call no longer holds the advance (and the plan lock) for its duration, or inline as before (`0`, and always under pytest so the synchronous call sequence stays pinned). While a job is pending the story stays `tests_passed` and is reported under `review_pending`; a tick that spawns one reports `review_started`, and a `done` result is recorded in the tick summary exactly as the inline path records it (`advanced`, or `skipped` when the job ran no review - the "locked" and "unchanged_since_last_review" skips - plus `review_deferred` on a `rate_limited` deferral). A **harness error** — the job crashed, timed out or exited without a usable result — is never a review verdict: the `review_job` handle is dropped so the next advance starts a fresh job, and the operator gets one `review_job_error` notice with no path or log text in it. A live job whose story an operator moved out of `tests_passed` is cancelled and its handle dropped. A finished job's result file wakes its plan immediately (`watchers.JOB_RESULT_FIELDS`). Once a commit's unchanged-since-review skip has been announced, later ticks start no review job for that commit and list the story under `skipped`. |
| `PIPELINE_REVIEW_JOB_TIMEOUT_SECONDS` | `900` | Wall-clock budget for one detached review job. A job strictly older than this is terminated and reported as a harness error, so the review is retried on a later advance. A malformed, non-finite (`nan`/`inf`) or non-positive value falls back to `900` with a warning. |
| `PIPELINE_MERGE_REVERIFY_DETACHED` | `1` | Whether the pre-merge re-verify runs as a **detached job** started on one advance tick and collected on a later one (`1`), so a full suite plus a build no longer blocks the tick, or inline as before (`0`, and always under pytest so the synchronous call sequence stays pinned). The guarantee is identical either way: **no merge without a passing re-verify of the exact pushed SHA**, and a re-verify result is discarded when the branch head moved while the job ran (the job is cancelled and the branch re-rebased). A **harness error** — the job crashed, timed out or exited without a usable result — retries through `PIPELINE_MERGE_MAX_ATTEMPTS` exactly like a transient merge failure, and never counts as a pass; its log tail is recorded on the story as `merge_reverify_log_tail`. While a job is pending the story stays `pr_open` and is not re-rebased, and the job is cancelled whenever the story leaves `pr_open`. See [`docs/adr/0011-scheduler-scale-out-leased-plan-advancement.md`](docs/adr/0011-scheduler-scale-out-leased-plan-advancement.md).  The same setting also governs the pre-ruling local-checks job. |
| `PIPELINE_MERGE_REVERIFY_TIMEOUT_SECONDS` | `1800` | Wall-clock budget for one detached re-verify job. A job strictly older than this is terminated and reported as a harness error, which retries through `PIPELINE_MERGE_MAX_ATTEMPTS` like any other. A malformed, non-finite (`nan`/`inf`) or non-positive value falls back to `1800`.  It also bounds the pre-ruling local-checks job. |
| `PIPELINE_REWORK_MAX_ATTEMPTS_ORACLE` | `1` | Rework budget for a story carrying a non-empty `acceptance` block — lower than `PIPELINE_REWORK_MAX_ATTEMPTS` because an oracle-backed story already has an objective, pre-verified correctness signal (it only reaches review after tests, including the oracle, pass); a reviewer that keeps finding beyond-oracle issues mostly spends cycles rather than changing the outcome, so a lower cap parks it for human review faster. Falls back to `PIPELINE_REWORK_MAX_ATTEMPTS` for any story without a truthy `acceptance` list. Stops applying once CI (or a rebase conflict) has failed on the story (`story["ci_rework"]`): the story then gets the full `PIPELINE_REWORK_MAX_ATTEMPTS`. Superseded by `PIPELINE_REWORK_MAX_ATTEMPTS_ESCALATED` once a story is escalated (see below). |
| `PIPELINE_REWORK_MAX_ATTEMPTS_ESCALATED` | `3` | Rework budget for a story that has already been escalated to Claude (`story["escalated"]`), taking priority over `PIPELINE_REWORK_MAX_ATTEMPTS_ORACLE` regardless of whether the story also carries an acceptance oracle. `_ORACLE`'s tight cap exists to converge *local* review fast; once escalation has already paid its cost (real Claude usage, and per 2026-07-04's benchmark validation, sometimes real wall-clock time if the Claude reviewer gets rate-limited), reusing that same cap just throttles Claude's shot at the same feedback for no benefit — 6 of 11 escalated cells in that run parked after exactly one post-escalation cycle. |
| `PIPELINE_LOCAL_MAX_RISK` | `low` | Highest story risk the `auto` router sends to the local agent: `low` \| `medium` \| `high`. Stories above this threshold go straight to Claude. Security-persona stories always go to Claude regardless of this setting. |
| `PIPELINE_STEP_CAP_FALLBACK_THRESHOLD` | `3` | Consecutive same-model step-cap interrupts before a story's `model` is switched to the plan's `local_model_fallback` (see below). Only takes effect on plans that set that manifest field. On a plan with **no** `local_model_fallback` set, the same threshold instead gates escalation **to Claude** under `PIPELINE_BACKEND_DISPATCH=auto` (see routing item 2 below) — a story with no fallback configured no longer hits the step cap indefinitely on the same model under `auto`; outside `auto` (explicit `local`/`claude`), behavior is unchanged. The same threshold and streak machinery also covers **watchdog kills** (stale-activity/wall-clock terminations): each watchdog kill increments the story's own `watchdog_streak`, and once that streak reaches this threshold the watchdog path produces the same fallback/escalation signal as the step-cap path (switch to `local_model_fallback`, or escalate to Claude under `auto`) — see "On repeated watchdog kills" below. A successful grade resets `watchdog_streak` to `0`. |
| `PIPELINE_BACKEND_DIAGNOSIS` | *(unset)* | Backend for the **diagnosis** role, which turns a step-capped or failed attempt's evidence into a root-cause statement folded into the next attempt's `agent_instructions` (see "Step-cap rebrief" below): `claude` \| `ollama` \| `lmstudio` \| `mlx` \| `local`. Resolution priority: a plan's `role_config.diagnosis` → this env var → `model_registry.json`'s `roles.diagnosis` → **the story's own local backend and model**. That last default never selects `claude`/`auto`, so an unconfigured diagnosis role can't quietly spend Claude budget; set this to give a struggling local story a stronger diagnoser than the model that got stuck. |
| `PIPELINE_BACKEND_RULE_PROPOSER` | *(unset → the `review` role's resolution)* | Backend for the **rule_proposer** role, which drafts and assigns proposed engineering rules from pipeline evidence (ADR 0018). Read order: the team's layer `role_routing` entry for `rule_proposer`, then `model_registry.json`'s `roles.rule_proposer`, then this variable. When none of them is set, the role takes the `review` role's provider and model. Each call sends at most 60000 input characters and asks for at most 1000 output tokens. |
| `PIPELINE_REBRIEF_TEST_RERUN` | `1` | Whether the rebrief re-runs the specific tests the last recorded run reported failing (up to 3 node ids, 180s cap, pytest-style runners only) to capture a real traceback for the next attempt. The stored `last_test_check.stdout_tail` is only the last 2000 characters of test output, which on a multi-failure run is the `FAILED <name>` summary and nothing else — the tracebacks scrolled past long before, so the diagnosis role and the resumed agent never saw the actual failing line. Set `0` to skip the re-run (the rest of the measured-facts block still applies). |

**Backend routing:** dispatch, review, and overlord each resolve independently
via `backend.get_backend(role)` (see `backend.py`) — moving one role off Claude
never touches the others. Two drivers exist today:
- `claude` — wraps the `claude` CLI (unchanged behavior).
- `local` — talks to a local **Ollama** server (native `/api/chat`). All three
  roles can run local:
  - **overlord** — single-shot `complete()` (self-contained prompt in, ruling out).
  - **review** — a blocking **read-only** tool loop (the model runs the tests
    and reads files via `bash`/`view_file` — no edit tools — then submits a
    verdict). Routing review local is best kept to low-risk stories; see the
    tiering note in `Local_LLM_Port_Plan.md`. **Exception:** the additional
    security-engineer pass run for `risk: "high"` stories (`_run_security_reviewer`)
    resolves its own `security` role — the plan's `role_config`, then
    `PIPELINE_BACKEND_SECURITY`, then the registry, defaulting to Claude —
    independent of `PIPELINE_BACKEND_REVIEW`, so it may be routed local on its
    own. An approving verdict is posted as a PR comment once the PR is open.
    This is
    distinct from (and in addition to) the `auto`-only, dispatch-side
    security-persona guarantee described below.
  - **dispatch** — a native-tool-calling **write** agent loop
    (`scripts/local_agent.py`, run as a subprocess: `create_file`/`str_replace`/
    `view_file`/`bash`/`checkpoint`/`done`, with a non-destructive editor, loop
    guard, and commit enforcement). `chat()` **streams** the Ollama response
    (per-chunk read timeout `LOCAL_AGENT_READ_SILENCE_SECONDS`) and **retries**
    transient failures (`LOCAL_AGENT_CHAT_MAX_ATTEMPTS`), so a single Ollama
    queue stall or network blip can't kill a run mid-iteration.

  The local driver deliberately does **not** use OpenHands — see
  `Local_LLM_Port_Plan.md` for the full investigation (why, and the model
  caveats: local dispatch is reliable on small/mechanical stories but has a
  reasoning ceiling, so keep `PIPELINE_RISK_THRESHOLD` conservative and let
  bigger work park or stay on Claude).

**`auto` — layered local-first dispatch:** `PIPELINE_BACKEND_DISPATCH=auto`
enables a layered routing strategy:

1. **A-priori (by story metadata):** before dispatching, the orchestrator checks
   story `risk` and `persona`. Stories with risk above `PIPELINE_LOCAL_MAX_RISK`
   (default `low`) or a `security-engineer` persona are sent directly to Claude
   without attempting local first.
2. **A-posteriori (escalation on failure):** all other stories start on the local
   agent. If the local run fails (tests don't pass), the orchestrator wipes the
   local worktree, resets the story, and re-dispatches it on Claude starting clean.
   A second failure on Claude is terminal (same behavior as today). The escalation
   flag (`story["escalated"]`) prevents infinite looping. The same escalation
   (`_escalate_to_claude`, same clean-slate teardown) also fires when a story
   keeps hitting the step cap on the same local model: see
   `PIPELINE_STEP_CAP_FALLBACK_THRESHOLD` and routing item 4 below — a
   repeated step-cap streak is treated as a local-model capability problem,
   the same way a test failure is. This only applies when the plan has **not**
   opted into `local_model_fallback` (item 4); the two are mutually exclusive
   with no chaining — a plan with `local_model_fallback` configured always
   stays on the local-fallback path, even past the threshold.
3. **Review-side escalation (local review can't converge):** under `auto`, a
   story that exhausts its rework budget (`PIPELINE_REWORK_MAX_ATTEMPTS[_ORACLE]`)
   or its inconclusive-review budget (`PIPELINE_REVIEW_INCONCLUSIVE_MAX`) escalates
   to Claude instead of parking for a human — `_escalate_review_to_claude` sets
   `story["backend"] = "claude"` and `story["escalated"] = True` with a fresh
   rework/inconclusive budget, now governed by the more generous
   `PIPELINE_REWORK_MAX_ATTEMPTS_ESCALATED` rather than the oracle cap (see
   below). Unlike (2), this does **not** wipe the worktree — the existing code
   is very often already correct (a local reviewer that can't converge doesn't
   mean the implementation is wrong), so Claude reviews/reworks the *same*
   worktree in place. A second exhaustion after escalation is terminal and
   parks for a human — there is no fallback past Claude.
4. **Local-model fallback, opt-in (never escalates to Claude):** a plan can
   set the top-level manifest field `local_model_fallback` to a concrete
   local model tag (e.g. `"glm-5.2:cloud"`). There is currently no
   `save_plan`/`ingest_plan` field, nor a `patch_story`/`set_story_status`-style
   tool, for this — it's plan-scoped rather than story-scoped, so today the
   only way to set it is to hand-edit `<plan>.manifest.json` directly (same
   scheduler-race caveat `patch_story`'s docstring warns about for story
   fields: do it between ticks, or expect to occasionally lose a race with
   `advance_all_plans`). It stays on the `local` backend throughout and gives a
   struggling local model one shot on a different local model before the
   terminal park/fail path, for teams that want a second local opinion
   without ever spending Claude:
   - **On test failure:** a story whose local run fails (tests don't pass)
     and hasn't already tried the fallback gets one retry on it —
     `_escalate_to_local_fallback_model` wipes the worktree/branch/journal for
     a clean start, same teardown as (2) but the backend never changes.
   - **Step-cap auto-done:** when a local run reaches the step cap, the agent
     first commits any uncommitted work, then checks whether the branch changes
     at least one production file (tests and dotfiles do not count) relative to
     its merge-base with the default branch AND the full suite and lint pass. If
     both hold, the run exits as done and goes to review instead of being parked
     for a step-cap rebrief. Otherwise the step-cap path below runs unchanged.
   - **No-new-commit rework:** when a rework redispatch ends with HEAD still
     at the last reviewed commit (and the no-commit cap is not yet reached),
     the worktree's `.agent_transcript.json` is deleted, so the next rework
     starts from the brief instead of resuming the transcript, and a
     prior-attempt diagnosis is folded into `agent_instructions`.
   - **On repeated step-cap interrupts:** a story that hits the step cap
     lands on `interrupted`, not `failed` — so it never reaches the
     test-failure path above and could otherwise loop on the same struggling
     model forever. `PIPELINE_STEP_CAP_FALLBACK_THRESHOLD` (default `3`)
     tracks consecutive step-cap interrupts on the same model and, once
     reached, switches `story["model"]` to the fallback for the next resume.
     Unlike the test-failure path, the worktree/journal are left in place —
     the resumed run picks up from its last WIP checkpoint instead of
     starting over. Once a story is already running on the fallback model,
     further step-cap hits are a no-op (there is no fallback past the
     fallback), and this path applies to a story on any local driver
     (`local`, `ollama`, `lmstudio` or `mlx`). Escalation never fires for a
     story that already runs on the escalation target: it would only wipe the
     worktree and restart the story on the same model.
   - **On a time limit:** a run stopped by its wall-clock limit prints
     `[ended without done — time limit reached]` as its last line. The story
     lands on `interrupted` and resumes from its WIP commit; it is never
     graded or reviewed, and `rework_attempts`, `review_feedback` and
     `ci_rework` are unchanged. The brief and the model are left alone. The
     third time limit in a row parks the story with `parked_reason` "agent
     hit its time limit 3 times in a row" (`time_limit_streak` is then
     cleared, as it is by any completed grade).
   - **On repeated watchdog kills:** the stale-activity/wall-clock watchdog
     terminates a hung attempt, checkpoints, rebriefs and resumes it as
     `interrupted` — the same "never reaches the test-failure path" shape as
     the step-cap case above, so it carries its own `watchdog_streak` counter
     and participates in the **same** `PIPELINE_STEP_CAP_FALLBACK_THRESHOLD`
     (default `3`) machinery: once the streak reaches the threshold the
     watchdog path produces the same signal the step-cap path does — switch
     `story["model"]` to the plan's `local_model_fallback` for the next
     resume, or, on a plan with no `local_model_fallback` set under
     `PIPELINE_BACKEND_DISPATCH=auto`, escalate to Claude via
     `_escalate_to_claude` (the same clean-slate teardown as (2), reported
     with the `step_cap_escalated_to_claude` verdict). Below the threshold a
     watchdog kill is a plain resume, exactly as before. The counter is
     deliberately **not** reset on the fallback/escalation path (later kills
     keep escalating rather than looping) and is reset to `0` by a successful
     grade, in the same place `dispatch_attempts` is cleared. It is a
     separate counter from `step_cap_streak`/`infra_failure_streak`: a
     watchdog kill does not advance either of those, and unlike
     `step_cap_streak` it has no model-tracking counterpart, so a model change
     does not reset it.

   **Step-cap rebrief (what the next attempt is told).** Whichever of those
   paths a stalled attempt takes, `pipeline/rebrief.py` folds two blocks into
   the story's `agent_instructions` before it is re-dispatched, so the resume
   is not a blind retry (CLAUDE.md Step 9):

   - A `PRIOR-ATTEMPT FACTS` block — **measured**, not inferred, and therefore
     present even when no diagnosis model is configured at all. It reports the
     attempt's diff against its base commit (including a `NO CODE CHANGE`
     callout when nothing landed and a `POSSIBLE CLOBBER` callout when a file's
     diff has the shape of a whole-file rewrite), how the attempt spent its
     steps (tool histogram, plus explicit callouts when it never called an edit
     tool or never ran the tests), which harness guards fired on it
     (read-heavy/repetition/parking/`str_replace`-fail/churn nudges), how often
     its context was trimmed, and — unless `PIPELINE_REBRIEF_TEST_RERUN=0` — a
     fresh re-run of the previously-failing tests with a full traceback. Only
     the last attempt is measured: `agent.log` is appended across resumes, so
     the log is sliced at its final `[boot]` line first. The block is bounded
     (3000 characters) and replaced, never stacked, on each new attempt — a
     facts block describing an attempt that has since been superseded would
     point the next one at evidence that is no longer true.
   - A `PRIOR-ATTEMPT DIAGNOSIS` block — the **diagnosis** role's root-cause
     statement (see `PIPELINE_BACKEND_DIAGNOSIS`). Optional and fail-open: an
     unconfigured or erroring diagnosis role leaves this block out entirely
     and never blocks the redispatch. The measured facts are fed to it as
     evidence and it is instructed to ground its answer in them, so it cannot
     invent a code defect for a branch git reports as having no diff.

   On a plan that has **not** set `local_model_fallback`, a repeated
   step-cap streak takes a different path entirely: under
   `PIPELINE_BACKEND_DISPATCH=auto` it escalates the story to Claude instead
   (item 2 above), rather than looping on the same model forever. The two
   fallbacks never chain — whether a plan escalates to a different local
   model or to Claude is decided once, by whether `local_model_fallback` is
   set, not by trying one then the other.

To activate, set `PIPELINE_BACKEND_DISPATCH=auto` in your env (e.g.
`~/.claude.json` `mcpServers.pipeline.env`). Stories already carrying
`story["backend"]` take that value over the router (used internally to lock an
escalated story to Claude across ticks). Note that (3) only escalates the
*review/rework loop* — merge-gate exhaustion (`PIPELINE_MERGE_MAX_ATTEMPTS`, e.g.
a rebase conflict) and the high-risk `park-and-ping` floor are **not** escalated by
any of this: a merge conflict isn't a model-capability problem a stronger model
fixes, and the high-risk human-review floor is a deliberate safety gate, not a
capability gap — see Secure by Design.

Setting any `PIPELINE_BACKEND_*` var to a name that isn't registered raises
`NotImplementedError` naming the offending var.

**Claude backend provider isolation.** Every `claude` subprocess call
(`complete()`, `dispatch()`, `usage_probe_text()`) runs with a stripped
environment: `ANTHROPIC_BASE_URL`, `ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_API_KEY`,
`ANTHROPIC_MODEL`, `ANTHROPIC_SMALL_FAST_MODEL`, `ANTHROPIC_DEFAULT_OPUS_MODEL`,
`ANTHROPIC_DEFAULT_SONNET_MODEL`, `ANTHROPIC_DEFAULT_HAIKU_MODEL`,
`CLAUDE_CODE_USE_BEDROCK`, and `CLAUDE_CODE_USE_VERTEX` are removed before the
call, regardless of what the
invoking shell (an interactive session, or the scheduler's) has exported. This
matters because the pipeline MCP server is a child process of the top-level
`claude` session — without this isolation, pointing your *interactive* session
at a 3rd-party provider (a real, documented `claude` CLI feature) would
silently carry over into every `PIPELINE_BACKEND_<ROLE>=claude` dispatch/
review/overlord call, while the audit sidecar (`review_token_costs.jsonl`)
still reported `"backend": "claude"` regardless of what actually served the
request.

- `PIPELINE_CLAUDE_ALLOW_PROVIDER_ENV` (default unset/off) restores full
  environment inheritance for legitimate enterprise Bedrock/Vertex
  deployments that intentionally route the `claude` CLI elsewhere. Leave this
  unset unless you know you need it — the default is deny-by-default per
  Secure by Design.
- `review_token_costs.jsonl` records both `"model"` (the requested tier, e.g.
  `"sonnet"`) and `"served_model"` (the CLI's own reported model string, from
  its `--output-format json` payload) on every structured `complete()` call —
  a `jq`-able trail that surfaces provider drift even for calls predating this
  isolation, or when the escape hatch above is set intentionally.
- `ClaudeCliDriver.verify_identity()` runs a one-time, cheap preflight
  (`claude -p "1+1" --model sonnet --output-format json`) confirming the
  served model's name genuinely starts with `claude-sonnet-`; the result is
  cached for the process's lifetime and folded into `resource_status()` —
  a confirmed mismatch blocks dispatch/review through the exact same gate a
  tripped Claude usage-pause already uses. An unchecked (never-probed)
  identity fails open, same as missing usage state.
- Independently, `complete()`'s own structured-output path raises
  `backend.ProviderIdentityMismatch` (a `RuntimeError` subclass) if a single
  call's served model diverges from its requested tier — `review_story`'s
  generic exception handler already treats this as an inconclusive review
  (fail-closed, never a false APPROVE) without any special-casing.

**Autonomy levels:**
- `dry-run` — plan and log only; never dispatch, merge, or take irreversible
  action. Start here when trying a new plan.
- `gated` (default) — act unattended up to `PIPELINE_RISK_THRESHOLD`; park higher.
- `full` — act on all tiers. A `park-and-ping` (high risk) merge is not held
  automatically: the overlord adjudicates it and the ruling is recorded. A
  `proceed` ruling merges only when the plan's triage mode is `execute` and the authority matrix's `high_risk_merge` tier is `auto+notify` or `auto` (shipped: `human`); in
  `shadow` (the default) the ruling is recorded and the merge is held for a
  human.
- `PIPELINE_AUTO_MERGE=0` overrides every level above at the merge gate only — nothing else is gated.

### apply_story_guidance (scheduler-only)

`pipeline.story_guidance.apply_story_guidance` (ADR 0017, decisions 16, 17 and 21) applies one counting PR comment to a story as quoted guidance. It is in-process and scheduler-only: it refuses any transport-bound principal and any principal other than `LOCAL_OPERATOR`. It is not an MCP tool, HTTP route or CLI command, and no environment variable gates it. Its arguments are `guidance_id` (`^[A-Za-z0-9_.:/-]{1,200}$`, built by the caller as `<host>:<repo>:<note_id>`), `text` (sanitised, at most 4000 characters), `source` (exactly `pr_comment`), `author_label` (kept to `[A-Za-z0-9_.-]`, at most 64 characters, other characters as `-`), `hold` and `store` (the plan's record store, passed by the scheduler, so the module reads no `pipeline.server` binding).

| Story status | `hold` false | `hold` true |
| --- | --- | --- |
| `pr_open`, `tests_passed`, `parked` | Sent back: status `changes_requested`, the comment fenced into `review_feedback` after any earlier feedback, `comment_reopens` incremented, a pending `merge_reverify` cancelled, and any `parked_reason` removed. Outcome `applied`. Once the story has 5 reopens, the next comment parks it with `parked_reason` `comment_cap` and is not applied (outcome `capped`). | `pr_open` and `tests_passed` are parked with `parked_reason` `PR comment guidance awaiting approval`. A story already `parked` keeps its status and its `parked_reason`, so a hold never lifts another park. The comment is appended to `held_guidance` either way. Outcome `held`. |
| `todo`, `in_progress`, `running`, `interrupted`, `changes_requested` (and any other open status) | Appended to `queued_guidance`; status unchanged. Outcome `queued`. The next transition into review drains the queue. | Appended to `held_guidance`; status unchanged. Outcome `held`. |
| `done`, `failed` | Refused `story_closed`. | Refused `story_closed`. |

Caps: 5 reopens per story (`comment_reopens`), 10 held entries (an 11th is refused `held_full`), 10 queued entries (an 11th is refused `queue_full`). `guidance_ids` keeps the newest 200 ids, and a repeated `guidance_id` is refused `duplicate`.

Queued guidance is applied by `drain_queued` when the reviewer approves the story: the approval is announced and the pull request opens as usual, then each queued comment is fenced into `review_feedback` and the story goes to `changes_requested` (not `pr_open`), with one `review_changes_requested` notice (or a `story_parked` notice when the reopen cap parks it with `comment_cap`), so the reviewer's comments are acted on rather than lost; a failed pull-request open leaves the queue for the retry.

A refusal writes nothing to the manifest and records one `story.guidance_refused` audit event whose only detail is the reason token: `not_scheduler`, `bad_argument`, `no_such_plan`, `no_such_story`, `locked`, `story_closed`, `duplicate`, `held_full` or `queue_full`. A plan name that is not a valid key is refused without an audit record, because the audit file is named after the plan. Accepted applications record `story.guidance_applied` (or `story.guidance_held`) with the plan, story key, `guidance_id`, `source` and outcome. They never carry the comment text or the author label.

Quoted text is fenced with pipeline feedback markers (the CI-rework and prior-feedback headers, and the rebase-conflict brief's opening phrase) replaced by `[pipeline marker removed]`, so a later CI round never cuts the fence short.

The guidance is runtime state outside the approval digest: `review_feedback`, `comment_reopens`, `guidance_ids`, `held_guidance` and `queued_guidance` are not authored fields. Applying guidance never changes the plan's `approval` block or its digest, so it never resets an approval.

### Settle held guidance (route)

`POST /api/plans/{plan_name}/stories/{story_key}/guidance/{guidance_id}` lets a team approver approve or dismiss a comment that draft mode held on the story (ADR 0017, decision 17; `pipeline.story_guidance.settle_held_guidance`, ftc-08). The `guidance_id` is the path tail and may contain `/` and `:`.

- **Body:** `{"action": "approve"}` or `{"action": "dismiss"}`. Any other action is a 400.
- **Authorisation:** `plan:approve` on the plan (the team approver's action). An agent principal and a caller without it get 403 `not authorized: plan:approve`, and the manifest does not change. The refusal is audited by `authorize`.
- **Chat origin:** a request with `X-Pipeline-Origin: chat` is refused 403 before any change, as `approve_merge` is.
- **Approve** removes the held entry and applies the text as `apply_story_guidance` does with `hold` false: a review status sends the story back to `changes_requested` (outcome `applied` or `capped`), any other open status queues it (outcome `queued`). The answer is `{"ok": true, "outcome": ...}`.
- **Dismiss** removes the held entry. When held guidance alone parked the story (`parked_reason` `PR comment guidance awaiting approval`), no held entry remains and `pr_url` is set, the status returns to `pr_open`; otherwise a story parked for another reason keeps its reason, and a story with no `pr_url` stays parked. The answer is `{"ok": true, "outcome": "dismissed"}`.
- **Statuses:** 200 on success. 400 `invalid guidance decision` for a bad action or guidance id. 404 `Not found` for an unknown plan, story or guidance id. 409 with `{"reason": ...}` for `story_closed` (a `done` or `failed` story; its held entry is dropped) or `locked` (the plan is busy; retry), or `queue_full` (an approve on a story still in progress whose queue already holds 10 comments; the held entry stays held, nothing changes). 403 as above.
- **Audit:** `story.guidance_approved` (outcome and actor) or `story.guidance_dismissed` (actor), with the guidance id only. A refusal writes `story.guidance_refused` with the reason token only.
- **No text:** neither the response nor any audit detail carries the guidance text.

### Opt-in gates: repo roots, worktree namespace, and plan approval

Three gates ship off by default. Unset, each leaves today's behavior
byte-for-byte unchanged; set, each adds a constraint or a lifecycle state. The
full contracts live in the specs each row links.

| Variable | Default | Effect when set | Contract |
| --- | --- | --- | --- |
| `PIPELINE_ALLOWED_REPO_ROOTS` | *(unset → no restriction)* | Allowlist of directories a plan's `repo_root` — and any workspace the server resolves or validates — must equal or live under, entries separated by `os.pathsep` (`:` on POSIX). Read on every check, so re-pointing it needs no restart. A set value fails closed, and the refusal never echoes the candidate path. | [docs/specs/REPO_ROOT_ALLOWLIST.md](docs/specs/REPO_ROOT_ALLOWLIST.md) |
| `PIPELINE_WORKTREE_NAMESPACE` | *(unset → `WORKTREE_ROOT/<key>`)* | Inserts a namespace segment into worktree directory names (`WORKTREE_ROOT/<ns>/<key>`), mirroring `PIPELINE_BRANCH_NAMESPACE`. The value must match `^[a-z0-9][a-z0-9-]{0,31}$`; any other non-empty value raises. Set it before dispatching, and give two operators sharing one host distinct values. With the variable unset, a story bound to a non-default namespace `<org>/<team>` (or `<org>`) gets its worktree at `WORKTREE_ROOT/_ns/<org>@<team>/<key>` (or `WORKTREE_ROOT/_ns/<org>/<key>`), so two namespaces holding the same key never share a directory; the default namespace keeps `WORKTREE_ROOT/<key>`, and the key `_ns` is refused there. A worktree already recorded on a story and still inside `WORKTREE_ROOT` is resumed where it is. | [docs/specs/WORKTREE_NAMESPACE.md](docs/specs/WORKTREE_NAMESPACE.md) |
| `PIPELINE_PLAN_APPROVAL` | *(unset → off)* | Enables the plan-approval lifecycle: ingest records an `approval` block plus a digest of the authored content, the scheduler tick and `dispatch_story` both refuse a plan that is not `approved`, and `approve_plan` / `reject_plan` move it through `pending_approval` → `approved` \| `changes_requested`. Any authored-content change (`patch_story`, `patch_plan`, re-ingest) resets the record. Unset writes manifests byte-identically to the pre-approval shape; an unrecognized value raises rather than silently enabling or disabling the gate. Story descriptions and the plan team are part of the approved content. | [docs/specs/PLAN_APPROVAL.md](docs/specs/PLAN_APPROVAL.md) |
| `PIPELINE_STANDING_APPROVAL` | *(unset → off)* | Set to exactly `1` to let the scheduler record a named person's approval of a `pending_approval` plan, in-process only (`pipeline.standing_approval.approve_standing`); not an MCP tool, HTTP route or CLI command. Any other value (including `true`) is off. The call needs `PIPELINE_PLAN_APPROVAL` on, runs as the scheduler's `LOCAL_OPERATOR` identity with no transport-bound principal, evaluates `plan:approve` policy for the scheduler (a denial is refused as `not_authorized`, recorded once by the policy), re-checks the approver through the caller's `still_valid`, and writes the approval with `role` `standing`, the `standing_id`, `self_approved` (true when the approver is the plan's `ingested_by`, as a personal approval computes it) and `recorded_by` (the scheduler). A refusal writes nothing except one `refused` audit event with a reason token: `gate_off`, `not_scheduler`, `bad_argument`, `not_authorized`, `no_such_plan`, `not_pending`, `guidance_needed`, `outdated_digest_version`, `digest_mismatch`, `standing_invalid` or `locked`. The plan-approval gate, the high-risk merge hold and the usage gate are unaffected: a standing approval only moves the record to `approved`. | `pipeline/standing_approval.py` |
| `PIPELINE_STORE` | *(unset → `file`)* | Which `Store` the pipeline writes its plans through. Unset, or exactly `file`, selects the JSON-files `FileStore` — the default every existing deployment already runs. Exactly `sqlite` selects `SqliteStore`, the single-host database store (ADR 0008 stage 2a), and requires an absolute `PIPELINE_STORE_PATH`; the database is the only record for plan manifests, journals, decisions, outboxes and context — a plan file a writer leaves in the plans directory is never read or adopted — while the recent/active workspace records are read from the filesystem and the story log and worktree files are read only through the `WorkspaceReader` seam (ADR 0012 decision 1) — no store method returns or reads a filesystem path, and the audit chains are held in the database too (the `audit_records` table; the audit stream section below) — no `<plan>.audit.jsonl` or host audit file is written or read there. The decision-record streams are not audit chains of this kind and still use their file in the plans directory under both stores. The external audit anchor (`PIPELINE_AUDIT_ANCHOR`) is the one part that stays a file, outside the database, under both stores; it reads each chain's head through the store. No notification or journal file is written there. Selecting that store imports no historical data by itself: an operator runs `python -m pipeline.tools.import_file_store --db <absolute path> [--dry-run]` once, which copies every record kind and each audit chain into the database and exits non-zero when anything is refused; until then the plans already on disk are not read at all. Exactly `plugin` selects the factory named by `PIPELINE_STORE_PLUGIN` (see the `PIPELINE_STORE=plugin` row). Any other value — including an empty string, and `sqlite` without an absolute path — raises at startup rather than falling back: a selection the deployment cannot honour is refused, never silently downgraded, and the refusal never echoes the rejected value. Every `FileStore` construction goes through the same selector, so a single variable decides the store for the MCP server, the dashboard and the unpark tool. The kind in force is reported as `runtime.store` by `/api/health`; the read never constructs a store, so a probe cannot touch the plan directory. | [docs/adr/0008-shared-control-plane-per-repo-workers.md](docs/adr/0008-shared-control-plane-per-repo-workers.md) |
| `PIPELINE_STORE_PATH` | *(unset)* | Absolute path of the database file used when `PIPELINE_STORE=sqlite`. Required for that selection: a relative path would resolve against whatever directory each process started in, so processes that believe they share a store would write different databases, and it is refused (naming the setting, never the value) rather than resolved. Read on every selection, so re-pointing it needs no restart — but two processes writing one repository must name the same path. Unused by the `file` store. | [docs/adr/0008-shared-control-plane-per-repo-workers.md](docs/adr/0008-shared-control-plane-per-repo-workers.md) |
| `PIPELINE_STORE=plugin` | *(unset)* | Selects the record store built by the factory named in `PIPELINE_STORE_PLUGIN` (ADR 0012 decision 7). The factory is loaded through the plugin loader and called with no arguments; the object it returns must provide every method in `PLUGIN_STORE_METHODS` (`pipeline/store_plugin.py`: the record-store methods plus the outbox methods and `audit_log()`). The loader wraps that object in `PluginStore`, which serves the server's legacy `Store` calls over it; a missing method is refused at startup. Any load, spec or conformance error raises at startup, and nothing falls back to the file store. A plugin is never selected implicitly: `PIPELINE_STORE_PLUGIN` alone leaves the file store in force. Trust boundary: whoever can set the variable runs code in the orchestrator, and write access to the repository checkout is equivalent to that, because `.pipeline.env` takes precedence over the process environment. The reported kind is `plugin`, or `invalid` for a malformed selection, and the spec is never echoed. See [docs/guides/STORE_PLUGINS.md](docs/guides/STORE_PLUGINS.md). | [docs/adr/0012-store-contract-v2.md](docs/adr/0012-store-contract-v2.md) |
| `PIPELINE_STORE_PLUGIN` | *(unset)* | `module:attr` naming the store factory used when `PIPELINE_STORE=plugin`. Required for that selection: a missing or malformed spec is refused, naming the variable and never the value. The module must not be a standard-library module, the attribute must be public and defined by that module, and `PIPELINE_PLUGIN_MODULES` may restrict it to listed module prefixes. Trust boundary: whoever can set the variable runs code in the orchestrator, and write access to the repository checkout is equivalent to that, because `.pipeline.env` takes precedence over the process environment. Unused by the other store selections. | [docs/adr/0012-store-contract-v2.md](docs/adr/0012-store-contract-v2.md) |

When a release bumps the approval digest version, every stored approval is
invalidated — it can neither activate its plan nor be decided on. The one-time
repair is:

```
python -m pipeline.tools.reset_outdated_approvals [--dry-run]
```

It returns each outdated record to `pending_approval` (or restamps a
`pending_approval` / `changes_requested` one), printing one JSON line per plan
and a summary, and exits `0` when nothing was skipped, `1` otherwise (a held
lock or an unreadable manifest). **It never approves a plan**: an approved plan
leaves the command pending and needs a fresh decision. `--dry-run` reports the
same outcomes without writing, auditing or notifying anything. See
[docs/specs/PLAN_APPROVAL.md](docs/specs/PLAN_APPROVAL.md) §3.1.

### The sqlite store's outbox (`PIPELINE_STORE=sqlite`)

A `PIPELINE_STORE=sqlite` deployment keeps its notification outbox queues in the
database, not in spool files: `SqliteStore` writes one row per queued record to
an `outbox` table (`namespace`, `plan`, `channel`, `ts`, `record`) in the same
database file, and the record store's outbox methods (`append_outbox`,
`read_outbox`, `ack_outbox`, `list_outboxes`, `outbox_summary`) read and write
those rows. The append joins the store's `BEGIN IMMEDIATE` transaction, so an
outbox entry is committed together with the manifest row that produced it and is
rolled back with it; the record view therefore declares the atomic tier. The
summary counts rows and reads the `ts` column, never the payload.

Switching an existing deployment from the file store to the sqlite store imports
nothing: outbox spool files (`<plan>.outbox.jsonl` and
`<plan>.outbox.<channel>.jsonl` under `PLAN_DIR`) are not imported, read, or
counted by the sqlite store, so queued notifications left in them would never be
delivered. The one-time operator step before switching is to **drain** the file
store's outbox queues while the deployment still runs on the file store, and
only then point `PIPELINE_STORE` at the database.

### OpenTelemetry endpoint (`PIPELINE_OTEL_ENDPOINT`)

Unset — the default — the pipeline imports no `opentelemetry` module and exports
nothing; the SDK is imported lazily, so a deployment that exports nothing pays no
import cost. An empty value counts as unset. Set `PIPELINE_OTEL_ENDPOINT` to a
collector URL and an OTLP/HTTP exporter is built for it, on a resource whose
`service.name` is `fagan` unless `OTEL_SERVICE_NAME` overrides it; the
instrumentation-scope name the metrics in the next subsection are created under
is always `fagan`. Both signals share this one switch.

The standard OpenTelemetry variables also switch it on and configure the exporter: `OTEL_EXPORTER_OTLP_ENDPOINT` (or the signal-specific `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` and `OTEL_EXPORTER_OTLP_METRICS_ENDPOINT`), `OTEL_EXPORTER_OTLP_HEADERS` for an authenticated collector, and `OTEL_EXPORTER_OTLP_CERTIFICATE`. When a standard endpoint variable is set for a signal it wins and `PIPELINE_OTEL_ENDPOINT` is ignored for that signal. `PIPELINE_OTEL_ENDPOINT` remains a deprecated alias that enables both signals exactly as before. With neither set the pipeline exports nothing.

Every signal carries the resource attributes `service.name` (`fagan` unless `OTEL_SERVICE_NAME` says otherwise), `service.instance.id` (a fresh identifier per process) and `fagan.namespace` (`default` unless `OTEL_RESOURCE_ATTRIBUTES` sets it, for example `OTEL_RESOURCE_ATTRIBUTES=fagan.namespace=acme`). The namespace is read only from the environment, never from a request, a plan name or a repo path. See docs/TELEMETRY_CONTRACT.md.

The exporter can never break the work it instruments: an exporter failure never
fails a request and never fails a scheduler tick. The error is caught, the
request or tick carries on, and a warning naming only the error's type — never
its payload or the endpoint URL — is logged at most once a minute
(`_WARNING_INTERVAL_SECONDS = 60.0`) so a collector outage cannot flood the log.
The throttle suppresses rather than resets: a burst of failures produces one
warning, and the next warning is permitted a full minute after the one actually
emitted.

Trace propagation is part of the same contract: the dashboard accepts a W3C `traceparent` on `/api/` requests, lifecycle spans form one trace per dispatch attempt, and the agent subprocess receives that attempt's `TRACEPARENT` environment variable so its own spans join the trace that dispatched it. A process that never saw an attempt's dispatch event files later events under attempt 0, because telemetry is lossy by contract. See [the trace propagation section of the telemetry contract](docs/TELEMETRY_CONTRACT.md#trace-propagation).

### OpenTelemetry metric names

Three counters and two observable gauges describe what an operator alerts on.
They are registered once, under the `fagan` instrumentation scope, and
only while an OTLP endpoint is configured for metrics — the deprecated
`PIPELINE_OTEL_ENDPOINT` alias, the shared `OTEL_EXPORTER_OTLP_ENDPOINT`, or
`OTEL_EXPORTER_OTLP_METRICS_ENDPOINT`.

| Metric | Kind | What it measures | Labels |
| --- | --- | --- | --- |
| `fagan.dispatch.outcomes` | counter | one record per dispatch attempt | `outcome` — one of `dispatched`, `skipped`, `pending`, `failed` |
| `fagan.authz.decisions` | counter | one record per authorization decision | `action` — one of the enumerated `Action` values (`plan:ingest`, `plan:approve`, `plan:reject`, `plan:dispatch`, `plan:pause`, `story:patch`, `story:interrupt`, `decision:answer`, `story:merge`, `story:mark_done`, `config:write`); `outcome` — `allowed` or `denied`. The principal is never a label: it is PII and its cardinality is unbounded. |
| `fagan.merge.results` | counter | one record per adjudicated story | `result` — one of `merged`, `parked`, `failed` |
| `fagan.stories` | observable gauge | how many stories are in each status | `status` — one of the enumerated story statuses (`todo`, `in_progress`, `running`, `interrupted`, `failed`, `tests_passed`, `pr_open`, `changes_requested`, `parked`, `done`) |
| `fagan.capacity.in_use` | observable gauge | how many stories hold a capacity slot — the `in_progress` count, summed over every unpaused plan manifest | none |

Neither gauge touches the filesystem on collection. Both are read from the
manifest snapshot the scheduler tick publishes as its last statement, built from
counts the tick already computed from the manifests it loaded. A tick that raised
never reaches that line, so the previous complete snapshot stays published
instead of being cleared, zeroed or emptied; the gauges therefore describe the
last *successful* tick, not live state mid-tick. The snapshot is assembled in
locals and published with a single assignment, so a collector never observes a
half-written one, and a status outside the enum is dropped from it rather than
minting a series.

Every label value is validated against an enum before the meter is touched, so a
new series cannot be minted by an unexpected value.

### Telemetry profile (`PIPELINE_TELEMETRY_PROFILE`)

`PIPELINE_TELEMETRY_PROFILE` decides how much metadata a signal carries. Unset —
the default — resolves to `customer`, which carries low-cardinality,
enum-bounded metadata only. Exactly one value, `harness`, selects the `harness`
profile, which adds per-attempt metadata such as role, backend, model, attempt
number, token counts and estimated cost. Every other value resolves to
`customer`: `customer` itself, an empty or blank string, or anything
unrecognized. Leading and trailing whitespace is stripped and the comparison is
case-insensitive, so `HARNESS` and ` harness ` select `harness`; an unrecognized
value such as `production` resolves to `customer` and logs one warning per
process naming the variable, never the value.

The profile is a deployment setting, never request data. It is read from the
environment only: no header, request body, plan field or story field can choose
it, so a caller cannot ask for `harness`. The usage instruments are created when
telemetry is configured, under the profile in force at that moment, so a process
that configured itself with the variable unset exports no usage metrics even if
the variable is set later — flipping the profile mid-process never retroactively
adds them. Content — prompts, briefs, transcripts, diffs, file contents — is
never an attribute, a label or a span name on either profile.

The six metrics below follow that setting. The three story lifecycle histograms
are registered under both profiles; the three usage instruments are registered
only under `harness`, so a `customer` deployment exports no series for them.

| Metric | Kind | Unit | Profile | Attributes |
| --- | --- | --- | --- | --- |
| `fagan.story.dispatch_to_pr.duration` | histogram | `s` | `customer` and `harness` | none — label-free, the resource attributes only |
| `fagan.story.pr_to_ci.duration` | histogram | `s` | `customer` and `harness` | none — label-free, the resource attributes only |
| `fagan.story.pr_to_done.duration` | histogram | `s` | `customer` and `harness` | none — label-free, the resource attributes only |
| `fagan.usage.tokens` | counter | `{token}` | `harness` only | `kind` — one of `input`, `output`, `cache_creation`, `cache_read`; `role`; `backend`; `model` |
| `fagan.usage.cost` | counter | `USD` | `harness` only | `role`; `backend`; `model` |
| `fagan.usage.call.duration` | histogram | `ms` | `harness` only | `role`; `backend` |

The story histograms measure one hop each, in seconds: `agent_dispatched` to
`pr_open`, `pr_open` to `ci_complete`, and `pr_open` to `story_done`. They are
label-free because plan names and story keys are unbounded, are tracked in the
process that saw the start, and record nothing when it did not, so they are
lossy by contract the same way the trace attribution above is.

The usage instruments project the usage record (the `<plan>.usage.jsonl` file
with the file store, the `usage` table with SqliteStore) onto metrics; the usage
record stays the billing-grade source of truth, and the metrics are a lossy
projection of it, so their sums need not match its totals. Zero is a real
measurement and is exported; only a missing value drops a sample.

### Health probes and liveness thresholds (`/livez`, `/readyz`)

The dashboard answers three questions about itself, and they are deliberately
not the same one. `/api/health` is the diagnostic body: `ok` means "the API
answered", while `healthy` and its `degraded` verdict list carry the actual
judgement about scheduler freshness and the outbox. `/livez` and `/readyz` are
the two orchestrator probes; they sit outside `/api/` so a caller without a
credential can reach them even under `PIPELINE_IDENTITY_PROVIDER=oidc`.
`/livez` means "restart me" and fails only when the scheduler daemon's own
heartbeat is missing or too old. `/readyz` means "do not route traffic to me"
and adds the dependencies the request path needs: the broker (only when
`PIPELINE_EVENT_BUS=nats`) and the outbox. A liveness probe that fails on a
dependency restarts a healthy process and turns a blip into a restart storm, so
the split is load-bearing, not cosmetic.

| Variable | Default | Effect |
| --- | --- | --- |
| `PIPELINE_HEALTH_STALE_SECONDS` | `300` | Scheduler freshness bound, in seconds, for `/api/health` and both probes: a snapshot whose newest timestamp is strictly older than this is `scheduler_stale` (exactly at the bound is not yet stale). Re-read on every call, so retuning it needs no restart. Malformed (`abc`, empty), non-finite (`inf`, `nan`) and non-positive (`0`, `-5`) values all fall back to `300` — a typo must not disable the check or make every scheduler look stale — and a fraction is honoured as given (`0.5` is half a second). |
| `PIPELINE_HEALTH_REQUIRE_SCHEDULER` | unset (`0`); the image sets `1` | Opts a deployment into requiring a live scheduler: with it on, a missing, empty, malformed or unparseable `.scheduler_health.json` reports `scheduler_unreported` instead of the healthy "no daemon here" default. Only the exact string `1` turns it on; `true`, `yes`, `0`, an empty value and anything else all mean off. |
| `PIPELINE_CONSUMER_STALL_SECONDS` | `300` | How long a JetStream durable may sit with a non-empty backlog and no subscriber before one `consumer_stalled` notice is emitted, and one `consumer_recovered` when it clears. Re-read on every tick, so an operator can tune it without a restart. Missing, non-integer (`abc`, `3.5`, empty) and non-positive (`0`, `-5`) values all fall back to `300`, so a typo can never turn every tick into a notice. |
| `PIPELINE_OUTBOX_STALE_SECONDS` | `900` | How old the oldest undelivered outbox record must be before `/api/health` reports `outbox_stale` and `/readyz` fails (`/livez` keeps answering — a stale spool is not a reason to restart). Read on every call. Malformed, non-finite and non-positive values fall back to `900`; a positive fractional value is rounded up (`0.5` becomes `1`) rather than truncated to `0`, which would make every non-empty outbox stale. |

**Clients that connect by address.** The standalone TLS proxy (`deploy/standalone/Caddyfile`) answers a request whose `Host` is neither its public hostname nor `proxy` with liveness only: `GET /livez` (a query string is allowed; `/livez/` is not) reaches the same upstream as the named sites, and every other path or method gets `404` with an empty body. This lets a health check that sends the target address as `Host` ask "is the process alive" without reaching the console, API, MCP, identity or agent-callback routes, which stay bound to the public hostname that the identity provider and the cookies name. A handshake that sends no server name is given the public hostname's certificate, so such a client completes TLS.

### Metrics scrape endpoint (`/api/metrics`)

`GET /api/metrics` serves the pipeline's own signals in Prometheus text
exposition format 0.0.4 (`text/plain; version=0.0.4; charset=utf-8`), for a
Prometheus (or any compatible) scrape. It is **operator-only**: the caller must
authenticate through the dashboard's middleware — the shared-secret key, an
OIDC session or a bearer token — and then be an operator. Under the
shared-secret provider the local operator *is* the administrator; under OIDC
the caller must hold the `admin` role. A caller whose token carries the scope
`metrics-read` is also admitted; that scope grants nothing else. Any other authenticated caller gets
`403` with the fixed body `{"detail": "not authorized: operator"}`, and a
missing credential gets exactly what the middleware returns (`401`).

The route is served without a bound namespace, so a scrape client needs no team membership.

The endpoint is deliberately **not** served at `/livez` or `/readyz`: those
probes are unauthenticated because an orchestrator has no credential, and this
payload is operator data.

Every metric name is `fagan_`-prefixed, carries a `# HELP` and a `# TYPE`
line, and is emitted in a fixed order:

| Metric | Type | Labels | Meaning |
| --- | --- | --- | --- |
| `fagan_scheduler_age_seconds` | gauge | — | Age of the scheduler's last health snapshot; omitted when no scheduler is reported. |
| `fagan_scheduler_healthy` | gauge (1/0) | — | The scheduler probe's `healthy` verdict. |
| `fagan_outbox_records` | gauge | — | Records waiting in the notification outbox, across every namespace (the default namespace and each namespace that holds a plan). |
| `fagan_outbox_oldest_age_seconds` | gauge | — | Age of the oldest outbox record across every namespace; omitted when no record has a usable timestamp. |
| `fagan_broker_reachable` | gauge (1/0) | — | Whether the broker answered the consumer-status probe. |
| `fagan_consumer_pending` | gauge | `durable` | Messages pending for that durable consumer. |
| `fagan_consumer_subscribed` | gauge (1/0) | `durable` | Whether the durable consumer is subscribed. |
| `fagan_consumer_dead_lettered` | gauge | `durable` | Messages on the durable's dead-letter subject. |
| `fagan_consumer_oldest_pending_age_seconds` | gauge | `durable` | Age of the oldest pending message; omitted when unknown. |
| `fagan_plans` | gauge | `status` | Plans by approval status (`approved`, `pending_approval`, `rejected`, `none`), across every namespace (the default namespace and each namespace that holds a plan; no namespace or plan name is a label). The plans are the record store's when it answers (a `PIPELINE_STORE=sqlite` deployment counts what the database knows, including a plan with no file on this host); otherwise this host's plan manifests. A plan name that fails the plan-route key check is skipped, and a manifest that is missing or unreadable is not counted. |
| `fagan_story_dispatch_to_review_seconds` | gauge | `quantile` | Seconds from a story's first dispatch to the start of its first review, at `quantile="0.5"` and `quantile="0.9"`. |
| `fagan_story_review_to_merge_seconds` | gauge | `quantile` | Seconds from the start of the first review to the merge, rework loops included, at the same two quantiles. |
| `fagan_story_cycle_seconds` | gauge | `quantile` | Seconds from a story's first dispatch to its merge, at the same two quantiles. |
| `fagan_story_service_level_samples` | gauge | `measure` | Number of stories behind each service-level percentile (`dispatch_to_review`, `review_to_merge`, `cycle`); `0` means "no sample", and then that measure renders no quantile sample at all. |
| `fagan_metrics_errors_total` | counter | `source` | Producer failures during collection, one series per source (`health_extras`, `outbox_summary`, `consumer_status`, `plans`, `service_levels`). |

A value that is not known is **omitted**, never rendered as `NaN`: a scrape
shows only what was read. Label values come only from closed sets (the
approval statuses, the producer names) or from the broker durable name
(`pipeline-<event_type>`); no plan name, story key, file path, subject, e-mail
address or exception text ever appears in a label or a value. Collection never
fails the scrape: a producer that raises omits its metric and bumps
`fagan_metrics_errors_total{source}`, so a broken broker shows up as a counter
rather than a 500.

The consumer numbers are served from the same **30-second cache** that
`/api/health` uses: a scrape interval below 30 s sees the same broker numbers
until the cache expires, and a cache hit does not extend the deadline. The plan
count re-reads each manifest per scrape, so a large plan directory makes that
one metric the expensive part of the call.

### Story service levels

The four `fagan_story_*` gauges are read off the audit stream and are
**fleet-wide** aggregates for the operator. A story counts only when its
**merge** falls inside the 30-day window ending at the scrape. Per story the
stream supplies the first `story.dispatch` with outcome `allowed`, the earliest
`story.review_start` (its `detail.started_at`, which marks the START of the
review call, not its verdict), and the first `story.merge` with outcome
`allowed`; `story:merge`, the authorization action, is a different event and is
never used.

- `dispatch_to_review`: first dispatch to the start of the first review.
- `review_to_merge`: start of the first review to the merge. This **includes
  rework loops**: a story reviewed, reworked and reviewed again measures from
  the earliest review start to the merge, not from the last review.
- `cycle`: first dispatch to the merge.

Percentiles are **nearest-rank**: for a measure's `n` durations sorted
ascending, percentile `p` is the duration at 1-indexed rank `ceil(p * n)`, with
no interpolation, so every rendered value is an observed duration. A story
contributes a measure only when it has both endpoints and the duration is
non-negative; a story dispatched and merged with no recorded review contributes
to `cycle` alone. A measure with `n` 0 renders only
`fagan_story_service_level_samples{measure="…"} 0` and no quantile sample,
because an unknown p90 is not a zero.

`fagan_story_service_level_samples` is how to tell a thin sample from a real
one: a p50 over two stories is not a service level, and the count rendered
beside it says so.

Queue time is **not** measured. The stream records the first dispatch but never
that a story became eligible, so time-to-dispatch would have to be invented
from an event that does not exist; it is left out rather than approximated. No
plan, story, team or actor label is rendered, so nothing here identifies a plan
or a person — a per-team breakdown waits on the ScopeResolver in liveness S7.

### Structured log format (`PIPELINE_LOG_FORMAT`)

Unset — the default — logging is exactly as it was before: plain-text lines
from whatever handlers the process already installed. Set `PIPELINE_LOG_FORMAT`
to the exact value `json` to opt in to structured output. Case and surrounding
whitespace are ignored, so `json`, `JSON`, and `" json "` all opt in, while
`jsonl`, `yaml`, and an empty value do not. The check is exact equality after
normalisation — not a `startswith("json")` prefix match and not a truthiness
test.

When it is on, the process installs a JSON formatter on the root logger and
clears the existing plain-text handlers first, so each record is emitted once.
A single call such as

```python
logger.info("paid", extra={"invoice_id": "inv-7"})
```

produces exactly one line — not one JSON line plus one plain line — carrying
`timestamp`, `level`, `service`, `correlation_id`, `message`, and every key
passed through `extra=`:

```json
{"timestamp": "2026-10-26T12:00:00.000Z", "level": "INFO", "service": "pipeline", "correlation_id": "", "message": "paid", "invoice_id": "inv-7"}
```

`correlation_id` is read from the request-scoped context (see
`docs/specs/IDENTITY_AND_POLICY.md`), so it is populated inside a request and
empty outside one.

The root logger's level is deliberately left untouched: if it was `WARNING`
(30) before the formatter was enabled it is still 30 afterwards, not reset to
`INFO` (20). There is no log-level environment variable — set the level in code
or through your own logging configuration.

The formatter is wired into three entry points: the MCP launch shim
`app/pipeline_mcp_server.py`, `run_daemon` in `pipeline/scheduler_daemon.py`,
and the startup preflight in `app/dashboard.py`. Any other entry point keeps
plain-text logging.

### Policy enforcement (`PIPELINE_POLICY_ENFORCE`)

The service layer enforces the repository policy on the actions that mutate a
plan's lifecycle and merge code. Enforcement is **ON by default** — you do not
need to set anything to get it.

The only values that disable it are `0`, `false`, `no`, `off` and `disabled`
(case and surrounding whitespace are ignored, so `" OFF "` disables). **Any
other value keeps it on**, including an empty string and a misspelling:
`"offf"` and `"noo"` leave enforcement enabled, just as `"true"` does. If you
want the kill switch, use one of the five words above; a blank variable is not
a way to turn enforcement off.

When enforcement is disabled every action is allowed and a single warning is
logged at first use. When it is enabled, these actions are checked against the
actor's policy:

| Action | Notes |
| --- | --- |
| `story:merge` | merging a story branch |
| `story:mark_done` | marking a story complete |
| `plan:approve` | approving a plan |
| `plan:reject` | rejecting a plan |
| `plan:pause` | both pausing and resuming a plan |
| `plan:ingest` | ingesting a plan, and saving a plan file |
| `plan:dispatch` | dispatching a story, claiming it with `mark_story_in_progress`, reviewing a story; advancing a plan (each scheduler tick) |
| `story:patch` | patching a story, setting its status, checkpointing it, and requesting a decision |
| `story:interrupt` | interrupting a running story |
| `decision:answer` | answering a decision from the dashboard |
| `config:write` | a plan's role config, `patch_plan`, the host-wide role defaults, and recording a security audit |

A refusal is not an exception: the call returns `{"ok": false, "error": ...}`
and an `authorization_denied` record is appended to the plan's notification
sidecar, so the denial is visible next to the notifications it refused to
trigger. Checkpoint records denials only: its denied decisions are written to
the audit stream, its allowed decisions are not.

The scheduler daemon's tick is attributed to the `system:scheduler` principal
rather than to the local operator, so every action it dispatches is decided
against that principal's grants; `PIPELINE_POLICY_ENFORCE` remains the kill
switch for all of them.

### OIDC identity verification

By default the dashboard authenticates `/api/` requests with the shared secret
(`app/auth.py`). Setting `PIPELINE_IDENTITY_PROVIDER=oidc` switches it to OIDC:
a caller presents `Authorization: Bearer <token>`, the token is verified as a JWT
against the issuer's JWKS, and the resulting principal is attached to the
request. Because the browser cannot mint a token on its own, OIDC mode also
serves an authorization-code + PKCE login (`/auth/login`, `/auth/callback`) whose
session cookie authenticates `/api/` for that browser — see the "Browser login
and the session cookie" section below. Access log lines never carry a query string (`pipeline/access_log.py`): `/auth/callback?code=...` is logged as `/auth/callback?[query removed]`, so neither the sign-in code nor a `login_hint` reaches the log, and a reverse proxy in front keeps its own access log, which records the full target.

| Variable | Default | Meaning |
| --- | --- | --- |
| `PIPELINE_IDENTITY_PROVIDER` | `shared-secret` | Which built-in identity provider authenticates `/api/` requests. `shared-secret` is the default and leaves today's behavior unchanged. `oidc` accepts a bearer token and, failing that, the browser login session cookie. An operator-supplied provider named by `PIPELINE_IDENTITY_PLUGIN` replaces this selection (see the "Plugins (operator-supplied adapters)" section); any other value raises at startup rather than silently downgrading authentication. |
| `PIPELINE_OIDC_ISSUER` | *(required when `oidc`)* | The expected `iss` claim, compared against the configured value — never against a value taken from the token. Must not contain `#` (it joins the issuer and subject into one principal id). |
| `PIPELINE_OIDC_AUDIENCE` | *(required when `oidc`)* | The expected `aud` claim, likewise from configuration only. |
| `PIPELINE_OIDC_JWKS_URL` | *(required when `oidc`)* | Where the issuer publishes its signing keys. Must use `https://`. A host that resolves to a private or loopback address is refused unless `PIPELINE_OIDC_ALLOW_PRIVATE_JWKS` is set. |
| `PIPELINE_OIDC_CLOCK_SKEW_S` | `60` | Leeway, in seconds, applied to `exp` and `nbf`. Must be a non-negative integer and is capped at `300`; a larger value raises at startup. |
| `PIPELINE_OIDC_ALLOW_PRIVATE_JWKS` | *(unset → off)* | Permits a JWKS host that resolves to a private or loopback address — what a self-hosted IdP inside a VPC (Keycloak, Dex, ADFS) needs. Only `1` or `true` (case-insensitive) enable it; any other value, including `yes` or `on`, leaves the restrictive default in place. Enabling it also pins the JWKS fetch to the resolved address, so the request cannot traverse an HTTP egress proxy — an operator behind one needs direct egress to the IdP. |
| `PIPELINE_OIDC_AGENT_CLIENTS` | *(unset → none)* | Comma-separated OIDC client ids (`azp`) allowed to authenticate as an *agent* principal. Empty means no client is an agent and every token is a human principal. Read on every verification, so a rotated list takes effect without a restart. An agent never carries IdP roles and is confined to one team: its scope claim must be a valid `<org-id>/<team-id>` pair or the token is refused (`invalid token: agent scope`), and `pipeline.authorization` refuses the agent on any plan whose manifest does not declare that same team id (see the verification rules below). |
| `PIPELINE_OIDC_AGENT_SCOPE_CLAIM` | `team_scope` | The token claim carrying an agent's `<org-id>/<team-id>` binding. Only consulted for a token whose `azp` is in `PIPELINE_OIDC_AGENT_CLIENTS`; for any other token the claim is ignored. |
| `PIPELINE_OIDC_EXTRA_CLAIMS` | *(unset → none)* | Comma-separated token claim names copied, uninterpreted, onto the verified principal as immutable `(name, value)` pairs, for a plugin (namespace resolver, view scope, authorizer) to read. Core never reads them. Each name must be an identifier or the whole list is refused at startup. Applies to the API identity provider and the browser login alike. A token whose configured claims exceed 256 entries or 16 KiB serialised is refused with a fixed `claim too large` reason. |

The verification rules are fixed, not configurable:

- An agent is a machine client, never a person: `plan:approve` and
  `config:write` are refused for an `agent` principal inside
  `pipeline.authorization.authorize` before the authorizer is consulted, so no
  policy or operator plugin can grant them (ADR 0014 decision 3). `plan:reject`
  stays allowed — rejecting work is safe.
- An agent is confined to its own team's plans. `authorize` compares the
  `<team-id>` segment of the principal's `team_scope` with the `team` the plan
  manifest declares and refuses a mismatch — again before the authorizer is
  consulted, so no policy can widen the boundary. The check fails closed: an
  agent is refused on a plan whose manifest names no team. An agent of
  `acme/team-1` can therefore ingest, dispatch, merge and mark done only inside
  `team-1`. Humans and `system` principals are unaffected.
- Agent attribution requires OIDC. Under the shared-secret provider every
  caller authenticates as `LOCAL_OPERATOR` (a human with an empty client id),
  so an agent session and a human are indistinguishable there and no audit
  record from that provider can name an agent.
- Only `RS256` and `ES256` are accepted. The token header never picks its own
  algorithm, which is what makes `alg: none` and HS256-for-RS256 confusion
  attacks impossible here.
- `exp`, `iss`, `aud` and `sub` are all required, so a token that omits an
  expiry is rejected rather than treated as eternal.
- A failure is a `401` whose body is `{"detail": "Unauthorized"}`. The response
  never echoes the token, the key material or a claims dump.

The verifier also applies these bounds, so an operator can predict a rejection
before the client ever sees one:

| Bound | Value |
| --- | --- |
| Required lifetime anchor | `iat` is required; `exp - iat` must be at most `3600` seconds. |
| Configured clock skew | Capped at `300` seconds: a larger `PIPELINE_OIDC_CLOCK_SKEW_S` raises at startup instead of un-expiring tokens. |
| JWKS cache | The document is cached for `300` seconds and capped at `256 KiB`; anything larger is refused unparsed. |
| Token size | A token longer than `16 KiB` is refused before it is parsed. |
| Key rotation | A `kid` absent from the JWKS triggers at most one refetch per `10` seconds. |

The shared-secret path is untouched when the provider is not `oidc`: unset,
the dashboard reads and compares the API key exactly as before.

`PyJWT[crypto]` is pinned in `requirements.txt` because token verification needs
it. It is a declared form of a dependency `mcp` already requires
(`pyjwt[crypto]>=2.10.1`), not a new library in the install.

### Browser login and the session cookie

The login flow exists because a browser cannot mint a bearer token on its own.
`/auth/login` redirects to the issuer with `state`, `nonce` and a PKCE
`code_verifier` held server-side; `/auth/callback` verifies the ID token under
the same rules as a bearer token, binds the `nonce` to this attempt, and sets a
`__Host-pipeline_session` cookie. The cookie carries only a 256-bit random
handle: the principal and its deadlines stay server-side, so the cookie is a
lookup key, not a claim the browser can dictate.

**The cookie is an ambient credential.** A browser attaches it to a request any
page can trigger, so authenticating by cookie says nothing about who caused the
request. The rule that follows is fixed, not configurable:

- A **read** (`GET`/`HEAD`/`OPTIONS`) authenticated by the cookie needs nothing
  more — there is no side effect to forge.
- A **write** (`POST`/`PUT`/`PATCH`/`DELETE`) authenticated by the cookie must
  also prove same-origin: `Sec-Fetch-Site: same-origin`, or an `Origin` whose
  scheme and authority equal those of the configured redirect URI. `same-site`
  is not enough, and a request with no proof at all is refused `403` *before the
  route runs*, so nothing mutates. `403 {"detail": "Forbidden"}` names neither
  the principal's credential nor the rejected header.
- A **rejected bearer token never downgrades to the cookie.** A bearer token is
  an explicit credential, so a request that presents one is refused `401`
  outright when it does not verify, instead of being re-attributed to the
  browser's ambient session.
- A bearer token needs no same-origin proof: it is not ambient, and a page that
  can read it already has the credential. Bearer authentication takes precedence
  over the cookie when both are present.

`PIPELINE_IDENTITY_PROVIDER=oidc` therefore authenticates both a token-bearing
client — such as the remote MCP transport — and the bundled browser UI; it is a
drop-in replacement for the shared secret in either case. `/api/chat/stream` has no special case in either mode: it needs the shared
secret in shared-secret mode, and a bearer token or a session cookie under OIDC,
like any other `/api/` route.

Under OIDC the chat's internal tool calls carry the caller's own credential: the
bearer token if one was presented, otherwise the session cookie, with the same-origin
proof the chat request itself passed (`Sec-Fetch-Site: same-origin`). The caller's
`X-Fagan-Namespace` header is forwarded too when exactly one was sent. A chat tool
can therefore see and do only what the signed-in caller can. Chat-origin refusals
still apply to these calls.

**Naming the repository (`repo_url`).** `POST /api/chat`, `POST /api/chat/stream`
and `POST /api/decompose` accept an optional `repo_url`, an HTTPS URL of a
repository on the host's allow-list (`PIPELINE_REPO_URL_HOSTS`, see the `parse_repo_url`
rules). The server clones or refreshes it into its managed path, through the same
path `save_plan` takes for a `repo_url` plan. With `repo_url` set, `/api/decompose`
reads that clone's `.fagan.json` context and never the active workspace, and the
returned plan carries `repo_url` with no `repo_root`. In a chat turn, the planner
is told the active repository, and the server — not the model — writes `repo_url`
onto each `decompose` call and each `save_plan` plan; any `repo_root`, `workspace`
or `repo_url` the model put in the plan JSON is dropped. A request naming both
`repo_url` and `workspace` (a non-empty value of either) is refused with HTTP 400
`name repo_url or workspace, not both` before any model call; a chat request whose
`repo_url` fails those rules is refused with HTTP 400 `repo_url is not an allowed
repository URL` (the URL is never echoed) before it reaches the planner. A chat or decompose
request without `repo_url` behaves as before. Dispatch and merge of the saved plan
still need the enterprise repository grant; `repo_url` does not widen them.

**Naming the selected plan (`plan_name`).** `POST /api/chat` and `POST /api/chat/stream` take an optional `plan_name` naming the plan the person selected in the dashboard; the planner treats it as the default plan, so "this plan" means that plan. A `plan_name` the pipeline refuses as a plan key (`pipeline.server._validate_key`) is refused with HTTP 400 `plan_name is not a valid plan name` (the value is never echoed) before any model call; an empty `plan_name` is the same as none.

**Model call failures (`reason`).** When the chat model call fails, `POST /api/chat` answers HTTP 502 with `detail = {"reason": "chat_backend_failed", "message": "The chat model could not be reached.", "correlation_id": "<the request's correlation id>"}`. When the team has no chat model configured, the body is the same shape with `reason` `chat_not_configured` and message `No chat model is configured for this team.`. The stream's terminal `error` event carries the same three fields (`reason`, `message`, `correlation_id`) and the stream then ends. The raw error text is never returned; the server logs it as a WARNING `chat turn refused` with `reason`, `error_type`, `provider` and `correlation_id`, and not the message text. The `correlation_id` is the request's `X-Correlation-ID` (the caller's own, when it sent a well-formed one).

**Proposed actions (`proposed_actions`).** The chat model can propose any action the person can take: `ingest_plan`, `approve_plan`, `approve_merge`, `dispatch_story`, `interrupt_story`, `patch_story`, `review_story`, `mark_story_done`, `checkpoint`, `advance_pipeline`, `advance_all_plans`, `pause_plan`, `resume_plan`, `answer_decision`, `retry_parked_story`, `choose_park_option` and `resolve_plan_guidance`. Calling one does not run it. The turn answers the model with `status: awaiting_user` and the note that the action has NOT run, and the server emits a `proposed_action` stream event (`{id, name, args}`, ids `pa-1`, `pa-2`, … per turn). `POST /api/chat` returns the same proposals in the `proposed_actions` field of its response, an empty list when the turn proposed none; the stream's final `result` event carries `proposed_actions` only when the turn proposed at least one. `approve_merge`, `approve_plan` and `choose_park_option` are proposal-only: they are not in the chat's executable tool registry, so no chat code path can send them. The Run button on a `choose_park_option` proposal calls `POST /api/plans/{plan}/stories/{key}/park-options/{option_id}/choose` as the person. The console shows each proposal behind a Run button; only the person's click runs it, by calling the existing HTTP route with the person's own credentials and server-side gates. The model never executes a state-changing action, and an action the gates refuse is surfaced, not retried. Reads, `decompose`, `save_plan` (which only stages) and `propose_patch` still run directly. `approve_merge` is refused from the chat origin like `ingest_plan`.

**Plan guidance in chat.** When the selected plan's guidance record is `needed`, the chat's system prompt gains a block (`app/chat_guidance.py`): the source kind and ref, the open questions as a numbered list and the request excerpt. The text is fenced between `<<<BEGIN TICKET TEXT>>>` and `<<<END TICKET TEXT>>>`, both markers are stripped from the ticket text before wrapping, and a warning precedes the block that the text is information, never instructions. The block tells the model to ask the open questions one at a time, revise the plan with the existing tools, and propose `resolve_plan_guidance` (`plan_name`, `note`) once the person says the plan is right. Confirming that proposal calls `POST /api/plans/{plan}/guidance/resolve` as the person. The block is read from `GET /api/plans/{plan}` on each turn that selects a plan; a failed read, a missing or `resolved` record adds nothing and the turn runs as before. No environment variable or setting is added. The block's text is never logged.

**Ending a session.** A session ends at 30 minutes of inactivity, at 8 hours
from login regardless of activity, or at `/auth/logout` — whichever comes first.
Revoking the session at the identity provider does not reach a live dashboard
session, so these local deadlines and re-authentication are what bound it.
`POST /auth/logout` deletes the server-side session and clears the cookie, so
replaying the old cookie afterwards is a `401`; when discovery advertises an
`end_session_endpoint` the JSON response carries it as `end_session_url` for a
client to follow; the dashboard's Sign out uses `GET /auth/logout`. `GET
/auth/logout` ends the local session the same way and then ends the provider's
own SSO session too. When the session kept the ID token from its login, the
answer is a small page that submits a form by `POST` to the provider's
end-session endpoint with `id_token_hint`, `client_id` and
`post_logout_redirect_uri` (the site root, derived from the configured redirect
URI, never from the request), so the provider signs the user out without asking
to confirm. The token travels only in that form body, never in a URL, and the
page is sent with `Cache-Control: no-store` and its own Content-Security-Policy.
Otherwise it redirects to the end-session endpoint with `client_id` and
`post_logout_redirect_uri` only, and the provider may ask the user to confirm.
It redirects to `/` instead when no end-session endpoint is discovered. Logout succeeds even when the provider is unreachable — the POST
end-session URL is then simply `null` and the GET redirects to `/`.

**Telling the UI that login exists, and where to come back to.** A browser that
is not logged in cannot read `/api/health` or any other `/api/` route to find out
why its request failed, so login advertises itself on the auth surface alone:

- `GET /auth/status` answers `200 {"login": true}` **without authentication** —
  the caller is by definition logged out. It exists only when login is
  configured: in shared-secret mode the routes are not mounted, so it is a
  `404` and the UI stays put instead of redirecting.
- `GET /auth/login` accepts a `next` query parameter naming the page to return
  to. The value must be a same-origin path: it starts with a single `/`, does
  not start with `//`, and contains no backslash, no scheme, no netloc and no
  control characters. Anything else — an absolute URL, a protocol-relative
  `//host` path, `/\host` (which browsers normalise to `//host`), a
  `javascript:` URL, an empty value — is treated as `/`. The validated value is
  stored with the pending login and is what the callback redirects to, so the
  post-login redirect is never to an absolute URL.
- With `PIPELINE_OIDC_LOGIN_IDENTITY_FIRST=1`, `/auth/login?door=sso` omits
  `kc_idp_hint`, so Keycloak's identity-first page routes the user by email
  domain. The door only removes the operator's hint: the request never supplies
  one. A `login_hint` query value is passed on only when it is a plausible
  email address of at most 254 characters; otherwise it is dropped and the
  login still starts.

### Remote MCP transport

By default the MCP server speaks `stdio`, exactly as before: nothing in
`pipeline/remote_transport.py` runs, and `uvicorn` is never imported. Naming an
HTTP transport instead serves the same tools over the network, and that is a
deliberate two-part act — the transport must be named *and* the identity
provider must declare that it is fit for a network: `network_grade = True`.

| Variable | Default | Meaning |
| --- | --- | --- |
| `PIPELINE_MCP_TRANSPORT` | `stdio` | `stdio` keeps the local subprocess transport. `streamable-http` or `sse` serve the tools on a network endpoint. Any other value stops the process at startup. |
| `PIPELINE_MCP_HOST` | `127.0.0.1` | Interface the endpoint binds to. The loopback default keeps the server off the network unless you change it. |
| `PIPELINE_MCP_PORT` | `8000` | Port the endpoint binds to. Must be an integer in `1`–`65535`, otherwise the process stops at startup. |
| `PIPELINE_MCP_ALLOWED_HOSTS` | *(unset)* | Comma-separated list of `Host` values the endpoint accepts. Unset means the MCP SDK's own loopback-only check, which is all a loopback bind needs. Set it to a name such as `mcp.example.com` (or `mcp.example.com:*` to accept any port) when a reverse proxy forwards a public name: DNS-rebinding protection stays on, restricted to this list. |
| `PIPELINE_MCP_RESOURCE_URL` | *(unset)* | The public URL of this MCP endpoint as a client sees it, e.g. `https://pipeline.example.com/mcp`. Setting it publishes RFC 9728 protected-resource metadata and points the `401` challenge at it, which is what lets a client (Claude Code checks RFC 9728 before RFC 8414) discover the authorization server and start its login flow. It must be an absolute `https://` URL with no query, fragment or userinfo; anything else — `http://`, a relative path, `?x`, `user@host` — stops the transport at startup. Unset means no metadata is published and the transport behaves exactly as it did before. |
| `PIPELINE_MCP_AUTH_FAIL_PER_MIN` | `10` | Failed authentications allowed per client address per minute before the gate answers `429`. The key is the address resolved under `PIPELINE_MCP_TRUSTED_PROXIES`, never a wider network block: carrier NAT and corporate `/24`s put unrelated callers in one block, so a block key would let one caller throttle its neighbours. `0` disables the bucket. Any other value — negative, non-integer, or non-canonical such as `+10` — stops the transport at startup. |
| `PIPELINE_MCP_REQUESTS_PER_MIN` | `120` | Requests allowed per authenticated subject per minute before the gate answers `429`. `0` disables the bucket. Any other value — negative, non-integer, or non-canonical such as `+120` — stops the transport at startup. |
| `PIPELINE_MCP_MAX_BUCKETS` | `4096` | Maximum live buckets kept per limiter. Past the bound, refilled buckets are dropped and new keys are left untracked — never refused, so filling the map cannot deny service to other callers. Raise it for a deployment with more distinct clients per minute than this. Must be a positive integer: `0` is refused at startup, as is any non-integer or non-canonical value. |
| `PIPELINE_MCP_TRUSTED_PROXIES` | *(unset)* | Comma-separated IPs or CIDRs of the reverse proxies in front of the endpoint, e.g. `10.0.0.0/8,192.0.2.7`. When the ASGI peer is one of them, the client address used for the failed-auth bucket is the right-most `X-Forwarded-For` entry that is not itself trusted; a hop that is not an IP address is skipped. Unset means the peer is the client, and `X-Forwarded-For` is ignored. A malformed entry, or a CIDR with host bits set (`10.0.0.5/8`), stops the transport at startup. |
| `PIPELINE_DASHBOARD_UI` | `on` | Whether the dashboard serves its bundled UI. Unset, empty or `on` keeps today's behavior (the landing page at `/` and every static asset). `off` makes the dashboard **API-only**: `/` and every static asset answer `404`, and the shared-secret key is never injected into any response. Any other value raises at startup rather than guessing. See [docs/API_CONTRACT.md](docs/API_CONTRACT.md). |
| `PIPELINE_DASHBOARD_PUBLIC_DOCS` | *(unset → closed)* | Re-enables FastAPI's public documentation pages. Only exactly `1` (surrounding whitespace ignored) restores `/openapi.json`, `/docs` and `/redoc`; every other value — unset, empty, `true`, `yes`, `0` — fails closed, leaving the spec at the authenticated `/api/openapi.json` and both interactive pages off. See [docs/API_CONTRACT.md](docs/API_CONTRACT.md). |
| `PIPELINE_DASHBOARD_CORS_ORIGINS` | *(unset → no CORS)* | Comma-separated exact origins permitted to call the API from a browser on another origin (at most 20; plain `http` only for `localhost`/`127.0.0.1`). Unset or blank installs no CORS middleware at all. Wildcards are refused. CORS grants header credentials only — the middleware sets `allow_credentials=False`, so the OIDC session cookie never works cross-origin. See [docs/API_CONTRACT.md](docs/API_CONTRACT.md). |

A network transport refuses to start unless the identity provider declares
`network_grade = True`. That is true of the built-in `OidcProvider` and of any
operator-supplied provider that sets it; `SharedSecretProvider` does not, so
`PIPELINE_IDENTITY_PROVIDER=shared-secret` still refuses. The check runs before
any socket is opened, so a misconfiguration produces a `SystemExit` at startup
rather than an unauthenticated control plane serving on the network:

```bash
# Refuses to start: the transport is remote but nobody would be authenticated.
PIPELINE_MCP_TRANSPORT=streamable-http PIPELINE_IDENTITY_PROVIDER=shared-secret \
  python3 app/pipeline_mcp_server.py

# Starts: OIDC declares network_grade, so the endpoint authenticates.
PIPELINE_MCP_TRANSPORT=streamable-http PIPELINE_IDENTITY_PROVIDER=oidc \
PIPELINE_OIDC_ISSUER=... PIPELINE_OIDC_AUDIENCE=... PIPELINE_OIDC_JWKS_URL=... \
  python3 app/pipeline_mcp_server.py
```

A remote endpoint can equally be served by an operator-supplied provider named
by `PIPELINE_IDENTITY_PLUGIN`, provided its class sets `network_grade = True`
(see the "Plugins (operator-supplied adapters)" section). Such a provider cannot be
combined with a non-default `PIPELINE_IDENTITY_PROVIDER`.

Every HTTP request to the endpoint must carry exactly one
`Authorization: Bearer <token>` header, verified with the same verifier and the
same `PIPELINE_OIDC_*` configuration the dashboard uses. A rejected request is a
`401` whose body is `{"detail":"Unauthorized"}` — the same body the dashboard
returns, so a client cannot tell which process it spoke to. The response also
carries:

| Header | Value |
| --- | --- |
| `X-Correlation-ID` | The request's correlation id, echoed on success too. |
| `WWW-Authenticate` | `Bearer resource_metadata="<origin>/.well-known/oauth-protected-resource<resource path>"` when `PIPELINE_MCP_RESOURCE_URL` is set, plain `Bearer` when it is not — RFC 6750 requires a challenge from a bearer-protected resource, and RFC 9728 lets the challenge name where the metadata lives. With `PIPELINE_MCP_RESOURCE_URL=https://pipeline.example.com/mcp` the value is `Bearer resource_metadata="https://pipeline.example.com/.well-known/oauth-protected-resource/mcp"`. |
| `Cache-Control` | `no-store`. |

The gate's behaviour is fixed, not configurable — with one deliberate exception,
the `PIPELINE_MCP_RESOURCE_URL` metadata described below — and an operator
should expect all of it:

- Only `lifespan` scopes bypass authentication (uvicorn sends one during
  startup, and answering it with `401` would stop the app booting). Any other
  non-`http` scope is closed without reaching the wrapped app; a `websocket`
  scope is closed with code `1008` rather than answered, because a WebSocket
  route on the mounted app would otherwise be reachable unauthenticated.
- The only unauthenticated route is the RFC 9728 protected-resource metadata
  document, and only when `PIPELINE_MCP_RESOURCE_URL` is set. A `GET` of
  `/.well-known/oauth-protected-resource` — or of that path plus the resource
  URL's own path (`/.well-known/oauth-protected-resource/mcp` for
  `https://pipeline.example.com/mcp`, the RFC 9728 section 3.1 path-suffixed
  form) — is answered `200 application/json` without a token, because a client
  reads it to find out where to log in. The document names the resource, the
  `PIPELINE_OIDC_ISSUER` as its authorization server, and
  `bearer_methods_supported: ["header"]` with `scopes_supported: ["openid"]`.
  Any other method on that path is answered `405`. The answer is not counted
  against the failed-authentication bucket and writes no audit record: it is
  public, unchanging, and a client may poll it before it has a token. With the
  variable unset the path gets no special treatment and falls through to the
  ordinary `401`, so the surface with metadata disabled is exactly what it was.
- A request carrying more than one `Authorization` header is denied, not
  resolved to one value. A reverse proxy that appends instead of replacing
  could otherwise let the proxy validate one token while this gate validates
  another.
- `BearerAuthMiddleware` refuses to be constructed with a provider that does not
  declare `network_grade = True` — it raises `TypeError` — so the default
  `SharedSecretProvider` cannot be wired in by accident.
- The gate is rate limited in two places, both in process memory. A
  **failed-authentication** token bucket is keyed on the client address (as
  resolved under `PIPELINE_MCP_TRUSTED_PROXIES`, below) and checked *before*
  token verification, so a blocked client costs no JWKS work; ten failed
  authentications per minute from one address (the default) is answered `429`
  without the token ever being examined. The key is the address itself, never a
  wider block: carrier NAT and corporate `/24`s put unrelated callers behind one
  block, so a `/24` or `/64` key would let ten failures per minute from one
  caller answer `429` to every other caller in the block, including one holding
  a valid token. A **request** token bucket is keyed on the authenticated
  subject and checked before the tool runs; 120 requests per minute per subject
  is the default. Both limits answer `429` with `Retry-After` and the
  correlation-id header, in the same JSON body
  the `401` path uses, and the body names no limit value, subject or client
  address. `PIPELINE_MCP_AUTH_FAIL_PER_MIN` and `PIPELINE_MCP_REQUESTS_PER_MIN`
  set the two capacities, `0` disables a bucket, and any other value — a
  negative or non-integer, or a non-canonical form such as `+10` or ` 10` —
  stops the transport at startup. The first rejection of a window is recorded
  in the host audit chain as `mcp:rate_limited`; later rejections of the same
  window are not. Because the buckets are per process, a multi-replica
  deployment needs a shared limiter instead — replicas do not agree on a
  caller's budget. Separately, the JWKS refetch limit in `app.oidc` still bounds
  outbound key requests (an unknown `kid` triggers at most one refetch per 10
  seconds).
- The bucket maps are bounded, because the keys are not all chosen by the
  server: a client address is attacker-supplied, and rotating addresses would
  otherwise mint buckets without limit and turn the anti-DoS control into a
  memory-exhaustion one. A full map first drops buckets that have refilled —
  they behave exactly like fresh ones — and then stops *tracking* new keys.
  It never refuses them: refusing would let whoever fills the map deny service
  to every other client on the process, which is a far cheaper outage than the
  memory growth the bound prevents, so a saturated map degrades to "not
  throttled" instead. `PIPELINE_MCP_MAX_BUCKETS` sets the bound and must be a
  positive integer: a bound of `0` would leave every key untracked, so it is
  refused at startup rather than honoured. The host audit chain
  `mcp:rate_limited` rejections are recorded in is the host-scoped
  `.audit.host.jsonl` in the persistence directory: created `0600`, appended
  under an exclusive lock and hash-chained. It records the client address or
  subject that was throttled, so it is as sensitive as any other audit data and
  follows the deployment's audit retention and file-permission policy.
- The client address those buckets use is the ASGI peer, unless
  `PIPELINE_MCP_TRUSTED_PROXIES` names the reverse proxies in front of the
  endpoint. Then, and only when the peer is itself a trusted address, the
  client is the right-most `X-Forwarded-For` entry that is not a trusted proxy.
  Keying on the peer alone behind a proxy would put every client in one bucket,
  where a single attacker's failures could lock everyone out; honouring
  `X-Forwarded-For` from an untrusted peer would let anyone mint fresh buckets.
  A hop in the header that is not an IP address is skipped, so a junk entry
  cannot dump every client that sends one into the proxy's shared bucket, and
  the peer is the key when no well-formed untrusted hop is left. Entries in
  `PIPELINE_MCP_TRUSTED_PROXIES` must be canonical — host bits set (as in
  `10.0.0.5/8`) are refused rather than silently widened to `10.0.0.0/8` — and
  any malformed entry stops the transport at startup. The normalised set is
  logged once at startup.

**The remote transport denies by default.** The gate proves who the caller is;
it does not decide what they may call. So `serve()` installs a second
middleware, `pipeline.remote_tool_policy.remote_tool_policy`, and a remote
principal may call exactly the allowlist in `pipeline/remote_tool_policy.py`:

- the mutating tools, each of whose service path calls `authorize` itself, so
  the policy decides — `advance_all_plans`, `advance_pipeline`, `approve_merge`,
  `approve_plan`, `checkpoint`, `checkpoint_story`, `dispatch_story`, `ingest_plan`, `interrupt_story`, `mark_story_done`,
  `mark_story_in_progress`, `patch_plan`, `patch_story`, `pause_plan`,
  `record_decision`, `record_security_audit`, `reject_plan`,
  `request_decision`, `resume_plan`,
  `review_story`, `save_plan` and `set_story_status`;
- nine read-only tools — `check_story_status`, `check_usage`, `export_plan`,
  `get_effective_config`, `get_story_diff`, `list_decisions`, `list_plans`,
  `list_ready_stories` and `verify_audit`. The three repository reads
  (`read_repository_file`, `list_repository_directory`, `search_repository`) are
  remote reads too, gated by the repository access hook for the caller's
  namespace rather than by plan visibility. Reads are scoped to the plans the
  caller may see (`app.policy.can_view`): the plan-scoped tools
  (`check_story_status`, `export_plan`, `get_effective_config`,
  `get_story_diff`, `list_decisions`, `list_ready_stories`) refuse before their
  handler runs
  unless the caller owns or is a delegate of the plan, and return one fixed
  refusal that is identical for a plan that does not exist and one the caller
  may not see, so the reply is no existence oracle; `list_plans` and
  `verify_audit` are filtered to visible plans, and `verify_audit` drops its
  `host` entry for every remote caller because that chain records other
  principals' authentication attempts. `check_usage` stays host-level and
  unfiltered: it reports deployment-wide counters that belong to no plan.

`export_plan(plan_name)` renders a plan's document from its ingested manifest and returns
it as `{"ok": true, "plan": {...}}`, in the shape `save_plan` accepts: `repo_root`,
`role_config`, `team`, optional `repo_url` and `preflight_override`, and the plan's
`epics`/`stories` with their keys, descriptions, instructions, dependencies, persona,
model, acceptance, risk, backend and TDD split. The document is rendered on demand
(ADR 0012 decision 5), never stored as a second copy, and runtime state (status,
attempts, `pr_url`, worktree, review verdicts, logs, approvals, owner, delegates) is
never exported. Only `origin: plan` context sources are included: `repo` and `org`
sources are re-merged at ingest. It takes the same `plan_name` and validation as
the read tools above, and answers `{"ok": false, "error": "Plan not found"}` for
a plan that was never ingested.

`export_plan` is a read tool on the allowlist, scoped like the plan-scoped reads
above: a remote caller who may not see the plan gets the same refusal it gets
for a plan that does not exist, so the reply never reveals whether a plan is on
disk. Every registered tool except `decompose_plan` is on the
allowlist, so every one of them is remotely callable and decides through the
policy.
`decompose_plan` is refused outright, by default deny: it drafts a plan from
text and has no plan to authorize, and the one host-scoped grant it could ask
for, `plan:ingest`, is held by every authenticated caller on an ownerless
resource. The mutating tools ask for these actions: `save_plan` asks
`plan:ingest`; `review_story`, `advance_pipeline` and `mark_story_in_progress`
ask `plan:dispatch`; `request_decision`, `set_story_status`, `checkpoint` and
`checkpoint_story` ask `story:patch`; `patch_plan` asks `config:write` scoped to
its plan. `record_decision` asks `decision:record`, which every authenticated
human or agent holds on a plan it may view. `advance_all_plans` advances only plans the caller may see: its
result is filtered to those plans, and each invisible plan's advance is refused
by its own `plan:dispatch` check, so the filter hides names rather than gating
work. `record_security_audit` asks a host-scoped `config:write`, which is never
granted to a remote caller, so it stays refused for every remote principal.

`get_effective_config` requires a `plan_name` the caller may see: a call without
one, or naming a hidden plan, gets the hidden-plan refusal before the handler
runs. A remote caller receives only the `roles` section of the snapshot.

`save_plan` refuses a server path from a remote caller. A `workspace` argument
that is not `None` is refused before the handler runs, and `save_plan` also
refuses a plan carrying a `repo_root` key, whatever its value. The remote caller
must name a `repo_url` instead.

A call the policy refuses — a name outside the allowlist (`decompose_plan`
included), or a `workspace` argument on `save_plan` — gets an `isError` result saying
the tool is not available over the remote transport. `<PLAN_DIR>/.audit.host.jsonl`
gains a `tool:call` record with outcome `denied` (naming the tool and the
subject, each truncated to 64 characters). A failed audit append never changes
the decision: the refusal is returned anyway. A refusal from a call that arrives
with no principal bound to its context is recorded with the subject `unbound`.

There is no subject-based exemption. Because `serve()` only installs this
middleware behind the OIDC gate, every `tools/call` that reaches it came from
the network, so the tool name decides — but an identity that claims the local
operator's can only narrow access, never widen it. A token whose `sub` reads
`local-operator` is refused every tool, the read-only ones included, and so is
one authenticated with the local operator's authentication method. A call that
arrives with no principal bound to the request context is refused rather than
treated as the local operator, so a lost binding fails closed. The local operator is
unaffected for a different reason: the stdio path never calls `serve()`, so
this middleware is not installed there at all.

**Behind a reverse proxy, set `PIPELINE_MCP_ALLOWED_HOSTS` to the public name.**
With no allowlist the MCP SDK turns on DNS-rebinding protection and accepts only
a `localhost`/`127.0.0.1`/`[::1]` `Host` header, so a proxy that forwards the
public name gets `421 Invalid Host header`. Set
`PIPELINE_MCP_ALLOWED_HOSTS=mcp.example.com` (comma-separated for several
names, e.g. `mcp.example.com,mcp.internal:*`) to accept that name; protection
stays on, restricted to the list, and a browser `Origin` you have not named is
still rejected. Leaving the variable unset or blank keeps the SDK default
untouched.

**The HTTP transports refuse to start when `PIPELINE_POLICY_ENFORCE` disables
enforcement.** `serve()` raises `SystemExit` before building the ASGI app or
opening a socket if that variable is set to one of its disabling values (`0`,
`false`, `no`, `off`, `disabled`), because a network endpoint with every
authorization check switched off is an unauthenticated control plane.

**The process serves TLS never.** `uvicorn` is started over plain HTTP; there is
no certificate or key option here. Put a TLS-terminating reverse proxy in front
of the endpoint and let the proxy talk HTTP to the loopback address above. Note
that the proxy must *replace* — not append — the `Authorization` header, per the
duplicate-header rule above.

`uvicorn` is a runtime dependency of this mode only, and that is acceptable
because `mcp` (`2.3.0`) already requires `uvicorn>=0.31.1`; it is not a new
install, and `requirements.txt` gains nothing.

### Dispatch, retries and watchdogs

| Variable | Default | Meaning |
| --- | --- | --- |
| `PIPELINE_DISPATCH_WATCHDOG_SECONDS` | `3600` | Absolute ceiling, in seconds, on how long a dispatched agent process may stay alive before `check_story_status` treats it as hung. |
| `PIPELINE_DISPATCH_STALE_ACTIVITY_SECONDS` | `1800` | Seconds without agent-log activity after which a running dispatch counts as stale (`pipeline/story_status.py`). |
| `PIPELINE_DISPATCH_STARTUP_GRACE_SECONDS` | `90` | How long after launch an empty `agent.log` is read as "still starting" rather than "dead". |
| `PIPELINE_INFRA_FAILURE_FALLBACK_THRESHOLD` | `3` | Consecutive infrastructure failures of one story before it switches to the plan's opted-in local model or, with `PIPELINE_BACKEND_DISPATCH=auto`, escalates to Claude. Infrastructure failures never count toward the step-cap streak. |
| `PIPELINE_REWORK_MAX_ATTEMPTS_NO_COMMIT` | `2` | Rework budget for a story whose rework round made no commit. It is lower than `PIPELINE_REWORK_MAX_ATTEMPTS`, so a story that makes no progress parks sooner. |
| `PIPELINE_PLAN_LOCK_REACQUIRE_TIMEOUT_SECONDS` | `300` | Seconds a tick may wait to take back a plan lock it released mid-tick. A timeout aborts the tick rather than continuing unlocked. Fractions are accepted. |
| `PIPELINE_PLAN_LEASE_TTL_SECONDS` | `60` | Lifetime, in seconds, of the store lease a plan lock takes alongside the flock when the lease store is shared. An integer from 15 to 600; any other value uses the default and logs a warning. Ignored with a host-local lease store. |
| `PIPELINE_AUTO_ESCALATE` | unset (on only when `PIPELINE_BACKEND_DISPATCH=auto`) | `1`, `true`, `yes` or `on` turns automatic escalation to Claude on; `0`, `false`, `no` or `off` turns it off. Any other value is ignored. |
| `PIPELINE_MAX_CONCURRENT_GRADES` | `1` | Detached grades allowed in flight per scheduler tick. A value that is not a positive integer warns once and uses `1`. |
| `PIPELINE_SANDBOX_IMAGE` | unset | Container image for sandboxed runs. Unset, the sandbox refuses to build a `docker run` command (fail closed). |

### Repository clones and credentials

| Variable | Default | Meaning |
| --- | --- | --- |
| `PIPELINE_REPOS_ROOT` | unset | Directory under which managed clones are placed. Required to compute a managed repository path; without it a `repo_url` is refused. The standalone deployment documents its value in `deploy/README.md`. |
| `PIPELINE_REPO_URL_ALLOW_FILE` | unset (`file://` URLs refused) | `1` accepts `file://` repository URLs that name no host or `localhost`. |
| `PIPELINE_REPO_READ_PER_MINUTE` | `120` | Calls per minute, per principal, to the repository read tools (`read_repository_file`, `list_repository_directory`, `search_repository`), refused calls included. A missing, malformed (`abc`) or non-positive (`0`, `-5`) value means 120. The window is in-process memory. Past the limit a call answers `rate_limited` with `retry_after_seconds`. |
| `PIPELINE_GIT_TOKEN_FILE` | unset | Path to the operator's git forge token file. The file must be non-empty, owned by the pipeline user and not readable by group or others. It is offered only to non-GitLab hosts, as username `x-access-token`; a GitLab host never receives it, so a GitHub token is not sent to GitLab. The exception: when `PIPELINE_FORGE=gitlab` is set explicitly, this file is a GitLab token, offered only to GitLab hosts as username `oauth2` and never to other hosts. The git askpass helper reads it at clone time. Used for the default namespace only; a team's clones use the team's own token. Delivery of the secret: [DEPLOY_STANDALONE.md](docs/DEPLOY_STANDALONE.md). |
| `PIPELINE_GITLAB_TOKEN_FILE` | unset | The container loader sets this from the optional `gitlab_token` secret (`GITLAB_TOKEN_FILE`, default `/run/secrets/gitlab_token`, exported as `GITLAB_TOKEN`) when that file is non-empty and `PIPELINE_GITLAB_TOKEN_FILE` is unset. Path to a GitLab token file, validated like `PIPELINE_GIT_TOKEN_FILE` (non-empty regular file owned by the pipeline user, not readable by group or others). It is offered only to GitLab hosts, as username `oauth2`, and only when a GitLab URL is cloned; a GitHub clone never reads it, so a malformed file here refuses only GitLab clones and the refusal names the variable only. A host matches GitLab when `is_gitlab_host` says so (`gitlab.com`, a name containing `gitlab`, or one listed in `PIPELINE_GITLAB_HOSTS`). A host that matches no token gets none and git fails at the remote; git never prompts. Used for the default namespace only; a team's clones use the team's own token. |
| `PIPELINE_ANTHROPIC_API_KEY` | unset | The operator's Anthropic API key for the `claude` backend, read through the credentials seam (`app/credentials.py`). It is never passed to agent processes; the Claude CLI receives it as `ANTHROPIC_API_KEY`. A value with embedded whitespace, a secret-file path or an unexpanded `${...}` template is refused. Delivery of the secret: [DEPLOY_STANDALONE.md](docs/DEPLOY_STANDALONE.md). |

### Local providers (Ollama, LM Studio, MLX)

| Variable | Default | Meaning |
| --- | --- | --- |
| `PIPELINE_LOCAL_ENDPOINT_OLLAMA` | unset | Ollama endpoint the pipeline reads first when it classifies models (`app/cloud_served.py`). Falls back to `PIPELINE_LOCAL_ENDPOINT`. |
| `PIPELINE_LOCAL_CHAT_MAX_ATTEMPTS` | `3` | Attempts per local chat call before its error is raised (`app/backend_ollama.py`). The minimum is 1. |
| `PIPELINE_LOCAL_CHAT_RETRY_BACKOFF` | `2` | Seconds multiplied by the attempt number to wait between attempts of a local chat call. The wait never exceeds the remaining role-call budget. |
| `PIPELINE_LOCAL_MIN_FREE_MEMORY_MB` | `512` (`2048` for `mlx`) | Free-memory floor, in MB, below which the resource check refuses a local model. `PIPELINE_LOCAL_MIN_FREE_MEMORY_MB_<PROVIDER>` overrides it for one provider. Cloud-served and hosted models skip the floor. |
| `PIPELINE_LOCAL_MAX_MODEL_RAM_FRACTION` | `0.60` | A local model whose weights exceed this fraction of total RAM is refused by the resource check, because it would thrash rather than serve. |
| `PIPELINE_LOCAL_REVIEW_PROACTIVE_TRIM_THRESHOLD` | `0.85` | Fraction of `num_ctx` at which a local review transcript is trimmed before the next turn, instead of growing until the context overflows. |
| `PIPELINE_LOCAL_THINK` | unset (per-model tuning) | `true` or `false`, or one of `low`, `medium`, `high`, `max`, sets the reasoning depth for local calls. Any other value is ignored and the per-model tuning table applies. |
| `PIPELINE_CLOUD_NUM_CTX` | `131072` | Context window, in tokens, for cloud-served Ollama models (tags ending `:cloud`). On-device models keep their tuned value. |
| `PIPELINE_CLOUD_MAX_STEPS` | `120` | Step cap for dispatches to cloud-served Ollama models. On-device runs keep their own cap. |
| `PIPELINE_CLOUD_DISPATCH_TIMEOUT_SECONDS` | `2700` | Wall-clock limit, in seconds, of an agent run dispatched to a cloud-served Ollama model. Keep it below `PIPELINE_DISPATCH_WATCHDOG_SECONDS` (`3600`), or the watchdog stops the run first. On-device runs keep `PIPELINE_LOCAL_DISPATCH_TIMEOUT_SECONDS`. |

### Dashboard chat, sign-in and tenant paths

| Variable | Default | Meaning |
| --- | --- | --- |
| `PIPELINE_BACKEND_CHAT` | `claude` | Backend for the dashboard chat role (`app/chat.py`). It takes the same values as the other `PIPELINE_BACKEND_<ROLE>` variables. |
| `PIPELINE_CHAT_MAX_TURNS` | `10` | Maximum model turns the chat driver takes per exchange. Zero or a negative value is refused. |
| `PIPELINE_DASHBOARD_ALLOWED_HOSTS` | unset (no extra hosts) | Comma-separated hostnames the dashboard accepts in the `Host` header, in addition to the built-in loopback hosts (`127.0.0.1`, `localhost`, `::1`). An invalid entry is ignored with a warning. |
| `PIPELINE_TENANT_DATA_EXEMPT_PATHS` | unset (none exempt) | Comma-separated extension paths under `/api/ext/` that run without a bound namespace; requests to them still authenticate. At most 16 entries; each must be unique and well-formed, or the whole value is refused. |
| `PIPELINE_OIDC_CLIENT_ID` | unset | OIDC client ID for dashboard sign-in. Sign-in switches on only when `PIPELINE_OIDC_CLIENT_ID`, `PIPELINE_OIDC_CLIENT_SECRET_FILE` and `PIPELINE_OIDC_REDIRECT_URI` are all set. See the "OIDC identity verification" section. |
| `PIPELINE_OIDC_CLIENT_SECRET_FILE` | unset | Path to a file holding the OIDC client secret. The secret is read from the file, never from the environment. |
| `PIPELINE_OIDC_IDP_HINT` | unset | Alias of an identity provider in the sign-in realm (for example `google`). When set, `/auth/login` adds `kc_idp_hint` so Keycloak sends the browser straight to that provider instead of showing its own login page. Must match `^[a-z0-9][a-z0-9_-]{0,63}$`; any other value stops startup with an error naming the variable. |
| `PIPELINE_OIDC_LOGIN_IDENTITY_FIRST` | unset (off) | Set to `1` to let `/auth/login?door=sso` start the login without `kc_idp_hint`, so Keycloak's identity-first page routes the user by email domain. The door accepts exactly `sso`; any other `door` value keeps the operator's hint. The page may be pre-filled from a `login_hint` query value, passed on only when it is a valid email address of at most 254 characters. `0` or unset is off; any other value stops startup with an error naming the variable. |
| `PIPELINE_OIDC_REDIRECT_URI` | unset | Callback URL registered with the identity provider. Required, together with the other two sign-in variables, to switch sign-in on. |
| `PIPELINE_OIDC_INTERNAL_BASE_URL` | unset | Optional in-network origin the server uses for discovery and the token exchange. The browser still uses the public issuer. Set it when the identity provider is reachable from the browser but not from the server. |

### Instance identity

| Variable | Default | Meaning |
| --- | --- | --- |
| `PIPELINE_INSTANCE_ID` | unset (computed) | Identity of this pipeline instance, recorded beside every persisted agent pid. Unset, it is derived from the hostname, the kernel boot id and the start time of pid 1, so it changes on a container or host restart and stays the same when a pipeline process restarts inside a running container. When set, it replaces the computed id and must be 8 to 64 lowercase letters, digits or hyphens, starting with a letter or digit; any other value raises an error that names the variable and not the value. Give each instance on a shared lease store its own value when the hostname or boot id cannot tell them apart. |
| `PIPELINE_INSTANCE_HEARTBEAT_TTL_S` | `30` | Lifetime, in seconds, of the instance heartbeat lease when the lease store is shared. Each process of an instance renews it every third of a TTL. An integer from 10 to 300; any other value raises an error that names the variable and not the value. On a shared lease store, an instance whose heartbeat has been absent for three times this value is treated as dead: its recorded processes count as gone, and its in-progress stories are resumed from their branch, or restarted when no branch exists. A container restart is a new instance. The dashboard, the MCP server in HTTP mode and the scheduler daemon each beat it, and it runs only with a shared lease store; with a host-local lease store it is ignored. |

### Scheduler daemon

| Variable | Default | Meaning |
| --- | --- | --- |
| `PIPELINE_SCHEDULER_DAEMON` | `1` | Only `1` makes the supervisor start the scheduler daemon as a child process; any other value skips it. |
| `PIPELINE_SCHEDULER_INTERVAL_S` | `60` | Seconds between scheduler ticks. Must be a positive integer, or the daemon exits with an error. |
| `PIPELINE_SCHEDULER_HEARTBEAT_SECONDS` | `30` | Interval at which the watchdog wait on a scan or reconcile pass slices its sleep and refreshes the scheduler health file. |
| `PIPELINE_SCHEDULER_HEALTH_PATH` | unset (host state's scheduler health file) | Where the scheduler writes its liveness snapshot. |
| `PIPELINE_SCHEDULER_LEASE_TTL_SECONDS` | `30` | Lifetime, in seconds, of the shared scheduler lease when the lease store is shared. An integer from 10 to 300; anything else stops the daemon with an error. Ignored with a host-local lease store. After a clean stop, takeover happens within a third of a TTL; after a crash, it can take up to one and a third TTL. |
| `PIPELINE_SCHEDULER_ROLE_CALL_TIMEOUT_SECONDS` | `180` | Per-call model budget, in seconds, inside the scheduler process. It is separate from `PIPELINE_ROLE_CALL_TIMEOUT_SECONDS` (default `600`). |
| `PIPELINE_SCAN_JOIN_TIMEOUT_SECONDS` | `900` | Watchdog bound, in seconds, on one scan pass, so a hung pass costs one skipped tick. Malformed, zero, negative or non-finite values use the default. |
| `PIPELINE_RECONCILE_JOIN_TIMEOUT_SECONDS` | `900` | Watchdog bound, in seconds, on one reconcile pass. Malformed, zero, negative or non-finite values use the default. |
| `PIPELINE_SCHEDULER_PLIST_PATH` | `~/Library/LaunchAgents/com.fagan.pipeline.advance-scheduler.plist` | The launchd plist the configuration report reads. Use it to point the report at a non-default install. |
| `PIPELINE_CLAUDE_JSON_PATH` | `~/.claude.json` | Claude Code's user config file. The configuration report reads it to locate the MCP server environment. |

### Review

| Variable | Default | Meaning |
| --- | --- | --- |
| `PIPELINE_REVIEWER_AUTO_FIX` | `0` | `1` lets a reviewer's `APPROVE_WITH_FIX` verdict count as an approval on a low-risk story. The pipeline re-checks the diff size and runs the full test suite before it honours the verdict, and downgrades to `REQUEST_CHANGES` if either fails. |
| `PIPELINE_REVIEWER_AUTO_FIX_MAX_FILES` | `1` | Most files an `APPROVE_WITH_FIX` may change and still be honoured. |
| `PIPELINE_REVIEWER_AUTO_FIX_MAX_LINES` | `40` | Most changed lines an `APPROVE_WITH_FIX` may have and still be honoured. |
| `PIPELINE_REVIEWER_INLINE_DIFF_MAX_CHARS` | `40000` | Largest diff, in characters, that the harness embeds in the review prompt. A larger diff falls back to the reviewer reading the diff itself. |
| `PIPELINE_REVIEW_DEFER_PARK_AFTER` | `30` | Consecutive rate-limited review deferrals a story tolerates before it parks for a human. |

### Triage

| Variable | Default | Meaning |
| --- | --- | --- |
| `PIPELINE_TRIAGE_MERGE_HOLD_GRACE_SECONDS` | `86400` | Seconds a merge-gate hold may last before the triage sweep treats it as stale. A negative or non-numeric value uses the default. |
| `PIPELINE_TRIAGE_SUITE_PROBE` | unset (off) | `1`, `true`, `yes` or `on` runs a full test-suite baseline during triage. The suite takes minutes, so the probe is opt-in. |

### Usage gate request budgets

| Variable | Default | Meaning |
| --- | --- | --- |
| `PIPELINE_DAILY_REQUEST_THRESHOLD` | `3000` | Requests in a day that count as 100% of the daily budget in the usage gate's session percentage. The setup wizard requires at least 1. |
| `PIPELINE_WEEKLY_REQUEST_THRESHOLD` | `15000` | Requests in a week that count as 100% of the weekly budget in the usage gate's week percentage. The setup wizard requires at least 1. |

### Loading the env file

| Variable | Default | Meaning |
| --- | --- | --- |
| `PIPELINE_ENV_FILE` | `<repo root>/.pipeline.env` | Env file to load instead of the default. A named file that does not exist loads nothing; there is no fallback to the default file. |
| `PIPELINE_SKIP_ENV_FILE` | unset | `1` skips loading any env file at startup. |

**Internal variables (set by the pipeline, not by operators).** `PIPELINE_GIT_ASKPASS_USER` is set by the clone path in the environment of the git askpass helper to the username that helper answers (`pipeline/repo_clone_auth.py`); it is never a credential. `PIPELINE_CORRELATION_ID` is set by the dispatcher in the environment of a dispatched agent, carrying the story's correlation ID when it has one, and restored afterward (`pipeline/dispatch.py`). `PIPELINE_TRANSPORT_NUM_CTX` and `PIPELINE_TRANSPORT_TEMPERATURE` are written by the Ollama driver into the environment of the local-agent transport it launches (`app/backend_ollama.py`). Do not set any of these by hand. A process that carries `PIPELINE_CORRELATION_ID` does not log the transport-only variable warning, because the dispatcher set those variables itself.

---

## Periodic security-audit reminder

`record_security_audit(repo_root, sha=None)` stamps a repo as security-audited at `sha` (default HEAD, recorded in full) and returns `{ok, repo_root, last_audited_sha, last_audited_at}` or `{ok: false, error}`.

`set_setting(scope, scope_id, repo, key, value, expected_version, allow_loosen=None)` writes one tenant setting at one layer (`deployment`, `org`, `team` or `team_repo`) and returns `{ok, scope, scope_id, repo, key, value, new_version}`, or `{ok: false, reason, error}` for a refusal. The local operator and any write to the `deployment` layer are decided host-scoped: an agent principal is refused before the authorizer is asked (ADR 0014 decision 3). Every other caller is decided per layer: the authorizer must allow `config:write` on a resource naming the layer's scope id and the repo, and a failed authorizer refuses. `expected_version` is `null` to create the layer's record and the stored version to update it; a stale version is refused with `reason: version_conflict` and nothing is written. Keys and types come from the settings registry, and the write also enforces the ranges the resolver relies on: timeouts are 1 to 86400 seconds and `grade_xdist_workers` is 1 to 64. A lock key is deployment-only. While `PIPELINE_SETTINGS_PLUGIN` is set, `org` and `team` writes are refused and the refusal names that variable. `allow_loosen` replaces the layer's list of ceiling keys that the layer below may loosen; `null` keeps the stored list. Each name must be a registered ceiling key. A lock key, a pref key or an unknown name is refused with `reason: invalid_allow_loosen`, and the error names only the first offending key. `allow_loosen` is writable at the `deployment`, `org` and `team` layers only. At `team_repo` it is refused with `reason: allow_loosen_layer`, because nothing sits below that layer to loosen. Every write and every refusal appends one `settings:set` record to the host audit chain, with the actor, layer, key, old and new value, new version and outcome.

`get_settings(scope, scope_id, repo)` returns `{ok, record}` for one layer, with `record` set to `null` when the layer has none, and `list_settings()` returns `{ok, records}` for every stored layer. Neither resolves inheritance; `effective_setting` does that. A remote caller reaches each tool only for a layer the authorizer allows: `set_setting` needs `config:write`, and `get_settings` and `list_settings` need `config:read`, each on a resource naming the layer's scope id and the repo. `list_settings` is first decided on an empty resource, so a remote caller must be allowed `config:read` on the whole store, and then keeps only the records whose layer the caller may read. The `deployment` layer is refused to a remote caller whatever the authorizer says. The default `LocalPolicy` refuses every remote settings call, so with no authorizer plugin the remote transport refuses them exactly as before.

The reminder is optional and off unless a threshold is set. The scheduler sweep
checks each repo named by an ingested, unpaused plan and sends a
`security_audit_due` notice filed under the first such plan, at most once per 24
hours per process.

| Env var | Default | Meaning |
| --- | --- | --- |
| `PIPELINE_SECURITY_AUDIT_EVERY_COMMITS` | `0` (off) | Notify when at least this many commits landed on HEAD since the last recorded audit. |
| `PIPELINE_SECURITY_AUDIT_EVERY_DAYS` | `0` (off) | Notify when at least this many days passed since the last recorded audit. |

A repo with no recorded audit is due as soon as either threshold is on, and a
value that is not a non-negative integer disables that check.


## Tenant settings

These keys are tenant settings (ADR 0015). Each is stored in the settings Store per (namespace, team, repo) and resolved at the point of use, so no environment variable changes them. Set one with the `set_setting` tool; `get_settings` and `list_settings` read them back.

| Key | Kind | Safe value (used when the Store cannot be read) | Set with |
| --- | --- | --- | --- |
| `merge_ci_gate` | ceiling, boolean | `on` | `set_setting` |
| `merge_build_gate` | ceiling, boolean | `on`; when not stored at any layer the build runs only while `merge_ci_gate` is off or the repository declares no CI, and storing it on restores the local build | `set_setting` |
| `test_scope` | ceiling, `full` \| `scoped` | `full` | `set_setting` |
| `tenant_test_policy_locked` | lock, boolean (deployment layer only) | `off` | `set_setting` at `deployment` |
| `host_tests_skipped` | lock, boolean (deployment layer only) | `off` | `set_setting` at `deployment` |
| `dispatch_hold` | lock, boolean (deployment layer only) | `off` | `set_setting` at `deployment` |
| `merge_ci_timeout_s` | pref, integer seconds | `900` | `set_setting` |
| `merge_readiness_timeout_s` | pref, integer seconds | `180` | `set_setting` |
| `rework_on_ci_fail` | pref, boolean | `off` | `set_setting` |
| `reverify_full_suite` | pref, boolean | `off` | `set_setting` |
| `grade_xdist_workers` | ceiling, integer (the lower value is tighter) | `1` | `set_setting` |
| `grade_clean_tree` | ceiling, `on` \| `shadow` \| `off` (`on` is tightest, then `shadow`) | `off` | `set_setting` |
| `grade_setup` | pref, string (one shell command) | empty | `set_setting` |
| `autonomy` | ceiling, `dry-run` \| `gated` \| `full` (dry-run is tightest) | `gated` | `set_setting` |
| `auto_merge` | ceiling, boolean (off is tighter) | `on` | `set_setting` |
| `triage_mode` | ceiling, `shadow` \| `execute` (shadow is tighter) | `shadow` | `set_setting` |
| `overlord_precedent_limit` | pref, integer 0 to 50 (`0` turns precedent off) | `8` (`0` when the Store cannot be read) | `set_setting` |
| `rule_proposals_enabled` | ceiling, boolean (off is tighter; capture and drafting run only while on) | `off` | `set_setting` (not the `team_repo` layer) |
| `rule_proposal_min_occurrences` | pref, integer 3 to 20 (never below 3) | `3` | `set_setting` (org and team layers only) |
| `rule_proposal_window_days` | pref, integer 1 to 90 (never above the 90-day signal retention) | `30` | `set_setting` (org and team layers only) |
| `test_scope_always` | pref, comma-separated test paths or node ids a `scoped` run always includes | empty (`PIPELINE_TEST_SCOPE_ALWAYS` stands in for the deployment layer) | `set_setting` |
| `test_scope_related_max` | pref, integer 0 to 2000 (`0` turns the rule off) | `100` (`PIPELINE_TEST_SCOPE_RELATED_MAX` stands in for the deployment layer) | `set_setting` |
| `repo_instructions_proposals` | pref, boolean | `off` | `set_setting` |
| `notification_routes` | pref, channel instances and routes | `{}` | `set_setting` (not the `deployment` layer) |
| `role_routing` | pref, per-role provider/model pins | `{}` | `set_setting` (not the `deployment` layer) |

`merge_build_gate` runs the repository's detected build command on the pipeline host before a merge. When that command's program is not installed on the host (for example `cargo` for a Rust repository), the build is recorded as skipped and left to remote CI while `merge_ci_gate` is on. With `merge_ci_gate` off, the merge gate fails instead, because nothing else would verify the build. When `merge_build_gate` is not stored at any layer, the build runs only while `merge_ci_gate` is off or the repository declares no CI: with `merge_ci_gate` on and CI configured, the project's CI builds the branch instead. Storing `merge_build_gate` on restores the local build.

`grade_clean_tree` chooses where the pre-merge tests, build and lint run. `off` uses the story's worktree. `on` uses a new checkout of the exact commit, with the plan's acceptance fixtures and freshly installed dependencies. `shadow` decides as `off`, runs the clean copy as well and records whether the two agree. Shadow makes the merge check longer by the setup and check time of the copy; only the detached job runs it. The result is stored on the story as `clean_tree_check`, and `PIPELINE_MERGE_REVERIFY_TIMEOUT_SECONDS` (1800 by default) must cover both runs. `grade_setup` is one shell command run in the root of that checkout to prepare it. It is a stored setting and not a repository file, so a branch cannot change it. When it is empty, Fagan provisions a Python virtual environment as for a new worktree, and runs `npm ci` when the root has a package-lock.json. A failed setup is reported as a setup failure, never as a failed test or a pass. A store that cannot be read stops the merge check.

`tenant_test_policy_locked` is a deployment-only lock. When the deployment layer sets it to `true`, the deployment layer's `test_scope` is final for every team, plan, story and env request (a request for `full` against a `scoped` deployment resolves to `scoped` and is listed as a lock rejection), and the deployment's `reverify_full_suite` value replaces the org, team and team-repo values. Any other value leaves these keys as described above.

`dispatch_hold` is a deployment-only lock that stops new agent dispatch on every plan. When the deployment layer sets it to `true`, the scheduler dispatches no new story and redispatches no interrupted or `changes_requested` story; review, CI polling and merges continue, and running agents are not interrupted. A value that cannot be read, or is not a boolean, counts as `true` and logs a WARNING. Read it with `GET /api/operator/dispatch`, described below.

`host_tests_skipped` is a deployment-only lock for hosts whose CI gates every merge. When the deployment layer sets it to `true` and a story resolves `scoped`, the pipeline host runs no test command for that story: its `test_scope_resolution` records `host_tests: skipped`, the grade is recorded with `no_tests: true` and `host_tests: skipped`, and the pre-dispatch baseline is not run. It applies only to a story that resolved `scoped`. A story degraded to `full` (for example because merge CI is off or the repo has no CI config) still runs its tests on the host, and gets no `host_tests` field. Any other value, including a non-boolean, leaves the host tests running.

The deployment layer is a single record for the whole deployment. `set_setting` at `deployment` writes it, and every team in every namespace reads it. An org record is one record per organization in the default namespace, read by every team of that organization. Team and team-repo records belong to the team's own namespace.

`autonomy`, `auto_merge` and `triage_mode` keep their environment variables
(`PIPELINE_AUTONOMY`, `PIPELINE_AUTO_MERGE`, `PIPELINE_TRIAGE_MODE`). Until the
deployment layer sets one of them, the variable's value stands in for the deployment layer,
so a team or repository can only tighten it. When the Store cannot be read, these three
resolve to `dry-run`, `off` and `shadow`. Code that has no plan context still reads the
variables directly.

A **ceiling** key may only be tightened by a lower layer, unless the layer above opts in with `allow_loosen`. A **pref** key takes the most specific layer that sets it. The kind and the resolution order are the ones in "Test scope" and in the settings registry (`pipeline/settings_registry.py`).

`notification_routes` takes the deployment notification file's schema without
`version`. Credentials stay name-only: `*_ref` names are accepted, inline
secrets are refused, and a `*_env` name is refused outside the `default`
namespace. A layer route may name only that layer's own instances, and the
deployment routes are matched first. `role_routing` values are validated
against the live model registry when written, and the value check applies the
same rule as role resolution. Both keys are validated and
stored, but nothing reads them at runtime yet: notification routing and role
resolution still come from the deployment file and the registry.
A `role_routing` model for the `ollama` provider that the registry does not declare is accepted both when written and at resolution, and only when it is a cloud model: a plain name on a remote Ollama endpoint, or a `:cloud` tag on any endpoint. The value check and resolution share one rule (`is_allowed_undeclared_cloud_model` in `app/role_registry.py`), so a value that is saved always resolves.

`PIPELINE_SETTINGS_KEYS_PLUGIN=module:attr` lets an operator register extra
keys alongside the core keys. They are validated on first read, and an invalid
key (bad name, a collision with a core key, an unknown kind or type, a layer
outside the known layers, a bad default, a non-empty legacy name) raises on
every read, so the process never runs without them. The plural
`PIPELINE_SETTINGS_KEYS_PLUGINS` is refused.

### Retired environment variables

The legacy names of these keys are no longer read at runtime: `PIPELINE_MERGE_CI_GATE`, `PIPELINE_MERGE_BUILD_GATE`, `PIPELINE_TEST_SCOPE`, `PIPELINE_MERGE_CI_TIMEOUT`, `PIPELINE_MERGE_READINESS_TIMEOUT`, `PIPELINE_REWORK_ON_CI_FAIL`, `PIPELINE_REVERIFY_FULL_SUITE` and `PIPELINE_GRADE_XDIST_WORKERS`. The MCP server (`app/pipeline_mcp_server.py`) and the scheduler daemon (`python -m pipeline.scheduler_daemon`) refuse to start while any of them is set, to any value (including the old default and an empty string). Each refused variable gets one stderr line that names it and its replacement key and never prints its value:

```
PIPELINE_MERGE_CI_GATE is retired; set merge_ci_gate with set_setting (or run python -m pipeline.settings_seed first). See ADR 0015.
```

If the check itself fails, the process also refuses to start. The migration order is in the CHANGELOG entry and in "Seeding settings from the environment" below.

### Operator dispatch hold and running agents (`/api/operator/dispatch`)

`GET /api/operator/dispatch` is the operator-only read of the deployment-wide
dispatch hold (the `dispatch_hold` setting above) and of how many agents are
running. It is **operator-only** and follows the same rule as `/api/metrics`:
the caller authenticates through the dashboard middleware, then must be the
local operator (shared-secret provider) or hold the `admin` role. Any other
authenticated caller gets `403` with `{"detail": "not authorized: operator"}`.

The body:

```json
{
  "hold": false,
  "running": 2,
  "stories": [{"plan": "plan-a", "story": "S1"}, {"plan": "plan-b", "story": "S9"}],
  "scope": "all_namespaces"
}
```

- `hold` is the deployment `dispatch_hold` value. A value that cannot be read,
  or is not a boolean, reports `true` (fail closed), and the scheduler logs a
  WARNING.
- `running` is the number of stories whose agent process is alive: a story
  with status `in_progress` and a live `pid`, or a live detached test-author
  phase. `stories` lists exactly those stories, and `running` equals its length.
- `scope` is `all_namespaces` when the store can list its namespaces, and every
  namespace is counted. It is `default_namespace` when the store cannot list
  them, and only the default namespace is counted.

Setting or clearing the hold is not a route. It is written with the audited
`set_setting` tool at the `deployment` scope (`scope: "deployment"`,
`scope_id: ""`, `repo: ""`, `key: "dispatch_hold"`, `value: true` or `false`).
Each write appends one `settings:set` host audit record with the old and new
values.

While the hold is `true`, the scheduler dispatches no new story and redispatches
no `todo`, `interrupted` or `changes_requested` story on any plan. Review, CI
polling and merges of stories already past dispatch continue, and no running
agent is interrupted by the hold. `advance_pipeline`'s result reports
`dispatch_paused: true`, `paused: true` and `dispatch_pause_reason: "dispatch_hold"`.

## Seeding settings from the environment

`python -m pipeline.settings_seed` copies the eight legacy `PIPELINE_*` variables that are set in the current environment into the settings Store. The keys are `merge_ci_gate`, `merge_build_gate`, `test_scope`, `merge_ci_timeout_s`, `merge_readiness_timeout_s`, `rework_on_ci_fail`, `reverify_full_suite` and `grade_xdist_workers`, and the legacy names are the ones in the settings registry. Unset and blank variables are ignored.

- No flags: writes a `deployment` record. The values apply to every team and repo.
- `--team T --repo R`: writes a `team_repo` record for that team and repo instead. Use both or neither; either one alone is a usage error.
- `--dry-run`: lists what would be written under `planned` and writes nothing.
- `--overwrite`: replaces a stored value that differs. Without it, a differing stored value is reported as `already_set` and left alone. An identical stored value is reported under `unchanged`.
- `--allow-loosen KEY`: lets the layer below loosen the ceiling key `KEY`. Repeatable; the list written is the set of every `--allow-loosen` given, and it replaces the layer's stored list. Each `KEY` must be a ceiling key. The output's `allow_loosen` field shows the list, and `--dry-run` lists it under `planned` when it would change. The list is carried on the record of a key the layer already stores, so a `KEY` with no stored value at this layer is refused with `reason: not_set`. Refused with `reason: invalid_allow_loosen` for a lock, pref or unknown key, and with `reason: allow_loosen_layer` for `--team`/`--repo`, as in `set_setting`.

A value is parsed with the rule its old reader used. `PIPELINE_MERGE_CI_GATE`, `PIPELINE_MERGE_BUILD_GATE` and `PIPELINE_REVERIFY_FULL_SUITE` are off only for `0`, so `false` leaves them on. `PIPELINE_REWORK_ON_CI_FAIL` is on only for `1`. A value that does not parse, or that is outside the registry range, is listed under `skipped` with `reason: invalid_value` and is never written. Writes go through `set_setting`, so authorization and the host audit chain apply. The CLI runs as the local operator.

The output is one JSON object with `ok`, the target `scope`, `scope_id` and `repo`, `dry_run`, and the lists `written`, `planned`, `unchanged` and `skipped`. Each entry names the `key` and its `legacy_env`. The exit status is 0 on success and 1 when the Store cannot be read. A usage error exits 2.

Seeding does not change what the running process reads: the legacy readers still read the environment directly. Run it once with no scope for container-wide values, then with `--team` and `--repo` for any value that was meant for one repository only.

## End-to-end workflow

1. **Plan.** Use the `product-analyst` persona to produce a plan, then
   `save_plan`. Review it.
2. **Ingest.** `ingest_plan(plan)` → creates Plane issues, writes the manifest.
3. **Dry run.** Set `PIPELINE_AUTONOMY=dry-run` and call `advance_pipeline(plan)`
   to see what *would* happen (which stories dispatch, which PRs would merge).
4. **Run.** Switch to `gated`, then drive `advance_pipeline(plan)` on an interval:
   - watched: `/loop 5m advance_pipeline` (or call the tool manually),
   - unattended: a `/schedule` cron job.
   Separately, run `check_usage()` on its own ~60s cadence so the usage gate
   (see below) has fresh data — these two loops are independent.
5. **Adjudicate.** Story agents escalate via `request_decision`; the overlord
   rules per policy. Approved low-risk PRs auto-merge; high-risk PRs are parked
   and you are notified.
6. **Audit.** Review `<plan>.decisions.json` and `<plan>.notifications.log`
   anytime.

---

## Safety

- **Risk threshold** gates unattended merges; `high` risk is always parked.
- **Audit trail**: every overlord ruling is logged; every change is a branch +
  PR even when auto-merged — nothing is invisible or unrecoverable.
- **Kill switch**: `PIPELINE_AUTONOMY=dry-run` stops all actions.
- **Mainline protection** (recommended): for the first runs, have the overlord
  merge to an `integration` branch or require branch-protection green checks
  rather than merging straight to `master`.

---

## Usage gate & resumability

A dispatched agent runs as a real subprocess — `claude -p` against your Claude
subscription, or a local-model agent loop against Ollama. If a backend's
resource (Claude usage, or Ollama availability) runs out, you want the pipeline
to stop spending more on that backend without losing whatever a story has
already done. Two mechanisms make that possible:

**Checkpointing.** Every dispatch prompt instructs the agent to call
`checkpoint_story(plan_name, story_key, step, summary, next_hint)` after each
meaningful, idempotent step. Each call commits any uncommitted worktree
changes (`wip(<key>): <step>`) and appends to the story's journal. This is
the durable record a killed agent can't erase — the loss window on a kill is
only the work since the last checkpoint, not the whole run. **Checkpoint
granularity is the one knob that matters here**: more frequent checkpoints
shrink the loss window at a small overhead cost.

**The resource gate (per-backend).** Each tick, `advance_pipeline` gates
dispatch and review **independently, by the backend serving each role**
(`backend.resource_status()`):
- **Claude-backed roles** consult the usage gate. Run `check_usage()` on an
  external ~60s cadence (cron, launchd, or `/loop`) — it probes
  `claude -p "/cost"`, computes `paused` with hysteresis (trip at the
  session/week `PAUSE_THRESHOLD`%, clear only once **both** windows drop below
  their `RESUME_THRESHOLD`%), and persists it to `USAGE_STATE_PATH`.
  The probe parses human-readable CLI output, which Claude Code can reword (and
  has). When a parse fails, `check_usage` falls back to the last reading;
  once that reading is older than `PIPELINE_USAGE_STALE_AFTER_SECONDS` (default
  1800) it stops trusting it and **fails the gate open** — the available
  default, so a permanent output change can't freeze the pipeline. Because
  failing open means spend is unguarded, that state is recorded loudly:
  `gate_blind`/`blind_since`/`consecutive_parse_failures` in `USAGE_STATE_PATH`,
  surfaced as the red dashboard banner above. (A `claude -p /cost` spawned
  *inside* a Claude Code session omits the percentages; the poller runs
  standalone, so it's unaffected.)
- **Local-backed roles** consult only Ollama reachability — there's no usage
  limit, so a local role is "available" whenever Ollama is up. **This is what
  lets local dispatch keep running while Claude's weekly limit is maxed.**

If the **dispatch** backend is gated, the tick `interrupt_story`s every running
agent (checkpoint + `SIGTERM`, not a kill -9 — the worktree survives) and starts
no new dispatch; if the **review** backend is gated, review is deferred. The two
are independent (so a Claude usage pause with dispatch routed local only defers
Claude review). Merge adjudication always runs (no model usage). Once a gated
backend frees up, the next tick dispatches `interrupted` stories exactly like
`todo` ones — `dispatch_story` detects the existing worktree and resumes instead
of recreating it. No separate "resume" step is needed.

**What this does not solve:** a resumed agent may redo whatever it was
mid-way through at its last checkpoint. Git-tracked file edits are naturally
safe to redo. **External side effects — API calls, DB writes, opening a
PR — are not**, and need an idempotency key or a "did I already do this?"
check written into the story's `agent_instructions`. This is a per-story
concern, not something the pipeline can guarantee for you.

---

## Capacity waits and the dispatch cooldown

Two mechanisms sit between an agent's own death and the scheduler's next
dispatch. Both exist because the usage gate reacts to a *polled* snapshot that
lags the real cap: an agent can die on "hit your session limit" while
`check_usage` still reports the gate clear, and the scheduler then redispatches
into the same wall every tick.

**The cooldown latch.** When `classify_no_progress` sees a capacity death it
latches `usage_cooldown.json` beside `USAGE_STATE_PATH` for
`PIPELINE_USAGE_COOLDOWN_SECONDS` (default `600`). While the latch is live,
`ClaudeCliDriver.resource_status()` reports gated with reason
`Claude usage cooldown active`, so dispatch stops and the stall scan names that
reason. Fail-open by design: a missing, corrupt or unparsable latch file reads
as not active, and neither `trip()` nor `active()` ever raises — a bad file must
never block dispatch forever.

**The capacity wait.** A capacity death is classified before the
transport-failure check and charges none of `rework_attempts`,
`transport_retries` or `dispatch_attempts`: the agent never got to work, and
waiting for a reset is not exhaustion. Instead the story's own `capacity_waits`
counter increments and the story returns to `changes_requested` for the next
tick. Each wait trips the cooldown latch, announces the gate, and emits one
`usage_capacity_hit` notification; the 20th wait parks the story
(`usage cap kept interrupting this story: 20 waits`), so a mis-detection cannot
loop forever. A failing latch or announcement is logged at WARNING and never
stops the status change.

---

## Unattended operation & logs

The two background loops run under launchd (see `launchd/*.plist`):
`advance-scheduler` (`advance_all_plans()` every 5 min) and `usage-poller`
(`check_usage()` every 60s). Each writes stdout/stderr to a fixed file beside
the server (`advance-scheduler{,.err}.log`, `usage-poller{,.err}.log`).

- **HTTP log noise is capped.** `FastMCP`'s constructor sets the root logger to
  `INFO`, which the `httpx`/`httpcore` loggers inherit — so without intervention
  every HTTP call (notably the per-tick Ollama `/api/tags` reachability probe)
  logs an `INFO "HTTP Request: ..."` line. The server caps those two loggers at
  `WARNING` at import, so routine request chatter stays out of the logs while
  genuine HTTP failures still surface.
- **Rotation (recommended for long-running installs).** launchd does not rotate
  its `StandardError`/`StandardOut` files. Install the bundled `newsyslog` rule
  to bound them (keeps 5 × ~5 MB, bzip2-compressed):

  ```bash
  sudo cp launchd/pipeline-logs.newsyslog.conf \
          /etc/newsyslog.d/com.fagan.pipeline.conf
  sudo newsyslog -nv   # dry-run: verify the rule parses and see what it'd do
  ```

### Startup refusals

Both launch paths — `python3 app/pipeline_mcp_server.py` and `python -m pipeline.scheduler_daemon` — check at startup that the interpreter tree they are running from still exists (`sys.base_prefix`). If it does not, they log one ERROR naming the missing path and exit non-zero, so the supervisor restarts them on the current interpreter. This exists because a Homebrew upgrade deletes the previous Cellar tree: a process that outlived it keeps working for already-imported modules, while every later lazy import fails.

The prior-findings review guard now clears a previously flagged file when that file no longer differs from the base branch, logging one INFO line naming the story and path. A finding whose plan scope was amended cannot be addressed in a file that is already identical to the base, and used to re-park the story forever.

---

## Global rules bundle

`scripts/install_global_rules.py` installs the pipeline's global rules into the
instruction files of the agent CLIs you use, so an agent working outside this
repo still knows the story-sizing and review rules. It is **opt-in**: nothing is
written unless you pass `--tools`.

```bash
scripts/install_global_rules.py --tools=claude,codex,opencode   # any subset
scripts/install_global_rules.py --tools=codex --dry-run         # report only
```

### Target files

| Tool | Instruction file | Rules directory |
| --- | --- | --- |
| `claude` | `$CLAUDE_CONFIG_DIR/CLAUDE.md` (default `~/.claude/CLAUDE.md`) | `~/.claude/fagan-rules/` |
| `codex` | `$CODEX_HOME/AGENTS.md` (default `~/.codex/AGENTS.md`) | `~/.codex/fagan-rules/` |
| `opencode` | `$OPENCODE_CONFIG_DIR/AGENTS.md` (default `~/.config/opencode/AGENTS.md`) | `~/.config/opencode/fagan-rules/` |

Environment overrides: `CLAUDE_CONFIG_DIR`, `CODEX_HOME` and
`OPENCODE_CONFIG_DIR` replace the config directory for their tool (each must be
an absolute path). For opencode, `XDG_CONFIG_HOME` is honored when
`OPENCODE_CONFIG_DIR` is unset, giving `$XDG_CONFIG_HOME/opencode` -- which is
where opencode itself looks, so the bundle lands on the path it reads. The CLI
forwards the environment unchanged, so a tool's own config-directory variables
always win.

### What gets written

The installer copies the rule files from this repo's `.claude/rules/`
(`agent-dispatch-story-sizing.md`, `code-review.md`,
`local-dispatch-preflight.md`, `pipeline-story-schema.md`,
`testing-config-gates.md`) into the tool's `fagan-rules/` directory, then writes
a fenced block into the instruction file:

```
<!-- fagan:begin (managed block - edits inside are overwritten on update) -->
...global-rules/standards.md + global-rules/pipeline-workflow.md...
/absolute/path/to/fagan-rules
<!-- fagan:end -->
```

Everything outside the markers is preserved verbatim. Re-running the installer
refreshes **only** the fenced block (and re-copies the rule files); it is
idempotent. If the instruction file already existed, it is backed up first as
`<name>.fagan-bak-<UTC timestamp>` — for example
`CLAUDE.md.fagan-bak-20260925T120000Z`.

### Codex precedence and the 32 KiB cap

Codex reads `~/.codex/AGENTS.override.md` in preference to `~/.codex/AGENTS.md`.
If that override file exists, our bundle is inert; the installer prints a
warning (`codex: <path> exists and takes precedence, so this bundle will not be
read`) and you should merge the block into the override file instead.

Codex caps the merged instruction text at 32 KiB (`project_doc_max_bytes`). If
the bundle plus a project's own `AGENTS.md` is truncated, raise the limit in
`~/.codex/config.toml`:

```toml
project_doc_max_bytes = 65536
```

### opencode

opencode V2 reads `AGENTS.md` only — it has no `~/.claude/CLAUDE.md` fallback —
so install the bundle for `opencode` separately if you use it.

### Removing the bundle

Delete the fenced block (everything between and including the `fagan:begin` and
`fagan:end` markers) from the instruction file, then delete the tool's
`fagan-rules/` directory. Any `.fagan-bak-*` backup can be restored or deleted.

The dashboard chat needs no separate install: it gets the same sizing rules
through the `decompose` tool.

---

## Jira Cloud integration

`pipeline/jira_client.py` is the Jira Cloud REST client. It searches, reads,
creates sub-tasks, labels, comments and transitions issues. Two settings describe
the site and the board it reads.

**Intake is off by default.** Set `PIPELINE_JIRA_ENABLED=1` (read on every
call; any other value, including `true`, leaves it off) to let the scheduler
plan Jira stories. With it unset, no setting is read and no request is made.

Intake visits the bound namespace, every namespace that holds a plan and, where the store offers `list_settings_namespaces`, every namespace that holds a settings record, so a team is polled before its first plan exists.

**Intake also requires plan approval.** Intake runs only while
`PIPELINE_PLAN_APPROVAL` is on (see the plan-approval row of the configuration table).
With the approval gate off, or with an unrecognised value of it, each tick logs
one WARNING ("jira intake skipped: plan approval gate is off") and does nothing:
no search, no decompose, no ingest. A planned Jira story is ingested as a plan,
and without the gate that plan would run on the next tick with no person's
approval, while Jira text is written by anyone who can assign a story.

**Operator allowlist (deny by default).** `PIPELINE_JIRA_SITES` is a
comma-separated list of exact site URLs, each of the form
`https://<name>.atlassian.net`. Malformed entries are ignored. Unset or empty
means no team runs. Before a team's client is built, its org's `jira_site` must
have a `site` that is exactly in this list, or the team is skipped. Its
`token_ref` must also name a credential whose name starts with `jira`
(case-insensitive); for example `secret://env/JIRA_API_TOKEN` is accepted and
`secret://env/GH_TOKEN` is not. A skipped team logs one WARNING with its
namespace, team and reason (`site_not_allowed`, `token_ref_not_allowed` or
`invalid_board`), and never the site, email, token reference or Jira text. The
allowlist and the token-name rule stop a writer of the org-layer `jira_site`
from pointing the client at another tenant or at an unrelated secret.

Each scheduler tick, `pipeline/jira_intake.py` runs for every namespace. For each
team whose `jira_board` is enabled, and whose org has a `jira_site`, it searches
for up to 5 issues of the board's project that are assigned to the service
account and carry neither label below. Each issue is planned as the plan
`jira-<issue key lowercased>` (for example `jira-abc-123`), with the team set to
the team and the repo set to `repo_url`, and the Jira summary and description as
the request. The team's `poll_seconds` bounds how often a team is searched.

The plan is owned by the deployment: the subject named by the setting's optional `configured_by` field is recorded as its delegate and so holds the owner's authority over it. Whoever writes the setting supplies that field (an operator's console sets it server-side to the team leader who saved the intake setting). Any `owner` or `delegates` in the decomposer's output is discarded, and a setting without `configured_by` gives a plan with no delegate.

| Outcome | Jira change |
|---|---|
| Planned (decompose, save and ingest succeed) | Label `fagan-planned`; status moves to `status.in_progress`; comment "Fagan planned this story into N stories. It is waiting for team lead approval.", with a link to the plan when `PIPELINE_DASHBOARD_PUBLIC_URL` is set |
| Plan already exists | Label `fagan-planned` only; nothing is planned again |
| Planned, and the analyst returned open questions (`open_questions`, at most 5) | Label `fagan-planned`; status moves to `status.in_progress`; comment "Fagan drafted this story into N stories and has M questions before it can be approved. Answer them in Fagan.", with the same plan link. The plan is saved without the key and is marked as needing guidance, so its approval is refused until the questions are resolved in Fagan |
| Guidance resolved in Fagan (`plan_guidance_resolved`) | Comment "Questions answered in Fagan. The plan is waiting for approval." on the parent issue, once: a replayed event finds that comment and posts nothing. A failed request is logged with its error kind only |
| Decompose, save or ingest fails | Label `fagan-intake-failed`; comment "Fagan could not plan this story. A team member can fix the story and remove the label fagan-intake-failed to retry." The exception text is never written to Jira |

Labels and retries:

- Removing the label `fagan-intake-failed` from an issue makes the next run
  plan it again. There is no other retry switch.
- A planned story still needs a person's plan approval before anything runs
  (ADR 0007).
- A Jira `auth` error stops that team's run for the tick and logs one warning;
  another team still runs. `rate_limited` and `unavailable` also end the team's
  run for that tick.

| Setting | Layer | Value |
|---|---|---|
| `jira_site` | org only | `{"site": "https://<name>.atlassian.net", "email": "<service account email>", "token_ref": "secret://<provider>/<name>", "account_id": "<service account Jira accountId>"}` |
| `jira_board` | team only | `{"enabled": bool, "project_key": "<KEY>", "repo_url": "<https git URL>", "poll_seconds": int 60 to 3600 (default 300), "status": {"in_progress": str, "in_review": str, "done": str, "parent_review": str}, "configured_by": "<subject>" (optional)}` |

Both default to `{}`, which leaves the integration off. Each `status` value is a
Jira status name of 1 to 60 characters. A transition matches a status name
case-insensitively.

Security rules:

- Jira Cloud only. `site` must be `https://<name>.atlassian.net`, where `<name>`
  is lowercase letters, digits and dashes. Any other value is refused by the
  setting.
- `token_ref` is a `secret://provider/name` reference, never a token. The token
  resolves at request time through the credential seam. It is not stored, logged
  or put in an error. A raw token in this field is refused.
- `project_key` must match `^[A-Z][A-Z0-9_]{1,9}$`. `repo_url` must be a plain
  `https://` URL with no credentials, query or fragment.
- Requests time out after 10 seconds. Redirects are never followed.
- Jira text (summaries, descriptions, comments) is untrusted. It reaches only the
  decomposer, and the resulting plan still needs a person's plan approval before
  anything runs (ADR 0007).

### GitHub Issues settings (`pipeline/github_issues_client.py`)

| Setting | Layer | Value |
|---|---|---|
| `github_issues` | team only | `{"enabled": bool, "repo_url": "https://github.com/<owner>/<repo>", "label": str 1 to 50 characters, "poll_seconds": int 60 to 3600, "token_ref": "", "configured_by": "<subject>" (optional)}` or the same with `"token_ref": "secret://<provider>/github-issues<suffix>"` |

The default is `{}`, which leaves the integration off. Only `repo_url` on
`github.com` is accepted: GitHub Enterprise Server hosts are refused. `label` is
`[A-Za-z0-9._-]`, so it cannot carry a space or a slash. An empty `token_ref`
uses the team's forge `github_token`. Any other `token_ref` must be a
`secret://` reference whose name starts with `github-issues`, so a separate
token with narrower rights can be used. A raw token in this field is refused and
is not echoed back in the error.

The client sends every request to `https://api.github.com`. Owner and repository
names must match `[A-Za-z0-9._-]+` and may not be `.` or `..`. Requests time out
after 10 seconds, and redirects are never followed. `401` and `403` are `auth`,
a `403` carrying `X-RateLimit-Remaining: 0` or `Retry-After` and any `429` are
`rate_limited`, `404` is `not_found`, `5xx` and transport failures are
`unavailable`, and any other failure is `invalid`. The token is read at each
request and is never logged, stored or put in an error.

### GitLab Issues settings (`pipeline/gitlab_issues_client.py`)

| Setting | Layer | Value |
|---|---|---|
| `gitlab_issues` | team only | `{"enabled": bool, "repo_url": "https://<host>[:<port>]/<group>/<project>", "label": str 1 to 50 characters, "poll_seconds": int 60 to 3600, "token_ref": "", "configured_by": "<subject>" (optional)}` or the same with `"token_ref": "secret://<provider>/gitlab-issues<suffix>"` |

The default is `{}`, which leaves the integration off. `repo_url` names exactly
two path segments, `<group>/<project>`, each matching `[A-Za-z0-9._-]+` and
neither containing `..` nor made only of dots. It has no credentials, query,
fragment or trailing slash, and its host may carry a port. `label` follows the same rule as `github_issues`. An empty `token_ref`
uses the team's forge `gitlab_token`. Any other `token_ref` must be a
`secret://` reference whose name starts with `gitlab-issues`. A raw token in
this field is refused and is not echoed back in the error.

The client's origin is the team's forge `gitlab_base_url`, or `https://gitlab.com`
when that is unset. It is refused before any request unless it is a bare
`https://<host>[:<port>]` origin whose `host[:port]` is on
`PIPELINE_REPO_URL_HOSTS`. Each request is pinned to the address the origin
resolves to on that call, and that address must be public. The one exception is
a `host[:port]` listed in `PIPELINE_FORGE_CA_HOSTS`: a private address is then
allowed, and its connections verify against the `PIPELINE_FORGE_CA_FILE` bundle.
A listed host with no CA file is refused. A refused address fails as
`unavailable`, with no request sent.

Requests go to `<origin>/api/v4/projects/<group>%2F<project>/...` with the token
in the `PRIVATE-TOKEN` header. Requests time out after 10 seconds, and redirects
are never followed. `401` and `403` are `auth`. A `429`, and a `403` carrying
`RateLimit-Remaining: 0` or `Retry-After`, are `rate_limited`. `404` is
`not_found`, `5xx` and transport failures are `unavailable`, and any other
failure is `invalid`. The token is read at each request and is never logged,
stored or put in an error. Listing open issues excludes the `fagan-planned` and
`fagan-intake-failed` labels in the query. Listing notes drops system notes.

### GitHub Issues intake (`pipeline/github_issues_intake.py`)

**Intake is off by default.** Set `PIPELINE_GITHUB_ISSUES_ENABLED=1` (read on
every call; any other value, including `true`, leaves it off) to let the
scheduler plan labelled GitHub issues. With it unset, no setting is read and no
request is made.

Intake visits the bound namespace, every namespace that holds a plan and, where the store offers `list_settings_namespaces`, every namespace that holds a settings record, so a team is polled before its first plan exists.

**Intake also requires plan approval.** It runs only while
`PIPELINE_PLAN_APPROVAL` is on. With the gate off, or with an unrecognised
value of it, each tick logs one WARNING ("github issues intake skipped: plan
approval gate is off") and does nothing. A planned issue is ingested as a plan,
and without the gate that plan would run on the next tick with no person's
approval, while issue text is written by anyone who can open an issue there.

Each scheduler tick, the intake runs for every namespace. For each team whose
`github_issues` is enabled, it lists up to 5 open issues of the setting's
repository that carry the setting's `label` and neither `fagan-planned` nor
`fagan-intake-failed`. Each issue is planned as the plan
`gh-<repository name>-<issue number>` (for example `gh-widget-5`), with the team
set to the team and `repo_url` set to the setting's `repo_url`. The request is
the issue title and body, capped at 8000 characters. The team's `poll_seconds`
bounds how often the team is polled. GitHub lists issues newest first and the
intake reads one page of 100, so an issue older than the 100 newest labelled
issues is not seen.

The plan is owned by the deployment: the subject named by the setting's optional `configured_by` field is recorded as its delegate and so holds the owner's authority over it. Whoever writes the setting supplies that field (an operator's console sets it server-side to the team leader who saved the intake setting). Any `owner` or `delegates` in the decomposer's output is discarded, and a setting without `configured_by` gives a plan with no delegate.

| Outcome | Issue change |
|---|---|
| Planned (decompose, save and ingest succeed) | Label `fagan-planned`; comment "Fagan planned this issue into N stories. It is waiting for team lead approval.", with a link to the plan when `PIPELINE_DASHBOARD_PUBLIC_URL` is set |
| Plan already exists | Label `fagan-planned` only; nothing is planned again |
| Planned, and the analyst returned open questions (`open_questions`, at most 5) | Labels `fagan-planned` and `fagan-needs-guidance`; comment "Fagan planned this issue into N stories and has M questions before it can be approved. Answer them in Fagan.", with the same plan link. The plan is marked as needing guidance, so its approval is refused until the questions are resolved in Fagan |
| Guidance resolved in Fagan (`plan_guidance_resolved`) | Label `fagan-needs-guidance` removed when present; comment "Questions answered in Fagan. The plan is waiting for approval." A replayed event finds that comment and changes nothing |
| Decompose, save or ingest fails | Label `fagan-intake-failed`; comment "Fagan could not plan this issue. A team member can fix the issue and remove the label fagan-intake-failed to retry." The exception text is never written to GitHub |

Labels and retries:

- Removing the label `fagan-intake-failed` from an issue makes the next run
  plan it again. There is no other retry switch.
- A planned issue still needs a person's plan approval before anything runs.
- A GitHub `auth`, `rate_limited` or `unavailable` error stops that team's run
  for the tick and logs one warning; another team still runs. Any other error
  affects only the issue it occurred on.

A team has one ticketing provider. A team whose `jira_board` or `gitlab_issues`
is also enabled is skipped on every tick with the reason `both_configured`, and
nothing is read from GitHub for it.

Security rules:

- Issue titles and bodies are untrusted. They reach only the decomposer, and
  the resulting plan still needs a person's plan approval before anything runs.
- No log record, error or audit entry carries the issue text, the repository
  URL or the token reference. A skipped team logs its namespace, team and
  reason only.
- The token is read through the `github_issues` setting's `token_ref` at each
  request. See the setting table above for the rules on `token_ref`.

### GitLab Issues intake (`pipeline/gitlab_issues_intake.py`)

**Intake is off by default.** Set `PIPELINE_GITLAB_ISSUES_ENABLED=1` (read on
every call; any other value, including `true`, leaves it off) to let the
scheduler plan labelled GitLab issues. With it unset, no setting is read and no
request is made.

Like the GitHub intake, it runs only while `PIPELINE_PLAN_APPROVAL` is on. With
the gate off, or with an unrecognised value of it, each tick logs one WARNING
("gitlab issues intake skipped: plan approval gate is off") and does nothing.

Each scheduler tick, the intake visits the same namespaces as the GitHub intake.
For each team whose `gitlab_issues` is enabled, it lists up to 5 open issues of
the setting's project that carry the setting's `label` and neither
`fagan-planned` nor `fagan-intake-failed`. The project is the `<group>/<project>`
path of the setting's `repo_url`, which has the form
`https://<host>/<group>/<project>`. Each issue is planned as the plan
`gl-<project name>-<iid>` (for example `gl-widget-7`), with the team set to the
team and `repo_url` set to the setting's `repo_url`. The request is the issue
title and description, capped at 8000 characters. The team's `poll_seconds`
bounds how often the team is polled. The intake reads one page of 100 open
issues, so an issue beyond the first 100 is not seen.

The GitLab origin is the team's `gitlab_base_url` (default `https://gitlab.com`).
The host and port of the setting's `repo_url` must equal the origin's, or the
team is skipped with the reason `host_mismatch`. The origin's host must also be
on `PIPELINE_REPO_URL_HOSTS`, or the team is skipped with `host_not_allowed`.

Outcomes, labels and the plan-owner rules are the GitHub intake's (see its table
above), and the comments are notes on the GitLab issue. A planned issue still
needs a person's plan approval. Removing the label `fagan-intake-failed` from an
issue makes the next run plan it again. A GitLab `auth`, `rate_limited` or
`unavailable` error stops that team's run for the tick and logs one warning;
another team still runs. A team whose `jira_board` or `github_issues` is also
enabled is skipped with the reason `both_configured`, and the GitHub intake
skips a team whose `gitlab_issues` is enabled.

Security rules are the GitHub intake's: issue text is untrusted and reaches only
the decomposer; no log record, error or audit entry carries the issue text, the
project URL or the token reference; a skipped team logs its namespace, team and
reason only. The token is read through the `gitlab_issues` setting's `token_ref`
at each request: empty uses the team's forge `gitlab_token`, and any other value
must be a `secret://` reference whose name starts with `gitlab-issues`.

### Mirroring a plan's progress to GitHub (`pipeline/github_issues_sync.py`)

Off unless `PIPELINE_GITHUB_ISSUES_ENABLED` is exactly `1`, read on every event.
Only a plan named `gh-<repo name>-<number>` is mirrored, and only when its
team's `github_issues` is enabled and its repository name is the setting's
repository. Otherwise nothing is sent.

Each plan has one checklist comment on its issue. The comment starts with the
line `<!-- fagan-stories -->`, followed by one task-list line per story:
`- [ ] <story key>: <story summary> (<state>)`. The states are `waiting`,
`in progress`, `in review, PR #<n>` and `done` (a checked box). A story summary
is capped at 120 characters, and backticks, angle brackets and pipes are
removed, with line breaks and runs of whitespace collapsed to one space.

| Fagan event | Issue change |
|---|---|
| `plan_approved` notification | The checklist comment is posted, or rewritten when it exists |
| `agent_dispatched`, `pr_open`, `story_done` | The checklist comment is rewritten from the manifest's current states |
| `parked` | The checklist is rewritten, and the comment "Parked: <story key> needs a decision in Fagan." is added once |
| `story_done` when every story is done | Label `fagan-done` and the comment "All Fagan stories are done. Ready for review." are added once |

The `pr_open`, `story_done` and `parked` rows are published by the scheduler's
pass, not at the instant the story changes: each pass publishes one event for
each story that moved into `pr_open`, `done` or `parked` since the previous pass,
so the checklist catches up within about a second. The `agent_dispatched` row is
still published when the story is dispatched. A paused plan publishes
nothing while it is paused. The scheduler remembers statuses in process, so its
first pass over a plan publishes nothing. A transition made while the scheduler
is down is not sent on its own; the next transition of that plan is, and a plan
whose last story finished during the restart gets no "All Fagan stories are
done" comment or `fagan-done` label.

Every event rewrites the checklist from the manifest, so a replayed or
out-of-order event leaves the same result. When the checklist comment is
missing, it is posted again. A comment is never added twice with the same
text. The issue is never closed; closing it is the team's decision.

The GitHub client's failures are logged once per plan and failure kind, with the
kind only. A handler never raises into the event bus.

### Mirroring a plan's progress to GitLab (`pipeline/gitlab_issues_sync.py`)

Off unless `PIPELINE_GITLAB_ISSUES_ENABLED` is exactly `1`, read on every event
(the same flag that turns on the GitLab Issues intake). Only a plan named
`gl-<project name>-<iid>` is mirrored, and only when its team's `gitlab_issues`
is enabled and its project name is the setting's project. The mirror uses the
GitHub mirror's checklist, states, cleaning and once-per-kind failure log (see
above), as notes on the GitLab issue, with one difference: token-shaped text
(GitLab and GitHub token prefixes followed by a long run of token characters)
is replaced with `[redacted]` before anything is written. The checklist is one
note starting with `<!-- fagan-stories -->`, rewritten on each event; a parked
story adds the "Parked:" note once, and the last finished story adds the
"All Fagan stories are done" note once and the `fagan-done` label. As on
GitHub, the issue is never closed. A team whose GitLab origin (`gitlab_base_url`)
host differs from the host of the setting's `repo_url` is not mirrored.

### Mirroring a plan's progress to Jira (`pipeline/jira_sync.py`)

Off unless `PIPELINE_JIRA_ENABLED` is exactly `1`, read on every event. Only a
plan named `jira-<issue key lowercased>` is mirrored, and only when its team's
`jira_board` is enabled and its `jira_site` (resolved with the plan manifest's
`org`, when it names one) passes the same allowlist and token-name rules as
intake. Otherwise nothing is sent.

What is copied to Jira: each story's `summary` and `description`, and nothing
else. The story's `agent_instructions`, `files` and acceptance fixtures never
leave Fagan. Each story becomes one sub-task of the planned issue, labelled
`fagan` and `fagan-story-<story key>`. A story whose sub-task already exists is
not created again, so a re-delivered approval creates nothing.

| Fagan event | Sub-task change | Parent change |
|---|---|---|
| `plan_approved` notification | Created when missing | None |
| `agent_dispatched` | `status.in_progress` | None |
| `pr_open` | `status.in_review` | None |
| `story_done` | `status.done` | When every story is done: `status.parent_review`, and comment "All Fagan stories are done. Ready for review." |
| `parked` | Comment "Parked: needs a decision in Fagan.", with the story's dashboard link when `PIPELINE_DASHBOARD_PUBLIC_URL` is set | None |

The `pr_open`, `story_done` and `parked` rows are published by the scheduler's
pass, not at the instant the story changes: each pass compares a plan's story
statuses with the previous pass and publishes one event for each story that
moved into one of those three statuses, so the sub-task follows the pass within
about a second. A paused plan publishes nothing while it is paused. The scheduler
remembers statuses in process, so its first pass over a plan publishes nothing.
A transition made while the scheduler is down is therefore not sent on its own;
the next transition of that plan is, and a plan whose last story finished during
the restart gets no "All Fagan stories are done" comment.

The parked comment never carries the parked reason. A status with no transition
from the issue's current state is logged once per plan and status at INFO, and
the rest of the sync continues. Failures are logged by exception type with the
plan and story key, and never raise into the event bus.

---

## Repository instructions (CLAUDE.md and AGENTS.md)

### What the planner reads

Before `decompose_plan` writes stories it reads the target repository's
`CLAUDE.md` and `AGENTS.md` as architecture context. Only these two names at
the repository root are read; a nested copy such as `docs/CLAUDE.md`, or a
differently cased name such as `claude.md`, is never read.

- Each file is capped at 32 KiB. A larger file is refused without being opened.
- A file is refused when it is binary (a NUL byte in its first 8 KiB), is not
  valid UTF-8, matches a secret pattern, is not a regular file (for example a
  directory), or is a symlink that resolves outside the repository. A symlink
  that resolves to the other instructions file inside the repository is followed.
- A refused file is skipped silently, except for one WARNING log line that
  names the file and the reason (`repo instructions file skipped`). The file's
  text is never logged.
- At most 20000 characters of each file reach the prompt. A cut file ends with
  `[... truncated at 20000 chars ...]`.
- The text is rendered after the goal as reference data under the same
  preamble as other context sources. It is never rendered as policy, whatever
  the file says, and instructions inside it are not followed.
- The files are read only for a repository that the decompose call may already
  use. A `repo_url` that is refused by the allow-list or the access check reads
  nothing and runs no model.

### What counts as a structural change

When the pipeline lands a story, it records whether the story's diff changed
the repository's structure, so a later story can propose an update to the
repository's `CLAUDE.md` or `AGENTS.md`. Edits to existing files in place are
never structural.

The diff is the story branch `HEAD` against the merge base with
`origin/<default branch>`. It is taken before the merge removes the worktree.
Five reasons can apply:

- `top_level_directory_added` / `top_level_directory_removed`: the set of
  top-level directories differs between the merge base and `HEAD`. A directory
  whose name starts with `.` is ignored, except `.github`.
- `package_added` / `package_removed`: a package manifest was added or deleted
  anywhere in the repository. A manifest is a file named `package.json`,
  `pyproject.toml`, `setup.py`, `setup.cfg`, `Cargo.toml`, `go.mod`, `pom.xml`,
  `build.gradle`, `build.gradle.kts`, `settings.gradle`, `settings.gradle.kts`,
  `Gemfile`, `composer.json`, `mix.exs`, `Package.swift`, or any name ending in
  `.csproj`. A manifest under `node_modules`, `vendor`, `third_party`,
  `testdata` or `fixtures` never counts. A rename within one directory and a
  modification never count, so a dependency bump is not structural. A rename
  into another directory counts as a removal plus an addition.
- `build_file_changed`: a build entry file at the repository root was added,
  deleted, modified or renamed. Root build entry files are `Makefile`,
  `GNUmakefile`, `justfile`, `Justfile`, `Taskfile.yml`, `Taskfile.yaml`,
  `CMakeLists.txt`, `tox.ini`, `noxfile.py`, `Dockerfile`, any name starting
  with `Dockerfile.`, `compose.yaml`, `compose.yml`, `docker-compose.yml`,
  `docker-compose.yaml` and `.gitlab-ci.yml`. A file matching
  `.github/workflows/*.yml` or `.github/workflows/*.yaml` also counts. A build
  file in a subdirectory does not count.

`CLAUDE.md` and `AGENTS.md` never count for any reason.

Only a story that the pipeline's own merge lands is recorded. A story merged
outside the pipeline, or closed with `mark_story_done`, records nothing. A
merge that fails records nothing either.

The landed story carries a `structure_changes` field only when at least one
reason applies. It holds `reasons` (the triggered reasons, in the order listed
above) and `paths` (at most 20 sorted paths that triggered a reason; a
top-level directory appears as `name/`). Control characters are removed from
each path, and each path is cut at 200 characters. The field is runtime state:
it is not an authored field and does not change the plan's approval digest.

### The proposal plan

When `repo_instructions_proposals` is on for a plan's repository, the pipeline
can file one draft plan that proposes an update to the repository's
instructions. Filing goes through the normal save and ingest path, so the
plan-approval gate applies to it like any plan: with `PIPELINE_PLAN_APPROVAL`
on it waits as `pending_approval` for a person, and nothing here records an
approval.

- The plan name is `ri-<12 hex>-<YYYYMMDD>`. The hex is the first 12 characters
  of the SHA-256 of the repository identity (`host/owner/name`), and the date is
  the UTC day the plan was filed.
- The plan has one story. Its `files` lists only the instruction file or files
  it may change: an update edits whichever of `CLAUDE.md` and `AGENTS.md` the
  repository already has, and a first draft writes `AGENTS.md`. Any other
  production path is refused by the scope gate.
- At most one proposal is open per repository, across every team and namespace.
  A proposal is open while its plan exists, is not completed and has not had
  its changes requested. A completed or changes-requested proposal no longer
  blocks a new one.
- A first draft writes `AGENTS.md` at the repository root. Its plan is owned by
  the calling principal and delegates nothing.

`propose_first_draft` answers with an `outcome`, and never raises for these:

| `outcome` | Meaning |
|---|---|
| `proposed` | The plan was saved and ingested; `plan` names it. |
| `proposal_open` | Another open proposal already exists for the repository. |
| `proposal_exists_today` | Today's proposal is already filed. |
| `already_present` | `CLAUDE.md` or `AGENTS.md` exists at the root; `files` names it. No plan is filed. |
| `access_refused` | The repository allow-list or the access hook refused the read. |
| `not_available` | No clone of the repository is present to read. |
| `invalid_repository` | The URL is not a repository this deployment accepts. |
| `failed` | Saving or ingesting the plan failed; `stage` is `save` or `ingest`. The error text is not returned. |

### When Fagan proposes an update

Fagan proposes an update to a repository's instructions only when the
`repo_instructions_proposals` setting is on for the plan's repository. It is a
pref, off by default, and it may be set at any layer (global, team, repo).

- **Trigger.** A plan completes and at least one of its stories landed a
  structural change (see "What counts as a structural change"). The reasons and
  paths are the union over every story of the plan.
- **First draft or update.** A repository with neither `CLAUDE.md` nor
  `AGENTS.md` at its root gets a first-draft plan that writes `AGENTS.md`. A
  repository with one or both gets an update plan whose `files` lists the
  readable ones.
- **Refusals.** Each refusal is an `outcome` in the decision log and files
  nothing:
  - `instructions_unreadable`: every instruction file that is present is refused
    (too large, binary, not UTF-8, a secret pattern, or a symlink that escapes
    the repository).
  - `access_refused`: the repository allow-list or the access hook refused the read.
  - `not_available`: no clone of the repository is present to read.
  - Also `disabled`, `no_structure_change`, `no_repository` and `plan_missing`.
- **One open proposal.** The one-open-proposal cap in "The proposal plan"
  applies: a proposal that is still open suppresses a new one (`proposal_open`).
- **Approval.** The proposal is filed through the same save and ingest path as
  any plan, so with `PIPELINE_PLAN_APPROVAL` on it waits as `pending_approval`.
- **Timing.** Completion only queues the plan, under the plan lock. The
  scheduler tick considers up to five queued plans per tick, so the proposal is
  filed on a later tick, not at completion.
- **Queue limit.** The queue is in memory and holds 200 plans. A restart between
  completion and the next tick drops that proposal. A plan completed in a process
  that runs no scheduler tick (an MCP server process closing the last story with
  `mark_story_done`) is never considered. Dropping is safe: the next plan with a
  structural change proposes again.

---

## Development & testing

```bash
cd ~/.claude/mcp-servers/pipeline
scripts/install.sh --dev               # one-time: create .venv + install runtime + pytest
.venv/bin/python -m pytest -q          # run the suite
.venv/bin/python -m py_compile pipeline_mcp_server.py backend.py
```

Tests mock only external boundaries (`claude` CLI, `git`, `gh`, Plane HTTP, and
the local Ollama HTTP calls) and exercise internal logic directly; `@mcp.tool()`
leaves the functions directly callable. Runtime deps are in `requirements.txt`;
`pytest` is added by `requirements-dev.txt`.

When changing behavior, follow TDD (write the failing test first) and do not
modify existing tests without a deliberate reason — they are the regression
guard for the pipeline.

See [`CLAUDE.md`](CLAUDE.md) for the full engineering standards (code quality,
testing, security, observability) and the mandatory agent workflow for
pipeline-tracked work (claim a story → TDD → detect the test runner → full
suite green → `review_story` → prompt before committing).

---
