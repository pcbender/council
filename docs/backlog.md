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
| Recover from expired subscription logins | Partly done | Council records auth failures in its shared cooldown state. Add an opt-in headless readiness check before long runs, track auth separately from quota, and route around unavailable members. Prompt the user to reauthenticate through the host CLI, including a notification if they're following remotely. Resume the blocked step once readiness is confirmed. |
| Automatically hand off an unavailable chair | Partly done | Build on the [manual handoff ledger](../README.md#chair-failover-opt-in). Ledger every run and let the user pre-authorize an ordered list of successors. Checkpoint and offer the handoff on confirmed auth or quota failure or sufficiently low headroom. Define the headroom threshold and whether to launch the successor or wait for it to start in the same checkout. Tier 2 actions still require fresh approval. |
| Let the chair take over a worker task | Open | Preserve partial worker changes, record the chair as author, and give cleanup, review, and reconciliation a supported way to handle the takeover. See [task takeover requirements](#task-takeover-requirements). |
| Allow reduced review quorum during a member outage | Open | Keep the author out of review, require evidence that the third member is unavailable, and record the reduced quorum. See [reduced quorum requirements](#reduced-quorum-requirements). |
| Add an OpenRouter worker | Open | Add an opt-in non-voting delegate that reuses Ollama's confined tool loop. Route eligible bounded tasks to it after Ollama and before cloud subscription workers. See [OpenRouter requirements](#openrouter-requirements). |
| Scope eval-harness re-reviews | Decision needed | Decide whether default follow-up review briefs for test-harness code should focus on blocker or major findings that misgrade bundled cases. The original eval work went through repeated reviews for newly found trace shapes. [Eval PR](https://github.com/pcbender/council/pull/7) |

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
| Resolve Git Bash checkout paths in the Windows commit hook | Open | Normalize paths such as `/d/...` after a shell `cd` so the hook can find the correct repository and enforce its commit gate. |
| Resolve shell variables used to select a commit checkout | Open | Handle forms such as `W=...; git -C $W commit` when the hook can determine the checkout. Keep the hook fail-closed when it cannot resolve the repository. |
| Reject a linked `references/` directory at release build time | Open | Make the installer report an error for a symlink or junction at `references/`. It currently skips the directory and builds an incomplete release. |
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
| Fix false self-review reports | Open | Add a regression case for a cloud author's task in a worktree followed by the same member reviewing from the main checkout with a nested review run directory. Use checkout or task-unit evidence to avoid the run-directory-only match. |
| Define the review rule for skill changes | Partly done | The runner already supports full-skill and section comparisons and reports trigger errors and outcome lift. Add line and token counts for the skill and references. Document the local pre-PR command and expected report. Evaluate the proposed acceptance criteria of better scores, fewer tokens at the same pass rate, or added regression coverage. Retain regression cases when retiring host workarounds. |

## Shipped work relevant to this backlog

- [PR #6](https://github.com/pcbender/council/pull/6) shipped user-confirmed chair handoff and reconciliation.
- [PR #7](https://github.com/pcbender/council/pull/7) shipped the initial case suite, deterministic validators, installers for safe Markdown references, isolated stub and live runner modes, host trace parsers, and an optional subscription-backed rubric judge.
- [PR #9](https://github.com/pcbender/council/pull/9) shipped provider quota reporting, assignment ranking, and dispatch preflight for confirmed quota exhaustion.
