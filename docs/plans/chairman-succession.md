# Automatic chairman succession

Status: draft, authority model decided by the owner, 2026-12-16. Implements the owner's specification "Automatic Chairman
Succession and Resource Management". Extends backlog B-05. Phases 1 and 2 are implemented (`scripts/council_session.py`,
`council.py session`, `session supervise --detach`, process containment, and `tests/test_session_recovery.py`). Phase 3
items `P3-1` through `P3-4` are merged to `main` (2026-12-18); `P3-5` (supervisor commits) and `P3-6` (`session supervise`
with real chairs and live handovers) remain — see [the Phase 3 specification](phase-3-real-chairs.md).

**Goal.** A user starts a session and walks away. Council works across successive chairs, hibernates when
no chair has quota, and resumes by itself until the work is done or a person is really needed.

## 1. What exists and what is missing

| Requirement | Already there | Missing |
| --- | --- | --- |
| Exclusive authority | `chair.json`: one chair, an epoch on every command, offer IDs, journaled transfers, refusal of stale epochs | Expiry and replacement without a person; authority above a single run |
| Handoff | `chair handoff` with notes and a launched successor | Automatic trigger; continuity when no notes were written |
| Quota | Live probes for Codex, Claude and Gemini with windows, reset times and shared buckets; `near`, `critical` and `exhausted` levels; cooldowns | Consumption rate; a stored registry; measured, estimated or unknown labels on each value |
| Subordinate work | Live operations are adopted across a transfer, then reconciled | Reconciliation without a person when the evidence is clear |
| Durable state | Run ledger, Git fingerprints, operations, blocked steps, Swarm checkpoints and heartbeats | Objectives, constraints, decisions, task graph, open questions and pending external actions as structured records |
| Process control | Worker timeouts; successor windows started outside the caller's process tree | Containment of a retired chair's process tree (B-04) |
| Runtime | None. Every command is started by an agent and then exits | A supervisor that outlives every agent |
| Hibernation | Reset times are known | State, wake-up and reactivation |

## 2. Conflicts to resolve

1. **Reviewers run out.** A former chair can never review its run. With three cloud members, two successions
   inside one run leave no independent reviewer, so its gate can never pass. *Resolution:* put a **session**
   above runs. The session outlives many chairs; each reviewable change keeps its own short run, authors and
   fixed policy. The selector prefers a successor that keeps the open run reviewable, and prefers to rotate
   between changes. The quorum is never lowered. If no independent reviewer remains, that change waits as
   blocked and other work continues.
2. **Confirmation.** Every transfer needs `--user-confirmed`, and the policy hook asks. *Resolution:* the user
   grants a recorded, revocable **succession mandate** when the session starts: which members may chair,
   spending limits, the soft threshold and any delegated actions (section 5). Transfers inside the mandate need no prompt. Manual transfers
   outside a session keep today's rules.
3. **Fencing stops commands, not edits.** A stale epoch blocks `council.py`, but an old agent can still write
   files. *Resolution:* the runtime contains and ends the processes it launched, and confirms that before a
   successor may write. A founding interactive CLI was not launched by Council, so it cannot be ended safely;
   the policy hook refuses its writes once its epoch is stale, and where hooks are absent the successor
   works in a separate worktree.
4. **Expiry is not proof of death.** An expired lease ends authority. It does not prove that a writer stopped.
   New writes to the same workspace wait for verified process exit, as the resource plan already requires.
5. **Roadmap order.** A scheduler was planned for 0.9, after F-010, B-06 (code) and B-07, and ADR-001 asks for a
   language evaluation before a durable scheduler. The owner has now made this foundational. *Resolution:*
   build it in Python as an opt-in module against mock agents. Before unattended use on real work, run it
   from an installed release, never from the checkout it is editing (the F-010 boundary), and land B-04.

## 3. Design

**Session.** `.council/sessions/<id>/session.json` holds the current state and its history in one file, replaced
atomically under a lock, so the two cannot disagree after a crash. Records: objectives, constraints, decisions, tasks with dependencies,
runs, assignments, open questions, test results, pending external actions, grants, mandate, lease and succession history.
Commands write these as work happens. Handoff notes are an optional addition, so an emergency successor can be
briefed from records and Git alone.

**Lease.** Chair, epoch, process key and the time it was last renewed. The epoch is the fencing token and only
increases. A chair whose lease has ended, or that was found lost, is refused at once and cannot renew itself. A chair renews by recording work or with `renew`; a chair that is silent for
30 minutes, or whose process is gone, is replaced. One that only cannot be reached, or whose login or configuration
looks broken, is replaced after three such observations in a row. A session transfer also moves the chair ledger of each open run, through the existing code.

**Runtime.** One deterministic step, `session tick`: read state, observe, take at most one journaled transition,
save. A supervisor process calls it in a loop. Because each tick is idempotent, a crash or restart just runs the
next tick. The supervisor starts outside any agent's process tree, as `chair handoff` windows now do. No LLM runs
while it waits.

**States.** INITIALIZING, RUNNING, SUCCESSION, HIBERNATING, REACTIVATING, BLOCKED, COMPLETED, CANCELLED. Quota
exhaustion leads to HIBERNATING. An expired login, invalid configuration or a required approval leads to BLOCKED,
and only when no other eligible chair or task can proceed.

