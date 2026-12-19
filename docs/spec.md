# Council System Specification

> **Status:** Authoritative specification of implemented behavior on `main` (v0.5.0 + Phase 3 items `P3-1`–`P3-4`, as of 2026-12-18). `P3-5` and the code of `P3-6` are also on `main`, but not yet described in full here.
> Unshipped work lives in [docs/plans/](plans/chairman-succession.md); strategic milestones live in [roadmap.md](roadmap.md); open issues live in [backlog.md](backlog.md).

Council coordinates multiple AI coding CLIs from one interactive session (`codex`, `claude`, `gemini` via `agy`) alongside local (`ollama`) and metered (`openrouter`) workers, enforcing worktree isolation, diff-bound cross-provider review, monotonic chair authority, and owner-gated integration.

---

## 1. Architecture & Packaging

Council runs on Python 3 using the standard library only, plus optional `pywinpty` on Windows for Antigravity (`agy -p`) non-TTY execution. It installs as a per-user skill and policy hook rather than a background service.

### Packaged Modules (`scripts/`)

All runtime code lives in 20 modules under `scripts/` ([council_install.py](../scripts/council_install.py) defines `RELEASE_FILES`, capped at `MAX_RELEASE_SIZE = 4 MiB`):

| Subsystem | Modules | Responsibility |
| --- | --- | --- |
| Core CLI & orchestration | `council.py` | CLI parser, config, member adapters, worktree task isolation, diff fingerprinting, standalone `chair` ledger, `gate`, `cleanup` |
| Swarm & delegates | `council_swarm.py`, `council_openrouter.py`, `council_budget.py` | Capacity-aware assignment and orchestrator review, Windows-only Codex/OpenRouter sandbox & loopback relay, microdollar spend limits |
| Sessions & real chairs | `council_session.py`, `council_session_cli.py`, `council_supervisor.py`, `council_agents.py`, `council_work.py`, `council_chair.py`, `council_process.py` | Multi-chair session state machine, CLI, detached supervisor loop, process-backed chair host (`CliModel`), single-turn JSON chair loop, cross-run work serializer, detached OS process containment |
| Quota & resources | `council_quota.py`, `council_quota_probes.py`, `council_quota_monitor.py`, `council_registry.py`, `council_resources.py` | Pure quota evaluation, read-only subscription probes, background monitor, quota registry for selection, read-only resource inventory |
| Evidence & reporting | `council_events.py`, `council_report.py` | Append-only per-repo production event log (`production-v1.jsonl`), lock-free read-only `report` aggregator |
| Policy hook & installer | `policy_gate.py`, `council_install.py` | `PreToolUse` authority/commit-gate hook, host registration, reproducible ZIP builds (`build-release`), GitHub Release updater |

*Note:* `council_quota.py` and `council_quota_probes.py` are staged into releases conditionally when present (`QUOTA_MODULES`), while `RELEASE_FILES` bundles all other runtime modules plus `README.md`, `SKILL.md`, `VERSION`, `council.config.json`, optional `LICENSE`, and non-link files in `references/`.

### Host Installation Paths

| Host | Skill path | Policy hook path (`--with-hooks`) |
| --- | --- | --- |
| Claude Code (`claude`) | `~/.claude/skills/council` | `~/.claude/settings.json` |
| Codex (`codex`) | `~/.agents/skills/council` | — |
| Antigravity (`gemini`) | `~/.gemini/config/skills/council` | `~/.gemini/config/hooks.json` |

---

## 2. Members, Delegates, & Configuration

### Participants

| Name | Kind | Executable / Endpoint | Can Vote? | Can Chair? | Notes |
| --- | --- | --- | --- | --- | --- |
| `codex` | Member | `codex` | Yes | Yes | Requires subscription auth (`auth_mode: chatgpt` in `~/.codex/auth.json`) |
| `gemini` | Member | `agy` | Yes | Yes | Headless `agy -p`; retries under PTY (`pty` / `pywinpty`) on empty no-TTY stdout |
| `claude` | Member | `claude` | Yes | Yes | Subscription login |
| `ollama` | Delegate | `http://127.0.0.1:11434` | No | No | Local tool-calling loop (`max_steps: 25`, `num_ctx: 16384`, `keep_alive: "30m"`) |
| `openrouter` | Delegate | `openrouter.ai` (Windows relay) | No | No | Windows-only; runs isolated `codex exec` against a local nonce-protected loopback relay |

Subprocess calls strip API-key environment variables via `scrubbed_env()` and verify subscription logins (`council check`), refusing to fall back to API billing for voting members.

