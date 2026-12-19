# Phase 3: real chairs

**Status:** active — approved by the owner on 2026-12-17; P3-1..P3-5 are done, and so are the code and offline recovery tests of P3-6 (2026-12-18); its live handovers remain.

This specifies phase 3 of [chairman succession](chairman-succession.md): Claude, Codex and Gemini chair a session
without a person at the keyboard, and the session sees their real quota. It is done when one supervised live
succession per member has passed with the owner present. Reboot, notifications and a real quota reset stay in phase 4,
and unattended use in phase 5.

## 1. Decisions

| # | Decision | Status |
| --- | --- | --- |
| 1 | The chair asks for work and the supervisor sends it out, for all three members. | Owner, 2026-12-17 |
| 2 | Live tests use one short handover per CLI, on the cheaper models. | Owner, 2026-12-17 |
| 3 | The design leaves room for chairs that call a model API directly. None is built now. | Owner, 2026-12-17 |
| 4 | Without a grant, a chair may go up to a commit on a feature branch. | Owner, 2026-12-16 |
| 5 | Chairs only read and answer. They run no commands and edit no files, so Gemini keeps `agy`'s sandbox. This replaces the earlier permission to chair without it. | Owner, 2026-12-17 |
| 6 | The throwaway live tests need one independent review vote, not two. | Owner, 2026-12-17 |

## 2. What was measured

On Windows 11 on 2026-12-17, with the cheaper models and no flag that turns off a safety control:

- Started as chairs under the real supervisor with permission to run session commands, all three CLIs took over, did a
  small task, saved a checkpoint and were stopped cleanly.
- That approach has problems. An unapproved command ends an `agy` run with exit code 0 and no answer. Codex cannot start
  `agy` from its sandbox and needs write access to `.git` to commit. A command sent right after `ack` can be refused.
- In Council's existing read-only mode (`council.run_member` with `write=False`), all three read a small repository,
  found the planted defect and returned one valid JSON turn in 8 to 15 seconds. Nothing in the repository changed.

Not measured: real quota exhaustion, long sessions, stronger models as chairs, and Linux.

## 3. Design

### Chair host
`ProcessAgent` starts one small Council program per epoch, the chair host. It is ordinary Python, not a model, and it
runs the model for one short turn at a time. Between turns no model runs, so a 20-minute worker costs the chair nothing.

The engine's rule stays as it is: if the chair's process ends, the chair is lost. Stopping the host's key also stops any
model running under it. The host renews the lease while it is healthy. It exits, and so fails as chair, when a turn
exceeds its time limit or three answers in a row are unusable.

The host starts the model with `council.scrubbed_env()`, so an API key in the owner's environment is never used by
accident. Only the host receives the `COUNCIL_SESSION_*` variables.

### One turn
The host sends the session brief, what changed since the last turn, and the results that are waiting. Each turn stands
alone, so a successor needs nothing from the previous chair's conversation. The model returns one JSON object:

| Field | Meaning |
| --- | --- |
| `turn` | The turn ID it was given. Any other value is rejected. |
| `ops` | A list of operations from a fixed set (below). |
| `checkpoint` | A short note for a successor. Saved every turn, so an emergency handover has recent notes. |
| `next` | `continue`, `wait` or `complete`. |

Operations: `record`, `add_task`, `finish_task`, `dispatch`, `answer`, `resume`, `review`, `return`, `approve`, `gate`,
`reconcile`, `reconcile_op` and `ask_owner`. `commit` and `request_action` come with P3-5, because until then there is no commit to act on. The host checks types, lengths, unknown fields and allowed values, then calls
the engine with its own chair name and epoch. The answer can never supply an epoch, a path to a program, a command-line flag, or a claim that
a gate passed. An invalid answer changes nothing and is returned once with the reason.

A helper left by a model must not make a host that has exited look alive, so P3-3 also reports when the main command of a
process ended and not only when its whole tree is gone.

Claude's chair turns do not use plan mode. In the first live run the model took plan mode as an order to start nothing,
and asked the owner to turn it off. It now gets only tools that read (`--restricted --tools Read,Glob,Grep`), without a
shell, MCP servers or the project's settings.

The host acknowledges after the first valid answer, then waits for RUNNING before it applies operations. That removes
the refused first command.

The host refuses a `wait` when nothing is running or queued for the owner, because nothing would end it. A chair that
needs the owner, for example because no reviewer is available, uses `ask_owner`. The session is then BLOCKED with that
question and uses no quota. `session status` shows it. `session answer --text "..."` is an owner command, so the approval
hook asks before it runs. It records question and answer under `decisions`, and a chair is selected in a new epoch. A
chair cannot ask while work is running. (Owner, 2026-12-17)