**Chair adapter.** One narrow contract over the existing adapters: `status()`, `start(brief, key)`, `alive(key)`,
`request_checkpoint(key)` and `stop(key)`. The session records the key *before* it starts anything, and one key never
starts two processes. `stop` returns true only when nothing started under that key is left, even if the start failed
or its caller died. Until it does, no successor starts; then its quota and login are checked once more. Capability and quota discovery stay in the existing modules. The mock agent implements the same contract.

**Trigger.** Soft threshold 90% of any applicable window by default, configurable. A successor needs 5 points of
headroom below it, or it would hand off again at once. Buckets are keyed by account and
provider bucket, so two models on one pool are exhausted together. Unknown quota is never treated as healthy: such
a member ranks after measured ones.

### Recovery at each stage

| Stage | If it fails or the runtime dies here |
| --- | --- |
| DETECT | Nothing changed. The next tick observes again. |
| QUIESCE | Stop new dispatch. After a time limit, continue; live workers stay attached to the session. |
| CHECKPOINT | The outgoing chair gets a bounded time to add notes. Without them, use the structured records. |
| SELECT | No candidate: HIBERNATING until the earliest reset. |
| TRANSFER | One atomic write under the lock. It either happened or it did not; the transition ID prevents a repeat. |
| RESTORE | The successor fails to start or does not acknowledge: end it, exclude it for a cooldown that doubles each time, select again. After four failures in a row it waits for the owner's `retry`. |
| RESUME | Reconcile interrupted work from evidence. Ambiguous writes are held, never replayed. |

## 4. Phases

| Phase | Status | Content | Done when |
| --- | --- | --- | --- |
| 1. **Mock quota exhaustion** | Done | `scripts/council_session.py`: records, lease, tick, selector, hibernation. Scripted mock agents and a fake clock. | Every acceptance criterion passes offline except real process containment. No subscription is used. |
| 2. Runtime process | Done | Detached supervisor, restart recovery, process-tree containment (B-04), cancel, pause and resume. | Mock agents run as real processes; killing the chair or the supervisor at each stage recovers. |
| 3. Real chairs ([specification](phase-3-real-chairs.md)) | In progress (`P3-1`–`P3-4` done; `P3-5`–`P3-6` open) | Adapters for Codex, Claude and Gemini chair turns; live quota registry with consumption rate and confidence. | One supervised live succession per member, with the owner present. |
| 4. Wake-up and visibility | Open | Reactivation after reboot, `session status`, event log entries, notification on BLOCKED. | A live hibernate and resume across a real quota reset. |
| 5. Unattended use | Open | Run from an installed release; dynamic thresholds from recorded consumption and handoff cost. | The owner starts a session, leaves, and the work completes. |

Phase 1 acceptance tests, named after the specification: proactive A to B; A to B to C; chair killed without
warning; incomplete handoff; two claimants, one winner; stale chair reconnects and is refused; shared pool exhausts
two routes; hibernate when all are exhausted; reactivate at reset; restart the runtime at every stage; uncommitted
work and assignments preserved; cancel during hibernation; zero prompts across a full cycle. Delegation adds: an
ungranted push is queued while other work continues; a grant survives succession; an item added after a phase grant
is not covered; a failed gate stops a granted merge.

Learning-based chair selection stays out of scope. The selector is one replaceable function, and each decision is
journaled with its inputs so later evaluation has data.

## 5. Authority of an unattended chair

Decided by the owner on 2026-12-16. By default a chair may do everything up to committing on a feature branch.
Merges, pushes, releases and extra spending wait for the owner, who can delegate them per work item.

**Grant.** `{id, actions, scope, limits, granted_at, expires, revoked_at}`
- *Actions:* `merge`, `push`, `release`, `spend`. Each is named separately; merge does not imply push.
- *Scope:* one work item, or a phase. A phase grant covers the items in that phase when it was granted. Items
  added later need their own grant, so a chair cannot widen its authority by adding work.
- *Limits:* target branch for merge and push, version for release, an amount for spend. Every grant must set them.
- *Use:* a request names the full commit ID. Using it checks the grant again, works once, and covers only that commit. An
  unused approval ends with its work item.

**Rules**
- Only the owner grants. `session grant` goes through the policy hook's approval prompt, as transfers do now. A
  chair can request a grant, never approve one.
- A grant belongs to the session, so it survives succession. It ends when its item completes, or when revoked.
- A grant replaces the owner's approval only. Tests, independent review and the gate must still pass on the
  exact change, and a reduced quorum or gate override is never covered.
- Force-pushes, history rewrites, and changes to policy, grants or approvals cannot be delegated.
- Each use is journaled with the grant ID. Without a matching grant the action is queued, `session status` shows
  it, and other work continues. The session is BLOCKED only when nothing else can proceed.
- The policy hook must recognize grants before any of this works for a real push or merge. That is a governance
  change, so it lands under the F-010 boundary with its own review. Phase 1 tests the rules with mock actions.

Automatic successors run without their own interactive terminal, because an interactive CLI stops at its first
permission prompt. `session status` and a live log show what they are doing, and `chair handoff` remains the way to
take over in a visible window.
