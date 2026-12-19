# Council

Council helps you use spare AI subscription capacity and get independent reviews of your code. Start in Claude Code, Codex or Antigravity. The agent you’re using chairs the work and calls other signed-in tools.

## What Council does today

Compare independent plans, delegate bounded changes in Git worktrees and ask reviewers to check the exact staged change. If the diff changes, the reviewers need to look again. One ready voting peer can answer a consultation. By default, `chair init` requires as many votes as there are enabled non-chair members (two in the shipped configuration). Swarm initializes a one-vote policy. Both workflows must satisfy reviewer eligibility and any stricter repository rules. A second session on one subscription cannot provide independent cross-provider review.

[Swarm](#swarm) assigns work by available capacity and holds back review capacity. The chair can accept a submission, but integration still requires the applicable gate. Local Ollama and metered OpenRouter workers can contribute without voting. **On Windows, automatic OpenRouter assignment is enabled by default. With a key available, balanced routing can spend credits and send prompts, code in model context and tool results to OpenRouter.** Check [routing and spending settings](#openrouter-worker-on-windows) before dispatch.

## Where Council is heading

**Council — The learning software factory.**

*Incremental progress toward the ideal.*

Most AI companies are trying to build a better worker. Council is trying to build a better organization.

Our [long-term goal](docs/vision.md) is to show which engineering practices improve delivery, explain the evidence and leave you in control.

Today, `council report` counts records. The [next milestone](docs/roadmap.md) connects assignments to tests, reviews and integration so you can see where work had to be repeated. Guided single-resource workflows and optional learning across projects are longer-term goals.

## When to use Council

- **Choose an approach.** Use `council approach` for an architecture decision, migration, or wide-reaching refactor. The chair recommends a plan and waits for your approval before making changes.
- **Get an independent review.** Use `council review` on a staged patch where a missed regression would be costly. You get findings and a recorded pass, revise, or reject verdict.
- **Delegate implementation.** Use `council task` for a clearly scoped job, such as adding tests to an existing module. Use `council implement` when the work calls for planning, implementation, and cross-review.

For routine edits and quick questions, a single-agent session is usually enough. Bringing in peers adds calls and can take longer.

See the [system specification](docs/spec.md), [documentation index](docs/README.md), and [project backlog](docs/backlog.md) for shipped contracts, active plans, and outstanding issues.

## Modes & How to Invoke in Each CLI

Each CLI uses its own skill-trigger prefix in chat:
- **Claude Code (`claude`)**: `/council ...` (e.g., `/council check`, `/council approach <problem>`)
- **Codex (`codex`)**: `$council ...` (e.g., `$council check`, `$council approach <problem>`, or browse via `/skills` — a leading `/` in Codex is reserved for built-in TUI commands)
- **Antigravity (`agy`)**: `council ...` in plain text (e.g., `council check`, `council approach <problem>` — a leading `/` in `agy` is reserved for built-in slash commands)

| Mode | Prompt (`/` in Claude, `$` in Codex, plain in `agy`) | What happens |
| --- | --- | --- |
| **Swarm** | `council swarm <goal>` | The chairman delegates scoped work by capacity, reviews submissions as they arrive and approves or returns each one |
| **Consult** | `council approach <problem>` | Voting council proposes plans in parallel; Chairman synthesizes an adaptive task plan + worker assignments and waits for your go-ahead |
| **Rank backlog** | `council rank backlog <document>` | Council recommends a dependency-aware execution order and explains what can start, what is waiting, and why |
| **Implement** | `council implement <task>` | Runs deliberation straight into worktree task execution, cross-review, gate check, and branch merge |
| **Ask** | `council <question>` | Open design/architecture deliberation across the council |
| **Task** | `council task <what to do>` | Dispatches a worker (`ollama`, `codex`, `claude`, or `gemini`) inside an isolated `.council/worktrees/` branch |
| **Review** | `council review` | Voting council reviews the staged diff and runs the fail-closed `gate` |
| **Check** | `council check` | Reports member auth, provider-reported five-hour and weekly quota, Council dispatch counts and cooldowns, and installed or warm Ollama models |

Run artifacts live in `.council/runs/` and isolated task worktrees in `.council/worktrees/`. Add `.council/` to each repo's `.gitignore` (`task` mode refuses to run without it).

For example, use `$council rank backlog docs/backlog.md` in Codex. You can include priorities or deadlines in the request. The chair saves the ranking in the run's `synthesis.md` and records which voting peers contributed. The source document is read-only. To request a single peer's ranking directly, use `python scripts/council.py consult --chairman codex --member claude --brief <run>/brief.md --backlog docs/backlog.md`.

### Swarm

Try `$council swarm add CSV export and cover it with tests` in Codex. The chair splits the goal, writes briefs and makes the acceptance decision. Each dispatch runs one worker synchronously. Launch separate commands concurrently for independent, disjoint briefs. Each worker can hold one Swarm reservation at a time across local runs.

From a checkout with `.council/` ignored, create a fresh run folder and a brief with an explicit `## Allowed paths` bullet list. `swarm init` sets the gate to one independent passing review. Swarm holds back the last eligible voting peer from writing. Add `--reviewer NAME` at initialization to reserve a specific peer. Existing ledgers, ordinary Council defaults and stricter repository enforcement remain unchanged.

```sh
python scripts/council.py swarm status --chairman codex
python scripts/council.py swarm init --chairman codex --dir .council/runs/export
python scripts/council.py swarm dispatch --chairman codex --epoch 1 --dir .council/runs/export --task-id csv --brief .council/runs/export/csv.md
python scripts/council.py swarm status --chairman codex --dir .council/runs/export --json
# Read the report, inspect the staged diff and run tests in the reported worktree.
python scripts/council.py swarm return --chairman codex --epoch 1 --dir .council/runs/export --task-id csv --fingerprint HASH --feedback "Escape embedded quotes and test the result."
# After reviewing the revision, use its current fingerprint.
python scripts/council.py swarm review --chairman codex --epoch 1 --dir .council/runs/export --task-id csv
python scripts/council.py swarm approve --chairman codex --epoch 1 --dir .council/runs/export --task-id csv --fingerprint NEW_HASH
python scripts/council.py gate --chairman codex --epoch 1 --dir .council/runs/export --workspace .council/worktrees/export-swarm-csv
```

Swarm balances five-hour and weekly usage, favoring lower utilization. During the last hour before a five-hour reset, it discounts short-term usage below 90% while still counting weekly usage in full. Recent Council activity breaks ties. Busy workers, required reviewers, unavailable logins, cooldowns and exhausted quotas are excluded. Unknown usage appears as `?`.

| Subscription usage | Default routing |
| --- | --- |
| Below 60% | Prefer subscriptions with room to spare |
| 60–80% | Spread work toward less-used subscriptions |
| 80–90% | Prefer OpenRouter for routine work when healthier resources are unavailable |
| 90–95% | Reserve the subscription for deep tasks |
| 95% or more | Skip the subscription |

Local Ollama leads for fast tasks, follows healthy subscriptions for standard tasks and comes last for deep work. The chair stays out of the pool. Explicitly request a small chair task with `--member codex --chairman codex --tier fast` (substitute the active chair). Swarm checks for healthy chair capacity and an available independent reviewer. It requests an independent review on completion. Approval requires a pass on the current generation and staged fingerprint from a cloud member who did not author the task. Retry with `swarm review` if a reviewer was unavailable.

For account totals, run GasGauge locally on port 4477. Swarm reads aggregate seven-day USD spend, its source (analytics, tracker or partial history), lifetime spend and credit balance from the local summary.

#### Model and effort per task

| Static preset | Fast | Standard | Deep |
|---|---|---|---|
| Codex | GPT-6 Luna low | GPT-6.2 Astra medium | GPT-6.3 Astra high |
| Antigravity | Gemini 4 Hydrogen low | Gemini 4 Hydrogen medium | Gemini 4 Neon high |
| Claude Code | Sonnet low | Sonnet medium | Opus high |
| Ollama | Qwen 3.5 9B | Qwen 2.5 Coder 14B | Qwen 3 Coder 30B |
| OpenRouter | DeepSeek V4 Flash | Qwen 3 Coder Next | DeepSeek V4 Pro |

These presets are a baseline for evaluation. Check `resources --discover` for local availability clues. Catalog entries alone establish neither qualification nor permission to spend. A tier model takes precedence over a member's configured model. Without `--tier` or `--model`, cloud calls to `ask`, `consult`, `review` and `task` use the configured model or the `standard` preset. An explicit `--effort` overrides the preset.

The chair chooses the settings for each task. `--tier` covers most work. To override its preset, pin a member and add `--model`, `--effort` or both:

```sh
python scripts/council.py swarm dispatch --chairman codex --epoch 1 --dir .council/runs/export --task-id locking --brief .council/runs/export/locking.md --member claude --model opus --effort high
```

Model names and effort levels differ by provider, so both flags require `--member` and the values go to that CLI unchanged. `ollama` accepts `--model` only. Use `--effort low` for DeepSeek on OpenRouter: it thinks at high effort by default and can spend a whole reply on it. Swarm checks quota against the chosen model, stores the settings with the task and reuses them for the offer, answers and revision rounds. If the task moves to another worker, Swarm prints a note and uses that worker's tier preset.

#### Offers and recovery

The worker receives a read-only offer before coding. An acceptance records its understanding, plan and verification steps alongside the base commit, workspace and allowed paths. A decline or invalid response moves to the next eligible candidate. A question pauses the task. The chair can answer directly or supply a revised brief for a negotiated scope. A replacement brief must cover any files already changed.

```sh
python scripts/council.py swarm answer --chairman codex --epoch 1 --dir .council/runs/export --task-id csv --answer "Use UTF-8" --brief revised.md
python scripts/council.py swarm resume --chairman codex --epoch 1 --dir .council/runs/export --task-id csv
python scripts/council.py swarm review --chairman codex --epoch 1 --dir .council/runs/export --task-id csv --tier deep --member claude --model opus --effort high
```

`swarm review` chooses a reviewer by capacity for the requested tier (default `standard`). Both `--model` and `--effort` require `--member`. Automatic reviews of chair work always use `standard`. Each verdict shows the model. Council refuses a review if the model belongs to another barred member, such as Claude reviewing Claude's work through agy.

Use the current `--epoch N` on mutations for ledgered runs. Each assignment gets a new generation and exclusive task and worker locks. The branch and worktree stay with the task. Each completed attempt saves its report, staged patch and task record under `checkpoints/<id>/<generation>/`. If a worker exits unsuccessfully, Swarm verifies the branch, scope and staged fingerprint before handing the same worktree to another eligible worker. Violations and changed checkpoints stop the handoff. If no one accepts, the task stays queued for `swarm resume`.

Status reports observations every 15 seconds during a write. A stale heartbeat alone never grants a second writer access. If the controller itself dies, inspect the worktree, confirm all writers stopped, perform any required `chair reconcile`, then use `swarm resume --workers-stopped`. Swarm checks and stages recoverable changes before making a continuation offer. Approval leaves work staged. Existing commit gates still apply.

### OpenRouter worker on Windows

Balanced Swarm routing can spend OpenRouter credits automatically. Set `delegates.openrouter.auto_assign` to `false` to require explicit selection. A task explicitly pinned to `--member openrouter` stays on that provider and skips subscription probes, including during recovery. The Codex chairman can delegate to this separate, non-voting worker.

```sh
python scripts/council.py swarm dispatch --chairman codex --epoch 1 --member openrouter --dir .council/runs/export --task-id csv --brief .council/runs/export/csv.md
```

The worker uses the native Windows binary from the per-user npm Codex install and uses `deepseek/deepseek-v4-pro` for deep or untiered work, `deepseek/deepseek-v4-flash` for fast and `qwen/qwen3-coder-next` for standard. Council and GasGauge read the `openrouter.key` field in `~/.openrouter/auth.json`. Set `OPENROUTER_KEY_PATH` to override the file or `OPENROUTER_API_KEY` to supply a key directly. Keep secrets out of the repository and Council configuration.

Each invocation gets a temporary Codex home, ephemeral login storage, a restricted shell environment and a workspace permission profile with network access disabled. Before inference, Council checks that the sandbox refuses access to an outside canary and existing credential files. The runner refuses to proceed if the sandbox check fails. A local relay holds the provider key and accepts only the selected model's Responses requests with a one-run token. The worker sends the prompt, model context and tool results to OpenRouter. Use it only with code suitable for that provider.

#### Spending limits

Council checks every paid request, including offers, retries and revisions. The limits are **$3 per task**, **$10 per run**, **$15 per local calendar day**, **$50 per rolling seven days** and **$50 per local calendar month**. The lowest remaining limit applies. It preserves a **$5 account balance** and warns at 75%. A fresh balance is required. Use `swarm status --dir ... --task-id ...` for the full breakdown.

The shared ledger beside Council's state file reserves an estimate under a lock before forwarding each request. It uses encoded prompt size, framing overhead, the full output allowance and OpenRouter provider price filters. Verified costs replace reservations. Missing usage counts conservatively. The task ID and run directory determine attribution across worker changes. The default ceiling is 60 requests per implementation round and 32,768 output tokens per request, thinking included. A reply that reaches it fails the round with `cut off: output limit`. Each task's `billing` record lists OpenRouter's generation IDs, for looking up a request with OpenRouter's `/generation` API. Local controls cannot guarantee a provider-side dollar cap or account for simultaneous spending by other apps. Use a dedicated OpenRouter key with a provider spending limit for additional protection.

## Requirements

- Python 3.9+ (stdlib only; `pip install pywinpty` recommended on Windows for `agy`'s non-TTY fallback).
- Git.
- Consumer subscription CLIs (enable whichever ones you use in `council.config.json`):
  - **Gemini**: Antigravity CLI (`agy`), logged in once interactively.
  - **Claude**: Claude Code CLI (`claude`), logged in via `claude.ai` subscription (`claude auth status`).
  - **Codex**: Codex CLI (`codex`), logged in with ChatGPT (`codex login`; API keys are refused).
- **Ollama** (optional, enabled by default as the local `ollama` worker delegate):
  - Running locally at `http://127.0.0.1:11434` with at least one pulled coding model.
  - **Recommended 3-tier lineup for 16 GB VRAM + high system RAM (e.g. RTX 5080 + 64–96 GB DDR5)**:
    - `fast` (100% VRAM, quickest turnaround): `ollama pull qwen3.5:9b` (~6.6 GB).
    - `standard` (100% VRAM coding workhorse): `ollama pull qwen2.5-coder:14b` (~9.0 GB).
    - `deep` (30B-A3B MoE coder leveraging fast DDR5 spillover): `ollama pull qwen3-coder:30b` (~18 GB).
    - If a configured tag isn't pulled yet, `council.py` automatically falls back to whatever coding model is installed in `ollama list`.

## Install from GitHub Releases

Download `council-<version>.zip` from [GitHub Releases](https://github.com/pcbender/council/releases), extract it, and open a terminal in the extracted folder. Run these commands on Windows, or substitute `python3` for `python` on macOS and Linux. Replace `claude` with the CLI you use to chair the council.

```powershell
python scripts/council.py install
python "$HOME/.council/app/scripts/council.py" check --chairman claude
```

The installer copies Council to `~/.council/app/`. You can delete the extracted download. It registers one skill per host in `~/.claude/skills/council`, `~/.agents/skills/council` (Codex), and `~/.gemini/config/skills/council` (Antigravity). Use `--target claude`, `--target codex`, or `--target gemini` for a subset. Windows uses per-user directory junctions. Council migrates identifiable legacy Codex links and reports conflicting user-managed paths. If you have inspected a reported dangling link, use `install --force` to repair it.

Sign in to your chair and at least one voting peer for a readiness check. Passing `check` does not guarantee a review quorum. For the default gate with the shipped roster, plan for two eligible peer reviews. Agree on any lower vote count explicitly before initializing the run. Start a new session in your project and try a Council Ask to confirm the peer can answer. `check` lists missing peers, quota cooldowns, and optional Ollama availability. Git supports repository operations such as task worktrees and staged reviews.

Put personal settings in `~/.council/council.config.json` to preserve them across releases. Use `--with-hooks` on `install` to enable the optional policy hooks for Claude Code and Antigravity. If you already enabled Council hooks in a linked checkout, the installer can repair their paths during migration.

### Update or uninstall

```powershell
python "$HOME/.council/app/scripts/council.py" update
python "$HOME/.council/app/scripts/council.py" uninstall
```

`update` checks the latest stable GitHub Release, verifies its ZIP against GitHub's SHA-256 asset digest, and uses the same staged installer. You can also download and install a newer ZIP manually. `uninstall` removes the Council-owned app, links, and hooks and preserves your config and history. If Windows is using an installed file and blocks a replacement, close the session using it and retry.

### Develop or build a release

From a contributor checkout, run `python scripts/council.py install --link` to keep the skills pointed at the checkout.

To release:
1. Merge a PR that sets `VERSION`.
2. Tag the merge commit with an annotated `v<version>` tag whose message is the release notes. `--cleanup=verbatim` keeps Markdown headings, which git otherwise strips as comments.
3. Push the tag.

```powershell
git tag -a --cleanup=verbatim -F notes.md v0.3.0 <merge-commit>
git push origin v0.3.0
```

The `Release` workflow then:
- runs the tests on Windows and Linux;
- checks that `VERSION` matches the tag;
- builds the ZIP;
- installs the ZIP into a scratch home folder;
- publishes the ZIP and its `.sha256` file;
- verifies the digest GitHub reports, which is what `update` checks.

On pull requests the same workflow runs as a dry run, without publishing. To build locally:

```powershell
python scripts/council.py build-release --output dist
```

Run the test suite with:

```powershell
python -m unittest discover -s tests -v
```

## Resource inventory and discovery

Run these commands from the Council checkout or use the installed runner path.

```powershell
python scripts/council.py resources
python scripts/council.py resources --discover --agent gemini
python scripts/council.py resources --discover --json
```

`resources` works offline. It shows the configured runtime, funding channel, supported Council roles and fast, standard and deep settings for each agent. Disabled agents remain visible. Council reads built-in defaults, then the configuration beside the executing skill, then `~/.council/council.config.json`. A model shown as `default` is left to the CLI. Extra arguments can override requests.

To label a profile without changing assignments, merge an optional list of short capability tags into the agent or tier in your personal configuration. Tier tags replace agent tags. These are descriptive notes and confer no permissions, qualifications or routing preference.

```json
{
  "members": {
    "gemini": {
      "tiers": {
        "fast": {"inventory_tags": ["documentation", "test-fixtures"]}
      }
    }
  }
}
```

`--discover` queries enabled providers. Use `--agent` with `codex`, `gemini`, `claude`, `ollama` or `openrouter` to limit both output and requests. Subscription CLIs report catalog IDs, native effort options when available, observed defaults and shared quota windows. For Antigravity, match the exact model ID to its pool. A pool label alone never adds a model. Ollama lists installed tags. OpenRouter uses the public model catalog without a key. Text output limits OpenRouter to configured matches. JSON includes the full returned catalog and available prompt and completion list prices in USD per million tokens.

The `council-resources/1` JSON separates requested `profiles` from per-agent `discovery` observations. Check each provider's status even when the command succeeds. An unavailable provider leaves other results usable. A listing does not guarantee access or price eligibility. Discovery submits no inference jobs and writes no Council state, reservations or routing settings. Provider CLIs can maintain their own logs and caches.

## Smart Routing, Tiers & Global Usage Ledger

`council.config.json` defines semantic tiers (`fast`, `standard`, `deep`) mapped to each CLI's `--model` and reasoning `--effort` flags, while `delegates.ollama` configures local worker models, context size (`num_ctx`), and `keep_alive`.

Because subscription rate limits are account-wide across repositories, `council.py` maintains a lightweight rolling ledger in `~/.council/state.json`:
- Tracks 5-hour and 24-hour Council dispatch counts per agent.
- Automatically places a member into a 60-minute cooldown if a run hits `QUOTA` (clearable early with `python scripts/council.py check --clear-cooldown <member|all>`).
- Queries Ollama's `/api/tags` and `/api/ps` so the Chairman can see which local model is already warm in VRAM.

### Subscription quota and assignments

`python scripts/council.py check --chairman codex` reads signed-in provider quota through Codex App Server, Antigravity's standalone `/usage`, and the version-gated Claude Code usage control request. These probes start no model turns. `--no-quota` skips provider probes. `--json` includes quota buckets, the configured model/effort profiles, and assignments ordered by quota within each tier under the standard gate. A CLI default stays unresolved unless the provider supplies its identity. Unknown or unreported windows remain visible.

Models can share an account or group quota. Antigravity's Claude and GPT group is part of the Google sign-in. Assess the assigned model's applicable buckets and the reviewers' capacity before selecting a route. Keep task fit and the run's voting policy in the assignment decision. A fresh, known exhausted route stops dispatch before worktree creation. Near-limit routes warn, and critical shared buckets admit one Council dispatch at a time. Unknown quota falls back to the existing dispatch behavior. The dispatch commands accept `--ignore-quota` for an explicit override. The provider still applies its limits.

### Local production events

Council appends dispatch and task classification events to `.council/events/production-v1.jsonl`
in the repository's primary checkout. The log is local and append-only, with no pruning or rotation.
Council skips recording with one stderr warning when `.council/` or any event path it would create
is missing Git ignore coverage. Dispatches from linked worktrees of repositories with a separate
Git directory are skipped with a warning unless `core.worktree` identifies the primary checkout.
The log excludes prompts, model output, stderr, file contents, credentials, environment variables,
and file paths beyond the run folder name. The log is not tamper-evident before F-010.

### Evidence report

`python scripts/council.py report [--json] [--run <glob>]` summarizes the evidence in the main
checkout's `.council/runs/*/` and, when present, the production event and write-failure logs. It is
read-only: it never writes, creates, locks, renames or deletes anything. (`chair report` is a
different command that records member outages.)

The report has one table per record class and makes no cross-record claims. It shows worker
completion from `*.meta.json` and, separately, from `dispatch.finished` events; integrity
validation from task records and, separately, from `task.classified` events; final verdicts per
reviewer (latest round only); journaled review operations from `chair.json` (journaled, not
proof of dispatch); and the final `gate.json` decision per run (latest gate only; not linked to a
task). Every figure shows `n=` and `unknown=`; a missing field counts as unknown, never as 0.
First-pass acceptance, task-gate and task-review linkage, event coverage, integration, release and
customer value are reported as `unknown` until increment 2 and F-009 record them.

Archived records (`<name>.before-<op_id>`) are inventoried with unresolved provenance and are not
counted. A file that keeps changing while it is read, or that does not parse, is reported as
`malformed` and left out of the tables. `--json` prints `{"generated_at": ..., "report": {...}}`;
the `report` object is byte-identical for identical inputs, includes a snapshot digest, and lists
the source files behind every row.

## Chair Failover (opt-in)

A run can record who chairs it, so another CLI can take over when the chair runs low on quota or its session ends. Every transfer is user-confirmed. Use `check` for provider quota and `chair status` for the run's successor and reviewer eligibility. When the council skill runs a consult, task or review, it initializes this ledger right after creating the run folder and before dispatching anything.

### Continue this session in another CLI

When your agent is about to hit its limit, tell it to hand off, for example "hand the chair to Claude". It writes the handoff notes and runs:

```powershell
python scripts/council.py chair handoff --chairman codex --to claude --notes .council/handoff-notes.md --user-confirmed
```

On Windows this opens the successor in a new, interactive terminal window in the same checkout. It reads the notes, accepts the chair and waits for you. No existing run is needed: the session is recorded as a new `<timestamp>-handoff` run. To hand off a run that already has a ledger, add `--dir <run> --epoch <N>`.

- The chair moves only when the successor accepts. If its CLI does not start, the offer is withdrawn and the original chair keeps the run.
- While an offer is pending, a second handoff is refused, so you never get two successors. If you close the window before it accepts, use the `chair cancel` and retry commands that `handoff` printed.
- The new session does not inherit the old agent's identity, Git overrides, or API keys that would bill Claude, Codex or Gemini.
- On macOS and Linux, or with `--no-launch`, it prints the first prompt for you to paste into the successor.

### Find and stop local agents

Run `python scripts/council.py agents` (or `agents --json`) in the checkout to see live agents. After a handoff, look for the old chair by member and host. For example, a `claude` chair might be running in `agy`.

- `agents stop <id>...` stops named agents. A chair also requires `--user-confirmed`. Council refuses to stop an ancestor marked `this session`.
- `agents stop --all` stops workers, reviewers and consults. Add `--dir <run>` to limit it to one run. For supervised sessions, follow the printed `session cancel` command.

The local registry requires an ignored `.council/` directory. If a worker's launcher has also exited, inspect the worktree before running the suggested `chair reconcile` command.

### Retired Pi chairs

Only Claude, Codex and Gemini can take the chair. Legacy Pi runs remain readable. To recover one, use the normal confirmed takeover from a neutral terminal with Pi as the outgoing chair and an eligible subscription member as successor.

### When work can proceed after a handoff

- **Workers still running.** A running operation no longer blocks a transfer. A live worker is *adopted*: its task finishes in its original epoch, reports `SUPERSEDED`, and keeps its worktree without staging or publishing anything or leaving an approval. Meanwhile the new chair can run `chair status`, `checkpoint`, `ask` and `consult`, and a new `task` on a disjoint worktree and inputs **with a distinct brief** (chair dispatch requirements). The CLI's brief-hash check skips live adopted operations, so a duplicate brief could start elsewhere while the adopted worker runs; once that task stops and awaits reconciliation, the same brief is refused. Reconcile the original operation before retrying the same brief. `review`, `gate`, `cleanup`, `task --continue` for an adopted task, and anything touching its worktree are refused until each adopted operation finishes and is reconciled with `chair reconcile`.
- **Not live.** If the old session died, operations that were still marked running are *interrupted*: confirm no worker or test process remains, then pass `--workers-stopped` to `takeover`/`accept`. If `chair status` reports drift, inspect the changes in the main checkout and in the recorded non-draining worktrees, and pass `--accept-drift` only once they have settled. Changes inside a live draining task worktree do not count as drift.
- **Review.** After reconciliation, request fresh reviews from the eligible reviewers; earlier verdicts and approvals are void. Optional headless chair review ends at the transfer. A transfer never changes the quorum: if the recorded votes or required reviewers cannot be met by the remaining eligible members, the gate pauses until they can (or you accept a new run with a different policy).

### Reference

- Once initialized, the work commands (`consult`, `ask`, `review`, `task`, `gate`, `cleanup`) and ownership-checked chair actions require `--chairman` and `--epoch`; `init` takes only `--chairman`, and `status`, `candidates` and `report` have their own arguments. Stale requests, and all new work while an offer is pending, are refused. `check` and folders without a ledger behave as before.
- If the old session is gone, run `takeover` (or `offer` then `accept`) from any terminal. Unfinished writes need `chair reconcile` before further writes or cleanup.
- A step refused or stopped by an expired login is recorded as a blocked step (`chair status` shows it with the login command). After logging in, `chair resume --dir $run --chairman <chair> --epoch <N> --block <id>` re-checks the login and the step's inputs and prints a `chair dispatch --dir $run --block <id> --chairman <chair> --epoch <N>` command that replays the stored dispatch and claims the step once; a new chair, or a dispatch that stopped without finishing, gets a reissue from `chair resume`. `--acknowledge "<note>"` covers a CLI that cannot confirm the login, and `--supersede "<note>"` drops a step whose inputs changed. A task that failed on an expired login needs `chair reconcile` first, since it may have written.
- Former chairs and task authors cannot review or satisfy the gate. The vote count and required reviewers fixed in the ledger do not drop; the gate pauses if they cannot be met. A transfer voids earlier verdicts and `approved.json` (the commit hook checks run, epoch, checkout and worktree). Stale or unavailable optional reviews do not block a fresh quorum, except where the enforced commit gate requires every eligible reviewer.
- A ledger belongs to its main checkout: only that checkout and the exact task worktrees it recorded can be reviewed, gated or approved, and an outside run folder with the same name is refused. `cleanup` records removed worktrees so they never need reconciliation later.
- Limitations: the ledger guards against mistakes, not a determined local user (the epoch is not a secret and files can be deleted from a shell). Liveness covers `council.py` processes, not worker CLIs that outlive them, hence the explicit confirmation. Git drift detection ignores ignored files. A run and its worktrees cannot be moved to another checkout.

## How Write Mode Is Confined

Every `task` runs on a dedicated branch `council/<run>-[<step>-]<worker>` inside `.council/worktrees/<run>-[<step>-]<worker>`:

- **Ollama (`ollama`)**: Driven by a thin stdlib HTTP tool loop inside `scripts/council.py` (~500-token system prompt). Python validates every `list_files`, `read_file`, `write_file`, and `edit_file` path *before* touching disk — rejecting worktree escapes, NTFS alternate data streams/aliases, symlinks/junctions, hardlinks, `.git`, `PROTECTED_GLOBS`, and paths outside the brief's `## Allowed paths`. Its zero-argument `run_tests` tool executes **only** the Chairman's `## Test command` from `task.md` (`shell=False`, killing the full process tree on timeout). Note that `run_tests` runs as a local user process without an OS kernel sandbox, so `snapshot()` also hashes `.council` approval/verdict/gate files alongside the main checkout to detect any out-of-bounds tampering. A GPU lock (`~/.council/ollama.lock`) prevents overlapping local runs from thrashing VRAM.
- **Codex (`codex`)**: Runs `codex exec --sandbox workspace-write --cd <worktree>`. Can edit files and run test commands inside the worktree; network and writes outside the worktree (including `.git/` commits) are blocked.
- **Claude (`claude`)**: Runs `claude --print --restricted --permission-mode acceptEdits --permission-prompts none --add-dir <worktree>`. Bash/PowerShell/WebFetch are removed and file edits are confined to the worktree; the Chairman runs tests afterward.
- **Gemini (`gemini` via `agy`)**: Runs `agy --print <prompt> --add-dir <worktree> --mode accept-edits --sandbox`. File edits inside the worktree are allowed; edits elsewhere and all shell commands are auto-denied.
- **Post-run verification**: Regardless of worker, `council.py` snapshots the main checkout (HEAD, branch, staged/unstaged hashes, untracked hashes, ignored mtimes, git config/hooks, refs, stash) before and after, checks that no commits were made in the worktree, and validates all changed paths against `Allowed paths` and `PROTECTED_GLOBS`. Any breach is flagged `VIOLATION`; main-checkout breaches name the changed paths (also recorded as `main_checkout_changes` in the task record). Council can't tell the chair's own edits from a worker's, so `task` warns before dispatch not to edit, stage or run tests in the main checkout until the task finishes.
- **Worker temp folder**: Workers and Ollama's `run_tests` get `TEMP`/`TMP`/`TMPDIR` pointing at a fresh `.council/tmp-<id>` inside their worktree for each round, which Git ignores. A sandbox that can't write the system temp folder would otherwise send Python's `tempfile` to the current directory, where test fixtures (including nested repos) were staged. Its contents are left out of the ignored-file check. Council never deletes inside the worktree: if it did, a link swapped in by the worker or a leftover process could redirect the delete outside the worktree. `cleanup` removes the folder with the worktree. If `.council` or the temp folder is a link or file before dispatch, the worker doesn't start; if either was replaced by one during the run, the task is a `VIOLATION`.

## Review & Fail-Closed Gate Policy

- `ollama` is a **non-voting delegate** and never participates in `gate` verdicts.
- Reviewers are derived, not fixed. For a ledgered run, `chair status --dir <dir> --json` shows the recorded votes, required reviewers, chair history and authors (plain `chair status` lists hypothetical successors, not the current chair's reviewers). Eligible reviewers are the enabled roster minus chair history and authors; a headless chair vote counts only when the run opted in (`init --chair-review`) and the worktree qualifies.
  - The vote count fixed at `chair init` does not change. A one-vote policy must be agreed explicitly before `init --votes 1`, and still honors required reviewers and the enforced commit gate.
  - The standalone `gate --require` shortcut for 1-reviewer sign-off on small <50-line Ollama tasks (when `.council/enforce-commit-gate` is off) applies only to unledgered runs.
- Any `reject` → **REJECT**; any `revise`, `unparseable`, `unavailable`, stale diff fingerprint, or missing required reviewer → **REVISE** (and withdraws any prior `.council/approved.json`); `pass` with a `blocker` or `major` finding is downgraded to `revise`.

## Shared Project Context (`AGENTS.md`) & Policy Hook

- Keep shared repository rules in `AGENTS.md` at the repo root (`codex` and `agy` load it natively; if a repo also has `CLAUDE.md`, start `CLAUDE.md` with `@AGENTS.md`). Both `AGENTS.md` and `CLAUDE.md` are protected in write mode.
- `scripts/policy_gate.py` enforces the Chairman's Tier 0 / Tier 1 / Tier 2 / Never policy and optional `.council/enforce-commit-gate` commit gate natively in **both** Claude Code (`settings.json`) and Antigravity (`hooks.json`), recognizing `council/*`, `claude/*`, `codex/*`, `agy/*`, and `gemini/*` feature branches.

## Background

Council evolved from an earlier multi-agent framework (Cantor). See [docs/archive/history.md](docs/archive/history.md) for the original design notes.
