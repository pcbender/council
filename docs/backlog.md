# Council project backlog

Outstanding bugs, features, and decisions across Council. Each item describes the work that remains.

## Status guide

| Status | Meaning |
| --- | --- |
| Open | The listed work is outstanding. |
| Partly done | A foundation has shipped and the remaining work is listed here. |
| Decision needed | A product or policy choice comes before implementation. |
| Waiting on host support | An external CLI capability needs to be verified first. |
| Recurring | Revisit when the listed event occurs. |

## Member routing, chair continuity, and review

| Work item | Status | Remaining work |
| --- | --- | --- |
| Close the auth-recovery race gaps | Open | Four documented gaps from the auth-routing and resume reviews: (1) the required-reviewer guard in task admission runs outside the ledger transaction, so a concurrent `gate --require <worker>` can still make the worker a required reviewer; re-check inside `chair_operation`. (2) Runtime auth evidence is dated at `run_member` start, a few seconds before the CLI spawns (local check, Git snapshot, PTY retry), so a user vouch in that window can be overruled; stamp at the actual spawn and per PTY attempt. (3) A review's staged-diff file and its fingerprint come from separate Git reads, so an index that changes and changes back (A to B to A) between them sends the reviewer B under A's fingerprint, including on a resumed review; derive the fingerprint from the captured diff the reviewer receives. (4) Printed `chair` commands (including `chair dispatch`) put the script path and run folder in double quotes, which PowerShell expands, so a folder containing `$` is passed with a different path; render paths with literal quoting per shell. |
| Give workers a git-ignored temp directory | Partly done | Workers now get TMP/TEMP/TMPDIR in a fresh ignored `.council/tmp-<id>` inside their worktree each round, which `cleanup` removes with the worktree. Remaining: a regression case for test runs that escape the offline guard and invoke installed CLIs. |
| Attribute main-checkout changes during a worker run | Partly done | `task` now warns before dispatch and names the changed main-checkout paths in the VIOLATION and task record. The status still fails closed. Remaining decision: whether changes the chair can show were its own (for example, only tool caches or files outside every worker's reach) may downgrade to a warning without weakening escape detection. |
| Make cleanup tolerate a half-removed worktree | Open | On Windows, `cleanup --discard` fails when a process (including the chair's own shell) holds the worktree folder: git unregisters it, the delete fails, and a retry errors "is not a working tree", leaving the folder and `council/*` branch. Finish removal when the worktree is already unregistered. Worker temp folders (`.council/tmp-<id>`) now stay in the worktree until cleanup and can hold read-only files or folders from test fixtures (Git pack files), so clear read-only bits without following links or hard links. |
| Contain processes that outlive a worker run | Open | The plain runner waits only for the worker it started, so a leftover child can keep changing the worktree after the post-run checks. Batch A avoids Council-side deletes in the worktree for this reason. Stop the worker's whole process tree (a Windows job object, a POSIX process group) before the post-run checks. |
| Scale review timeouts and reconsider naming the chair as reviewer | Open | A Codex review of a ~40K diff timed out at the 900s default; scale the review timeout with diff size. A run created with `chair init --reviewers <chair>` locks itself when the chair edits the work (its review no longer counts and the fixed policy can't be met), so salvage needs a new run; document or avoid naming the chair. |
| Automatically hand off an unavailable chair | Partly done | Build on the [manual handoff ledger](../README.md#chair-failover-opt-in). Ledger every run and let the user pre-authorize an ordered list of successors. Checkpoint and offer the handoff on confirmed auth or quota failure or sufficiently low headroom. Define the headroom threshold and whether to launch the successor or wait for it to start in the same checkout. Tier 2 actions still require fresh approval. |
| Let the chair take over a worker task | Open | Preserve partial worker changes, record the chair as author, and give cleanup, review, and reconciliation a supported way to handle the takeover. See [task takeover requirements](#task-takeover-requirements). |
| Allow reduced review quorum during a member outage | Open | Keep the author out of review, require evidence that the third member is unavailable, and record the reduced quorum. See [reduced quorum requirements](#reduced-quorum-requirements). |
| Add an OpenRouter worker | Open | Add an opt-in non-voting delegate that reuses Ollama's confined tool loop. Route eligible bounded tasks to it after Ollama and before cloud subscription workers. See [OpenRouter requirements](#openrouter-requirements). |
| Scope eval-harness re-reviews | Decision needed | Decide whether default follow-up review briefs for test-harness code should focus on blocker or major findings that misgrade bundled cases. The original eval work went through repeated reviews for newly found trace shapes. [Eval PR](https://github.com/pcbender/council/pull/7) |
| Bound review rounds for all changes | Decision needed | Batch A (worker temp folder) took five review rounds, each mostly finding edge cases in the previous round's fix, and running a 9-minute full suite before every round. Proposed rule for `SKILL.md`: state the threat model in the first brief; choose the design with the least surface before review; run targeted tests while iterating and the full suite once alongside the final review; scope follow-up rounds to confirming the previous findings and to blockers and majors in the changed lines; after two rounds, ask the user whether to merge with the rest logged or to redesign. Generalizes the eval-harness item above. |
| Speed up the test suite | Open | The full suite (281 tests) takes about 9 minutes on Windows, mostly Git subprocesses and worktree setup in task and chair tests. Profile it, share fixture repositories across tests, and consider a fast subset for iteration. |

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

- Make enabling the worker a per-repo Tier 2 config change. Configure models by tier and surface readiness in `check`.
- Enforce per-run and per-day spend caps. Record cost in `~/.council/state.json` and read the key only from `OPENROUTER_API_KEY`.
- Confine tools and transmitted repository data to the task's allowed paths, exclude secrets, and support restricting providers to zero data retention.

## Policy gate, release packaging, and host maintenance

| Work item | Status | Remaining work |
| --- | --- | --- |
| Reject a linked `references/` directory at release build time | Open | Make the installer report an error for a symlink or junction at `references/`. It currently skips the directory and builds an incomplete release. |
| Simplify and harden policy-gate shell parsing | Open | Follow-up from shell-variable checkout resolution: split shell lexing and splitting into a helper module (updating installer packaging), keep known checkouts across non-location-changing control flow such as `if ($?)`, fail closed on expanded command words (`$f /dir`), `trap`, and `[Environment]::SetEnvironmentVariable`, cap parser work on pathological inputs, and wrap `evaluate()` in `main()` so unexpected errors ask rather than allow. |
| Recheck Codex and Antigravity adapter flags | Recurring | After a major host release, verify `codex exec --output-last-message` and the Antigravity flags from `agy --help`. Update the adapters or `extra_args` when needed. |
| Enable confined test execution for Gemini workers | Waiting on host support | Recheck whether Antigravity's per-session allow rules via `agy --settings` take effect. If they do, verify confinement before enabling test commands in Gemini task mode. |

## Skill invocation and instructions

| Work item | Status | Remaining work |
| --- | --- | --- |
| Choose an invocation policy per host | Decision needed | Decide whether to keep model invocation enabled across Claude Code, Codex, and Antigravity, or offer a user-invoked-only install option where supported. Preserve the supported explicit invocation forms, including plain `council …` on Antigravity. |
| Improve skill discovery cues | Open | Compare candidate frontmatter descriptions that cover `/council`, `$council`, and plain `council <mode>`. Use trigger evals to check natural Council requests and exclusions for routine single-agent reviews, ordinary delegation, and unrelated Ollama or SDK work. |
| Move optional skill instructions into references | Partly done | Release packaging already supports `references/*.md`. Move detailed chair failover instructions into a reference with a short pointer in `SKILL.md`. Decide whether troubleshooting belongs in a reference or in CLI error messages. |
| Shorten the skill and automate repeatable steps | Open | Use evals to identify instructions that can be removed without a regression. Identify steps the CLI can scaffold or validate, such as run folders and task briefs. Distinguish durable Council rules from host workarounds so the latter can be retested after host upgrades. |

## Skill evaluations

| Work item | Status | Remaining work |
| --- | --- | --- |
| Capture the baseline for the current skill | Open | Run the isolated suite with supported Claude Code, Codex, and Antigravity hosts before tuning `SKILL.md`. Record host and model, trigger and outcome rates, and any invalid or unsupported trials. Use stub mode for the repeatable baseline and a small live smoke subset within the declared call budget. The eval PR lists the baseline as pending. [Eval PR](https://github.com/pcbender/council/pull/7) |
| Extend the cases from real Council runs | Partly done | The initial suite has 20 cases. Add sanitized real examples for underspecified prompts and dogfood failures, including overlapping Ollama calls, broad staging in review mode, and ordinary commits where the optional commit gate is off. |
| Define the review rule for skill changes | Partly done | The runner already supports full-skill and section comparisons and reports trigger errors and outcome lift. Add line and token counts for the skill and references. Document the local pre-PR command and expected report. Evaluate the proposed acceptance criteria of better scores, fewer tokens at the same pass rate, or added regression coverage. Retain regression cases when retiring host workarounds. |

## Recommended execution order

Updated from the v0.2.1 Council backlog ranking (`20261201-1102-rank-backlog`), with Batch A and #3 shipped:

| Rank | Work item | Rationale and dependencies | Batch |
| ---: | --- | --- | --- |
| 1 | Give workers a git-ignored temp directory | Unanimous #1 for eliminating a reproduced false VIOLATION in Codex runs. Foundation shipped in PR #18 (see below); remaining regression case for tests escaping the offline guard is still open. | A |
| 2 | Attribute main-checkout changes during a worker run | Second reproduced false-VIOLATION source in the same task-finish check. Pre-dispatch warning and changed-path reporting shipped in PR #18 (see below); downgrade policy decision remains open. | A |
| 3 | Fix false self-review reports | Shipped (see below). Unblocks #8 and #14. | |
| 4 | Close the auth-recovery race gaps | Review fingerprint and in-transaction reviewer checks first, then spawn-time auth evidence and literal path quoting per shell. Gates #15 and #16. | |
| 5 | Make cleanup tolerate a half-removed worktree | Windows recovery hygiene and read-only temp cleanup; prerequisite for paired takeover cleanup in #14. | B |
| 6 | Scale review timeouts and reconsider naming the chair as reviewer | Scale review timeout with diff size and decide whether to forbid `--reviewers <chair>` or document the lock-in before #16. | B |
| 7 | Scope eval-harness re-reviews | Decision only. Can be settled any time during #3–#6 (or generalized via **Bound review rounds for all changes**), and must land before #11 and #12. | |
| 8 | Capture the baseline for the current skill | Run the stub suite and a budgeted live subset after #1–#3 so trials aren't misgraded. Record invalid or unavailable trials. | |
| 9 | Reject a linked `references/` directory at release build time | Small packaging fix; prevent silently incomplete release bundles before moving more instructions into packaged references in #18. | C |
| 10 | Simplify and harden policy-gate shell parsing | Modularize the shell lexer/splitter (updating installer packaging alongside #9), preserve known checkouts across benign `if ($?)` blocks, close indirect command/env edge cases, and guard `main()`. Review parser changes separately. | C |
| 11 | Extend the cases from real Council runs | Turn the fixed dogfood failures from #1–#6 into sanitized regression cases after #8 so the baseline stays reproducible. | |
| 12 | Define the review rule for skill changes | Use #8 and #11 to evaluate acceptance criteria, document the pre-PR check, and add line and token counts before tuning `SKILL.md`. | |
| 13 | Choose an invocation policy per host | Decision only (can be decided during #8). Resolve model-invoked vs. user-invoked-only policy before tuning discovery cues in #17. | |
| 14 | Let the chair take over a worker task | Close the provenance, gate author inference, and paired-cleanup gap, building on #3 and #5 while preserving review requirements. | |
| 15 | Automatically hand off an unavailable chair | Decisions first: headroom threshold and whether to launch the successor or wait for it. Builds on the manual ledger and closed auth race gaps in #4. | |
| 16 | Allow reduced review quorum during a member outage | Needs #4, #6, and #14 before introducing a recorded reduced-quorum exception. | |
| 17 | Improve skill discovery cues | Needs #13, plus #8, #11, and #12 to verify discovery cues support the policy while excluding unrelated requests. | |
| 18 | Move optional skill instructions into references | Needs the packaging fix in #9, the baseline in #8, and the handoff design from #15 to avoid rework. | |
| 19 | Shorten the skill and automate repeatable steps | Use the expanded eval cases and review rule (#11, #12) to check for regressions after #17 and #18. | |
| 20 | Add an OpenRouter worker | Optional non-voting capacity last; requires per-repo Tier 2 approval, spend caps, secret exclusion, and zero-data-retention controls. | |

Batches: **A** = one PR for the task-finish VIOLATION fixes (foundation shipped in PR #18); **B** = one small PR for run salvage and review resilience; **C** = one PR for the installer and policy gate.

Added after the `20261201-1102-rank-backlog` run (not yet placed in the sequence):
- **Bound review rounds for all changes** (decision needed; generalizes #7 above)
- **Speed up the test suite**
- **Contain processes that outlive a worker run**

Waiting and recurring items:
- **Enable confined test execution for Gemini workers** once Antigravity's per-session allow rules via `agy --settings` are verified and confinement is proven.
- **Recheck Codex and Antigravity adapter flags** after each major host release before the next live run for that host.

## Shipped work relevant to this backlog

- [PR #6](https://github.com/pcbender/council/pull/6) shipped user-confirmed chair handoff and reconciliation.
- [PR #7](https://github.com/pcbender/council/pull/7) shipped the initial case suite, deterministic validators, installers for safe Markdown references, isolated stub and live runner modes, host trace parsers, and an optional subscription-backed rubric judge.
- [PR #9](https://github.com/pcbender/council/pull/9) shipped provider quota reporting, assignment ranking, and dispatch preflight for confirmed quota exhaustion.
- [PR #10](https://github.com/pcbender/council/pull/10) shipped `rank backlog` consultation mode and hardened Gemini headless dispatch.
- [PR #11](https://github.com/pcbender/council/pull/11) resolved literal Git Bash drive paths such as `/d/...` after `cd` in the Windows commit hook.
- [PR #18](https://github.com/pcbender/council/pull/18) gave workers a fresh ignored `.council/tmp-<id>` directory inside their worktree each round, added pre-dispatch main-checkout warnings, and named changed main-checkout paths on VIOLATION.
- Nested main-checkout reviews no longer trigger false self-review reports when a cloud member authored an earlier worktree task; cross-review attribution now uses resolved worktrees, diff fingerprints, and main-checkout gate evidence.
- Expired subscription logins are detected before dispatch and tracked as untimed blocks separate from quota; routing, `check` and the gate account for them, and provider content-policy refusals report `REFUSED`. In chair-ledgered runs an `AUTH` refusal or failure is recorded as a blocked step that `chair resume` clears after reauthentication (positive evidence, or a recorded `--acknowledge`); the printed `--block` dispatch claims it once, and a task that failed on `AUTH` needs reconciliation first.
- Runs opted in with `chair init --chair-review` let the chair's own model review another member's work from a separate headless session. This keeps one-member outages, such as Gemini quota exhaustion, reviewable without lowering the no-self-review rule. It ends once the chair authors work in the run and at any chair transfer.
- The hook resolves simple Bash and PowerShell assignments in checkout paths for `cd` and `git -C` (including Git Bash `/d/...` mounts on `-C`) and fails closed when the target repository cannot be determined.
