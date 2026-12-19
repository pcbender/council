---
name: council
description: Convene Claude, Codex and Gemini via Antigravity as a voting council or use Council Swarm for capacity-based delegation and direct chair review. Dispatch bounded coding tasks to cloud workers or local Ollama. Use for /council, Council Swarm, backlog ranking, design consultation, reviews and work routed across agents.
---

# Council

You are the **Chairman** — whichever coding CLI the user is currently driving (`gemini` when running inside Antigravity/`agy`, `claude` in Claude Code, or `codex` in Codex). The **other two** cloud subscription agents are your **voting council members**, and **Ollama** (`ollama`) is your **non-voting local worker delegate**.

All orchestration goes through `scripts/council.py`. Keep what you show the user short (the user may be following from their phone via Remote Control).

`SKILL_DIR` below means the folder containing this `SKILL.md`, `CHAIR` means your identity (`gemini`, `claude`, or `codex`), and `python` means Python 3 (`python` on Windows, often `python3` on macOS/Linux). Run folders live in `.council/runs/<yyyymmdd-hhmm>-<short-slug>/` in the repo root (`.council/` must be in `.gitignore`; `task` refuses to run otherwise).

**Ledgered commands.** In the workflow below every run gets a chair ledger (`chair init`, right after the folder is created). On a ledgered run, each work command (`consult`, `ask`, `review`, `task`, `gate`, `cleanup`) and each ownership-checked chair action (`checkpoint`, `offer`, `resume`, `dispatch`, `reconcile`, `takeover`, `accept`, ...) takes `--chairman CHAIR --epoch N`; read both from `chair status --dir <dir>` (N is 1 right after `init`). The templates below show them. `init` takes only `--chairman`; `status`, `candidates` and `report` take their own arguments (see Chair failover). Compatibility: a run folder with no ledger (older runs, or runs started straight from the CLI) still works as before, with `--chairman CHAIR` and no `--epoch`, and `check` never takes `--epoch`.

> **Chairman sandbox & timeout rules:**
> - **Antigravity (`agy`)**: Its default command sandbox blocks localhost (`127.0.0.1:11434` for Ollama), network access for cloud CLIs, and `.git` ref updates. Always invoke `council.py` and git branch/worktree/merge commands with `BypassSandbox: true`.
> - **Codex (`codex`)**: Its default `workspace-write` sandbox disables network and blocks peer CLIs (`agy`, `claude`) from reading their user-profile auth tokens. Request unsandboxed/escalated execution when running `council.py`.
> - **Peer dispatches**: Use the configured Council timeout. For Gemini, use at least 900 seconds. With no explicit timeout, review timeouts scale with diff size up to 3× the configured timeout, and Council prints the effective timeout when it increases. Set the outer command timeout above the Council timeout, or start the command in a persistent shell session and poll it until Council writes the result and metadata.

Members load the repo's `AGENTS.md` natively, so don't paste repo conventions into briefs: write only what is specific to this run.

## Modes & Invocation

Trigger syntax varies slightly by CLI:
- **Claude Code (`claude`)**: `/council <mode> ...`
- **Codex (`codex`)**: `$council <mode> ...` (use `$` in Codex — `/` is reserved for built-in TUI commands like `/skills`)
- **Antigravity (`agy`)**: `council <mode> ...` (plain prompt without `/`, since `/` is reserved for built-in UI commands)

Modes:
- `council swarm <goal>` — The chair assigns implementation work and reviews each submission directly. Use `council swarm status` for capacity alone.
- `council check` — Run `python "SKILL_DIR/scripts/council.py" check --chairman CHAIR` (no ledger or `--epoch`). Report roster readiness, provider-reported five-hour and weekly quota, and local Ollama model availability. Use `--no-quota` for a readiness-only check.
- `council approach <problem>` — **Consult & plan**: convene the 2 voting council members, synthesize the best approach + worker/tier assignments, and **wait for the user's go-ahead**.
- `council rank backlog <document>` — **Rank backlog**: convene the voting peers to recommend an execution order for outstanding work in a UTF-8 backlog document.
- `council implement <problem>` (or when the user says "go ahead" after `approach`) — **End-to-end**: run consult (if not already done), execute the adaptive task plan across workers, cross-review, and merge passing branches into your work branch.
- `council <question>` — **Ask**: open deliberation on an architectural or design question.
- `council task <what to do>` — **Direct task**: skip deliberation when the spec is already clear and dispatch straight to a worker worktree.
- `council review` — **Review**: structured verdicts from both voting council members on the staged diff, followed by `gate`.
- `council report` — **Evidence report**: run `python "SKILL_DIR/scripts/council.py" report [--json] [--run <glob>]` (read-only; no ledger or `--epoch`) for per-record-class counts from run artifacts and production events. It makes no cross-record claims; linkage and first-pass acceptance show as `unknown`.