A later API chair replaces one function, `turn(prompt) -> answer, usage, outcome`, and can offer the same operations as
typed tools.

### Sending out work
1. `dispatch`, `review`, `answer`, `return` and `gate` write a **request** to `session.json` with its own ID, epoch, task,
   member, tier and the hash of its brief. The engine checks that the task is open and no other work holds it. Swarm
   checks the member, tier and brief when the step runs, and its refusal reaches the chair as the result. Work a chair
   gives itself must be `fast`, which the engine checks at once.
2. The supervisor saves a process key on the request, then starts the matching Council command through
   `council_process.start`. One key never starts two processes.
3. The outcome is read from the run's own records, never from the exit code alone. The step writes it as its last act,
   and the supervisor then stops whatever helper the step left behind. Git's file monitor, for example, never exits.

After a crash, a request without a process starts on the next tick, and one with a process is picked up again by its key.
If the key is spent and there is no clear result, the work is marked interrupted for the chair to inspect. A write is
never repeated automatically. Workers are not stopped when the chair changes. Cancelling the session stops both.

Each reviewable change gets one Swarm run. Council's existing rules for worktrees, reviews, spending limits and
self-review apply unchanged.

### Session-owned runs
A session's run has no separate chair authority of its own. Its ledger records `"session": {"id", "folder", "run"}` at
creation through `swarm init --session`, and `session.json` is the single source of authority checked at admission under
a strict lock order (`session.lock` -> `chair.lock`). Nothing moves between ledgers, so there is no offer, accept,
history hash or move recovery.

- **Admission vs. finalization.** Starting new work, `session_enter`, `chair init --session`, offers, retries,
  `approve`, auto-review and auto-reconcile require active session authority (`RUNNING`, not paused, valid un-expired
  lease for the assignment's chair and epoch, matching assignment `status: running` and compatible `kind`, and run not
  released). Once `cmd_task` or `cmd_run` has published under `chair.json`'s epoch, finalization checks `chair.json`
  ownership only, so a mid-worker or mid-review succession or pause never strands finished work or its review proof.
- **Lazy entry.** When a chair acts in an open run still led by another chair, `council_work` validates step
  preconditions first, then calls `session_enter`. Under `session.lock` -> `chair.lock`, `session_enter` refuses if
  earlier-epoch operations are still live or if adding the chair would leave fewer eligible reviewers than
  `policy["votes"]`, marks dead running operations `interrupted`, appends a `"session"` chair event, bumps `epoch` and
  `chairs`, and saves atomically. Untouched runs stay at their existing epoch, and a same-chair return (`A -> B -> A`
  when `B` never entered) preserves valid verdicts and approvals.
- **Reconciliation and waiting.** Unfinished operations in a run are not settled automatically; the chair inspects them
  and settles them with `reconcile_op` (which invokes `chair reconcile --workers-stopped`), and `swarm resume` passes
  `--workers-stopped` once the session waiting rule confirms no work process is alive. No step starts in a run while
  another step or leftover process still runs there, write steps serialize across runs in `Session._run_work` so
  `snapshot()` cannot flag concurrent governance changes, and an ended session keeps stopping leftovers until they exit.
- **Release and hand commands.** `chair offer`, `accept`, `cancel`, `takeover` and `handoff` are refused on bound runs,
  and `COUNCIL_SESSION_WORK` is refused on unbound or released runs. In this first release, `session release <run>
  --user-confirmed` is allowed only after the session has ended (`COMPLETED` or `CANCELLED`) with all work processes
  stopped and no live operations; it records the release in `session.json`, appends a `"release"` chair event, and clears
  `ledger["session"]` idempotently.
- **Approvals, reviewers and hooks.** Earlier-epoch Swarm approvals and independent-review proofs become reviewable
  again; older records without an epoch count as epoch 1. A task whose dispatch was refused before Swarm recorded its task
  can be dispatched again, in a new run, because no worker has started; after that, redispatch is refused. A step that
  failed three times in a row without changing the staged work is refused to that chair for a while. At
  `SELECT`, the ledgers of open, non-released tasks whose run began populate `session["reviewers"]`. Brief `## Test
  command` execution is disabled on session-bound runs until confined test execution exists. The approval hook protects
  `session.json`, its lock files, briefs and `work/*.result.json` (including
  Windows case, trailing-dot/space spellings and junctions), prompts for `session release`, and verifies `session.json`
  in `chair_stamp_current`.

### Commits
The supervisor commits. It requires the current session and run epochs, a passing gate for exactly the staged change
(`staged_fingerprint`), and a feature branch. It then records the full commit ID. After a crash it looks in Git before
doing anything. Pushes, merges and releases are still only recorded as requests.

