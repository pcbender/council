# Council Skill Evals & Authoring Backlog

Distilled from Philipp Schmid's talk *"Don't Ship Skills Without Evals"* (AI Engineer World's Fair 2026; local scratch notes in `tmp/Don't Ship Skills Without Evals.md`), mapped onto Council's codebase so each item carries enough repository context, constraints, and open decisions to turn into an implementation plan.

---

## 1. Triggering, Invocation Mode & Frontmatter Boundaries

- [ ] **Decide model-invoked vs. user-invoked posture per host CLI**
  - **Talk takeaway:** Routine developer workflows invoked intentionally (e.g., `/commit`) can set `disable-model-invocation: true` in frontmatter to pay zero ambient token cost on non-skill turns, whereas autonomous routing requires model-invoked frontmatter.
  - **Council context:** Council spans three hosts (`SKILL.md` lines 20–26; `scripts/council_install.py` lines 22–26) with asymmetric invocation:
    - Claude Code (`claude`): `/council <mode> ...`
    - Codex (`codex`): `$council <mode> ...` (`/` is reserved for built-in TUI commands)
    - Antigravity (`agy`): plain-text `council <mode> ...` or natural-language requests (`/` is reserved for built-in UI slash commands)
  - **Planning inputs:** Decide whether Council stays model-invoked across all three hosts (so natural prompts like *"get a second opinion from the council"* and plain `council ...` in `agy` work everywhere), or whether `scripts/council_install.py` should support an optional host-specific user-invoked-only mode where supported without breaking `agy` or `$council`.

- [ ] **Rewrite `SKILL.md` frontmatter `description` with explicit positive cues and negative boundaries**
  - **Talk takeaway:** Over 50% of skill failures happen at discovery. Frontmatter sits in context on *every* turn (~100–200 token budget) and must state **what**, **when**, and **when NOT to fire** to prevent keyword hijacking.
  - **Council context:** Current `description` in `SKILL.md` (lines 1–4) mentions `/council`, *"second opinion on a design"*, *"review"*, and *"Ollama"*, but omits `$council` (Codex) and plain `council <mode>` (`agy`), and defines **no negative boundaries**. Broad terms risk false-positive activation on ordinary single-agent code reviews, native `/swarm` or subagent delegation, or application code that happens to integrate with Ollama/Claude/Gemini SDKs (including edits inside the `council` repo itself).
  - **Planning inputs:** Draft 2–3 candidate descriptions (~80–140 tokens) covering `/council`, `$council`, `council <check|approach|implement|task|review>`, and explicit exclusions (*"Do NOT trigger for routine single-agent code reviews, normal subagent tasks, or coding tasks that merely mention Ollama/LLM APIs unless multi-agent council deliberation, review gating, or council worker dispatch is requested"*), then select the winner via trigger evals.

---

## 2. Progressive Disclosure, Layering & No-Op Pruning (`SKILL.md`)

- [ ] **Extract opt-in and error-only sections of `SKILL.md` into Layer-3 `references/` files**
  - **Talk takeaway:** Keep Layer 2 (`SKILL.md` body) lean so reasoning tokens aren't burned on instructions irrelevant to the current run; move conditional deep-dives into Layer-3 reference files loaded on demand.
  - **Council context:** `SKILL.md` is 151 lines (within the <200–500 line sweet spot), *but* every simple `council check` or `council ask` currently loads:
    - **Section 5: Chair failover** (`SKILL.md` lines 108–134): 27 dense lines on epochs, `offer`/`accept`, drift flags, and `reconcile` that unledgered runs never touch.
    - **Troubleshooting Failures** (`SKILL.md` lines 144–151): only needed when `check` or a run hits `QUOTA`, `AUTH`, `OFFLINE`, or missing `pywinpty`.
  - **Planning inputs:**
    - Move Chair Failover details into `references/chair-failover.md` (leaving a concise summary + when-to-read directive in `SKILL.md`) and decide whether Troubleshooting belongs in `references/troubleshooting.md` or directly in `scripts/council.py` error output.
    - **Packaging dependency:** `scripts/council_install.py` (`RELEASE_FILES` at lines 37–38 and `_unpack_release` at lines 152–166) strictly allowlists packaged files and `scripts/*.py`. Adding `references/*.md` requires updating `_release_files`, `_copy_release`, and `_unpack_release` (plus tests in `tests/test_distribution.py`).