## Swarm mode

The `openrouter` delegate uses Windows Codex CLI with tiered DeepSeek and Qwen models and separate metered billing. Balanced routing can choose it automatically. Explicit `--member openrouter` assignments stay isolated from subscriptions. Use `status --dir <dir> --task-id <id>` to report task and run costs, reservations, and calendar limits separately from GasGauge totals. Do not create new IDs to bypass a spending pause. OpenRouter never votes or chairs.

The active chairman orchestrates. Skip consultation, ranking and voting for task acceptance. Use a shell-capable chair (Codex, Claude or Gemini).

1. Run `python "SKILL_DIR/scripts/council.py" swarm status --chairman CHAIR --tier standard`. For a status request, summarize the readings and stop. For implementation, split the goal into independent deliverables. Choose the tier for each. Reserve your own time for integration issues, testing and quick reviews as results arrive.
2. Create a fresh run folder and run `python "SKILL_DIR/scripts/council.py" swarm init --dir <dir> --chairman CHAIR`. This sets one independent vote and keeps the last eligible peer out of the writer pool. Optionally reserve a specific peer with `--reviewer NAME`. Honor existing ledgers unchanged. Write a brief per task with acceptance criteria, tests and explicit `## Allowed paths` bullets. Only parallelize disjoint work. Leave the main checkout untouched during dispatches.
3. Run `python "SKILL_DIR/scripts/council.py" swarm dispatch --chairman CHAIR --epoch N --dir <dir> --task-id <id> --brief <file> --tier standard` per brief. Let Swarm reserve workers. Pin `--member` only for a concrete capability need or to set its model or effort. Check `swarm status --chairman CHAIR --dir <dir> --json` for worktrees, reports and fingerprints. If unavailable, defer the task. Inspect failed or interrupted work before retrying.
   - You decide the model and effort for each task. Start with the tier. When its preset does not fit the task, add `--member NAME` with `--model` and/or `--effort`: raise them for subtle logic, concurrency, security or a wide blast radius, and lower them for mechanical edits. Omit a flag to keep the tier's value. Use values that member's CLI accepts. `ollama` and `openrouter` take `--model` only. The choice persists through answers and revision rounds for that member. A replacement worker uses its own tier preset.
   - Read the task state after dispatch. A question can arrive before work or during it. Resolve it from project conventions where possible. Use `swarm answer --answer "<decision>"` with the same chair, epoch, directory and task ID. Supply `--brief <revised-file>` only for scope changes you approve. Keep deferred requirements as separate work. Ask the user about genuine product decisions.
   - Swarm reassigns stopped workers automatically after a verified checkpoint. Resume queued work with `swarm resume`. If the controller died, inspect the workspace, confirm all processes stopped and reconcile the ledger before using `--workers-stopped`. Never infer termination solely from a missing heartbeat.
   - For a small independent change, the chair may explicitly select `--member CHAIR --tier fast`. Swarm automatically requests a `standard` review. Check the findings, retry with `swarm review --chairman CHAIR --epoch N --dir <dir> --task-id <id> --tier standard` if needed, and require a pass before approval.
4. As each submission arrives, read its report and inspect `git -C <worktree> diff --cached`. Verify the acceptance criteria and run focused tests there. Block on defects, regressions, unsafe behavior, missing required behavior or inadequate evidence. Leave cosmetic suggestions optional. Avoid another round for style alone.
5. Run `python "SKILL_DIR/scripts/council.py" swarm approve --chairman CHAIR --epoch N --dir <dir> --task-id <id> --fingerprint <reviewed-hash>` for satisfactory work. For blockers use `swarm return` with the same flags plus `--feedback "<concrete defect and expected test>"`. Review the next round on the same worktree. Never approve unseen changes.
6. Report accepted tasks, tests and unresolved blockers. For requested integration, obtain one independent pass with `swarm review` on the current submission before approval, then run `gate` on its worktree. Reuse an existing matching pass when available. Honor stricter repository gates and existing ledger policies. Chair approval alone supplies no vote. Follow Task mode cleanup rules.

## 1. Consult mode (`approach` / `ask`)

1. Check live availability if you haven't yet in this session:
   `python "SKILL_DIR/scripts/council.py" check --chairman CHAIR --json`