Just before it publishes, the step notes the exact commit in the session folder. If it dies before its result is
written, the supervisor first makes sure that nothing of the step still runs. It then looks for that commit on the
task's branch. If it is there, the original step is recorded as done, even when the epoch has changed since. Otherwise
the step is interrupted. No chair claims the commit and nothing is published, so the rule on who may commit is the same.

### Telling outcomes apart

| Outcome | Evidence | What follows |
| --- | --- | --- |
| Good turn | Normal exit and a valid answer with the right turn ID | Apply it |
| Unusable answer | Empty, cut off, not JSON, or a tool was refused | Ask once more with the reason; counts towards the three |
| Login problem | Error output, confirmed by `confirm_runtime_auth` | Chair blocked, another member selected |
| Quota used up | Error output, confirmed by a fresh quota reading | Immediate succession |
| Too slow | Time limit | Host exits |

Text written by the model is never used as evidence of a login or quota problem.

### Quota
The supervisor reads quota with the existing probes, which use no model turns, in the background so that a slow probe
cannot delay a tick. A reading is reused for 3 minutes, or 1 minute when the projected use is within 10 minutes of the
threshold. A fresh one is taken before a successor starts and after a quota error. `council_registry` keeps the history and
supplies the rate and confidence. A failed probe means "unknown", which ranks last, and not a broken configuration.
Thresholds stay fixed until phase 5.

## 4. Gaps in today's code that this closes

- No code moves run ledgers with the session, and `session["reviewers"]` is never filled.
- A running worker that is not also a chair, such as OpenRouter or Ollama, cannot be checked. After three checks it is
  marked interrupted although it is still working.
- A task can be finished, and a session completed, while its work is still running.
- `ProcessAgent.start` passes the whole environment on, including API keys.
- The approval hook protects `chair.json` and `gate.json` from editing, but not a session's `session.json`.
- `council_registry.py` is not connected to sessions and is not in the release.

## 5. Tests

**Offline, with stand-in CLIs:** every row of the outcome table for each CLI; answers with a stale epoch, unknown fields
or injected flags; a 20-minute wait on a fake clock; the supervisor killed before and after each launch, ledger move and
commit; a succession while a worker runs. They must show one writer, no repeated work, no double commit and no process
left behind.

**Live, with the owner present:** a fresh throwaway repository outside the temp folder, on a feature branch, for each row.

| First chair | Successor | Reviewer |
| --- | --- | --- |
| Codex | Claude | Gemini |
| Claude | Gemini | Codex |
| Gemini | Codex | Claude |

The first chair has one small change made by a worker. The owner then asks for the successor with `session prefer`, which
gets the change reviewed, gated and committed. A row passes when:

- both chairs acknowledged, in two epochs, and the first left a checkpoint and no processes;
- the successor worked from the session's records alone;
- there is exactly one new commit, on the feature branch, with a review from the current epoch;
- quota readings for all three members were measured, not unknown;
- nobody was prompted, and nothing outside the repository changed.

`session prefer` shows that a handover works. It does not show real exhaustion, which is phase 4. Every row needs Codex, and
its weekly quota is used up until 2026-12-21 00:00 UTC, so the live tests come after that.

## 6. Work items

| # | Item | Needs | Status |
| --- | --- | --- | --- |
| P3-1 | Quota readings: connect and package `council_registry`, background probes | | Done |
| P3-2 | Requests and dispatch in the engine and supervisor, worker checks, completion guards | | Done |
| P3-3 | Chair host, turn format and outcome table, with a stand-in model | P3-2 | Done |
| P3-4 | Session-owned runs (`session.json` authority, lazy entry, `session release`); reviewers filled in; `session.json` and stamps protected by the hook | P3-2 | Done |
| P3-5 | Supervisor commits | P3-4 | Done |
| P3-6 | `session supervise` with real chairs, recovery tests, then the live handovers | All | Code and offline recovery tests done; live handovers remain |

Each item is its own reviewed pull request. P3-2 and P3-4 get the deepest review, because they decide who may act.

**Left out:** API chairs, chairs that edit files, several chairs at once, adaptive thresholds, and carrying out granted
pushes, merges or releases.

## 7. Main risk

Authority for session-bound runs now lives in `session.json` (checked under `session.lock` -> `chair.lock` at
admission), removing dual-authority ledger moves. The main remaining risk is keeping a clean boundary across processes
between admission, post-publish finalization, lazy-entry reviewer capacity, `session release` fencing, and commit-gate
stamp freshness; P3-4 tests exercise each of these boundaries directly.
