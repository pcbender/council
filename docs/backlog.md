# Council project backlog

Outstanding bugs, features, and decisions across Council. Each item describes the work that remains. Item IDs (`B-NN`) are stable; ranks in the execution order are not. Strategic factory items (`A-`, `F-`, `W-`) live in the [roadmap](roadmap.md); the [factory alignment](#factory-roadmap-alignment) section below records which engineering items they depend on.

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
| B-05 | Automatically hand off an unavailable chair | In progress | Owner priority since 2026-12-16; see the [succession plan](plans/chairman-succession.md). Build on the [manual handoff ledger](../README.md#chair-failover-opt-in). Ledger every run and let the user pre-authorize an ordered list of successors. Checkpoint and offer the handoff on confirmed auth or quota failure or sufficiently low headroom. Define the headroom threshold and whether to launch the successor or wait for it to start in the same checkout. Tier 2 actions still require fresh approval. |
| B-06 | Chair continuity follow-ups | Open | Logged from step 2 of chair continuity (branch `claude/chair-continuity`, plan in `.council/runs/20261202-pi-member-plugins/synthesis.md`). Minor: `chair status` suggests `chair reconcile` for adopted ops that are still live (build the list from `pending_reconcile()` only). Minor: an older Council that writes an offer or accept without journaling it invalidates a journaled ledger; release soon after merging and add a ledger schema version so older code refuses newer ledgers. Nits: a `chair.json` writer can forge a journaled offer+accept pair (cross-check that an accept during a task lists that op as adopted); `checkpoint()` compares superseded artifact paths as raw strings (use `_same_path` or the `.superseded-` pattern); private `op-<id>.*` inputs accumulate after current-epoch publication. Known: the policy-gate commit check can approve a Git mutation that then runs after a transfer. Step 3 (restricted pi chair, merged f618481): minor, a commit stamp written by another chair under global diff settings (`diff.noprefix`, `diff.algorithm`) gives a different fingerprint, so the pi chair's `git_commit` is denied (fails closed; pin prefixes/algorithm in both fingerprints). Old `~/.council/pi-policy/<sha>` copies accumulate with no cleanup, uninstall included. pi cannot edit `~/.council` config by design. If a pi reload fails to load the extension, pi starts with no tools at all (built-ins stay off). Process-group cleanup on POSIX misses descendants that start their own session. Step 4 (chair continuity & Pi handoff docs, merged with 4 findings from `20261202-pi-chair-docs-v2` Round 2): Major (`SKILL.md:99, 126`): pre-dispatch and standalone-review checks point to plain `chair status` instead of `chair status --json` + enabled roster + availability. Major (`SKILL.md:14`): claiming the entire workflow applies to Pi with only `CHAIR` changed conflicts with Pi's typed tools (no `git add` in standalone review or source edits; test/commit/merge require confirmation). Minor (`README.md:146`): PowerShell 5.1 walkthrough needs `$LASTEXITCODE` checks after `chair init` and `chair takeover` before launching Pi. Minor (`SKILL.md:165`): `chair cancel` example omits `--dir <dir> --chairman CHAIR --epoch N --user-confirmed`. |
| B-07 | Let the chair take over a worker task | Open | Preserve partial worker changes, record the chair as author, and give cleanup, review, and reconciliation a supported way to handle the takeover. See [task takeover requirements](#task-takeover-requirements). |
| B-08 | Allow reduced review quorum during a member outage | Open | Keep the author out of review, require evidence that the third member is unavailable, and record the reduced quorum. See [reduced quorum requirements](#reduced-quorum-requirements). |
| B-09 | Reconcile metered delegation with original requirements | Partly done | The Windows OpenRouter delegate and spending controls shipped in 0.4.0. Review remaining consent, disclosure and provider controls against the [original requirements](#openrouter-requirements). |
| B-10 | Scope eval-harness re-reviews | Decided | Folded into **Bound review rounds for all changes**: harness code follows the general rule, and for harness code a major is a defect that misgrades a bundled case. [Eval PR](https://github.com/pcbender/council/pull/7) |
| B-11 | Bound review rounds for all changes | Decided | Adopted in `SKILL.md` as **Bounded review rounds**: state the threat model in the first brief; choose the design with the least surface before review; use documentation checks alone for prose-only changes, otherwise run targeted tests while iterating and the full suite once alongside the final review; scope follow-up rounds to confirming the previous findings and to blockers and majors in the changed lines; after two REVISE rounds, ask the user whether to merge with the rest logged or to redesign. Origin: Batch A took five review rounds, each mostly finding edge cases in the previous round's fix. |
| B-12 | Speed up the test suite | Open | The full suite (281 tests) takes about 9 minutes on Windows, mostly Git subprocesses and worktree setup in task and chair tests. Profile it, share fixture repositories across tests, and consider a fast subset for iteration. |
| B-32 | Settle unconfirmed OpenRouter charges from the provider's record | Open | A failed or interrupted reply keeps its whole reservation as `uncertain`: $0.43 was held on 2026-12-16 for about $0.01 of real use. Billing records now list generation IDs. Look up each unsettled one with `GET /api/v1/generation`, replace the reservation with its cost, and keep the reservation when the lookup fails. Store each ID with its reservation as soon as it arrives, so that a relay that dies before settling can be recovered too; today such a reservation stays counted for good. |
| B-35 | Make delegate failures explain themselves | Open | Seen 2026-12-17. (1) Fixed: the OpenRouter relay now names the exception. Its "stream failed" runs came from the worker CLI closing its connection right after a complete answer, which no longer counts as a failure. (2) Open: the Swarm offer runs in an empty read-only folder, and a worker declined because it could not see the repository. Say so in the offer prompt. |
| B-36 | Let Claude models write through Antigravity | Waiting on host support | `--member gemini --model claude-opus-5-5-high` adds a separate quota pool, but both write runs on 2026-12-17 ended as `DENIED` in about 24 seconds: the model called a shell tool, which headless `agy` refuses, even though the brief forbade it. Depends on B-16. Council also records such work under `gemini`; record the model family for reviewer independence. |
| B-37 | Say what a late supervisor launch may have started | Open | Minor from the session wiring review (`council_session_cli.py`, `_supervise_detach`). If `council_process.start` fails late and the supervisor is then stopped, a chair that it already started can survive. The message should advise checking `session status`. |
| B-39 | Finish the supervisor status file's collision handling | Open | Minors from the recovery test review (`council_supervisor.py`). `read_status` does not retry a Windows `PermissionError`, so `session status` can briefly report an unreadable status. `_write_status` leaves its temporary file behind when it is interrupted during a retry. |
| B-40 | Prevent Windows `_file_lock` starvation under concurrent `fsync` load | Open | Seen 2026-12-18 on PR #48 Windows CI (`test_events.EventTest.test_concurrent_processes_append_400_lines`). `_file_lock` (`scripts/council.py`) polls non-blockingly (`msvcrt.LK_NBLCK`) with a flat `0.05` s sleep (~62 ms on Windows timer ticks) and wall-clock `time.time()`, so an active writer releasing and re-acquiring in <1 ms can starve other processes past `council_events._emit`'s 10 s lock timeout across 400 locked `os.fsync()` appends. Switch `_file_lock` to `time.monotonic()` with short jittered backoff, and align `test_events.py`'s `append_group` lock timeout with its 35 s process deadline. |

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

## Recommended execution order

From the Council backlog ranking `20261203-1530-rank-increment1` (chair claude; codex and gemini both participated), run after A-2 ([PR #30](https://github.com/pcbender/council/pull/30)) and A-1 ([PR #31](https://github.com/pcbender/council/pull/31)) merged and opened [increment 1](roadmap.md#increments-after-04-α). It replaces the v0.2.1 ranking (`20261201-1102-rank-backlog`). Work shipped since then and B-10/B-11 (decided) are under [shipped work](#shipped-work-relevant-to-this-backlog). Roadmap items appear where they share the engineering sequence. Ranks are merge priority for ready work; items in different lanes run in parallel.

| Rank | ID | Work item | Rationale and dependencies | Lane / PR |
| ---: | --- | --- | --- | --- |
| 1 | B-04 | Contain processes that outlive a worker run | Increment 1. Gates live outcome scoring and increment 2. Includes the POSIX descendant gap logged in B-06. | 1: own PR |
| 2 | W-001 | Profile Git and fixture overhead (roadmap), pre-change sample | Increment 1. Take the profile before #3 changes fixtures so it has a comparable before sample; finish it with #3's measurements. Feeds the workspace investigation trigger (increment 3). | 2 |
| 3 | B-12 / W-002 | Speed up the test suite | Increment 1. Target the fixtures #2 shows are expensive; split Git-independent from real Git integration tests with fast and full commands. The final gate retains the full suite for changes beyond documentation only (B-11). | 2: own PR |
| 4 | B-02, B-03 | Label or resolve the remaining false VIOLATION sources | Increment 1. B-02: the regression case for test runs that escape the offline guard. B-03: stay fail-closed for increment 1 and label chair-attributable changes in integrity results; downgrade only if attribution can preserve escape detection. | 3: integrity PR |
| 5 | B-13 | Reject a linked `references/` directory at release build time | Gates F-010 and B-20. Start during increment 1 so F-010 is ready when increment 1 closes. | 4: own PR |
| 6 | B-14 | Simplify and harden policy-gate shell parsing | Gates F-010. Modularize the lexer/splitter, keep known checkouts across `if ($?)`, close indirect command/env edge cases, cap parser work, guard `main()`, and verify the helper ships in a packaged install. Reviewed separately from #5. | 4: own PR |
| 7 | B-22 | Capture the baseline for the current skill | Increment 1. Baseline the **current, unchanged** skill, with skill, harness, hosts and models pinned. Stub trials can start early; score the live subset after #1 and #4. Decide B-18 during the run. Archive the baseline before any skill or case edit. | After #1, #4 |
| 8 | F-010 | Trusted-release execution boundary (roadmap) | After #5 and #6. With increment 1 complete, opens increment 2. | Own PR |
| 9 | B-26 | A-2 telemetry follow-ups | Before increment 2 expands the event writer; land evidence-path changes under F-010. | Own PR |
| 10 | B-27 | A-1 report mixed-version follow-up | Decide before mixed-version dogfooding whether coexistence must be supported. If not, verify active publishers use `_replace_file()` and close it without a patch. | Decision |
| 11 | B-17, B-06 (docs), B-01 | Instruction correctness fixes | After #7, re-run affected cases against baseline. Separate REJECT from REVISE, check surviving host instructions and document supported shells. Pi is retired. Keep Pi-specific B-06 notes as history and check shared recovery paths separately. | Docs PR |
| 12 | B-23 | Extend the cases from real Council runs | After #7 archives the original case set. | Own PR |
| 13 | B-24 | Define the review rule for skill changes | Uses #7 and #12 to evaluate acceptance criteria; line and token counts; the pre-PR comparison command. | Own PR |
| 14 | B-06 (code) | Chair continuity correctness | The policy-gate commit/transfer race, ledger compatibility and schema version (align with increment 2's versioned records), the stale `chair reconcile` suggestion, then the remaining nits. Before #16. Disjoint from #15. | Focused PRs |
| 15 | B-07 | Let the chair take over a worker task | Takeover provenance; gates any scheduler (0.9). Validate against #1's task-finish guarantees. | Own PR |
| 16 | B-05 | Automatically hand off an unavailable chair | Decide the headroom threshold and launch-vs-wait behavior first; implement after #14. | Own PR |
| 17 | B-08 | Allow reduced review quorum during a member outage | Design can start anytime; integrate after #15. The reduced quorum must be recorded as its own evidence. | Own PR |
| 18 | B-18 | Choose an invocation policy per host | If not decided during #7. Apply any configuration change after the baseline and before #19. | Decision |
| 19 | B-19 | Improve skill discovery cues | After #18; measured against #7 with #12 and #13. | Own PR |
| 20 | B-20 | Move optional skill instructions into references | After #5, #7 and #16's handoff design. | Own PR |
| 21 | B-21 | Shorten the skill and automate repeatable steps | After #19 and #20; verified with #12 and #13. | Own PR |
| 22 | B-09 | Resolve remaining OpenRouter requirements | Retain the original rank for follow-up work. Confirm per-repo Tier 2 consent and privacy requirements before expanding usage. | Own PR |

Lanes 1–4 run in parallel during increment 1; sequence edits that share runner tests or fixtures. Keep #19–#21 in separate PRs so each effect is measured on its own.

Ranking decisions (see the run's `synthesis.md`): the baseline comes before the instruction fixes (codex; gemini and the chair had proposed the reverse), following the roadmap rule to baseline the current trusted Council before behavior changes; W-001 starts before B-12 (codex); F-010 is scheduled explicitly and B-13/B-14 start during increment 1 (all three); B-27 becomes a decision (gemini, codex).

Waiting and recurring items:
- **B-16 Enable confined test execution for Gemini workers** once Antigravity's per-session allow rules via `agy --settings` can be tested; enable test commands only after verifying both that the intended command runs and that confinement blocks out-of-scope actions.
- **B-15 Recheck Codex and Antigravity adapter flags** after each major host release, before the next live run for that host (including B-22's live subset).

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

Reconciled with the [strategic roadmap](roadmap.md) after the 2026-12-03 factory review (Council run `20261203-factory-vision-review`, owner-approved with amendments). The ranked order above remains the engineering sequence. This table records only the engineering items that gate strategic work, and why.

| Backlog item | Strategic dependency | Why it matters to the factory |
| --- | --- | --- |
| B-04 Contain processes that outlive a worker run | Before increment 2 (live instrumentation) and any scoring of live outcomes | A surviving child process can change a worktree after post-run checks, so live evidence cannot be trusted until it is contained. Not a prerequisite for A-1 (reads existing files) or A-2 (records dispatch facts only). |
| B-12 Speed up the test suite | Merged with W-002 (increment 1) | Splits Git-independent tests from real Git integration tests and provides fast and full commands; produces the fixture half of the W-001 profile. |
| B-22 Capture the baseline for the current skill | Increment 1, before any routing or skill change is evaluated | The baseline against which later process changes are judged. |
| B-02, B-03 False-VIOLATION sources | Before increment 2 scores integrity outcomes | Integrity-validation results must not include known false positives; label or resolve them first. |
| B-07 Let the chair take over a worker task | Before any scheduler or automated takeover (0.9) | Takeover provenance must be recorded before authorship can be learned from. Not a prerequisite for telemetry. |
| B-08 Allow reduced review quorum | Independent of telemetry | Kept separate; when implemented, the reduced quorum must be recorded as its own evidence. |
| B-13, B-14 Packaging and policy-gate hardening | Before F-010 (trusted-release execution boundary) | Policy-gate gaps and silently incomplete release bundles weaken the trusted boundary. They do not gate A-1 or A-2: each of those adds its new module to the installer's release allowlist and verifies a packaged install imports it, within its own change. |

### B-25 Open review findings on the 0.4-α plan

Status: **Resolved**. The A-1 reviewers did not record an explicit confirmation: gemini passed A-1 at epoch 1 (its one minor, the plan's stale "missing events" wording, is fixed), and codex's final round-4 verdict was REVISE on the mixed-version ledger issue now logged as B-27. A-1 merged under a user-approved gate override after the chair handoff. The amendments and the [0.4-α plan](plans/0.4-alpha-evidence.md) merged with findings logged, by the product owner's decision, after two review rounds (run `20261203-factory-amendments-review`: gemini PASS; codex REVISE in round 2). Resolve these in the A-2 and A-1 task briefs, before dispatch, and have the A-1/A-2 reviewers confirm them:

1. ~~**A-1 snapshot:** two identical scans can certify a writer paused mid-publication (a ledgered retry whose new record holds the canonical name while the ledger still assigns it to the old attempt; gate and unledgered writers with no running operation). Require a settled publication boundary for any cross-file claim, or make no cross-file claims.~~ **Resolved by narrowing A-1:** A-1 makes no cross-file claims, so per-file consistency suffices; [factory architecture §5](factory-architecture.md#consistent-report-snapshots) requires a settled publication boundary before any future cross-record claim.
2. ~~**A-1 join keys:** the ledger does not reference overwritten `*.meta.json`, unledgered artifacts carry no dispatch ID, and run plus unit repeats across retries. Keep unprovable legacy matches unresolved.~~ **Resolved by narrowing A-1:** no joins; each record class is reported as stored.
3. ~~**A-1 gate linkage:** `gate.json` records no gate workspace, and `cmd_gate` journals no operation. Report gate decisions independently; defer task linkage to increment 2's versioned gate record.~~ **Resolved by narrowing A-1:** gate decisions are reported per run, labelled "latest gate only; not linked to a task"; task↔gate linkage is `unknown` until increment 2.
4. ~~**A-1 archived records:** the `.before-<op_id>` suffix names the displacing operation, not the producer. Use only an explicit producing-operation reference; otherwise mark provenance unresolved.~~ **Resolved by narrowing A-1:** archived records are inventoried with provenance `unresolved` and excluded from the tables.
5. ~~**A-1 event coverage:** the first recorded event cannot mark the start of coverage, and "any matching event" hides a missing event type or a pending append. Measure coverage per event type from an independent instrumentation boundary, or report it as unknown.~~ **Resolved by narrowing A-1:** event coverage is reported as `unknown`; event tables are never joined with artifact tables.
6. ~~**A-1 review counts:** a ledger review entry is journaled before dispatch and can abort; the ledger's working fingerprint differs from the task record's staged fingerprint. Count journaled review operations, not dispatches, and leave author attribution unknown unless it is provable.~~ **Resolved by narrowing A-1:** journaled review operations are counted by member and status, labelled "journaled, not proof of dispatch"; task↔review linkage is `unknown`.
7. ~~**Publish recovery (production workspaces):** a ref rolled back to its expected old value after a successful, unreceipted publish looks unpublished. Require durable evidence of this attempt's ref transition; otherwise the attempt is indeterminate.~~ **Resolved in the documentation:** the [publish-recovery contract](production-workspaces.md) now requires durable evidence that the update never happened before an attempt counts as *not published*, and adds the crash-after-update-then-rollback test case.
8. ~~**A-2 ignore check:** verify that every telemetry path the writer may create (both lock files and the failure log) is Git-ignored, not only the JSONL file.~~ **Resolved in A-2** (run `20261203-a2-production-events`).
9. ~~**A-2 location:** `home_checkout()` falls back to a linked worktree's root when the Git directory's basename is not `.git`. Resolve the primary checkout from Git worktree metadata, or visibly skip telemetry.~~ **Resolved in A-2**: resolved from `git worktree list`, with a visible skip otherwise.
10. ~~**Minor:** the snapshot text should name the `report` object, not the whole `--json` output, as the byte-identical part.~~ **Resolved in A-1:** the plan and README name the `report` object as the byte-identical part; `generated_at` sits outside it.

The chair's recommended resolution for items 1–6, to narrow A-1 to per-record-class facts with no cross-record linkage, was adopted with the product owner's approval to proceed with A-1. Linkage, first-pass acceptance and event coverage are reported as unknown until increment 2.

### B-26 A-2 telemetry follow-ups

Status: **Open** (minor). These were logged at A-2's final review round under bounded review rounds:

- On POSIX, a directory `fsync` error after the line has already been written and fsynced (seen on some FUSE or network filesystems) is reported as a failure, and a failure record is written for an event that is actually in the log. Suppress errors from the directory fsync once the record is durable.
- The worst-case emission delay is bounded but adds up to about 80 s: up to four 10 s `git` calls, the ignore check, and the events and failure locks for two events. Consider one overall deadline per batch, or skip the failure-log append after an events-lock timeout.
- When `_file_lock` creates `.council/events/`, the parent of that new directory is not fsynced. Fsync new parent directories, or document that this is best effort.

New engineering obligations from the review are tracked as roadmap items rather than duplicated here: durable per-repository production events (A-2), the read-only evidence report (A-1), schema versions on task and gate records (increment 2), the trusted-release execution boundary (F-010) and ADR-001 (F-011).

### B-27 A-1 report follow-ups

Status: **Open** (minor/edge-case). Logged at A-1's round-4 review (`20261203-a1-report`):

- On Windows volumes that advertise POSIX rename support (`FILE_SUPPORTS_POSIX_UNLINK_RENAME`), an older Council process still publishing `chair.json` with `os.replace()` can fail if a newer `council report` holds `chair.json` open concurrently. Once all active Council processes use `_replace_file()` (`FileRenameInfoEx`), this mixed-version window closes; if mixed-version coexistence is needed, gate live ledger reads on a version/writer marker or skip live locked ledgers.

## Shipped work relevant to this backlog

- Branch `claude/session-runtime` made sessions runnable (`council.py session`, `session supervise [--detach]`, a process-backed agent adapter, packaging and approval prompts) and resolved B-33, the quota registry follow-ups from the `registry3` review.
- Branch `claude/ignore-prefetch-refs` resolved B-34: refs that Git's scheduled background fetch moves (`refs/prefetch/`) no longer count as a violation of a worker's run. Every other ref stays strict.
- [PR #6](https://github.com/pcbender/council/pull/6) shipped user-confirmed chair handoff and reconciliation.
- [PR #7](https://github.com/pcbender/council/pull/7) shipped the initial case suite, deterministic validators, installers for safe Markdown references, isolated stub and live runner modes, host trace parsers, and an optional subscription-backed rubric judge.
- [PR #9](https://github.com/pcbender/council/pull/9) shipped provider quota reporting, assignment ranking, and dispatch preflight for confirmed quota exhaustion.
- [PR #10](https://github.com/pcbender/council/pull/10) shipped `rank backlog` consultation mode and hardened Gemini headless dispatch.
- [PR #11](https://github.com/pcbender/council/pull/11) resolved literal Git Bash drive paths such as `/d/...` after `cd` in the Windows commit hook.
- [PR #18](https://github.com/pcbender/council/pull/18) gave workers a fresh ignored `.council/tmp-<id>` directory inside their worktree each round, added pre-dispatch main-checkout warnings, and named changed main-checkout paths on VIOLATION.
- [PR #21](https://github.com/pcbender/council/pull/21) fixed false self-review reports on nested main-checkout reviews using resolved worktrees, diff fingerprints, and main-checkout gate evidence.
- [PR #22](https://github.com/pcbender/council/pull/22) closed the four auth-recovery race gaps (in-transaction required-reviewer check, spawn-time auth timestamps, single-read review diff/fingerprint snapshot, and literal path quoting in printed `chair` commands).
- `cleanup` finishes half-removed worktrees without following links or modifying hard-linked files, unregisters only the target worktree when `.git` is gone or unreadable entries remain, reports undeletable paths without a traceback, scales default review timeouts with diff size (`+30s/KB` over `10 KB`, up to `3x`), and refuses naming the chair in `chair init --reviewers` or `gate --require`.
- Expired subscription logins are detected before dispatch and tracked as untimed blocks separate from quota; routing, `check` and the gate account for them, and provider content-policy refusals report `REFUSED`. In chair-ledgered runs an `AUTH` refusal or failure is recorded as a blocked step that `chair resume` clears after reauthentication (positive evidence, or a recorded `--acknowledge`); the printed `--block` dispatch claims it once, and a task that failed on `AUTH` needs reconciliation first.
- Runs opted in with `chair init --chair-review` let the chair's own model review another member's work from a separate headless session. This keeps one-member outages, such as Gemini quota exhaustion, reviewable without lowering the no-self-review rule. It ends once the chair authors work in the run and at any chair transfer.
- The hook resolves simple Bash and PowerShell assignments in checkout paths for `cd` and `git -C` (including Git Bash `/d/...` mounts on `-C`) and fails closed when the target repository cannot be determined.