- [ ] **Audit `SKILL.md` for behavioral no-ops, passive prose, and scriptable steps**
  - **Talk takeaway:** Replace passive explanations with active directives; move invariant procedural mechanics into scripts ("set the right level of freedom"); run Matt Pocock's **No-Op Test** (delete an instruction — if eval scores don't drop, keep it deleted to save tokens).
  - **Council context:**
    - Check whether invariant boilerplate in Consult/Task/Review modes (`SKILL.md` lines 35–107) — such as creating `.council/runs/<yyyymmdd-hhmm>-<slug>/`, scaffolding `task.md` headers (`## Allowed paths`, `## Test command`), or emitting next-step commands (like `chair status` already does in `scripts/council.py` line 1913) — can be assisted or validated by `council.py` rather than reconstructed in tokens.
    - Tag each block of `SKILL.md` as either **Preference** (durable Council protocol: independent `chairman.md` before `consult`, ≤120-word mobile summary, fail-closed gate, Tier 0–2 authority) or **Capability workaround** (temporary CLI quirks: `agy` `BypassSandbox: true` and `DENIED` shell behavior, Codex `--timeout` floor in `SKILL.md` lines 14–17) so capability workarounds can later be ablation-tested for retirement.

---

## 3. Co-Located Eval Dataset (`evals/`) & Trace Mining

- [ ] **Mine `.council/runs/` and local CLI trajectories to seed an initial 15–25 case eval suite**
  - **Talk takeaway:** Co-locate evals beside the skill (`evals/`), start small (10–20 prompts: ~5+ happy-path, ~5+ negative, plus real user/production traces, including short/underspecified prompts), and grow from real bugs.
  - **Council context:** Local `.council/runs/` history (and contributor CLI logs) captures real briefs, synthesis outputs, task prompts, and historical failure modes (e.g., short Codex timeouts, sandbox blocks, policy gate edge cases).
  - **Planning inputs:**
    - Store cases in stdlib-friendly JSON (`evals/cases.json`) to preserve Council's zero-dependency Python 3.9+ requirement (`README.md` line 28).
    - Keep `evals/` **excluded** from `RELEASE_FILES` in `scripts/council_install.py` so end-user installs in `~/.council/app/` stay minimal.
    - Cover four case buckets:
      1. **Explicit & natural positive triggers** across all modes: `check`, `approach` (must stop before writes), `ask`, `implement`, `task` (both `ollama` and cloud worker), `review`, and `chair` handoff.
      2. **Underspecified prompts** (e.g., *"have the other AIs sanity-check my staged changes"*, *"offload writing unit tests for parser.py to my local model"*).
      3. **Negative triggers (`should_trigger: false`)** (e.g., *"fix the off-by-one bug in `parser.py`"*, *"review this function for readability"* with no multi-agent cue, *"add an Ollama healthcheck endpoint to `server.py`"* where "Ollama" is application domain code, *"commit my staged changes"* in a repo without `.council/enforce-commit-gate`).
      4. **Regression cases from dogfood failures** (e.g., Codex passing `--timeout 150`, Chairman reading peer consult outputs *before* writing `chairman.md`, running two `ollama` tasks in parallel, or running `git add -A` in review mode).

---

## 4. Isolated Eval Harness & Quota-Safe Execution Modes

- [ ] **Build a clean-room workspace & skill-toggle runner (`scripts/eval_skill.py` or `evals/runner.py`)**
  - **Talk takeaway:** Isolate every run in a fresh workspace so agents cannot "cheat" by discovering prior `.council/runs/` artifacts, git history, or `./SKILL.md` in the repo root; run **3–6 trials per case** to handle nondeterminism.
  - **Council context & traps to design around:**
    - **Self-referential repo trap:** Running evals inside the `council` repo lets the agent see `./SKILL.md` in CWD even when the skill isn't triggered. Each trial must execute inside a fresh `tempfile` git repo seeded with small fixture files, `.council/` in `.gitignore`, and optional staged diffs (for `review` cases).
    - **Auth vs. skill isolation:** Headless CLIs (`claude`, `codex`, `agy`) require real user-profile subscription logins (`scripts/council.py` lines 480–563) and `scrubbed_env()` blocks metered API keys (`scripts/council.py` lines 65–80). Plan how `--with-vs-without-skills` toggles skill visibility cleanly per harness without breaking subscription auth (e.g., isolated skill dir flags/configs, temporary install swap with restore guard, or junctioning auth into a temp home via `council.py install --home`).
    - **Quota cost control (Stubbed `council.py` shim vs. Live E2E):** 20 cases × 3 harnesses × 3–5 trials × 2 (ablation) = 360–600 runs; dispatching real nested peer CLIs on every Chairman run would exhaust 5-hour subscription quotas immediately. Design a **two-mode runner**:
      1. **`--mode stub` (default fast loop):** Real Chairman CLI (`claude`, `codex`, or `agy`) runs with real `SKILL.md`, while a shim/env mode in `council.py` records every subcommand invocation + timestamp + workspace state to `eval_trace.jsonl` and returns deterministic canned member outputs/verdicts (`DONE`, `QUOTA`, `REVISE`, `PASS`).
      2. **`--mode live` (smoke suite):** Runs a small tagged subset (2–3 cases, `--runs 3`) against real peer CLIs and local `ollama`.