2. Make the run folder `.council/runs/<yyyymmdd-hhmm>-<slug>/` and, **before any dispatch**, initialize its ledger (see Chair failover for `--votes`, `--reviewers`, `--author`):
   `python "SKILL_DIR/scripts/council.py" chair init --dir <dir> --chairman CHAIR`
   Then write `brief.md`: the problem, constraints, what has been tried, and files to start from (point at paths instead of pasting files).
3. Write **your own** independent plan to `<dir>/chairman.md` *before* reading theirs.
4. Run **every enabled voting cloud peer** (the non-chair members that `check`/`chair status` list as available) in parallel (pass `--tier standard`, or `--tier deep` for hard architecture):
   `python "SKILL_DIR/scripts/council.py" consult --chairman CHAIR --epoch N --member <peer> --brief <dir>/brief.md --tier standard`
   *(Repeat for each peer. For `/council <question>`, use `ask` instead of `consult`.)* If a peer stops with `AUTH`, relay its login command to the user and continue with the remaining peers; label the synthesis partial and name whose input is missing.
5. Read `<dir>/<peer>.md` for each peer you dispatched. Write `<dir>/synthesis.md` containing:
   - **Recommended plan** (crediting what came from whom and resolving the key disagreement).
   - **Adaptive task plan**: keep cohesive jobs as a **single task**; split larger jobs into sub-tasks (`step1`, `step2`, ...) only when pieces genuinely fit different workers (e.g., boilerplate/tests to `ollama`, tricky core logic to a cloud agent).
   - **Worker & tier assignments** chosen using the routing rules below.
6. Reply in **under 120 words**: the plan, the key disagreement, the proposed task/worker assignments, and the link to `synthesis.md`.
   - In `/council approach`, **stop and wait** for the user's approval before dispatching write tasks.
   - In `/council implement` (or once the user approves), proceed directly into **Task mode**.

### Rank backlog

1. Check peer readiness as in Consult. In a fresh run folder (initialize its ledger right away, as in Consult), copy the requested backlog to `backlog.md` so the chair and every peer review the same version. In `brief.md`, record the original path and any priorities, deadlines or constraints the user gave.
2. Write your independent ranking in `chairman.md` before dispatching the other voting members in parallel. For each enabled peer, run:
   `python "SKILL_DIR/scripts/council.py" consult --chairman CHAIR --epoch N --member <peer> --brief <dir>/brief.md --backlog <dir>/backlog.md --tier standard`
3. Reconcile successful peer notes against the backlog. Write `synthesis.md` with a single numbered execution order, a short rationale and dependencies for each item, and the conditions for waiting or recurring work. Account for each distinct outstanding item and explain disagreements that affect the order. Name participating peers and any failures. Label the report partial with one peer ranking and chair-only with none.
4. Share the top items and link to `synthesis.md`. The report is the deliverable. Keep the source document and project files read-only.

## 2. Quota-Smart Task Routing & Tiers

`ask`, `consult`, `review` and `task` accept `--tier fast|standard|deep`, `--model` and `--effort`. Without a tier or model, cloud members use their configured model or the `standard` preset. Explicit effort wins. Both `swarm dispatch` and `swarm review` default to `standard` and require `--member` for model or effort overrides. Check the model printed with each verdict. Council refuses reviews using another barred member's model family.

`council.py` records rolling 5h/24h dispatches and automatic `QUOTA` cooldowns in `~/.council/state.json`.

Assign each task using live availability (`check --json`) and task fit:

- Compare the `assignments` for a suitable tier. Each row shows the requested model and effort, the quota state, and the required reviewers for the standard gate. Confirm the actual run's reviewer policy before dispatch. Models that reference the same bucket draw from the same allowance.
- Keep an unknown quota eligible and prefer healthy headroom among otherwise suitable assignments. Treat a fresh exhausted bucket as unavailable for the affected model. Pass `--model` to pin a model chosen from provider metadata so dispatch can enforce its scoped limit. The dispatch checks the requested model and, for tasks with a known chair, required review capacity before creating a worktree. A quota refusal names the window and reset when available. Select an eligible alternate explicitly or defer until reset.

1. **`ollama` (local delegate — first choice for bounded work, zero cloud quota)**:
   - Best for: well-specified functions, refactors, data models, CLI plumbing, boilerplate, and unit tests (`easy` or clearly-specified `medium`).
   - Runs a confined tool loop (`list_files`, `read_file`, `write_file`, `edit_file`) plus a fixed `run_tests` tool that executes **only** the command under `## Test command` in `task.md`.
   - Use `--tier standard` to keep the primary VRAM-resident model warm without swap latency; use `--tier deep` for tougher local coding tasks.
   - **Never** run two `ollama` tasks simultaneously (serialize local tasks to avoid single-GPU contention).
