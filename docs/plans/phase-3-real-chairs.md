# Phase 3: real chairs

**Status:** approved by the owner on 2026-12-17. P3-1 to P3-4 are implemented.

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
`reconcile` and `ask_owner`. `commit` and `request_action` come with P3-5, because until then there is no commit to act on. The host checks types, lengths, unknown fields and allowed values, then calls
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
   checks the member, tier and brief when the step runs, and its refusal reaches the chair as the result.
2. The supervisor saves a process key on the request, then starts the matching Council command through
   `council_process.start`. One key never starts two processes.
3. The outcome is read from the run's own records, never from the exit code alone. The step writes it as its last act,
   and the supervisor then stops whatever helper the step left behind. Git's file monitor, for example, never exits.

After a crash, a request without a process starts on the next tick, and one with a process is picked up again by its key.
If the key is spent and there is no clear result, the work is marked interrupted for the chair to inspect. A write is
never repeated automatically. Workers are not stopped when the chair changes. Cancelling the session stops both.

Each reviewable change gets one Swarm run. Council's existing rules for worktrees, reviews, spending limits and
self-review apply unchanged.

### Moving the run ledgers
The succession plan says a session transfer also moves the chair ledger of each open run. That code does not exist yet.
Without it, the new chair would lead the session while the old one still leads its runs.

The session records every run it creates, with the chair that asked for it. Each active run whose ledger names another
chair than the lease moves to the lease's chair, through the existing `_offer_chair` and `_accept_chair` in one save,
as `chair takeover` does. Active runs are each open task's current run and any run that still has a process. A finished
task's run keeps its chair, and with it its approvals and reviewers.

- **When.** Runs move at RESUME, after the successor started and acknowledged, and only while it is alive. One that
  exits there is replaced, and a successor that fails before then never
  becomes a past chair of a run, which would keep it from reviewing there. No work starts before RUNNING, so the
  successor cannot act in a run that is not its own. While RUNNING, runs are checked on every tick as well, because a
  step from an earlier epoch may still create its run.
- **Waiting for work.** A run moves only while none of the session's work runs in it and no finished step left a
  process that could not be stopped. A step from an earlier epoch can no longer stage or publish once its run has moved,
  so the run waits for its result instead of losing it. The successor goes on meanwhile; only new steps in that run
  wait until it has moved. RESUME waits, with a `ledger` block, only for runs that could move but did not. The
  successor renews its own lease meanwhile, and a lease that ends while it waits moves nothing.
- **Only the session's own moves.** A run moves only if nobody changed it outside the session: it still has the chair
  that created it and no transfer, or its last transfer was one of this session's. Each move uses an offer ID made from
  the session and epoch, so a repeat after a crash finds the move done and only records it. A run changed by hand is
  left alone and named in a `ledger` block, for the owner, also while RUNNING. No step is asked for in it meanwhile, and
  one that was waiting ends with that reason.
- **No prompts.** Git changes since the run's checkpoint are recorded in the journal and do not stop the move: a
  session chair only reads files. Every step's processes are stopped before the session stops waiting for it, so the
  move states that the workers have stopped.
- **Settling leftovers.** A step runs only in a run whose ledger is exactly as the session recorded it. Before it runs,
  what earlier steps left unfinished in its run is marked as inspected, as `chair reconcile` does: the chair asked for
  this step after reading the last result. No step starts in a run, for any chair, while a process an earlier step
  left there still runs.
- **Unchanged chair.** When the same chair is selected again in a new epoch, its runs stay as they are, and so do their
  verdicts and approvals.

At SELECT, the open tasks' runs fill in `session["reviewers"]`: the mandate's chairs that are neither an author nor a
past chair of the run. When a run has no more of them left than it needs votes, only its own count. Selection takes them
last, so a change keeps its reviewers. The approval hook refuses edits to a
session's `session.json`, its lock files and the results of its work (`work/*.result.json`).

### Commits
The supervisor commits. It requires the current session and run epochs, a passing gate for exactly the staged change
(`staged_fingerprint`), and a feature branch. It then records the full commit ID. After a crash it looks in Git before
doing anything. Pushes, merges and releases are still only recorded as requests.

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

| # | Item | Needs |
| --- | --- | --- |
| P3-1 | Quota readings: connect and package `council_registry`, background probes | |
| P3-2 | Requests and dispatch in the engine and supervisor, worker checks, completion guards | |
| P3-3 | Chair host, turn format and outcome table, with a stand-in model | P3-2 |
| P3-4 | Run ledgers move with the session; reviewers filled in; `session.json` protected by the hook | P3-2 |
| P3-5 | Supervisor commits | P3-4 |
| P3-6 | `session supervise` with real chairs, recovery tests, then the live handovers | All |

Each item is its own reviewed pull request. P3-2 and P3-4 get the deepest review, because they decide who may act.

**Left out:** API chairs, chairs that edit files, several chairs at once, adaptive thresholds, and carrying out granted
pushes, merges or releases.

## 7. Main risk

Authority is recorded in two places, the session and each run ledger, and a crash between them could leave the old chair
able to publish. If the crash tests for P3-4 cannot show that this is closed, phase 3 will only hand over when no work is
running, and the owner will be told about that limit.