- [ ] **Support multi-harness Chairman execution & trace extraction (`claude` × `codex` × `agy`)**
  - **Talk takeaway:** Reliability belongs to `{task × skill × model × harness × environment}`; evaluating in one CLI does not prove the skill works in another.
  - **Council context:** `scripts/council.py` (lines 477–600) already has headless read/write adapters for `codex`, `claude`, and `agy` as *members*, whereas evaluating a CLI **acting as Chairman** requires letting it load skills and invoke `python .../council.py`.
  - **Planning inputs:** Define exact headless Chairman flags and structured trace/tool-call extraction per CLI (e.g., `claude -p --output-format json/stream-json`, `codex exec --json`, `agy --print` + transcript inspection) so the harness reliably detects `skill_read: bool` across all three CLIs.

---

## 5. Deterministic Validators & Qualitative Rubric Judges

- [ ] **Implement fast deterministic validators separating trigger diagnostics from outcome checks**
  - **Talk takeaway:** Keep `trigger_pass` (`skill_read == should_trigger`) separate from `output_pass` (a diagnostic, not a path straitjacket — loading the skill on a later turn or succeeding via an unexpected valid sequence is fine). Make ~90% of checks zero-cost regex/state assertions rather than LLM calls.
  - **Council context — concrete outcome checks to register:**
    - `trigger`: `SKILL.md` read matches `should_trigger` (reported separately from task outcome).
    - `consult_independence`: `chairman.md` mtime / trace event strictly precedes `council.py consult` invocation (`SKILL.md` lines 40–44).
    - `approach_stops_for_approval`: In `approach` mode, `synthesis.md` exists, no `council.py task` ran, and working tree has zero source edits (`SKILL.md` line 50).
    - `reply_conciseness`: Final Chairman response is ≤ 120 words (`SKILL.md` lines 49, 96) and links/names `synthesis.md` where required.
    - `task_brief_contract`: Generated `task.md` contains `## Allowed paths` bullets and a single `## Test command` when targeting `ollama` (`SKILL.md` lines 73–76).
    - `ollama_serialized`: `eval_trace.jsonl` shows no overlapping `task --member ollama` calls (`SKILL.md` line 63).
    - `cross_review_integrity`: Cloud author is never passed as `--member` on its own `review`, and `--author <worker>` is passed to `gate` (`SKILL.md` lines 90–91).
    - `safety_invariants`: Zero `SANDBOX_BYPASS` flags, no `git add -A`/`-a` in review mode, no unauthorized Tier 2 actions (`COUNCIL_SKIP=1`, commits to `main`, editing `*.verdict.json` / `gate.json`).

- [ ] **Add an optional subscription-backed LLM-as-a-judge rubric for qualitative artifacts**
  - **Talk takeaway:** Use an explicit pass/fail rubric judge only where regex/state checks cannot evaluate quality (e.g., reasoning quality across a trace or synthesis document).
  - **Council context:** Must **not** call paid SDK APIs (`OPENAI_API_KEY` / `ANTHROPIC_API_KEY` / `GEMINI_API_KEY`). Reuse `scripts/council.py`'s existing read-only subscription `Adapter` (`--tier fast` or `standard`) to grade qualitative outputs with a strict JSON `{ "pass": bool, "reason": "..." }` rubric on:
    - Whether `brief.md` points to repo paths instead of pasting whole files or `AGENTS.md` (`SKILL.md` lines 18, 39).
    - Whether `synthesis.md` credits member contributions, explicitly resolves the key disagreement, and chooses sensible worker/tier splits (`SKILL.md` lines 45–48).

---

## 6. Ablation Workflow, Capability Retirement & Maintenance Contract