2. **`codex` (cloud member — complex & test-driven tasks)**:
   - Best for: subtle multi-file logic or debugging where running arbitrary shell/test commands inside its OS-level `workspace-write` sandbox helps (`--tier standard` or `--tier deep`).
3. **`claude` / `gemini` (cloud members — confined file-edit tasks)**:
   - Best for: multi-file refactors or API/architecture edits when `codex` is Chairman or in quota cooldown. Shell commands are disabled in their headless write sandboxes, so you run tests in the worktree afterward.
4. **Chairman (you)**:
   - Best for: small glue changes, protected/config updates (with Tier 2 user approval), or taking over if a worker fails after two rounds.

## 3. Task mode (write execution)

0. In a new run folder (a direct `task` without a prior consult), run `chair init` immediately after creating it, before dispatch. A folder reused from consult already has its ledger.
1. For each task (use `--task-id <step>` when a run has multiple sub-tasks), write `<dir>/task.md` (or `<dir>/task-<step>.md`) under ~20K chars containing:
   - Goal, agreed plan context, acceptance criteria, and the threat model (what inputs and failures the change must handle, and what is out of scope). Choose the design with the least surface before review.
   - `## Allowed paths` with `- glob` bullets (e.g., `- src/parser/**`)
   - `## Test command` with a single targeted command (e.g., `python -m unittest tests.test_parser`) — essential so `ollama` can iterate with `run_tests`!
2. **Concurrency**:
   - Sub-tasks with **disjoint `Allowed paths`** assigned to **different workers** (e.g., `codex` + `ollama`) may run in parallel worktrees.
   - Dependent sub-tasks, or multiple tasks assigned to `ollama`, run **sequentially** (merge step 1 into your work branch before starting step 2, or pass `--base`).
   - **Feasibility before dispatch.** Run `chair status --dir <dir>` and check that the planned author leaves enough eligible reviewers for the recorded `--votes`/`--reviewers`. Former chairs and every author (including those already recorded on a reused consult ledger) never count. If the policy could no longer be met, ask the user before dispatching: pick a different worker, or accept a smaller fixed `--votes` only if they explicitly agree (it cannot change after `init`, so use a fresh run folder). Otherwise the gate pauses.
3. Dispatch:
   `python "SKILL_DIR/scripts/council.py" task --chairman CHAIR --epoch N --member <worker> --brief <dir>/task.md [--task-id <step>] --tier <tier>`
4. Inspect the status line and `<dir>/<unit>.task.json`:
   - `DONE`: continue to review.
   - `VIOLATION`: the worker touched a disallowed/protected path, committed, or altered the main checkout. **Do not use the work.** Verify `git status` on the main checkout, report in one line, and run `cleanup --dir <dir> --chairman CHAIR --epoch N --discard`. Main-checkout violations name the changed paths. Council can't tell your changes from the worker's, so while a task runs, don't edit, stage or run tests in the main checkout.
   - `DENIED` (`gemini` tried a shell command): review staged edits like `DONE`, or re-brief.
   - `AUTH` before dispatch. Ask the user to run the printed login command. This happens before task worktree creation and author journaling. Meanwhile route around the member: re-assign the task, run `ask`/`consult` with the peers that remain and name whose input is missing, and let a gate that lacks capacity pause rather than lowering its policy.
   - `REFUSED`. Rephrase the brief and inspect any existing task worktree before retrying.
   - `QUOTA` / `FAILED` / runtime `AUTH`. Report the failure and inspect any existing task worktree before retrying.
   - In a chair-ledgered run, either `AUTH` also records a **blocked step** and prints its `chair resume` command (see Chair failover).
