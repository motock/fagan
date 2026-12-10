# Fagan

[![CI](https://github.com/motock/fagan/actions/workflows/ci.yml/badge.svg)](https://github.com/motock/fagan/actions/workflows/ci.yml)
[![Fagan MCP server – quality and maintenance score on Glama](https://glama.ai/mcp/servers/motock/fagan/badges/card.svg)](https://glama.ai/mcp/servers/motock/fagan)
[![Listed on mcpservers.org](https://mcpservers.org/badge.svg)](https://mcpservers.org/servers/motock/fagan)

**Spend tokens on judgment, not typing.**

![Time-lapse of the Fagan dashboard: a story moves from todo, is sent back once by review, then passes its tests and merges](docs/screenshots/demo.gif)

*A real story ([STE-1, PR #986](https://github.com/motock/fagan/pull/986)) crossing the board: implemented by an open-weight model, sent back once by review, merged. 14 minutes, time-lapsed.*

**Try it** (macOS; Linux via Ollama or LM Studio), then see the [Quickstart](#quickstart):

```bash
curl -fsSL https://raw.githubusercontent.com/motock/fagan/master/scripts/remote-install.sh | bash
```

Frontier models cost money per token and are excellent at judgment. Local models
run free and are adequate at typing. This pipeline splits software engineering
along exactly that line: a frontier model decomposes the work, plans it, reviews
the diff, and adjudicates anything risky — while a local model writes the
implementation at no marginal cost.

What makes the cheap half trustworthy is inspection. In Michael Fagan's [1976 IBM
study](https://www.semanticscholar.org/paper/Design-and-Code-Inspections-to-Reduce-Errors-in-Fagan/fe02f66911c6331a81d01f9cf4fdce05b6b2aca3),
formal inspection found 82% of the defects in the released product — 38 per KLOC,
against 8 per KLOC for unit testing. Quality lives in the gate, not in the author.
So this project spends its budget on gates: TDD enforced before implementation, an
independent review pass, acceptance-oracle grading, a risk-tiered overlord that
stops for a human on anything irreversible, and a merge gate that re-runs the suite
against the rebased branch before anything lands.

The goal is narrow and specific: enterprise-grade engineering discipline —
decomposition, TDD, code review, dependency-ordered delivery — on a $20/month
budget.

For detailed reference material, see [REFERENCE.md](./REFERENCE.md).

**Before you start:** read [Reliability & limitations](#reliability--limitations)
below. This is an autonomous coding pipeline with real, documented failure
modes — it is not a hands-off "describe a feature, get a PR" tool yet.

## Platform support

Developed and run day-to-day on **macOS**. The core (MCP server, dashboard,
Claude-backend dispatch/review, the full test suite) is plain Python and CI
tests it on Ubuntu across Python 3.11–3.14 on every pull request and push,
plus macOS on 3.14 on every push to master and nightly. Two pieces are
**macOS-only**:

- **`launchd/*.plist`** — the scheduler/MLX-supervisor/usage-poller are
  packaged as launchd jobs on macOS. On Linux, render the systemd equivalent
  with `scripts/generate_systemd_units.sh` (see [Scheduler](#scheduler) below)
  instead of hand-rolling init files, or run the entry points directly in a
  foreground terminal/`tmux` session.
- **MLX** (`PIPELINE_LOCAL_PROVIDER=mlx`) — Apple Silicon only. Local dispatch
  works fine on Linux via **Ollama** or **LM Studio** instead
  (`PIPELINE_LOCAL_PROVIDER=ollama` / `lmstudio`).

Windows is untested.

## Quickstart

### One-line install

```bash
curl -fsSL https://raw.githubusercontent.com/motock/fagan/master/scripts/remote-install.sh | bash
```

This clones the repo to `~/.fagan` (override the location with
`FAGAN_INSTALL_DIR`, and the source URL with `FAGAN_REPO_URL`) and runs
`scripts/install.sh` inside it -- equivalent to the manual clone-and-run
steps below, minus the typing. Re-running it later updates the existing
checkout (`git pull --ff-only`) instead of re-cloning.

Piping a remote script into `bash` means trusting whatever that URL serves
at fetch time. If you'd rather read it first:

```bash
curl -fsSL https://raw.githubusercontent.com/motock/fagan/master/scripts/remote-install.sh -o remote-install.sh
less remote-install.sh   # or open it in an editor
bash remote-install.sh
```

Either way, `cd` into the install directory it reports (`~/.fagan` by
default); it has already done steps 1–3 below, so restart Claude Code (step 5). Prefer a manual clone? Use the
steps below instead.

This gets the MCP server registered and a first plan running end-to-end.
A first run needs no local model at all: with nothing configured, dispatch
and review fall back to the `claude` backend, which shells out to the Claude
Code CLI. That fallback is the *starting* configuration, not the intended one
— the cost split described above only happens once you deliberately route
the implementation role to a local model, which is why the shipped registry
ships no `roles` block of its own: see **Provider selection & authorization**
below for how to make that choice when you're ready.

```bash
# 1. Clone and install the Python environment
git clone https://github.com/motock/fagan.git
cd fagan
scripts/install.sh          # creates .venv, installs requirements.txt

# 2. Register the MCP server with Claude Code (adjust the path to where you cloned it)
claude mcp add -s user pipeline "$(pwd)/.venv/bin/python3" "$(pwd)/app/pipeline_mcp_server.py"

# 3. Copy the persona subagents and decision policy into place
#    (cp -n skips any file you already have — e.g. a customized code-reviewer.md —
#    instead of silently overwriting it; diff before removing -n if you do want the update)
mkdir -p ~/.claude/agents
cp -n agents/*.md ~/.claude/agents/
cp -n overlord-policy.md ~/.claude/overlord-policy.md

# 4. (Optional) Install the global rules bundle for your agent CLIs
#    scripts/install_global_rules.py --tools=claude,codex,opencode
#    Opt-in: nothing is written unless --tools is passed. It writes the bundle into
#    ~/.claude/CLAUDE.md, ~/.codex/AGENTS.md and ~/.config/opencode/AGENTS.md, copies
#    the rule files into the sibling fagan-rules/ directory, and backs up an existing
#    file as <name>.fagan-bak-<UTC timestamp>. Re-running refreshes only the fenced
#    block between the fagan:begin and fagan:end markers.

# 5. Restart Claude Code (or start a new session) so it picks up the MCP server
```

`scripts/install.sh` creates the `.venv`, installs `requirements.txt` and
`requirements-dashboard.txt` (the dashboard's `fastapi`/`uvicorn` deps, installed
on every run; a `--dev` install uses `requirements-dev.txt`, which already
includes the dashboard deps), and reports on the tools the pipeline shells out
to — required: `git`, `gh`, and the `claude` CLI; optional: `ollama` and
`docker` — with graceful-degradation messaging, and is safe to re-run. It does **not** register the MCP server, set environment
variables, or install the persona subagents — steps 2–3 above cover those. With
nothing but the `claude` backend configured, `ollama`/`docker` being absent is
expected, not an error.

From a Claude Code session in the project you want the pipeline to work on:

1. Ask the `product-analyst` subagent to turn a goal into epics/stories, or
   hand-write a plan per [the schema](REFERENCE.md#plan--story-schema).
2. `mcp__pipeline__save_plan` (or `ingest_plan`) with that plan and a
   `repo_root` pointing at the target project — **not** this pipeline repo.
3. `mcp__pipeline__list_ready_stories` to see what's unblocked, then
   `mcp__pipeline__dispatch_story` to claim and start one.
4. Watch progress with the dashboard: `scripts/dashboard.sh start`, then open
   `http://localhost:8000`.
5. For unattended operation, run the scheduler so ready stories advance
   without you calling `advance_pipeline` by hand:
   `.venv/bin/python3 -m pipeline.scheduler_daemon` (foreground, or under
   launchd/systemd/tmux — see [Scheduler](#scheduler) below).

Start with `PIPELINE_AUTONOMY=dry-run` (plans and logs only, nothing is
dispatched or merged) until you've watched one plan run and trust the gates —
see [Autonomy levels](REFERENCE.md#configuration-environment-variables).

**Only using the `claude` backend?** The `PIPELINE_LOCAL_*` and
`PIPELINE_BACKEND_*=ollama/lmstudio/mlx` variables, and Ollama/MLX/LM Studio
setup, only matter if you opt a role into local-model dispatch — but provider
selection itself is still a required setup step (the shipped registry routes
nothing; see **Provider selection & authorization** below), and even the
`claude` path needs two credentials before the first dispatch: `gh auth login`
(the pipeline opens and merges PRs through the GitHub CLI) and the Claude Code
CLI's own login. See
[Minimal configuration](REFERENCE.md#minimal-configuration) for the handful of
variables actually worth setting on day one, versus the ~100 that exist purely
for tuning.

### Provider selection & authorization

**Provider selection is a required setup step.** The shipped
`model_registry.json` deliberately declares which models exist per provider
but ships **no `roles` routing**: this project decouples from any single
provider, so the operator chooses. There are two supported ways to select a
provider per role, checked in this order by `resolve_role`:

1. **Plan role config** — a plan's per-role `provider`/`model` beats
   everything below.
2. **A `roles` block in a registry file** — the single source of truth for
   role routing; see below.
3. **`PIPELINE_BACKEND_<ROLE>` environment variables** — consulted only when
   the registry has no entry for the role (the empty-state path, so a fresh
   clone still boots); e.g. `PIPELINE_BACKEND_DISPATCH=ollama` opts the
   dispatch role into Ollama.
4. **The caller's own fallback** — for dispatch/review this is the `claude`
   backend.

For an interactive alternative to editing registry JSON by hand, run the
picker: `.venv/bin/python scripts/choose_providers.py`. It walks through all
nine roles one at a time, showing each role's current provider/model and where
that setting came from, and lets you switch it by typing an option number —
each of the nine roles is configured independently, and every change is
validated against the registry before it is written. It is safe to re-run any
time: re-running just re-reads the current routing, and pressing Enter keeps a
role's existing setting.

The same two registry files work for both selection styles:

- **`PIPELINE_MODEL_REGISTRY_PATH`** points the pipeline at any registry
  JSON you like.
- **`model_registry.local.json`** (repo root) is the convention for a
  personal registry: it is gitignored, so your per-role routing stays out of
  the repo. Point `PIPELINE_MODEL_REGISTRY_PATH` at it, or copy it over
  `model_registry.json` locally if you prefer not to set the variable.

A `roles` block names a provider and a *friendly* model name per role; the
friendly name must exist under that provider's `models` in the same file, and
the concrete tag is resolved from there. A typo raises an error rather than
silently falling back.

**Authorization matrix.** Selecting a provider also selects which credentials
you must establish first — `scripts/install_checks.py` probes these and
reports `unauthorized` (remedy: a login, not an install) where it can:

| Provider / tool | Credential needed | How to establish it |
| --- | --- | --- |
| `git` / `gh` | GitHub auth (the pipeline opens and merges PRs through `gh`) | `gh auth login` |
| `claude` backend | Claude Code CLI's own login | `claude auth login` (check: `claude auth status`) |
| any `:cloud` ollama tag | An ollama.com account, signed into the **local daemon** | `ollama signin` |
| `litellm` backend | Per-vendor API keys | See [docs/specs/LITELLM_PROVIDER.md](docs/specs/LITELLM_PROVIDER.md) |
| on-device ollama / lmstudio / mlx tag | Nothing extra | — |

On the `:cloud` rows: those calls are proxied through `https://ollama.com` by
the local ollama daemon, which sends its own credential — the pipeline sends
no credential of its own. `:cloud` tags are the *only* ollama tags that need
a sign-in; purely on-device tags need nothing beyond the daemon running.

### Getting-started walkthrough

The walkthrough works with whatever dispatch provider you have configured —
`PIPELINE_BACKEND_DISPATCH` (set it explicitly, or add a `roles` block to a
local registry — the shipped registry routes nothing; see **Provider selection
& authorization** above). With `claude` configured, dispatch and review shell
out to the Claude Code CLI; with a local provider such as `ollama` configured,
they run on that local model instead.

1. **Install** — one command: `scripts/install.sh` (see the quickstart above
   for what it does and does not do).
2. **Register the MCP server and personas** — quickstart steps 2–3 above
   (`claude mcp add ...` plus copying `agents/*.md` and the overlord policy),
   then restart Claude Code.
3. **Start the dashboard** — `scripts/dashboard.sh start`, then open
   `http://localhost:8000` and pick your target project in the workspace
   picker.
4. **Decompose a tiny goal** — ask the `product-analyst` subagent (or the
   dashboard's decompose action) to turn a one-liner goal into
   epics/stories, then `mcp__pipeline__save_plan` the result with its
   `repo_root` field pointing at your target project — not this pipeline repo.
5. **Dispatch the first ready story** — `mcp__pipeline__list_ready_stories`,
   then `mcp__pipeline__dispatch_story` on the first one, and watch the story
   advance across the kanban board in the dashboard.
6. **Watch it merge** — with `PIPELINE_AUTONOMY=gated` (the default), a
   risk-`low` story that passes review merges unattended. Start with
   `PIPELINE_AUTONOMY=dry-run` first, per the quickstart advice above.
   Set `PIPELINE_AUTO_MERGE=0` to keep everything automatic except merging; merges then happen only via `approve_merge` or by hand. `approve_merge` records your approval and returns; the scheduler lands the story.
7. **Prefer the scripted path?** — `.venv/bin/python scripts/smoke_getting_started.py`
   runs the same flow end-to-end without the dashboard, in a scratch
   `PLAN_DIR` that never touches your real plans. The smoke is
   provider-neutral: it runs on your configured dispatch provider
   (`PIPELINE_BACKEND_DISPATCH`, default `claude`) and announces the resolved
   provider, model and source up front, so you always know which backend it
   validated. Exit codes: `0` PASS (the story reached `tests_passed`), `1` the
   resolved provider is `claude` and the `claude` CLI is missing, exit 2 means
   the configured provider is empty or unrecognised — a configuration error,
   not a refusal of a local provider — `3` the bounded poll timed out, `4` the
   story failed. Honest caveat: PASS depends on the configured model actually
   completing the story, so a failure on a weak local model reflects that
   model, not a broken pipeline.

For what can still go wrong, see
[Reliability & limitations](#reliability--limitations).

### Companion MCP server (overlord + acceptance-oracle only)

Not ready to adopt the whole orchestrator? `pipeline/companion_server.py` is a
second, smaller MCP server (`pipeline-companion`) exposing two ideas that
stand on their own without adopting the rest of the pipeline:
`escalate_decision` (the overlord decision path) and the acceptance-oracle
helpers `classify_oracle_outcome` / `acceptance_digests`. It imports the real `pipeline.overlord` and
`pipeline.oracle_gate` modules rather than duplicating them, so it stays in
sync with the main server. Add it alongside the main server as a second
`mcpServers` entry:

```json
{
  "mcpServers": {
    "pipeline": {
      "command": ".venv/bin/python3",
      "args": ["app/pipeline_mcp_server.py"]
    },
    "pipeline-companion": {
      "command": ".venv/bin/python3",
      "args": ["-m", "pipeline.companion_server"]
    }
  }
}
```

The adoptable specs this server exports live in `docs/specs/`:
`OVERLORD_POLICY_SPEC.md` (the overlord decision path),
`ACCEPTANCE_ORACLE_PATTERN.md` (the acceptance-oracle grading pattern), and
`DOCKER_SANDBOX.md` (the opt-in Docker sandboxing behavior).

### Running the Docker server (Keycloak sign-in, TLS, remote MCP)

This is the production-style deployment — Keycloak sign-in, Caddy TLS and the
remote MCP transport — installed on a clean Docker machine with
`bash deploy/install.sh`. The operator guide is
[docs/DEPLOY_STANDALONE.md](docs/DEPLOY_STANDALONE.md). Plan approval is ON by
default for this stack (`PIPELINE_PLAN_APPROVAL`, see §6 and §7 of that guide),
so a newly ingested plan dispatches only after its owner or a delegate runs
`approve_plan`. This is not the `scripts/standalone-setup.sh` flow below: that
one starts the dashboard and scheduler directly and never registers an MCP
server.

### Running standalone (dashboard + scheduler, no MCP server)

The dashboard exposes the same operations as the MCP tools — save/ingest a plan,
decompose a goal, dispatch a story, advance, review, approve merge — so the
pipeline can run without registering an MCP server at all. That parity lives at
the HTTP API, not in the UI: the dashboard UI directly surfaces chat (including
drafting a plan), browsing plans, stories, journals and logs, the workspace
picker, the worktree-patch review/apply flow, role configuration, and ingesting a
saved plan. Dispatch, advance, review and approve-merge have UI-less API routes
(`/api/plans/{plan_name}/stories/{story_key}/dispatch` and friends) available for
scripting, and for the standalone flow the scheduler is the intended driver:
draft and ingest a plan from the dashboard, then let the scheduler dispatch,
advance, review and merge ready stories on its own. The
supported path is one command:

```bash
scripts/standalone-setup.sh up
```

`up` provisions a scratch data dir (default `~/pipeline-standalone`), writes
the shared operator env file with absolute paths, starts the dashboard and the
scheduler through their existing helper scripts, and then refuses to report
success until `GET /api/health` answers with an empty `config_mismatch` and
the intended `plan_dir`. Main options: `--data-dir DIR` (default
`~/pipeline-standalone`), `--target-repo DIR` (default: a scratch repo under
the data dir), `--port PORT` (default 8001), `--autonomy MODE` (default
`dry-run`), plus `--repo-root` and `--force`. `down` stops both processes and
leaves the scratch data in place; `status` prints the resolved paths and both
processes' state.

Both long-running processes read the same operator env file:
`scripts/dashboard.sh` and `scripts/scheduler.sh` both source
`.pipeline.env` (gitignored; see `.pipeline.env.example`) first, then
`.dashboard.env` (gitignored; see `.dashboard.env.example`) second, so
existing dashboard-only installs keep their current last-write precedence —
`.dashboard.env` still works and simply overrides `.pipeline.env` where they
overlap.

Because the dashboard and the scheduler are separate processes, `PLAN_DIR`
must match between the two: the scheduler writes a config fingerprint to
`<plan_dir>/.scheduler_health.json`, and `/api/health` reports
`config_mismatch` listing the fields where the dashboard's resolved config
differs from that fingerprint. A non-empty `config_mismatch` means the UI and
the scheduler are working different plan stores — check that both were
started with the same `PLAN_DIR` (the standalone script writes one env file
for exactly this reason, and fails hard on a non-empty `config_mismatch`).

The normal prerequisites still apply in standalone mode: `gh auth login` for
the PR/merge path (the pipeline opens and merges PRs through the GitHub CLI),
and provider authorization for whichever backend is configured — see
**Provider selection & authorization** above.

### Guided configuration (one command)

`scripts/install.sh` finishes by running `scripts/configure.py`, which detects what is already set up and writes `.pipeline.env`, role routing, and (optionally) background services. It prompts only when both stdin and stdout are TTYs; `--yes` and piped installs (`curl ... | bash`) apply secure defaults and never prompt.

Pass `--dry-run` to print the plan without writing anything. Every flag, key, and default is documented in [`docs/guided-setup.md`](docs/guided-setup.md).

## Components at a glance

| Piece | Location | Role |
|---|---|---|
| Persona subagents | `~/.claude/agents/*.md` | The SDLC roles agents play |
| Decision policy | `~/.claude/overlord-policy.md` | How the overlord decides |
| Pipeline MCP server | `app/pipeline_mcp_server.py` (launch shim) → `pipeline/` package | All pipeline tools + orchestration; `pipeline/server.py` is the entry module, split across `pipeline/*.py` (dispatch, review, ci, advance, store, etc.) |
| Backend seam | `app/backend.py` | Per-role driver routing (`claude` / `ollama` / `lmstudio` / `mlx` / `local`); single-shot, review, dispatch, resource gate |
| Local agent loop | `scripts/local_agent.py` | Native-tool-calling write loop for local dispatch (subprocess) |
| Monitoring dashboard | `app/dashboard.py`, `static/` | FastAPI status/lifecycle viewer; in standalone mode (see "Running standalone" above) it also drives save/ingest/dispatch/review/merge directly |
| Install / deps | `scripts/install.sh`, `requirements*.txt` | venv + dependency setup |
| Tests | `tests/unit/` (15,000+ tests) | `pytest`, run via the venv |
| Plans / manifests / logs | `~/.claude/plans/` | Plan, manifest, decisions, notifications |
| Worktrees | `~/.claude/worktrees/` | Isolated per-story branches |
| Issue tracker | Plane (external, optional) | Mirror of story state; skipped entirely when unconfigured (manifest is the source of truth) |

![Dashboard Comms view](docs/screenshots/dashboard-overview.png)

The dashboard's Comms view — ask what's blocked, draft a plan, or approve a
merge, all routed through the same gated API the kanban board's own buttons
call. More screenshots (the live kanban board and the workspace picker) are
in [docs/DEMO.md](docs/DEMO.md#screenshots).

### Beyond the core loop

- **Not just Python.** The test, lint and build gates detect the target
  repo's ecosystem from its build files, and a committed `.fagan.json`
  declares the commands for anything they can't detect. See
  [Test, lint and build commands](REFERENCE.md#test-lint-and-build-commands).
- **Notifications.** Every pipeline event goes to a per-plan notification
  log. Opt in to e-mail (`PIPELINE_NOTIFY_EMAIL_ENABLED=1`) and the scheduler
  sends plan completions, parked stories, and dispatch, test and agent
  failures through an outbox that keeps undelivered messages for the next
  attempt. A JSON routing file adds named channels of three types: e-mail,
  [Slack](REFERENCE.md#slack-channel-type), and a signed general `webhook`
  that POSTs to your own automation. Routes can be set on the team, org or
  team/repo settings layer, and deliver chosen events to a channel or to the
  plan's `plan_owner` and `plan_approvers` audiences. See
  [Notifications](REFERENCE.md#notifications-plan_completed-and-the-outbound-e-mail-channel)
  and [Notification routing](REFERENCE.md#notification-routing).
- **Jira Cloud intake.** With `PIPELINE_JIRA_ENABLED=1` and plan approval on,
  a Jira story assigned to the service account becomes a plan, and each of
  the plan's stories is mirrored as a Jira sub-task that follows its progress.
  See [Jira Cloud integration](REFERENCE.md#jira-cloud-integration).
- **Review from the dashboard.** Each story's modal shows a read-only diff of
  its worktree against its fork point (also the `get_story_diff` tool), a
  stuck story can take a proposed patch through
  [patch review and apply](REFERENCE.md#patch-review--apply-wap-9wap-10), and
  the plan list scopes to the active repository. The same diagnosis is
  reachable over MCP: `get_story_log`, `get_story_journal`, `get_story_worktree`
  and `get_story_events`, `list_plan_stories`, `get_story` and `get_story_ci` are plan-scoped
  reads that redact secret values before returning them, and none of them
  takes a path argument, because the plan name and story key name the story.
  `unblock_story` is the matching mutation, held to the plan's owner, a delegate or a team approver, and it resets plan approval when it changes
  the story's brief or files.
- **Cross-plan coordination.** A story can wait on a story in another plan
  (`blocked_by`), and the pipeline warns when two plans' in-flight stories
  edit the same files. See
  [Cross-plan coordination](REFERENCE.md#cross-plan-coordination).
- **Human-gated merges.** `PIPELINE_AUTO_MERGE=0` keeps dispatch and review
  automatic but parks every reviewed PR for you to merge, with
  `approve_merge` (it records your approval and returns; the scheduler lands
  the story on a later tick) or by hand.
- **Where agents run.** Opt-in [Docker sandboxing](docs/specs/DOCKER_SANDBOX.md),
  [remote dispatch or review over SSH](docs/specs/REMOTE_EXECUTION.md), and
  [LiteLLM routing](docs/specs/LITELLM_PROVIDER.md) to hosted vendors, and the
  [direct OpenAI provider](docs/DEPLOY_STANDALONE.md#openai-direct) for
  OpenAI's Responses API.
- **Stuck-story handling.** The scheduler flags an in-progress story whose
  agent has gone quiet (30 minutes by default), and with
  `PIPELINE_AUTO_TRIAGE=1` the overlord rules on a failed or parked story:
  escalate the model, split the story, patch a broken acceptance fixture, or
  hold it for you. With a parked story, the overlord also prepares options
  and a person chooses one (`choose_park_option`, from the dashboard or
  chat); nothing runs until then. See
  [Park options](REFERENCE.md#park-options). `pause_plan` stops one plan
  without touching the others.

---

## Architecture

```
 ┌────────────────────────────────────────────────────────────────────────┐
 │ Scheduler daemon (or a manual advance_pipeline call)                   │
 │ advance_pipeline(plan) — one idempotent tick                           │
 └────────────────────────────────────────────────────────┬───────────────┘
                          ready stories (deps satisfied)  │
                                                          ▼
 ┌───────────────┐  resolve backend +     ┌───────────────────────────────┐
 │ Plan/Manifest │  persona/model         │ Dispatch                      │
 │ (JSON, Plane) │───────────────────────►│  claude -p  OR  local loop    │
 └───────────────┘                        │  (tech-lead plans for local → │
                                          │   .agent_plan.md)             │
                                          └───────────────┬───────────────┘
                                                          ▼
                                          ┌───────────────────────────────┐
                                          │ Headless story agent, TDD-    │
                                          │ first, in an isolated git     │
                                          │ worktree                      │
                                          └───────────────┬───────────────┘
                                   local fail → escalate  │ tests +
                                      to claude (`auto`)  │ acceptance oracle
                                                          ▼
                                          ┌───────────────────────────────┐
                                          │ code-reviewer: VERDICT,       │
                                          │ opens a PR                    │
                                          └───────────────┬───────────────┘
                                                          ▼
      low    → decide silently            ┌───────────────────────────────┐
      medium → decide, notify the user    │ Overlord adjudicates risk     │──► decisions log
      high   → park, wait for a human     │ (blocked decisions, merge,    │    (audit trail)
                                          │  scope disputes)              │
                                          └───────────────┬───────────────┘
                                                          ▼ approved
                                          ┌───────────────────────────────┐
                                          │ Merge gate: rebase on master, │
                                          │ force-push, poll CI, re-run   │
                                          │ the suite on the rebased      │
                                          │ branch                        │
                                          └───────────────┬───────────────┘
                                                          ▼
                                                       master
```

## Personas (`~/.claude/agents/`)

Each persona is a Claude Code subagent: a markdown file with YAML frontmatter
(`name`, `description`, `model`, and optionally `memory: user`) and a
system-prompt body. The pipeline reads the body and dispatches a headless agent
with it as the role.

`memory: user` injects the user-memory directory into the system prompt on
every Claude call — high-leverage context but expensive in tokens. The
**reviewer personas** (`code-reviewer`, `security-engineer`) deliberately omit
it: their job is a mechanical check (run tests, read diff, emit `VERDICT`),
the CLAUDE.md rules they need are in the persona body, and skipping the
~132 KB memory injection shaves ~30-40% off every review call's input tokens.
The dispatch and overlord personas keep it because they benefit from project
context and are lower-volume.

| Persona | Default model | Responsibility |
|---|---|---|
| `product-analyst` | opus | Decompose a goal into epics/stories with acceptance criteria, dependencies, and per-story `persona`/`model`/`risk` |
| `solution-architect` | opus | General system design, tech selection, API design (delegates mobile to `mobile-architect`) |
| `software-engineer` | sonnet | Default TDD implementer for non-mobile work |
| `security-engineer` | opus | Threat modeling and security review (OWASP, Secure by Design) |
| `devops-release-engineer` | sonnet | Build/CI, branch & worktree hygiene, releases |
| `code-reviewer` | sonnet | Reviews a branch, emits a `VERDICT`, opens a PR |
| `tech-writer` | haiku | Docs for externally visible changes |
| `frontend-engineer` | sonnet | TDD implementer for browser UI (TypeScript, React, CSS), accessibility to WCAG 2.2 AA |
| `data-engineer` | sonnet | Schema, migrations and data access: forward-only migrations, stated rollback, tenant scoping |
| `ux-web-principal` | sonnet | Review-first UX guidance for web interfaces, findings by severity |
| `overlord` | sonnet | The decision authority (see below) |

Existing mobile specialists (`mobile-architect`, `mobile-engineer`,
`ux-mobile-principal`) and `qa-test-engineer` are used for mobile and test work.

To change a persona's behavior or default model, edit its `.md` file. The
frontmatter `model:` line is the fallback model when a story does not specify one.

---

## The overlord and the decision policy

The **overlord** (`~/.claude/agents/overlord.md`) rules on the user's behalf when
a story agent is blocked, two personas disagree, or a gate needs adjudication. It
follows `~/.claude/overlord-policy.md` (plus an optional per-repo
`<repo>/.overlord-policy.md` override).

**Decision tiers:**

1. **Routine / reversible** → decide silently (naming, internal structure, a
   library within the approved stack, refactors).
2. **Notify-async** (`risk: medium`) → decide, proceed, flag the user (new
   dependency, schema change, additive API change).
3. **Park-and-ping** (`risk: high`) → do **not** act unattended; hold for human
   review and notify. Anything irreversible, security/auth, money, production
   config, or breaking changes. **Held for a human in dry-run and gated; in
   `full` the overlord adjudicates it and records the ruling for post-hoc
   audit. A `proceed` ruling merges only when the plan's triage mode is
   `execute` and the authority matrix's `high_risk_merge` tier is `auto+notify` or `auto` (shipped: `human`); in `shadow` (the default) the ruling is recorded and the merge
   is held for a human.**

The overlord returns a structured ruling (`RULING` / `TIER` / `RISK` /
`RATIONALE` / `NOTIFY_USER`) that is parsed and written to the plan's decisions
log as an audit record.

---

## Reference

See [`REFERENCE.md`](REFERENCE.md) for the full MCP tools reference, the plan/story JSON schema, per-role provider/model configuration, guided decomposition and TDD-split details, every `PIPELINE_*`/`LOCAL_AGENT_*` environment variable, the end-to-end workflow, safety controls, the usage gate, and development/testing instructions.

For a worked end-to-end example of the pipeline developing this repository itself — the install command, the real pull requests it produced, and an honest account of what it can't do yet — see [`docs/DEMO.md`](docs/DEMO.md).

For how a release is cut, see [`docs/RELEASING.md`](docs/RELEASING.md).

For the one-command guided setup (flags, configuration keys, secure defaults, troubleshooting), see [`docs/guided-setup.md`](docs/guided-setup.md).

## Prerequisites

- **Python 3.11+** and the project venv. CI tests 3.11–3.14 on Ubuntu and
  3.14 on macOS on every push to master and nightly.
- **git** on PATH.
- **Claude Code CLI** (`claude`).
- **The active forge's CLI** — `PIPELINE_FORGE` selects the code host
  (`auto` \| `github` \| `gitlab`, default `auto`, resolved from the origin
  remote's hostname): `gh` for `github`, `glab` for `gitlab`. An unknown
  value raises.

## Scheduler

The **advance-scheduler** runs as a long-lived daemon rather than a periodic
launchd tick. launchd's role is limited to crash-restarting it via `KeepAlive`.

### Environment Variables
- **PIPELINE_SCHEDULER_INTERVAL_S** – default reconcile sweep interval (default 60 seconds).
- **PIPELINE_SCHEDULER_HEALTH_PATH** – optional path where the daemon writes its health JSON each iteration.

### Rendering the launchd files for your machine

The committed `launchd/*.plist` files and `launchd/pipeline-logs.newsyslog.conf`
are a reference copy: they carry the maintainer's own absolute paths (a
`/Users/<name>/...` home directory, a specific model cache path) and will not
work unedited on another machine. On a fresh install, regenerate them yourself
with `scripts/generate_launchd_plists.sh` (the guided setup renders these for you only when you opt into background
services) — it fills the templates in `launchd/`
(`launchd/com.fagan.pipeline.*.plist.template`) from three flags:

- `--repo-root` — the pipeline checkout the rendered files should point at
  (default: the repo that contains the script).
- `--out-dir` — where the rendered files are written (default:
  `<repo-root>/launchd`).
- `--mlx-model-path` — the local MLX model directory baked into the
  mlx-supervisor plist. As an alternative to the flag you can set the
  `MLX_MODEL_PATH` environment variable; the flag wins when both are given.
  The script fails closed — it exits with an error — when neither is supplied.

The same script also renders `launchd/pipeline-logs.newsyslog.conf` from
`launchd/pipeline-logs.newsyslog.conf.template`, substituting only the repo root.

```bash
scripts/generate_launchd_plists.sh \
  --repo-root "$HOME/.claude/mcp-servers/pipeline" \
  --out-dir "$HOME/.claude/mcp-servers/pipeline/launchd" \
  --mlx-model-path "$HOME/.cache/qwen2.5_coder_14b_manual"
```

These launchd files are macOS-only - see [Platform support](#platform-support).

### Rendering the systemd units for Linux

`scripts/generate_systemd_units.sh` renders the equivalent systemd user-unit
and logrotate files from `systemd/*.template`, the same way
`scripts/generate_launchd_plists.sh` does for launchd – minus MLX, which is
Apple Silicon-only:

```bash
scripts/generate_systemd_units.sh \
  --repo-root "$HOME/fagan" \
  --out-dir "$HOME/fagan/systemd"
```

Install as per-user systemd units (no root required):

```bash
mkdir -p ~/.config/systemd/user
cp systemd/com.fagan.pipeline.advance-scheduler.service ~/.config/systemd/user/
cp systemd/com.fagan.pipeline.usage-poller.service ~/.config/systemd/user/
cp systemd/com.fagan.pipeline.usage-poller.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now com.fagan.pipeline.advance-scheduler.service
systemctl --user enable --now com.fagan.pipeline.usage-poller.timer
  # Optional: let these run even when you are not logged in
loginctl enable-linger "$USER"
```

Log rotation (needs root, one-time):

```bash
sudo cp systemd/pipeline-logs.logrotate.conf /etc/logrotate.d/com.fagan.pipeline
```

## Reliability & limitations

This pipeline runs real autonomous coding loops, and they fail in specific,
documented ways — read this before pointing it at anything you care about.

- **Local (non-Claude) model dispatch is the weak point.** It works well for
  small, mechanically-scoped stories (one concern, ≤2 production files) and
  degrades sharply on anything bigger: large-file edits, multi-function
  stories, and anchored inserts into long existing functions reliably cause
  step-cap timeouts, stalls, or file corruption from stale line-number edits.
  `docs/plans/*.md` and `retros/*.md` in this repo are the actual incident
  record this finding comes from, not a marketing claim — read a few before
  trusting local dispatch on anything non-trivial. `PIPELINE_BACKEND_DISPATCH=auto`
  exists specifically to escalate a struggling local attempt to Claude rather
  than let it loop.
- **The "$20/month" framing is the design goal the gates are built around,
  not a benchmarked result yet.** The one full model-comparison run on
  record (`tests/benchmark/FINDINGS.md`) was contaminated mid-run by rate
  limits and credit exhaustion, so there is no clean apples-to-apples
  success-rate/cost comparison across backends published yet. The cleanest
  number there is narrow — `gpt-oss:20b` on-device, 2 T1 tasks, 2/2 success
  with the independent oracle passing on the merged code, one trial each —
  and is directional, not a quality comparison. Read that file for exactly
  what is and isn't known before citing a number from it.
- **A green test suite is not proof of a correct or complete change.** An
  executor (local or Claude) converges to the minimum diff that turns its own
  tests green, and can write a self-consistently wrong test that encodes the
  same bug as its implementation. See `.claude/rules/code-review.md`'s
  ["Merge-gate and AI-review lessons"](.claude/rules/code-review.md#merge-gate-and-ai-review-lessons-from-production-incidents)
  section — every lesson there came from a real merged regression, not a
  hypothetical.
- **A story marked `done` is not proof its title's full scope shipped.** A
  "migrate everything" or "remove all X" story can pass review and merge
  having only done part of the job, because review grades the story's own
  tests, not the title's claim. See `.claude/rules/agent-dispatch-story-sizing.md`.
- **The overlord's `park-and-ping` tier is a real safety floor, not a
  suggestion** — high-risk decisions (irreversible actions, auth/security,
  money, production config, breaking changes) stop for a human in `dry-run` and
  `gated`; in `full` the overlord adjudicates the high-risk merge hold and
  records the ruling for post-hoc audit. A `proceed` ruling merges only when
  the plan's triage mode is `execute` and the authority matrix's `high_risk_merge` tier is `auto+notify` or `auto` (shipped: `human`); in `shadow` (the default) the ruling is
  recorded and the merge is held for a human. Start any new deployment at
  `PIPELINE_AUTONOMY=dry-run` and read the decisions log before trusting
  `gated` or `full`.
- **This is a single-maintainer research project**, not a maintained product
  with an SLA. The test suite and CI are real gates, but expect rough edges,
  and expect the failure-mode catalog to keep growing as new ones are found.

If you hit a new failure mode, it's worth documenting (see `retros/` for the
existing format) rather than working around it silently — the whole value of
this project's design is that failure modes get named and fed back into how
stories are sized and reviewed.

## License

Fagan is licensed under the GNU Affero General Public License, Version 3.0
only — see [LICENSE](LICENSE) and [NOTICE](NOTICE). Releases through commit
`98550bb` were licensed Apache-2.0; [LICENSE-APACHE](LICENSE-APACHE) is the
text that governed those releases.

Fagan Enterprise — the standalone server distribution — is offered under
separate commercial terms. The AGPL of this repository governs the
open-source core; if you run an unmodified build as a network service, AGPL
§13 asks that you offer users the source, and pointing here at the exact
commit you run suffices for unmodified builds.