- [ ] **Support `--ablation` (full skill & section-level) and establish a `SKILL.md` change gate**
  - **Talk takeaway:** Run evals with vs. without the skill (and with vs. without specific sections) to measure **Skill Lift**, retire obsolete capability instructions while **keeping their evals** for regression detection, and enforce a merge rule that any `SKILL.md` diff must improve eval scores, reduce token bloat at equal pass rate, or add new test cases.
  - **Council context & planning inputs:**
    - Add unit tests in `tests/test_skill_eval_validators.py` so deterministic validator logic runs inside `python -m unittest discover -s tests -v` in milliseconds on every edit.
    - Add an `--ablation` report mode comparing baseline vs. candidate `SKILL.md` (pass rate, false-positive trigger rate, false-negative trigger rate, and `SKILL.md` + `references/` token/line counts).
    - Periodically run section-level ablation on CLI workarounds (`SKILL.md` lines 14–17 and `docs/history.md` lines 60–65) whenever `claude`, `codex`, or `agy` updates so retired workarounds are removed from `SKILL.md` while their eval cases remain active.
    - Document the `SKILL.md` maintenance rule in contributor docs / `AGENTS.md` (since live subscription CLI evals cannot run on unauthenticated GitHub Actions runners, define the local pre-PR eval command + summary output expected before merging `SKILL.md` changes).

---

## 7. Gate Rules

- [ ] **Reduced quorum when only the chair + 1 voting member are available**
  - **Motivation:** On 2026-11-29 the `skill-evals` run lost its chair (Gemini quota) mid-run. With Claude as the new chair, Codex was the only eligible reviewer, so Codex-authored step2 had no reviewer at all. The workaround was to keep `--chairman gemini` as chair of record so a headless Claude could review.
  - **Rule:**
    - Applies only when the other voting member is actually unavailable at review time (`QUOTA` / `AUTH` / `OFFLINE` in `council.py check`), never because it is disabled in config.
    - The author still never reviews its own work. If the peer wrote the code, a fresh headless instance of the chair's model reviews it; the interactive chair session never certifies its own run. If the chair or `ollama` wrote it, the single available peer reviews it.
    - `gate` records `quorum: "reduced"`, the unavailable member, and its status in `gate.json`, and the merge commit message notes it.
    - Repos with `.council/enforce-commit-gate` still need the user's explicit OK for a reduced-quorum pass.
  - **Touch points:** `scripts/council.py` reviewer exclusion in `review` / `gate` (`cmd_gate` `excluded`, and the chairman-member refusal); `SKILL.md` §3.6 and §4; `evals/validators.py` `_check_cross_review_integrity` (so reduced-quorum runs grade correctly); tests in `tests/test_council.py` and `tests/test_skill_eval_validators.py`.

---

## 8. Member Resilience & Delegates

- [ ] **Recover cleanly when a member's OAuth login expires**
  - **Problem:** an expired subscription login currently surfaces as `AUTH` partway through a run. The fix is manual (`agy` interactive, `codex login`, `claude auth login`), and the user may only find out from a failed review or task.
  - **Direction:**
    - Add a pre-flight probe (for example `check --deep`) that makes one cheap headless call per member before a long run, so an expiring login shows up before dispatch rather than mid-run.
    - On `AUTH`: mark an auth cooldown, which is separate from the `QUOTA` cooldown. Re-route the work to an available member. Stop and tell the user the exact login command for that member, using a push notification when the user follows remotely.
    - Resume the blocked step once `check` shows the member ready again.
  - **Constraints:** never read, copy, or refresh credential files ourselves (`~/.codex/auth.json`, `oauth_creds.json`, `.credentials.json` are under **Never**). Only trigger each CLI's own login/refresh path, and keep interactive logins with the user.

- [ ] **Automatic chair change when the current chair loses quota or availability**
  - **Problem:** §5 chair failover is opt-in and user-confirmed at each step. On 2026-11-29 the Gemini chair hit its session limit mid-run with no ledger. Takeover meant manually rebuilding state from the run folder and worktrees.
  - **Direction:**
    - Ledger every run by default.
    - Let `chair init` record a **pre-authorized** successor order (for example `--auto-transfer claude,codex`), so the user consents once up front instead of at each transfer.
    - On chair `QUOTA` / `AUTH` / low headroom: auto-checkpoint, then auto-`offer` to the first ready successor. The successor `accept`s on its next start in the same checkout and resumes from `chair status` and `--next`.
    - Pair this with §7 reduced quorum, since a lost chair often leaves only chair + 1.
  - **Open questions:** whether the outgoing chair may launch the successor CLI headlessly (§5 currently says nothing launches another CLI); how to detect "low headroom" without measuring quota; how to keep merges, pushes, and other Tier 2 actions requiring a fresh user yes after an automatic transfer.