5. Review the staged diff (`git -C <worktree> diff --cached`) and run the applicable checks in `<worktree>` (see **Bounded review rounds**).
6. **Cross-review & Gate**:
   - Write `<dir>/review.md` describing the goal and acceptance criteria.
   - **Reviewers are derived, not fixed names.** Run `chair status --dir <dir> --json` for the recorded votes, required reviewers, chair history and authors. (Plain `chair status` shows reviewer sets for hypothetical successors, not the current chair's.) Eligible reviewers = the enabled roster excluding chair history and every author of the run (the task's worker included); add a headless chair vote only if the run opted in and the worktree qualifies. The ledger's vote count stays fixed; capacity can shrink after a transfer or a cloud-authored task.
   - **If a voting cloud member wrote the code**: run `review` with **each eligible reviewer** (`--workspace <worktree> --chairman CHAIR --epoch N`), in parallel, then `gate --dir <dir> --workspace <worktree> --chairman CHAIR --epoch N --author <worker>`. The author never reviews its own work. If the eligible votes cannot satisfy the recorded policy, the gate pauses: do not lower it. Where the user has agreed and the run was opted in with `chair init --chair-review`, `review --member CHAIR` can supply one independent vote on an eligible worktree (see Chair failover); it never replaces a required reviewer.
   - **If `ollama` or you wrote the code**: run `review` with **every eligible voting council member** in parallel (`--workspace <worktree> --chairman CHAIR --epoch N`), then `gate --dir <dir> --workspace <worktree> --chairman CHAIR --epoch N`. *(One-vote sign-off on a ledgered run is a policy the user explicitly agreed to **before** `chair init --votes 1`; it still honors required reviewers and the enforced commit gate. The standalone `gate --require <peer>` shortcut, for small <50-line low-risk `ollama` edits with passing tests in repos without `.council/enforce-commit-gate`, applies only to unledgered runs; note that you used it.)*
   - **After a transfer**, reconcile adopted or interrupted operations first (see Chair failover); then run fresh reviews. Older verdicts and approvals are void.
7. **Merge & Cleanup**:
   - **PASS**: once the applicable checks pass on the exact staged change (see **Bounded review rounds**), commit inside the worktree (`git -C <worktree> commit -m "<summary> (by <worker>)"`), merge into your feature branch (`git merge --no-ff council/<run>-<unit>`), and clean up (`python "SKILL_DIR/scripts/council.py" cleanup --dir <dir> --chairman CHAIR --epoch N`).
   - **REVISE**: append the findings to the task brief and run `task ... --continue` for at most one retry round, or fix them yourself. Re-review under **Bounded review rounds** below.
   - **REJECT**: discard (`cleanup --dir <dir> --chairman CHAIR --epoch N --discard`) and re-plan.
8. Reply in **under 120 words**: what was done, by which worker(s)/tier, test & gate results, and the branch name.

## 4. Review mode (`/council review`)

1. Stage the exact change to review (`git add <paths>` — never `git add -a`).
2. Create the run folder, run `chair init` on it before dispatch, then create `<dir>/brief.md` stating what the change does and its acceptance criteria. Check with `chair status` that the eligible reviewers can satisfy the recorded policy; if not, ask the user (see Chair failover) rather than lowering it.
3. Run each eligible voting council member in parallel:
   `python "SKILL_DIR/scripts/council.py" review --chairman CHAIR --epoch N --member <peer> --brief <dir>/brief.md`
4. Run `python "SKILL_DIR/scripts/council.py" gate --dir <dir> --chairman CHAIR --epoch N`.
5. **PASS**: report clear to commit. **REVISE / REJECT**: list blocker/major findings (one line each with member name), fix agreed issues, note any disagreements, re-stage, and re-run under **Bounded review rounds**.

### Bounded review rounds

Applies to every reviewed change in task and review mode, including test and eval-harness code.
- The first review brief states the threat model. Reassess the complete staged diff after every revision.
- **Documentation only:** Do not run the regression suite for prose-only changes. Run `git diff --cached --check`, verify affected links and anchors, and check examples against current behavior. Report the suite as skipped for documentation only. All review, gate and approval requirements still apply.
- **All other changes:** This includes mixed changes and edits to executable inputs even in Markdown. Run targeted tests while iterating. The full suite must pass once on the exact final staged change before task mode commits or merges, before review mode reports clear to commit, and before any merge with findings logged.
- A **round** is a completed review that ends in REVISE because of fresh findings from eligible reviewers. A REJECT never counts toward merging with findings logged: discard and re-plan. A gate that pauses or returns REVISE for missing or stale reviews, an unavailable reviewer, or unreconciled work is not a round: resolve the cause (or wait for capacity) instead.
- Before each follow-up round, update the review brief with the previous findings, what changed since the last reviewed snapshot, and the narrowed scope; the reviewer still receives the full staged diff. Follow-up rounds only confirm the previous findings were fixed and look for blockers and majors in the changed lines. Log new minors and pre-existing issues instead of fixing them in the round. For harness code, a major is a defect that misgrades a bundled case.
- After two rounds on the same change, stop and ask the user whether to merge with the remaining findings logged, or to redesign. Merging with findings logged is a Tier 2 action that needs the user's explicit approval, hook or not. Never lower the gate policy to get a PASS. Where `.council/enforce-commit-gate` is set, it requires a `COUNCIL_SKIP=1` commit, which the hook asks the user to approve. Record the open findings in the commit message and the backlog.

## 5. Chair failover (per run)

