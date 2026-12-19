# Council project backlog

Outstanding bugs, features, and decisions across Council. Each item describes the work that remains. Item IDs (`B-NN`) are stable; ranks in the execution order are not. Strategic factory items (`A-`, `F-`, `W-`) live in the [roadmap](roadmap.md); the [factory alignment](#factory-roadmap-alignment) section below records which engineering items they depend on. Decided/resolved items (`B-10`, `B-11`, `B-25`), the frozen December 3 ranking, and the historical shipped-work log live in [backlog history](archive/backlog-history.md).

## Status guide

| Status | Meaning |
| --- | --- |
| Open | The listed work is outstanding. |
| Partly done | A foundation has shipped and the remaining work is listed here. |
| Decision needed | A product or policy choice comes before implementation. |
| Decided | The choice is made and recorded where it applies; no implementation remains. |
| Waiting on host support | An external CLI capability needs to be verified first. |
| Recurring | Revisit when the listed event occurs. |

## Member routing, chair continuity, and review

| ID | Work item | Status | Remaining work |
| --- | --- | --- | --- |
| B-01 | Document the shells printed `chair` commands support | Open | Printed `chair` commands now quote paths literally: single quotes, or PowerShell's doubled quote on Windows when the path contains `'`. Git Bash on Windows misreads that doubled form, and cmd.exe doesn't treat single quotes as quoting, so a path with a space no longer pastes into cmd.exe. Say which shells are supported where the printed commands are documented. |
| B-02 | Give workers a git-ignored temp directory | Partly done | Workers now get TMP/TEMP/TMPDIR in a fresh ignored `.council/tmp-<id>` inside their worktree each round, which `cleanup` removes with the worktree. Remaining: a regression case for test runs that escape the offline guard and invoke installed CLIs. |
| B-03 | Attribute main-checkout changes during a worker run | Partly done | `task` now warns before dispatch and names the changed main-checkout paths in the VIOLATION and task record. The status still fails closed. Remaining decision: whether changes the chair can show were its own (for example, only tool caches or files outside every worker's reach) may downgrade to a warning without weakening escape detection. Also: a `swarm review` or gate that finishes while another worker runs writes a verdict file, so Council flags that worker (seen 2026-12-16). Account for Council's own review operations, or refuse to start them until no worker runs. |
| B-04 | Contain processes that outlive a worker run | Open | The plain runner waits only for the worker it started, so a leftover child can keep changing the worktree after the post-run checks (and on Windows briefly held `council-answer-*/codex.raw.md` open on timeout; temp answer/backlog dirs now pass `ignore_cleanup_errors=True`). Batch A avoids Council-side deletes in the worktree for this reason. Stop the worker's whole process tree (a Windows job object, a POSIX process group) before the post-run checks. |
| B-05 | Automatically hand off an unavailable chair | In progress | Owner priority since 2026-12-16; see the [succession plan](plans/chairman-succession.md) and [Phase 3 plan](plans/phase-3-real-chairs.md). Builds on the [manual handoff ledger](../README.md#chair-failover-opt-in). Phases 1–2 and Phase 3 items `P3-1`..`P3-5` are done, as are the code and offline recovery tests of `P3-6` (`session supervise` with real chairs); the live handovers of `P3-6` and Phases 4–5 (hibernation/reset resume and unattended execution under F-010) remain. |
| B-06 | Chair continuity follow-ups | Open | Logged from step 2 of chair continuity (branch `claude/chair-continuity`, plan in `.council/runs/20261202-pi-member-plugins/synthesis.md`). Minor: `chair status` suggests `chair reconcile` for adopted ops that are still live (build the list from `pending_reconcile()` only). Minor: an older Council that writes an offer or accept without journaling it invalidates a journaled ledger; release soon after merging and add a ledger schema version so older code refuses newer ledgers. Nits: a `chair.json` writer can forge a journaled offer+accept pair (cross-check that an accept during a task lists that op as adopted); `checkpoint()` compares superseded artifact paths as raw strings (use `_same_path` or the `.superseded-` pattern); private `op-<id>.*` inputs accumulate after current-epoch publication. Known: the policy-gate commit check can approve a Git mutation that then runs after a transfer. Step 3 (restricted pi chair, merged f618481): minor, a commit stamp written by another chair under global diff settings (`diff.noprefix`, `diff.algorithm`) gives a different fingerprint, so the pi chair's `git_commit` is denied (fails closed; pin prefixes/algorithm in both fingerprints). Old `~/.council/pi-policy/<sha>` copies accumulate with no cleanup, uninstall included. pi cannot edit `~/.council` config by design. If a pi reload fails to load the extension, pi starts with no tools at all (built-ins stay off). Process-group cleanup on POSIX misses descendants that start their own session. Step 4 (chair continuity & Pi handoff docs, merged with 4 findings from `20261202-pi-chair-docs-v2` Round 2): Major (`SKILL.md:99, 126`): pre-dispatch and standalone-review checks point to plain `chair status` instead of `chair status --json` + enabled roster + availability. Major (`SKILL.md:14`): claiming the entire workflow applies to Pi with only `CHAIR` changed conflicts with Pi's typed tools (no `git add` in standalone review or source edits; test/commit/merge require confirmation). Minor (`README.md:146`): PowerShell 5.1 walkthrough needs `$LASTEXITCODE` checks after `chair init` and `chair takeover` before launching Pi. Minor (`SKILL.md:165`): `chair cancel` example omits `--dir <dir> --chairman CHAIR --epoch N --user-confirmed`. |
| B-07 | Let the chair take over a worker task | Open | Preserve partial worker changes, record the chair as author, and give cleanup, review, and reconciliation a supported way to handle the takeover. See [task takeover requirements](#task-takeover-requirements). |
| B-08 | Allow reduced review quorum during a member outage | Open | Keep the author out of review, require evidence that the third member is unavailable, and record the reduced quorum. See [reduced quorum requirements](#reduced-quorum-requirements). |
| B-09 | Reconcile metered delegation with original requirements | Partly done | The Windows OpenRouter delegate and spending controls shipped in 0.4.0. Review remaining consent, disclosure and provider controls against the [original requirements](#openrouter-requirements). |
| B-12 | Speed up the test suite | Open | The full suite (723 tests; originally logged at 281 tests / ~9 minutes) takes about 17 minutes on Windows CI, mostly Git subprocesses and worktree setup in task and chair tests. Profile it, share fixture repositories across tests, and consider a fast subset for iteration. |
| B-32 | Settle unconfirmed OpenRouter charges from the provider's record | Open | A failed or interrupted reply keeps its whole reservation as `uncertain`: $0.43 was held on 2026-12-16 for about $0.01 of real use. Billing records now list generation IDs. Look up each unsettled one with `GET /api/v1/generation`, replace the reservation with its cost, and keep the reservation when the lookup fails. Store each ID with its reservation as soon as it arrives, so that a relay that dies before settling can be recovered too; today such a reservation stays counted for good. |
| B-35 | Make delegate failures explain themselves | Open | Seen 2026-12-17. (1) Fixed: the OpenRouter relay now names the exception. Its "stream failed" runs came from the worker CLI closing its connection right after a complete answer, which no longer counts as a failure. (2) Open: the Swarm offer runs in an empty read-only folder, and a worker declined because it could not see the repository. Say so in the offer prompt. |
| B-36 | Let Claude models write through Antigravity | Waiting on host support | `--member gemini --model claude-opus-5-5-high` adds a separate quota pool, but both write runs on 2026-12-17 ended as `DENIED` in about 24 seconds: the model called a shell tool, which headless `agy` refuses, even though the brief forbade it. Depends on B-16. Council also records such work under `gemini`; record the model family for reviewer independence. |
| B-37 | Say what a late supervisor launch may have started | Open | Minor from the session wiring review (`council_session_cli.py`, `_supervise_detach`). If `council_process.start` fails late and the supervisor is then stopped, a chair that it already started can survive. The message should advise checking `session status`. |
| B-39 | Finish the supervisor status file's collision handling | Open | Minors from the recovery test review (`council_supervisor.py`). `read_status` does not retry a Windows `PermissionError`, so `session status` can briefly report an unreadable status. `_write_status` leaves its temporary file behind when it is interrupted during a retry. |
| B-41 | Recover a published session commit after the session epoch advances | Decision needed | Found by the review of P3-5 (`council_work.py`, `_commit`). If the process dies after `update-ref` publishes a supervisor commit but before its result is written, and the session epoch then advances (a chair restart or handover), `_passed_gate` refuses the retry because the gate belongs to the old epoch. Gating again cannot pass, because HEAD already holds the change, so recovery and `request_action` are stuck. This needs a design first, because it relaxes an authority rule: allow only read-only recognition of a commit that already exists, never a new commit, when its `Council-Work` and `Council-Session` trailers match a prior commit assignment of the same task and run, and the recorded gate passed for that assignment's epoch and exact tree. |

### Task takeover requirements

The skill already directs the chair to take over after a worker fails two rounds. In the eval run, a manually created chair worktree lacked a task record, so cleanup, path checks, author inference, and reconciliation missed it. [Takeover proposal](https://github.com/pcbender/council/pull/8)

- Add `task --takeover --task-id <step> --chairman <chair> [--from <member>]`. Start from the worker branch so its partial changes remain available. Record the chair as author, the original allowed paths, the start commit, and the staged-fingerprint baseline.
- Link the records with `takeover_of` and `superseded_by`. Teach gate author inference, reconciliation, eval validators, and cleanup to follow the pair. Cleanup removes both units.
- Run the normal allowed-path, checkout, and staged-fingerprint checks at task finish or before the next gate. Require review by the two other voting members unless the reduced-quorum rule applies.
- Support cleanup for run-owned worktrees under `.council/worktrees/<run>-*` with matching `council/<worktree-name>` branches. Report an error when no eligible worktree matches.

### Reduced quorum requirements

- Require current `QUOTA`, `AUTH`, or `OFFLINE` evidence for the unavailable voter. A disabled member in configuration does not qualify.
- For peer-authored work, use a fresh headless instance of the chair's model as reviewer. For chair- or Ollama-authored work, use the available peer. Keep the interactive chair session out of the reviewer role.
- Record `quorum: "reduced"`, the unavailable member, and its status in `gate.json`. Note the reduced quorum in the merge commit message. Keep explicit user approval when `.council/enforce-commit-gate` is enabled, and update the cross-review validator to recognize the approved review shape.

### OpenRouter requirements

**Delivered in 0.4.0.** The [shipped worker](../README.md#openrouter-worker-on-windows) uses an isolated Codex CLI and relay instead of Ollama’s tool loop. Credentials can come from a file or environment variable. Reservations and costs use a separate shared ledger. Task, run and calendar limits apply.

**Remaining gaps.** The delegate and automatic assignment are enabled by default without the originally proposed per-repository opt-in. The relay requests price limits without a zero-data-retention restriction. Verify whether transmitted context stays within allowed paths and excludes secrets before claiming either guarantee. Check readiness and model selection and reconcile credential and ledger choices with the owner.

**Historical acceptance targets**

- Make enabling the worker a per-repo Tier 2 config change. Configure models by tier and surface readiness in `check`.
- Enforce per-run and per-day spend caps. Record cost in `~/.council/state.json` and read the key only from `OPENROUTER_API_KEY`.
- Confine tools and transmitted repository data to the task's allowed paths, exclude secrets, and support restricting providers to zero data retention.

## Policy gate, release packaging, and host maintenance

| ID | Work item | Status | Remaining work |
| --- | --- | --- | --- |
| B-13 | Reject a linked `references/` directory at release build time | Open | Make the installer report an error for a symlink or junction at `references/`. It currently skips the directory and builds an incomplete release. |
| B-14 | Simplify and harden policy-gate shell parsing | Open | Follow-up from shell-variable checkout resolution: split shell lexing and splitting into a helper module (updating installer packaging), keep known checkouts across non-location-changing control flow such as `if ($?)`, fail closed on expanded command words (`$f /dir`), `trap`, and `[Environment]::SetEnvironmentVariable`, cap parser work on pathological inputs, and wrap `evaluate()` in `main()` so unexpected errors ask rather than allow. |
| B-38 | Close remaining policy-gate spellings | Open | Minors from the session wiring review, all older than that change. The credential check skips joined option values (`--agents=.codex/auth.json` asks and `--notes=.codex/auth.json` is allowed). Council commands started through `uv run python` or `pypy3` do not prompt. The PowerShell tokenizer misses a backtick followed by CRLF. For a copy or move whose destination is a folder, the protected-file rules see only the folder name, not the resulting file name; this applies to all of Council's protected records (from the P3-4 review). |
| B-15 | Recheck Codex and Antigravity adapter flags | Recurring | After a major host release, verify `codex exec --output-last-message` and the Antigravity flags from `agy --help`. Update the adapters or `extra_args` when needed. |
| B-16 | Enable confined test execution for Gemini workers | Waiting on host support | Recheck whether Antigravity's per-session allow rules via `agy --settings` take effect. If they do, verify confinement before enabling test commands in Gemini task mode. |

## Skill invocation and instructions

| ID | Work item | Status | Remaining work |
| --- | --- | --- | --- |
| B-17 | Separate REJECT from REVISE in review mode | Open | Minor follow-up from [PR #25](https://github.com/pcbender/council/pull/25). Review mode step 5 in `SKILL.md` still groups **REVISE / REJECT** under "fix and re-run", while **Bounded review rounds** says a REJECT means discard and re-plan. Give REJECT its own instruction in step 5 to match task mode. |
| B-18 | Choose an invocation policy per host | Decision needed | Decide whether to keep model invocation enabled across Claude Code, Codex, and Antigravity, or offer a user-invoked-only install option where supported. Preserve the supported explicit invocation forms, including plain `council …` on Antigravity. |
| B-19 | Improve skill discovery cues | Open | Compare candidate frontmatter descriptions that cover `/council`, `$council`, and plain `council <mode>`. Use trigger evals to check natural Council requests and exclusions for routine single-agent reviews, ordinary delegation, and unrelated Ollama or SDK work. |
| B-20 | Move optional skill instructions into references | Partly done | Release packaging already supports `references/*.md`. Move detailed chair failover instructions into a reference with a short pointer in `SKILL.md`. Decide whether troubleshooting belongs in a reference or in CLI error messages. |
| B-21 | Shorten the skill and automate repeatable steps | Open | Use evals to identify instructions that can be removed without a regression. Identify steps the CLI can scaffold or validate, such as run folders and task briefs. Distinguish durable Council rules from host workarounds so the latter can be retested after host upgrades. |

## Skill evaluations

| ID | Work item | Status | Remaining work |
| --- | --- | --- | --- |
| B-22 | Capture the baseline for the current skill | Open | Run the isolated suite with supported Claude Code, Codex, and Antigravity hosts before tuning `SKILL.md`. Record host and model, trigger and outcome rates, and any invalid or unsupported trials. Use stub mode for the repeatable baseline and a small live smoke subset within the declared call budget. The eval PR lists the baseline as pending. [Eval PR](https://github.com/pcbender/council/pull/7) |
| B-23 | Extend the cases from real Council runs | Partly done | The initial suite has 20 cases. Add sanitized real examples for underspecified prompts and dogfood failures, including overlapping Ollama calls, broad staging in review mode, and ordinary commits where the optional commit gate is off. |
| B-24 | Define the review rule for skill changes | Partly done | The runner already supports full-skill and section comparisons and reports trigger errors and outcome lift. Add line and token counts for the skill and references. Document the local pre-PR command and expected report. Evaluate the proposed acceptance criteria of better scores, fewer tokens at the same pass rate, or added regression coverage. Retain regression cases when retiring host workarounds. |

## Factory roadmap alignment

### December 16 follow-ups

These items refine the [evidence and usability trials](roadmap.md#evidence-and-usability-trials) without reranking the December 3 queue.

| ID | Status | Work and acceptance |
| --- | --- | --- |
| B-28 | Decision needed | Confirm the intended scope of Swarm’s one-vote default, its authorization history relative to F-010 and stricter repository policies. Document the distinction between submission acceptance and the integration gate. Preserve current safeguards pending a decision. |
| B-29 | Open | Inventory missing Swarm and metered evidence during increment 1 without blocking its exit. Specify runtime digest, model provenance and unknowns. After F-010 and increment 1, cover attempt linkage, returns, approvals, retries and charges in increment 2. Reconcile against actual records after interruption and restore. |
| B-30 | Decision needed | Choose an external fixture and first novice participant. Set success criteria and budgets before F-008 comparisons. Record blocked verification separately. Use results to scope the 0.6 handoff trial. |
| B-31 | Open | After the baseline, compare a static local status view with CLI diagnosis on complete and interrupted runs. Measure blocker identification time and accuracy. Keep missing evidence visible and commands out of scope. |

### Existing dependencies

Reconciled with the [strategic roadmap](roadmap.md) after the 2026-12-03 factory review (Council run `20261203-factory-vision-review`, owner-approved with amendments). See [backlog-history.md](archive/backlog-history.md#recommended-execution-order) for the December 3 ranking; chairman succession ([chairman-succession.md](plans/chairman-succession.md)) is the active owner priority. This table records only the engineering items that gate strategic work, and why.

| Backlog item | Strategic dependency | Why it matters to the factory |
| --- | --- | --- |
| B-04 Contain processes that outlive a worker run | Before increment 2 (live instrumentation) and any scoring of live outcomes | A surviving child process can change a worktree after post-run checks, so live evidence cannot be trusted until it is contained. Not a prerequisite for A-1 (reads existing files) or A-2 (records dispatch facts only). |
| B-12 Speed up the test suite | Merged with W-002 (increment 1) | Splits Git-independent tests from real Git integration tests and provides fast and full commands; produces the fixture half of the W-001 profile. |
| B-22 Capture the baseline for the current skill | Increment 1, before any routing or skill change is evaluated | The baseline against which later process changes are judged. |
| B-02, B-03 False-VIOLATION sources | Before increment 2 scores integrity outcomes | Integrity-validation results must not include known false positives; label or resolve them first. |
| B-07 Let the chair take over a worker task | Before any scheduler or automated takeover (0.9) | Takeover provenance must be recorded before authorship can be learned from. Not a prerequisite for telemetry. |
| B-08 Allow reduced review quorum | Independent of telemetry | Kept separate; when implemented, the reduced quorum must be recorded as its own evidence. |
| B-13, B-14 Packaging and policy-gate hardening | Before F-010 (trusted-release execution boundary) | Policy-gate gaps and silently incomplete release bundles weaken the trusted boundary. They do not gate A-1 or A-2: each of those adds its new module to the installer's release allowlist and verifies a packaged install imports it, within its own change. |

### B-26 A-2 telemetry follow-ups

Status: **Open** (minor). These were logged at A-2's final review round under bounded review rounds:

- On POSIX, a directory `fsync` error after the line has already been written and fsynced (seen on some FUSE or network filesystems) is reported as a failure, and a failure record is written for an event that is actually in the log. Suppress errors from the directory fsync once the record is durable.
- The worst-case emission delay is bounded but adds up to about 80 s: up to four 10 s `git` calls, the ignore check, and the events and failure locks for two events. Consider one overall deadline per batch, or skip the failure-log append after an events-lock timeout.
- When `_file_lock` creates `.council/events/`, the parent of that new directory is not fsynced. Fsync new parent directories, or document that this is best effort.

New engineering obligations from the review are tracked as roadmap items rather than duplicated here: durable per-repository production events (A-2), the read-only evidence report (A-1), schema versions on task and gate records (increment 2), the trusted-release execution boundary (F-010) and ADR-001 (F-011).

### B-27 A-1 report follow-ups

Status: **Open** (minor/edge-case). Logged at A-1's round-4 review (`20261203-a1-report`):

- On Windows volumes that advertise POSIX rename support (`FILE_SUPPORTS_POSIX_UNLINK_RENAME`), an older Council process still publishing `chair.json` with `os.replace()` can fail if a newer `council report` holds `chair.json` open concurrently. Once all active Council processes use `_replace_file()` (`FileRenameInfoEx`), this mixed-version window closes; if mixed-version coexistence is needed, gate live ledger reads on a version/writer marker or skip live locked ledgers.