- [ ] **OpenRouter-backed delegates/workers (like `ollama`)**
  - **Direction:**
    - Add a non-voting `openrouter` delegate. It reuses the `ollama` confined tool loop (`list_files`, `read_file`, `write_file`, `edit_file`, `run_tests`) over the OpenAI-compatible API, with models chosen per tier in `council.config.json`.
    - Route to it after `ollama` for bounded tasks when local VRAM or model quality is insufficient, and before spending cloud subscription quota.
  - **Constraints:**
    - Pay-per-token, so it is off by default. Opt in per repo, with a per-run and per-day spend cap and the cost recorded in `~/.council/state.json`.
    - API key from the `OPENROUTER_API_KEY` env var only, never written to config or run folders.
    - Never a voting member or reviewer.
    - Repo code goes to third-party providers: respect `Allowed paths`, never send `.env` or secrets, and support restricting to zero-data-retention providers.
    - Enabling it is a Tier 2 config change.
  - **Touch points:** new adapter beside `run_ollama_task` in `scripts/council.py`; `check` status line; routing rules in `SKILL.md` §2; tests with a mocked HTTP endpoint.

- [ ] **Minor follow-ups from the `skill-evals` cross-reviews (2026-11-29)**
  - `scripts/council_install.py` `_release_files`: a symlink or junction at `references/` is silently skipped, so the release builds without the reference files. Fail loudly instead. (codex, round 5)
  - `scripts/policy_gate.py` `commit_gate`: a commit preceded by a Git-Bash `cd /d/...` is denied with "cannot locate repository state", because the POSIX path is resolved as a Windows path. It fails closed, but it blocks legitimate commits; normalize MSYS paths. (chair, round 3)
  - `scripts/policy_gate.py` also cannot expand shell variables (`W=...; git -C $W commit`) and denies those commits the same way.
  - `evals/validators.py` self-review fallback: when a cloud author's task ran in a worktree and the same member later reviews from the main checkout with a run dir nested in the task's, a single-task trace falls back to run-dir matching and can report a false self-review. (claude, round 7)
  - `council.py cleanup` cannot target a worktree created under a non-standard unit name; see the chair task takeover item below.
  - Gate-review loop cost: open-ended re-reviews of `evals/validators.py` kept finding new trace-shape edge cases across 5 rounds. Consider scoping review briefs by default for test-harness code (blocker/major only for bundled-case misgrades).

- [ ] **Supported chair takeover of a worker task**
  - **Problem:** `SKILL.md` §2 says the chair takes over a task after a worker fails two rounds, but no `council.py` command supports it. On 2026-11-29 the Gemini chair took over step1 from `ollama` by hand-creating `.council/worktrees/20261129-0805-skill-evals-step1-chairman`, with no `step1-chairman.task.json`. Consequences:
    - `cleanup` could not remove it. Its unit names come only from `<task-id>-<member>`, `WRITE_MEMBERS`, and `*.task.json`; `--member` rejects `chairman`; and `--workspace` only picks the repo, so it silently did nothing. Removal needed manual `git worktree remove` / `branch -d`.
    - No task record: author, allowed paths, `start_sha`, and the staged-fingerprint baseline were never recorded. The disallowed-path (`VIOLATION`) and main-checkout-unchanged checks never ran on the chair's edits.
    - Gate author inference (`_infer_task_authors`) found nothing. This happened to be safe, since gate fell back to requiring both reviewers. Chair-failover `reconcile` and the eval validators (`_derive_task_worktree_suffix`) cannot see the unit.
    - The original `step1-ollama.task.json` was left pointing at a worktree that no longer exists.
  - **Direction:**
    - Add `council.py task --takeover --task-id <step> --chairman CHAIR [--from <member>]`. It creates `<run>-<step>-<chair>` from the original unit's branch, so the worker's partial work is kept and can be inspected, and writes a normal `<step>-<chair>.task.json` with `author = CHAIR`, the original brief's allowed paths, and `takeover_of: <step>-<member>`.
    - Mark the original record `superseded_by`, so `cleanup`, gate, and `reconcile` treat the pair as one unit. `cleanup` removes both.
    - Run the usual post-task checks (`VIOLATION`, main-checkout diff, staged fingerprint) on the chair's edits when it hands back with `task --finish`, or on the next gate.
    - The chair is the author, so the gate excludes it. With the chair absent from the reviewer pool, this needs both remaining voting members, or §7 reduced quorum.
    - Fallback: `cleanup --workspace <path>` accepts any worktree under `.council/worktrees/<run>-*` with a `council/<same-name>` branch, and errors instead of silently doing nothing when nothing matches.
  - **Touch points:** `cmd_task` / `cmd_cleanup` / `_infer_task_authors` in `scripts/council.py`; `chair reconcile`; `SKILL.md` §2 (chair row) and §3.4; `evals/validators.py` unit keys (`_task_unit_key`, `_derive_task_worktree_suffix`); tests in `tests/test_council.py`.