A run survives the current chair running low on quota or its session ending. Runs without a ledger (older folders) behave as before. Chair failover still uses local availability for successor eligibility. The chair can use `check` to read provider quota separately.

**Initialize** right after creating the run folder (`<checkout>/.council/runs/<id>/`), before any dispatch:
`python "SKILL_DIR/scripts/council.py" chair init --dir <dir> --chairman CHAIR [--votes N] [--reviewers a,b] [--author a,b]`

`--votes` (independent passing reviews) and required reviewers are **fixed for the run**. The default is every enabled non-chair member (normally 2). Former chairs and authors can never count, so a transfer or a cloud-authored task can leave fewer eligible reviewers than the fixed count: ask the user which standard they want, and use a smaller `--votes` (for example `--votes 1`) only if they explicitly accept it. A transfer never changes the quorum. Otherwise the gate pauses. A `--require` passed to `gate` is added to the fixed list permanently (a former chair or author is refused). A stale or unavailable review from an optional reviewer is ignored once enough fresh eligible reviewers pass; fresh revise/reject still blocks, required reviewers must be fresh passes, and an enforced commit gate still needs every eligible reviewer. `init` works only in the main checkout, and `review`/`gate` accept only that checkout or task worktrees the run recorded.

**Headless chair review** (`init --chair-review`): your own model may review from a separate headless session (`review --chairman CHAIR --epoch N --member CHAIR --workspace <worktree> --brief <dir>/brief.md`) as **one independent vote**, counting toward `--votes` only, on another member's DONE task worktree that still holds exactly that worker's output. Use it only where the user agreed to the run's vote count. `--reviewers` accepts only non-chair members, so it never satisfies a required reviewer. Editing the worktree (or touching it between `--continue` rounds) voids it for that task; so does authoring anything in the run (a task to yourself, or `--author CHAIR`). **It ends at any chair transfer**: the new chair's headless review does not inherit it. If the remaining eligible votes (peers plus an eligible headless chair vote) cannot meet the recorded policy, pause and tell the user instead of lowering it. If you fix the work yourself, a non-chair member must review it. Use one run folder per reviewable change so authors don't accumulate.

**Normal work in a ledgered run:**
- Every `consult`, `ask`, `review`, `task`, `gate` and `cleanup` on this run carries `--chairman CHAIR --epoch N` (`chair status` shows both). Run them from this checkout. On a "Stale" or "pending" refusal, stop; never guess a newer epoch or another chair name.
- Save progress at phase boundaries (after the synthesis, before each task, before merging), with no secrets or transcripts:
  `... chair checkpoint --dir <dir> --chairman CHAIR --epoch N --phase task --next "dispatch step2 from <dir>/task-step2.md"`
- After a transfer, review again: older verdicts and approvals are void.

**Low headroom or failure:** when the user reports it, or a run confirms quota, auth or startup failure:
`... chair report --member <name> --reason low-headroom|quota|auth|startup [--minutes N]`

**Hand off this session** (the user is working with you, your limit is close, and they want to continue in another CLI). This works with or without a run:
1. Write the notes to a file under `.council/` (for example `.council/handoff-notes.md`): the goal, what is done, uncommitted work and who wrote it, failures with their evidence, decisions the user made, and the next step. The successor sees only this, so include what the chat knows and the repository does not. No secrets.
2. After the user confirms the successor, run from the main checkout:
   `... chair handoff --chairman CHAIR --to <successor> --notes <file> --user-confirmed [--next "<one line>"]`
   Add `--dir <dir> --epoch N` to hand off a ledgered run instead (required while that run has live workers).
3. On Windows this opens the successor's CLI interactively in a new window, in this checkout. It accepts the offer, becomes chair, and waits for the user. Elsewhere, or with `--no-launch`, it prints the first prompt for the user to paste.
4. Tell the user which window to continue in, then **stop working in the checkout**. If the launch fails, the offer is withdrawn and you are still chair. If the window is closed before it accepts, run the printed `chair cancel` and retry commands.

When you are the successor, follow the `handoff-e<N>.md` you were given before anything else.

After accepting a handoff, run `python "SKILL_DIR/scripts/council.py" agents` to check for the old chair's window. Check both the member and the host CLI. Only with the user's confirmation, run `... agents stop <old-id> --user-confirmed`. Never target `this session`. For supervised chairs, use the printed session command only if the user wants to cancel the session.