### Configuration & Tiers

`load_config()` merges configuration in order:
1. Built-in `DEFAULT_CONFIG` ([council.py](../scripts/council.py))
2. Executing installation's `council.config.json` ([council.config.json](../council.config.json))
3. User override `~/.council/council.config.json`

Repository-local configuration files are **not** loaded automatically. Shipped defaults (`timeout_seconds: 900`, `quota_cooldown_seconds: 3600`):

| Participant | `fast` | `standard` | `deep` |
| --- | --- | --- | --- |
| `codex` | `gpt-6-luna` (`low`) | `gpt-6.2-astra` (`medium`) | `gpt-6.3-astra` (`high`) |
| `gemini` | `gemini-4-hydrogen-low` (`low`) | `gemini-4-hydrogen-medium` (`medium`) | `gemini-4-neon-high` (`high`) |
| `claude` | `sonnet` (`low`) | `sonnet` (`medium`) | `opus` (`high`) |
| `openrouter` | `deepseek/deepseek-v4-flash` | `qwen/qwen3-coder-next` | `deepseek/deepseek-v4-pro` |
| `ollama` | `qwen3.5:9b` | `qwen2.5-coder:14b` | `qwen3-coder:30b` |

Without `--tier` or `--model`, cloud `ask`, `consult`, `review` and `task` use the configured member model or the `standard` preset. Explicit `--effort` wins. An unresolved cloud model stops dispatch.

---

## 3. CLI Surface

Entry point: `python scripts/council.py <command> ...`

- **Read-only deliberation & review**: `ask`, `consult`, `review`, `gate`
- **Isolated implementation**: `task`, `cleanup`
- **Diagnostics & reporting**: `check`, `resources`, `report`
- **Orchestration & automation**:
  - `chair`: `accept`, `cancel`, `candidates`, `checkpoint`, `dispatch`, `handoff`, `init`, `offer`, `reconcile`, `report`, `resume`, `status`, `takeover`
  - `swarm`: `answer`, `approve`, `dispatch`, `init`, `resume`, `return`, `review`, `status`
  - `session`: `ack`, `add-task`, `answer`, `cancel`, `checkpoint`, `complete`, `finish-task`, `grant`, `pause`, `prefer`, `reconcile`, `record`, `release`, `renew`, `request`, `retry`, `revoke`, `start`, `status`, `supervise`, `unpause`, `use-action`, `withdraw-action`
- **Packaging & distribution**: `install` (`claude` | `codex` | `gemini`), `update`, `uninstall`, `build-release`

---

## 4. Execution Modes, Isolation, & Delegates

### Read-Only (`ask`, `consult`, `review`)

Members run read-only in parallel with identical repository context. `review` inspects the exact staged diff (or working diff when requested without stamping) and parses the final fenced JSON verdict block:

- **Verdict**: `pass`, `revise`, or `reject`
- **Findings**: `blocker`, `major`, `minor`, or `nit`

