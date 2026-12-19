# Council backlog history

> **Archived (2026-12-18):** Historical backlog records extracted from [docs/backlog.md](../backlog.md). See [docs/README.md](../README.md) for current active documentation.

## Decided and resolved items

| ID | Work item | Status | Record |
| --- | --- | --- | --- |
| B-10 | Scope eval-harness re-reviews | Decided | Folded into **Bound review rounds for all changes**: harness code follows the general rule, and for harness code a major is a defect that misgrades a bundled case. [Eval PR](https://github.com/pcbender/council/pull/7) |
| B-11 | Bound review rounds for all changes | Decided | Adopted in `SKILL.md` as **Bounded review rounds**: state the threat model in the first brief; choose the design with the least surface before review; use documentation checks alone for prose-only changes, otherwise run targeted tests while iterating and the full suite once alongside the final review; scope follow-up rounds to confirming the previous findings and to blockers and majors in the changed lines; after two REVISE rounds, ask the user whether to merge with the rest logged or to redesign. Origin: Batch A took five review rounds, each mostly finding edge cases in the previous round's fix. |

### B-25 Open review findings on the 0.4-α plan

Status: **Resolved**. The A-1 reviewers did not record an explicit confirmation: gemini passed A-1 at epoch 1 (its one minor, the plan's stale "missing events" wording, is fixed), and codex's final round-4 verdict was REVISE on the mixed-version ledger issue now logged as B-27. A-1 merged under a user-approved gate override after the chair handoff. The amendments and the [0.4-α plan](0.4-alpha-evidence.md) merged with findings logged, by the product owner's decision, after two review rounds (run `20261203-factory-amendments-review`: gemini PASS; codex REVISE in round 2). Resolve these in the A-2 and A-1 task briefs, before dispatch, and have the A-1/A-2 reviewers confirm them:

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

## Recommended execution order

From the Council backlog ranking `20261203-1530-rank-increment1` (chair claude; codex and gemini both participated), run after A-2 ([PR #30](https://github.com/pcbender/council/pull/30)) and A-1 ([PR #31](https://github.com/pcbender/council/pull/31)) merged and opened [increment 1](../roadmap.md#increments-after-04-α). It replaces the v0.2.1 ranking (`20261201-1102-rank-backlog`). Work shipped since then and B-10/B-11 (decided) are under [shipped work](#shipped-work-relevant-to-this-backlog). Roadmap items appear where they share the engineering sequence. Ranks are merge priority for ready work; items in different lanes run in parallel.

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

## Shipped work relevant to this backlog

- Branch `claude/session-runtime` made sessions runnable (`council.py session`, `session supervise [--detach]`, a process-backed agent adapter, packaging and approval prompts) and resolved B-33, the quota registry follow-ups from the `registry3` review.
- Branch `claude/ignore-prefetch-refs` resolved B-34: refs that Git's scheduled background fetch moves (`refs/prefetch/`) no longer count as a violation of a worker's run. Every other ref stays strict.
- Branch `claude/status-and-events` resolved B-40, Windows `_file_lock` starvation under concurrent `fsync` load: the wait is measured with `time.monotonic()` and polls with a short, jittered backoff (1 to 25 ms) instead of a fixed 50 ms sleep, so that a writer which releases the lock and takes it again within a millisecond no longer starves the others. The concurrent append test waits for the lock up to its own 35 s process deadline; the production timeout is unchanged.
- Branch `claude/supervisor-follow-ups` resolved B-37 and B-39: a failed detached launch says that a chair or work step may have survived and how to check, `session status` reads a status file again when Windows briefly refuses it, and an interrupted status write leaves no temporary file.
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