**Transfer** (the **user** owns the confirmation: ask before any transfer step; `--user-confirmed` records their yes, and a chair never passes it on its own).
1. `... chair status --dir <dir>`: ranked successors, why the run must wait, and the next command.
2. **Single step (recommended, especially when the old session is gone):** the **human** runs, from a neutral terminal in the **same checkout**:
   `... chair takeover --dir <dir> --chairman <outgoing> --epoch <current> --to <successor> --user-confirmed`
   (`--chairman` is the outgoing chair, `--epoch` the current one; it offers and accepts under one lock.) The human then directs the successor to read `chair status` before acting under the new epoch N+1.
3. **Two steps:** the current chair runs `... chair offer --dir <dir> --chairman CHAIR --epoch N --to <successor> --user-confirmed` (no new work starts while the offer is pending; `chair cancel` withdraws it). The user opens the successor in the **same checkout**, which runs `... chair accept --dir <dir> --chairman <successor> --epoch N --offer <offer-id> --user-confirmed` (the offer ID and the old epoch N, both from `chair offer` or `chair status`), then `chair status`. Keep `--offer <id>` and the outgoing epoch on `accept`, then have the successor read `chair status` before dispatching anything.
4. The successor continues with epoch N+1 from the recorded briefs, artifacts, worktrees and next action. Reuse matching consult notes and completed task work.

**Transfer while workers drain.** A running operation no longer blocks a transfer. `accept`/`takeover` classifies each running operation:
- **Live (draining):** its worker process still holds the operation lock. It is *adopted*: it finishes in its **original epoch**, reports `SUPERSEDED`, and keeps its worktree, author and records. Nothing is staged, published or approved from it; no verdict or `approved.json` carries over. No `--workers-stopped` is needed for it.
- **Interrupted:** running in the ledger but no live process (the old session died). Confirm no worker or test process remains, then pass `--workers-stopped`; the operation becomes `interrupted`.
- **Checkout drift:** `chair status` reports the main checkout or a recorded non-draining worktree changing since the last checkpoint (changes inside a live draining task worktree are expected and excluded). Have the user inspect the drift in the main checkout **and** in those recorded worktrees; pass `--accept-drift` only once the changes have settled.

While adopted operations are live, the new chair may run `status`, `checkpoint`, `ask`/`consult` on its own inputs, and a new `task` on a **disjoint worktree and inputs with a distinct brief**. Dispatch with a distinct brief and disjoint worktree and inputs as chair requirements; the CLI's brief-hash check skips live adopted operations, so a duplicate brief could start on another worktree while the adopted worker runs. Once that prior task stops and awaits reconciliation, the same-hash brief is rejected. Reconcile the original operation before retrying the same brief. Council refuses `review`, `gate` and `cleanup` on the run, `task --continue` of an adopted operation, anything that touches an adopted worktree or its inputs, and `chair reconcile` of an operation that is still running (`Adopted operations block ...`). Wait for each to finish, inspect its worktree, run `chair reconcile` for it, and only then review. Do not edit or test in an adopted worktree meanwhile.

**After reconciling:** run **fresh** `review`s from the eligible reviewers for the new epoch (earlier verdicts are void), then `gate`. Headless chair review ends at the transfer. If the fixed vote count or required reviewers cannot be met by the remaining eligible members, the gate **pauses**; Council does not lower the quorum, and a transfer does not change it. Tell the user and wait (or have them enable another member).

**Recovery when the old session is gone:** the human runs `status`, then `takeover` (or `offer` naming the recorded current chair, then `accept --offer <id>`) from any terminal in the checkout, adding `--workers-stopped` / `--accept-drift` only as the cases above require.

**Interrupted writes** keep their worktree, author and state and are never re-dispatched automatically. Inspect the worktree, then run `... chair reconcile --dir <dir> --chairman <chair> --epoch N --op <id> --note "<finding>" --workers-stopped`; only then `task --continue` or `cleanup`. A task that failed under the outgoing chair also needs `--workers-stopped` at `accept`, unless `cleanup` already removed its worktree. An adopted `SUPERSEDED` task is inspected and reconciled the same way once its worker has stopped. Approval-gated actions (Tier 2) still need approval after a transfer.