Only `review` rejects a model from the family of another member that chaired or authored the run (without a ledger: the known chair and the authors in the run's task records). Prefixes ignore case. Claude includes `claude`, `opus`, `sonnet`, `haiku` and `fable`, Codex includes `gpt` and `codex`, and Gemini uses `gemini`. Other names have no family. Verdicts and Swarm's `independent_review` record `model`. Older verdicts remain valid.

### Write Mode (`task`, `swarm`)

Each task step runs in a dedicated Git worktree and branch:
- **Worktree**: `.council/worktrees/<run>-<unit>`
- **Branch**: `council/<run>-<unit>`
- **Worker temp dir**: fresh Git-ignored `.council/tmp-<id>` inside the worktree (`TMP`, `TEMP`, `TMPDIR`)
- **Pre/post snapshot checks**: compares main checkout tracked/untracked state, Git config, governance files (`approved.json`, `enforce-commit-gate`, `gate.json`, `*.verdict.json`), and all refs (`refs/prefetch/` ignored). Changes outside allowed paths, edits to `PROTECTED_GLOBS` (`.git`, `.github/**`, `.council/**`, `AGENTS.md`, `CLAUDE.md`, `GEMINI.md`, lockfiles, `.env*`, settings/hooks), new commits, symlinks, or submodules fail the run with a `VIOLATION`.

### Swarm Dispatch (`council_swarm.py`)

Swarm routes briefs by quota headroom while holding back sufficient capacity for independent review:
- **Quorum**: `swarm init` (and `swarm init --session <sid>`) creates a 1-vote chair ledger (`chair init --votes 1`), separate from integration approval.
- **Lifecycle**: `dispatch` -> `DONE` / `QUESTION` / `FAILED` / `VIOLATION` -> chair inspects `diff` -> `approve` or `return` -> `review` -> `gate`.
- `swarm review` selects by capacity for `--tier` (default `standard`). Both `--model` and `--effort` require `--member`. Chair-authored tasks trigger a separate `standard` review and require an independent pass for the current epoch.
- **Checkpoints**: crash-idempotent `checkpoint()` marks superseded artifacts with `.superseded-` and records ledger state cleanly.

### Delegates (`ollama`, `openrouter`)

- **`ollama`**: Local iterative tool loop bounded by allowed paths. `## Test command` execution is disabled (`allow_test_cmd=False`) on session-bound tasks.
- **`openrouter` (Windows only)**:
  1. Verifies Codex elevated sandbox (`verify_sandbox`) against canary and credential paths before starting inference.
  2. Starts a local loopback `HTTPServer` (`127.0.0.1:0`) gated by a per-run bearer nonce (`COUNCIL_ROUTER_NONCE`), pinning `max_output_tokens = 32768`, `max_price = {"prompt": 1, "completion": 4, "request": 0}`, and model slug verification.
  3. Enforces integer microdollar limits under `~/.council/swarm/budget.json`: **$3/task**, **$10/run**, **$15/day**, **$50/week**, **$50/month**, and a **$5 balance floor** against `GET /api/v1/credits`. Unsettled failures remain `uncertain` until resolved.

---

## 5. Authority, Fencing, & Ownership Contracts

### Standalone Run Ledgers (`.council/runs/<run>/chair.json`)

A ledgered run enforces a single active chair and monotonically increasing `epoch` on every state-changing command (`--chairman <member> --epoch <n>`):
- **Transfers**: `offer` -> `accept` / `cancel` / `takeover` / `handoff`, journaled in the ledger with former chairs and task authors permanently excluded from independent review of that epoch/change.
- **Pending ops**: interrupted writes leave unresolved operations surfaced by `pending_reconcile()`; callers must reconcile before continuing.

### Local agents (`council_pids.py`)

`agents [--json]` lists live processes across linked worktrees. Each local agent has an atomic JSON record under the main checkout's ignored `.council/agents/`. Records contain process and launcher identities, role, member, CLI host, run, operation, task, workspace and start time. Reads discard stale PID and creation-time pairs and skip damaged records with a warning. If a `session.json` cannot be read, the live hosts of that session stay protected. Session hosts come from their existing process records.

`agents stop <id>...` rechecks each identity before stopping its process tree. Ancestors and session-managed chairs and supervisors are protected. Named chairs require `--user-confirmed`. A chair inside the process tree of another, such as a CLI behind its launcher script, must be named too. `agents stop --all [--dir <run>]` selects only workers, reviewers and consults. A provider stop leaves its launcher to report failure. Ollama runs inside its launcher. Inspect interrupted work and use `chair reconcile` when the launcher is gone.

### Session-Owned Runs (`P3-4`)

Session tasks bind their run ledger to `.council/sessions/<sid>/` via `session_id`:
- **Authority precedence**: `session.json` is the sole authority for session-bound runs. Standalone chair transfer commands (`offer`, `accept`, `cancel`, `takeover`, `handoff`) refuse bound runs.
- **Lock ordering**: Admissions that touch both ledgers acquire `session.lock` **before** `chair.lock` (`session_enter` and `session_ledger_txn`).
- **Admission vs. finalization**:
  - **Admission** (`session_lease_valid`, `COUNCIL_SESSION_WORK`, `SESSION_ALLOWED_OPS`): validates current session chair, epoch, and lease before starting work (`dispatch`, `answer`, `resume`, `return`, `review`, `approve`, `gate`, `reconcile_op`).
  - **Finalization** (`check_session=False`): post-`cmd_task` (in `dispatch_one`) and post-`cmd_run` (in `review`) finalize artifacts and journal entries even if the chair lease expires mid-worker-run.
- **Lazy entry & release**: A run enters a session lazily (`"session"` event) when work first enters it. `session release <run>` (`release_session_run`, `"release"` event) cleanly unbinds an ended session's run while preserving run epoch monotonicity if the same chair returns later (`A -> B -> A`).

### Fail-Closed Gate & Commit Stamp

- **`gate` verdict resolution**:
  - Any `reject` -> `REJECT`
  - Any `revise`, `unparseable`, `unavailable`, stale diff fingerprint/run/epoch, or missing required reviewer -> `REVISE` (and removes any existing `.council/approved.json`)
  - Any `pass` carrying a `blocker` or `major` finding -> downgraded to `revise`
- **Commit stamp (`.council/approved.json`)**: On `PASS`, records the staged diff fingerprint, run path, chair, epoch (and `session_id` + `session_epoch` for bound runs).

---

## 6. Sessions, Supervisor, Chair Host, & Process Containment

### Session State Machine (`council_session.py`)

States: `INITIALIZING`, `RUNNING`, `SUCCESSION`, `HIBERNATING`, `REACTIVATING`, `BLOCKED`, `COMPLETED`, `CANCELLED` (`FINAL = {"COMPLETED", "CANCELLED"}`).

- **Mandate defaults (`MANDATE`)**: `soft_percent=90`, `margin_percent=5`, `checkpoint_seconds=120`, `start_seconds=660`, `stop_seconds=60`, `lease_seconds=1800`, `cooldown_seconds=600`, `recheck_seconds=900`; `STRIKES=3` consecutive doubtful checks, `FAILURES=4` consecutive restore failures before waiting for owner `retry`.
- **Owner grants (`ACTIONS`)**: Only the owner may grant (`merge` / `push` with `branch` limit, `release` with `version` limit, `spend` with microdollar `amount` limit). Grants survive succession across items already in scope when granted.

### Supervisor & Work Execution (`council_supervisor.py`, `council_work.py`)

- `Session.tick()` is deterministic, idempotent, and calls no LLM: it observes chair liveness/quota, advances at most one transition per save, expires stale-epoch `requested` work, and stops leftover busy reviewers at `_on_select`.
- `WRITE_WORK` steps (`dispatch`, `answer`, `resume`, `return`) serialize across runs against `snapshot()` so concurrent tasks do not corrupt main-checkout integrity baselines.

### Real Chair Host (`council_chair.py`)

`ProcessAgent` launches `council_chair.py` once per epoch in read-only mode (`TURN_SECONDS=600.0`, `BAD_TURNS=3`, `RENEW_SECONDS=60.0`):
- Each turn receives a standalone prompt built from session records (`pending_reconcile`, `ledger_chair`, assignments, decisions).
- The model must reply with one JSON object containing `turn`, `ops` (at most 20 from the 13 `OPS`: `record`, `add_task`, `finish_task`, `dispatch`, `answer`, `resume`, `review`, `approve`, `return`, `gate`, `reconcile`, `reconcile_op`, `ask_owner`), `checkpoint`, and `next` (`continue`, `wait`, or `complete`). Chairs cannot edit files or run commands.

### Process Containment (`council_process.py`)

- **Claim before spawn**: writes an immutable hard-linked launch claim *before* starting the command; a concurrent `stop` winning the claim prevents launch.
- **Windows backend**: WMI process creation inside a private kill-on-close Job Object.
- **POSIX backend**: `fork`/`setsid` plus Linux `prctl` subreaper tracking (note: POSIX behavior has not yet been verified on a live POSIX host).

---

## 7. Policy Gate (`scripts/policy_gate.py`)

Registered as a `PreToolUse` hook on Claude Code and Antigravity. **Scope note:** the hook is a mistake-prevention guardrail based on shell/tool parsing, not an OS security sandbox.

| Tier | Decision | Examples |
| --- | --- | --- |
| Tier 0 / 1 | Allow | Local reads/tests/status/diff; feature-branch commits/pushes (`council/*`, `claude/*`, `codex/*`, `agy/*`, `gemini/*`); draft PRs |
| Tier 2 | Ask (`"ask"`) | Merges >400 lines or to `main`/`master`; pushes to protected branches; package installs; config/hook edits; `chair offer/accept/cancel/takeover/handoff`; `session` owner actions (`COUNCIL_SESSION_OWNER_ACTIONS`: `start`, `supervise`, `pause`, `unpause`, `cancel`, `prefer`, `retry`, `grant`, `revoke`, `answer`, `release`); `COUNCIL_SKIP=1` |
| Never | Deny (`"deny"`) | Permission/sandbox bypass flags (`NEVER_FLAGS`); credential access (`.codex/auth.json`, `.openrouter/auth.json`); forging `.council/` state (`gate.json`, `approved.json`, `chair.json`, `chair.lock`, `*.oplock`, `session.json`, `*.lock`, `*.result.json`), including Windows trailing-dot/case spellings and junctions; `UNKNOWN_REPO` when repo state cannot be located |

When `.council/enforce-commit-gate` exists in the repo, `git commit` requires exact staged changes (refusing `-a`, `-i`, `-o`, `--amend`, `-p`, partial pathspecs) matching a fresh `.council/approved.json` (and live `session.json` authority for session-bound runs).

---

## 8. Quota, Production Events, & Reporting

### Quota Probes & Registry (`council_quota*.py`, `council_registry.py`)

- `council_quota_probes.py` inspects local caches/endpoints without ever sending prompts or starting model turns (`status`: `live`, `unavailable`, `unsupported`, `skipped`).
- `assess_quota()` evaluates 5-hour (`300m`) and weekly (`10080m`) windows against `near_percent=80` and `critical_percent=95` (`healthy`, `near`, `critical`, `exhausted`, or `unknown`).
- `council_registry.py` and `council_quota_monitor.py` map shared account/group/model buckets (`confidence`: `measured`, `estimated`, `unknown`) to guide chair selection.

### Production Events (`council_events.py`, Roadmap `A-2`)

- Appends schema-versioned (`schema_version=1`) `dispatch.finished` and `task.classified` JSONL records to `<main checkout>/.council/events/production-v1.jsonl` (and write failures to `write-failures.jsonl`) **after** ledger locks exit, only if `.council/` and event paths are Git-ignored.
- Command, gate, and session authority decisions **never** read `.council/events/`.

### Read-Only Report (`council_report.py`, Roadmap `A-1`)

- Never acquires locks, writes, renames, or deletes files; reads each artifact via double-`stat` consistency (`stat -> read -> parse -> stat`).
- Reports one table per record class with explicit `unknown` counts for unprovable legacy cross-record joins.

---

## 9. On-Disk Storage Layout

```text
<main checkout>/.council/
├── approved.json                  # Commit-gate stamp (diff fingerprint, run, chair, epoch, session binding)
├── enforce-commit-gate            # Optional marker enabling strict commit-gate checks in policy_gate.py
├── events/
│   ├── production-v1.jsonl        # Append-only A-2 production telemetry
│   └── write-failures.jsonl       # Failed event-append diagnostics
├── runs/<run>/
│   ├── chair.json                 # Standalone/bound run ledger & journaled chair events
│   ├── chair.lock / *.oplock      # Lock files for serialized ledger mutations
│   ├── gate.json                  # Latest gate decision
│   ├── *.verdict.json             # Diff-bound reviewer verdicts
│   ├── swarm.json / *.task.json   # Swarm board, checkpoints, and task records
│   └── *.md                       # Member reports & diffs
├── sessions/<sid>/
│   ├── session.json               # Session state, mandate, lease, tasks, grants, history
│   ├── session.lock               # Held before chair.lock on bound-run admissions
│   ├── supervisor.lock / *.pid    # Active supervisor OS lock and metadata
│   └── *.result.json / work/      # Detached process claims, work results, and logs
└── worktrees/<run>-<unit>/        # Isolated task Git worktrees (`.council/tmp-<id>` inside)

~/.council/
├── council.config.json            # User configuration overrides
├── state.json                     # Local 7-day/500-row dispatch & quota cooldown history
├── swarm/budget.json              # Cross-process OpenRouter microdollar ledger
└── app/                           # Managed Council installation when copied (not linked)
```

---

## 10. Known Boundaries & Remaining Work

| Area | Current boundary / gap | Tracking |
| --- | --- | --- |
| Phase 3 remaining items | The live handovers of `P3-6` (`session supervise` with real chairs) have not been run; its code and offline recovery tests are done | [phase-3-real-chairs.md](plans/phase-3-real-chairs.md) |
| Phases 4–5 of succession | OS reboot wake-up, `BLOCKED` notifications, dynamic thresholds, and unattended runs under `F-010` not yet implemented | [chairman-succession.md](plans/chairman-succession.md), [roadmap.md](roadmap.md) |
| Process-tree containment in `task` | Standalone `council.py` task runners still wait on the direct child PID rather than a whole job/process group (`council_process.py` handles session chairs) | [backlog.md](backlog.md) (`B-04`) |
| POSIX process backend | `council_process.py` POSIX subreaper/setsid backend is implemented but unverified on a live POSIX system | [council_process.py](../scripts/council_process.py) |
| Published commit after an epoch change | A supervisor commit whose result was lost cannot be recovered once the session epoch advances, because its gate belongs to the old epoch | [backlog.md](backlog.md) (`B-41`) |
| Policy-gate folder targets | Copy/move commands naming a destination directory inspect only the folder name, not the resulting file path | [backlog.md](backlog.md) (`B-38`) |