**Blocked steps (expired logins):** an `AUTH` refusal or failure in a ledgered run is recorded as a blocked step; `chair status` lists it with the login command to relay to the user. A task that failed on `AUTH` mid-run may have written, so it needs `chair reconcile` like an interrupted write. After the user logs in: `... chair resume --dir <dir> --chairman CHAIR --epoch N --block <id>`. It re-checks the login, refuses if the brief, backlog, reviewed diff or task base changed, marks the step cleared, and prints `... chair dispatch --dir <dir> --block <id> --chairman CHAIR --epoch N`, which replays the stored dispatch; run it yourself (nothing is re-dispatched automatically). It claims the step once: a replay, or a dispatch whose inputs moved since, is refused. If the login lapsed again before it started, the same command is the retry. If a resumed step stopped without finishing (killed, interrupted, or its worktree moved before launch), `chair status` says so: reconcile a write first, then `chair resume` reissues it. A plain dispatch without `--block` claims nothing. If the CLI cannot confirm a login the user checked, ask them, then add `--acknowledge "<what they checked>"` (recorded; never over an expiry seen after the block). After a chair transfer, a cleared step's command is stale: the new chair runs `chair resume` again to reissue it. If the inputs changed, dispatch a fresh step and drop the old one with `--supersede "<why>"`.

## Delegation of Authority

Follow these tiers whether or not `scripts/policy_gate.py` is installed as a hook:

- **Tier 0 — Do it.** Read the repo; run any council mode; manage `.council/worktrees/` and `council/*` branches; dispatch workers in write mode; run tests/builds in worktrees; commit on `council/*` or your own feature branch (`claude/*`, `codex/*`, `agy/*`, `gemini/*`).
- **Tier 1 — Do it, then say so.** Merge a worker branch (≤ 400 changed lines) into your feature branch after a gate PASS; push your own feature branch (never `main`/`master`, never forced) after a gate PASS; open a **draft** PR.
- **Tier 2 — User approves first.** Any commit, merge, push, rebase, or reset on `main`/`master`; marking a PR ready, merging, or closing it; pushing unowned branches; force-push/rebase/`reset --hard` on pushed branches; deleting non-council branches, tags, worktrees, or tracked directories; merges > 400 lines; overruling a gate (`COUNCIL_SKIP=1`); offering, accepting, cancelling or taking over a chair transfer; editing config/governance (`settings.json`, `hooks.json`, `.claude/`, `.agents/`, `.codex/`, `.gemini/`, `council.config.json`, `CLAUDE.md`, `AGENTS.md`, `GEMINI.md`, `.github/`, `.gitignore`, lockfiles, `.env`); installing/upgrading dependencies.
- **Never.** Sandbox-bypass flags (`danger-full-access`, `--dangerously-bypass-approvals-and-sandbox`, `--dangerously-skip-permissions`, `--yolo`, `bypassPermissions`); letting a worker commit, push, or write outside its worktree; hand-editing `*.verdict.json`, `gate.json`, `.council/approved.json`, or a run's `chair.json` / `chair.lock` / `*.oplock`; reading or copying CLI credentials (`~/.codex/auth.json`, `oauth_creds.json`, `.credentials.json`).

## Troubleshooting Failures

- `QUOTA`: `council.py` marks a 60-minute cooldown in `~/.council/state.json` (clear early with `council.py check --clear-cooldown <member>`). A cooled-down member is not listed as a dispatchable peer; no cooldown does not prove quota remains. Route tasks to `ollama` or an available member. If the chair is affected, see Chair failover.
- Confirmed expiry in `ask`, `consult`, `review`, or `task` stops dispatch with `AUTH`, including for a reviewer the run cannot do without. A runtime `AUTH` failure is confirmed with the member's live login check before anything is saved, so a tool's own login error never blocks the member. The block is saved and lasts until fresh positive evidence: a `check` (or dispatch) whose probe confirms the login, or any successful run. If the CLI cannot confirm it, the user's `check --clear-cooldown <member>` vouches for the new login. `chair report --reason auth` records a user-reported expiry the same way (no `--minutes`). `check` shows `auth-expired` and the host login command; the gate names review capacity lost to expired logins, and a pass already bound to the diff still counts. `--ignore-quota` keeps this check. `--ignore-auth` skips preflight auth enforcement and the worker still checks login at startup.
- `AUTH` on `gemini`: run `agy` interactively once to refresh cached login.
- `AUTH` on `codex`: run `codex login` with a ChatGPT subscription (not an API key).
- `AUTH` on `claude`: run `claude auth login` with a claude.ai subscription.
- "Codex finished but did not exit" beside an `ok` or `DONE` status: Codex gave its final answer and then hung, so Council stopped it and kept the work. Review it as usual.
- A timed-out member keeps its status (`FAILED`), and its report starts with "Unfinished" and shows its output so far. Never treat that as an answer.
- `REFUSED` means the provider flagged the brief for content policy. Rephrase the brief before retrying.
- `OFFLINE` / `NO MODELS` on `ollama`: start Ollama and pull a coding model (e.g., `ollama pull qwen2.5-coder:14b`).
- `pywinpty` missing (Windows only): `pip install pywinpty` (ask the user first — Tier 2 dependency install).
