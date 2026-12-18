# Council factory architecture

> **Archived (2026-12-18):** Deferred long-term factory architecture proposal. See [docs/README.md](../README.md) for current active documentation.

Status: direction approved in principle on 2026-12-03 with amendments (Council review `20261203-factory-vision-review`). This is a direction and set of design constraints, not a finalized schema. The first implementation slice is specified in the [0.4-α plan](0.4-alpha-evidence.md), and the technology choice in [ADR-001](../adr/ADR-001-core-programming-environment.md). See [vision](../vision.md) and [roadmap](../roadmap.md).

## 1. Factory as the primary abstraction

A factory is a persistent, identifiable production environment associated with a product source repository but not necessarily rooted in a Git checkout. The factory owns production; Git owns the authoritative version history. It owns product intent, policy, production history, resource requirements and durable work state. An agent session is an interface or participant; a chair coordinates a run within the factory, not the lifetime of the factory.

```mermaid
flowchart TD
    Owner[Product owner / business functions] --> Factory[Factory identity and orchestration]
    Feedback[Customer feedback and usage evidence] --> Rank[Rank and product planning]
    Factory --> Rank
    Rank --> Plan[Release scope and task graph]
    Plan --> Route[Resource selection and scheduling]
    Repository[Authoritative Git repository] --> SCM[Source control manager]
    SCM --> Work[Isolated production workspaces]
    Route --> Work
    Work --> SCM
    SCM --> QA[Integration tests and independent review]
    QA --> SCM
    SCM --> Release[Approved delivery]
    Release --> Feedback
    Plan --> Ledger[Production evidence and predictions]
    Route --> Ledger
    QA --> Ledger
    Release --> Ledger
    Ledger --> Learn[Learning and forecasting]
    Learn --> Rank
    Learn --> Route
    Learn --> Owner
```

Keep product management, engineering, QA, operations, finance, marketing and governance as persistent organizational functions. They need not each have a permanent AI agent. Assign roles according to capability, independence and authority.

## 2. Existing foundations and module boundaries

As of v0.4.0, Council provides CLI dispatch, quota probes, tiered model routing, isolated worktrees, independent review gates, chair ledgers and handoff, backlog ranking and an evaluation harness. Claude, Codex and Gemini can chair. Pi chairs are retired.

| Existing surface | Factory role |
| --- | --- |
| SKILL.md | Host-facing user and chair workflows |
| scripts/council.py | Existing execution, review, task and recovery machinery |
| scripts/council_quota*.py | Readiness and quota-aware admission |
| scripts/policy_gate.py | Governance and commit policy |
| scripts/council_swarm.py | Capacity routing, reviewer reservation and submission handling |
| scripts/council_openrouter.py and scripts/council_budget.py | Metered worker, cost reservations and spending limits |
| scripts/council_events.py and scripts/council_report.py | Dispatch and classification evidence, read-only record counts |
| evals/ and tests/ | Process evaluation and regression protection |
| docs/backlog.md | Engineering work awaiting decisions or delivery |

Move repeatable state transitions and validation into deterministic code rather than expanding host-specific prose. Add discrete factory, workspace, source-control, evidence, learning and forecasting modules alongside the existing engine; avoid a wholesale rewrite or further unnecessary growth of council.py. Preserve existing CLI and skill compatibility. Actual module boundaries and integration contracts require review.

### Responsibility boundaries proposed on 2026-12-16

The four domains describe responsibilities within the existing design. They require no service split. CLI and skill workflows remain supported without a browser, a trained model or network participation.

| Domain | Responsibility | Limit |
| --- | --- | --- |
| Core | Own authoritative work state, inventory, permissions, budgets, gates and integration. | Recheck eligibility and authority at action time even when a client already checked. |
| Intelligence | Retrieve decisions, build local profiles, advise and evaluate. | Can abstain. Cannot authorize work, spend or its own promotion. |
| Control Room | Present local read-only projections first. | Show source, scope, freshness and unknowns. Future commands must use Core’s authorization and reject stale state. |
| Network | Exchange optional, evaluated observations or updates. | No production credentials, votes or automatic promotion. |

Start the Control Room with a static snapshot of report and Swarm status data. Show what is waiting, which verification is missing and which costs are reserved or settled. Never infer a gate from activity counts. Evaluate a server or event stream only after demonstrating a need and reviewing the stack under ADR-001.

## 3. Initialization, identity and provisioning

**Current decision (2026-12-03):** a factory remains rooted in its Git main checkout, with control state in the ignored `.council/` directory. Today's chair ledger, gate, task, cleanup and policy-gate code resolve the run folder and repository from that checkout (`repo_root()`, `main_checkout()`, `run_dir.parents[2]`), so the separated layout below would break them. The manifest, `council init` and the separated layout (F-002, F-003) are deferred strategic objectives. Revisit them when a second checkout, a multi-repository product or a recovery workflow creates a concrete identity requirement. Until then, the repository's main checkout is the factory's identity. Any future identity must define the behavior of clones, linked worktrees and restored copies, and must not move active chair authority or duplicate history.

Proposed long-term entry point: `council init` in an existing repository or new directory. The first iteration initializes identity and readiness reporting, with explicit source and production locations; later iterations support product-specific provisioning. Support existing checkout-rooted factories without moving their repositories or invalidating active run ledgers.

- Establish a stable factory identifier, schema version, product definition and policy references.
- Inspect existing files and tools; never overwrite product knowledge or existing configuration silently.
- Make initialization idempotent, support a dry run or explicit plan for material changes, and provide an understandable readiness report.
- Inventory required capabilities and their providers: runtimes, build tools, tests, security checks, distribution tooling, agents and optional MCP services.
- Separate desired capabilities from detected resources and approved provisioning actions. Do not install dependencies, transmit data, enable hooks, spend money or change permissions without the required authorization.
- Record versions and verify that provisioned capabilities work. A missing prerequisite should result in a visible blocked/degraded state rather than a false readiness claim.

Long-term separated layout option (not adopted; names and physical placement subject to design review):

```text
factory/                    # not a Git repository
  council.factory.json       # factory identity / repository binding
  repository/                # authoritative source checkout, controlled access
    .git/
    docs/                    # versioned product intent, backlog and policies
    src/
  production/                # isolated, ordinarily Git-free worker directories
  testing/                   # disposable test environments and temporary fixtures
  integration/               # trusted staging / integration workspace
  artifacts/                 # immutable change sets, build and test evidence
  .council/                  # trusted local control state
    factory.db
    runs/
```

This is a logical layout, not a security boundary. Actual directories may reside on different volumes or machines; the integration area may use a controlled Git checkout or worktree. Production and testing must be outside the authoritative Git tree and any ancestor Git checkout where repository discovery would defeat separation. Keep portable product policies versioned in the authoritative repository; bind local operational configuration to their approved revision. For an existing checkout, support an explicitly configured external production root rather than requiring repository relocation. Preserve the current .council ignore contract for legacy checkout-rooted operation and the existing global usage ledger. Do not store credentials in the manifest. Version-controlled product policies and local operational state have different lifecycles. Define backup, export and restoration of the evidence ledger; an ignored directory is not a durable backup. Clones and branches must not accidentally double-count events or acquire conflicting identities. Cross-machine coordination can be introduced later without making the first release depend on a server.

## 4. Separate production from source control

See [production workspace architecture](production-workspaces.md) for the proposed workspace and integration contracts, migration, test strategy and benchmark. Council currently uses Git for worker lifecycle, repository integrity checks, change detection and review binding. Keep Git authoritative for source history and final integration, but make it an explicit factory service rather than a prerequisite for ordinary editing, building and testing.

Introduce a workspace abstraction with the existing Git worktree backend and an opt-in filesystem backend. A trusted source control manager materializes an immutable base revision, validates a worker's returned change set, integrates it into an isolated candidate, and publishes only after the existing independent gate and authorization requirements are satisfied. Workers do not need authoritative repository credentials or write access. Some tasks and hosts may still require a Git workspace; preserve that option and report the selected backend.

Treat workspace separation as an early architecture decision and benchmark it before widespread adoption. Do not weaken repository integrity checks, author provenance, exact-diff approvals or recovery semantics to improve speed.

## 5. Production evidence and traceability

### Sources of record

| Record | Scope | Authoritative for | Lifecycle |
| --- | --- | --- | --- |
| Per-repository production event log (`<main checkout>/.council/events/production-v1.jsonl`, introduced by A-2) | One repository | Production events: dispatch outcomes and, later, task, attempt, gate, integration and release events | Append-only, never pruned automatically |
| Run artifacts (`*.task.json`, `*.verdict.json`, `gate.json`, `chair.json`, `*.meta.json`) | One run | Task records, review verdicts, gate decisions and chair ownership, as today | Unchanged |
| Global quota ledger (`~/.council/state.json`) | One machine, all repositories | Quota cooldowns, auth evidence and the short dispatch window used by admission | Pruned after 7 days or 500 rows, as today; preserved unchanged |

The gate, approvals and chair ownership never read the production event log. The log records that something happened; it cannot authorize anything. Reports join the event log with run artifacts and state which source each figure comes from. Derived cross-project intelligence (aggregating several repositories' logs) is deferred until a demonstrated need justifies it. It would be a derived index that can be rebuilt from the per-repository logs, never a new source of record.

Start with append-only, schema-versioned JSON Lines (Python standard library). Consider SQLite or a rebuildable derived index when volume, query needs or concurrency evidence justify it. Do not make a database the primary record before then.

### Durable telemetry requirements

- **Concurrent writes:** several Council processes (parallel consults and reviews, a draining worker after a chair transfer) may append at once. Each event is serialized to one complete line and appended under an exclusive cross-process file lock, then flushed to disk before the lock is released. Readers ignore a trailing partial line and report it.
- **Duplicate events:** every event carries an `event_id` derived from an immutable attempt identity and the event kind. For a ledgered run, the attempt identity is the run ID plus the producing operation ID, which an adopted operation keeps after a chair transfer. Otherwise it is a fresh random ID allocated once per dispatch, before the worker starts. A retried append of the same event therefore reuses its ID, while distinct attempts (retries, `--continue` rounds) never share one. Readers deduplicate by `event_id` and report the duplicates they collapsed. Writers never rewrite earlier lines; corrections are new events that reference the corrected `event_id`.
- **No interference with authority:** telemetry is never written while the chair ledger or an operation's publication lock is held. Payloads captured during publication are emitted after those contexts settle, so a slow or blocked telemetry write cannot delay publication, a gate or a chair transfer.
- **Schema evolution:** every event carries `schema_version`. Within a major version, changes are additive only: new optional fields, never renamed or retyped fields. Readers ignore unknown fields and report, rather than guess at, events from a newer major version. A new major version starts a new file (`production-v2.jsonl`) instead of rewriting the old one.
- **Observable write failures:** a telemetry write failure never changes the outcome or exit status of the command that produced it. It always prints a visible warning naming the log and the reason. A best-effort failure record goes to a separate, equally locked failure log. Because that log can fail too, its count is a lower bound, and when completeness cannot be established, reports mark event coverage as unknown. Telemetry failure is never silently swallowed, and missing events are never counted as zero.
- **Durability:** `.council/` is ignored by Git, which makes it local state, not a backup. Export and restore are later work (increment 2). Until then, reports state that the log is a single local copy.

### Consistent report snapshots

A report reads a point-in-time snapshot and labels it. Concurrent changes must not silently distort the result. Checking files one at a time is not enough: a task or gate can publish between two reads, pairing individually stable files from different states. The unit of consistency is therefore the **run folder**, certified by an optimistic double read:

- **Pass 1:** list every file in the run folder, then read and hash each one.
- **Pass 2:** list the folder again, and stat and hash every file again. The run is **certified** only if both listings and all hashes are identical. Any write during the interval, by a ledgered or unledgered writer, including an operation that starts and finishes within it, changes at least one file and fails certification.
- Retry a failed run a small fixed number of times. If it still fails, report it as `unstable` and exclude it from outcome totals.
- A certified run whose ledger shows a `running` operation, or that holds a live operation lock, is `in-flight`: listed, but its unfinished outcomes are not counted.
- Read the event log after certifying the runs, only up to its last complete line. Events that refer to work newer than a run's certified state are reported as `ahead of snapshot`, not reconciled silently.
- The snapshot digest is the hash of all certified runs' manifests plus the event-log offset. Identical snapshots produce byte-identical machine-readable output; the generation time sits outside the deterministic payload.

This certifies consistency within each run, not a single global instant across runs. Runs are independent records, so the report states this.

The first report (A-1) makes no cross-record claims: each figure derives from one record class, and no figure joins two files. Per-file consistency therefore suffices: each file is read between two stats and reread if it changes, and the event logs are read once up to their last complete line. The per-run double-read certification above is required only for future cross-record claims, and only once writers expose a settled publication boundary. Until then, two identical scans can still certify a writer paused mid-publication ([B-25](backlog-history.md#b-25-open-review-findings-on-the-04-α-plan) item 1).

### Outcome evidence

Each [outcome level](../vision.md#three-kinds-of-institutional-intelligence) is reported separately, from its own trusted evidence. A report never infers a higher level from a lower one.

| Level | Trusted evidence today | Status |
| --- | --- | --- |
| Worker completion | `*.meta.json` / dispatch event `ok`, exit code, timeout | Available |
| Integrity validation | `*.task.json` `status` (`DONE` vs `VIOLATION`/`FAILED`), violations | Available for tasks; known false-VIOLATION sources B-02 and B-03 must be labelled |
| Verification | Independent verdicts in `*.verdict.json`; trusted test-run evidence | Verdicts available; trusted test evidence not yet recorded (increment 2) |
| Acceptance | `gate.json` decision bound to a staged fingerprint | Final decision per run available. Attribute it to a task only when exactly one integrity-validated task attempt in the run matches the fingerprint and workspace; ambiguous matches are `unknown`. Verdict and gate files keep only the latest round, so first-pass acceptance stays `unknown` until ordered gate and test-cycle events exist (increment 2). |
| Integration | Merge commit observed in the target branch containing the accepted fingerprint | Not yet recorded; report as `unknown` (increment 2) |
| Release | Tagged release containing the integration commit | Not yet recorded; `unknown` |
| Demonstrated customer value | Product-owner feedback records and post-release observations | Manual records from F-009; otherwise `unknown` |

### Versioned on-disk formats

The run artifacts, the chair ledger, the quota ledger and the production event log are compatibility contracts. New fields are additive. A format change that is not additive needs a version bump, a reader that handles every older version still on disk, and a stated rule for older Council binaries that meet newer files (refuse, or read the known subset). Importing or indexing historical artifacts never mints approval and never transfers ownership.

### Event content

Existing run artifacts remain evidence. The event log is a structured record and index of production, not a substitute for the review gate or the chair ownership ledger.

Link stable IDs for factory, release, requirement, backlog item, task, attempt, operation, resource, review, evidence and decision. A task can have multiple attempts, and an attempt can have multiple reviews. Record predictions before outcomes; append corrections rather than silently replacing history.

Capture:

- Task category, language, scope, complexity assessment and relevant context/toolchain version.
- Resource identity: provider, resolved model when known, reasoning effort, tier, adapter and Council version.
- Predicted duration, resource requirements, quality and expected customer value where applicable.
- Actual elapsed and active execution time when observable, tokens or quota usage when available, incremental spend, failures, cancellations and retries.
- Workspace backend, source revision, snapshot and change-set identities; setup, scan, test, integration and cleanup durations, Git subprocess counts and disk use where measured.
- Test execution and results, independent findings, gate verdict, exact reviewed diff fingerprint, approval, merge, release and later regressions as distinct events.
- Evidence provenance, collection time and measurement quality: measured, provider-reported, estimated or unknown.

Unknown values are null, not zero. Subscription quota is not interchangeable with token counts or dollars. Capture partial, rejected, superseded, interrupted and abandoned work, not only successful work. Use event identities and transactional writes to handle retries and concurrent operations without duplication. Reconcile interrupted records without inventing results. Telemetry failure must be visible; a successful production result must not be misrepresented as a failed task, nor may missing evidence silently count toward a learning claim.

Initial integration points include record_usage(), cmd_task(), cmd_run(), cmd_gate(), checkpoint(), and the existing task and gate artifacts. Existing artifact import, if implemented, should identify provenance and incomplete fields; do not reconstruct unsupported historical measurements.

Minimize sensitive data. Record references and structured metrics rather than copying prompts, code, secrets, raw customer information or provider auth. Keep learning data separate from authorization evidence. Cross-factory aggregation should be local and opt-in initially, with explicit export controls.

**Proposed provenance additions.** Record the runtime artifact digest or development revision and dirty state alongside VERSION. Separate requested model and effort from observed identity. Mark unresolved versions unknown. Distinguish self-development, reference exercises and ordinary work. Link Swarm offers, attempts, returns, checkpoints, approvals and charges without counting reservations as settled costs. Preserve gaps across older schemas. Trusted lifecycle evidence waits for F-010.

## 6. Learning and allocation

The [resource management design](resource-management.md) starts with a fixed roster and proposes how to discover model and effort options, reserve concurrent sessions against shared quotas, preserve reviewer independence and control metered spending.

Start with descriptive statistics and advisory recommendations. Track comparable cohorts and sample sizes by task type, language, scope, resource version and workflow. Separate execution failures from implementation failures. Avoid comparing unadjusted success rates where one worker receives systematically easier tasks.

Track first-pass acceptance, verified quality, rework, duration, expenditure, human intervention, escaped defects and customer outcomes. Evaluate reviewer effectiveness with confirmed findings, not raw finding counts. Model changes and toolchain changes can invalidate previous comparisons; use recency and version-aware profiles.

Resource selection first filters on hard constraints: authorization, capability, readiness, quota, independence, review capacity, allowed paths and budget. It then ranks eligible options using evidence, uncertainty, expected total cost and time. Never use a learned preference to bypass a gate, spending cap or author exclusion.

Treat 30 recorded dogfood runs as an **observation checkpoint**, not as enough statistical evidence for adaptive routing. At the checkpoint, review sample sizes per cohort, missing-data rates and whether the reports changed any decision, then decide what to measure next. Adaptive routing needs comparable cohorts with adequate samples, adjustment for task difficulty, and a predeclared comparison against existing routing. Until those exist, recommendations stay descriptive and advisory.

Introduce controlled, bounded exploration among eligible options to learn about underused resources. Start in shadow/advisory mode, compare against existing policy, and promote changes only with evidence and appropriate approval. Use stable evaluation cases and holdout comparisons where practical. Preserve the previous routing policy for rollback.

### Proposed resource profiles and institutional memory

The chair describes role, complexity, risk, privacy, deadline, budget and verification needs. Core reserves review capacity and filters assignments. If the last eligible reviewer would have to author the work, surface the block. Intelligence compares feasible combinations by role, model revision, provider-specific effort, hardware and environment. Record source, date, coverage and uncertainty. Requalify after drift. Discovery grants no access to code or spending authority.

Keep provider claims, independent evaluations, local outcomes and imported observations distinguishable. Start with a curated catalog. Automate discovery when stale entries cause documented mistakes. Record significant dissent in the run synthesis and link consequential decisions to an ADR. Capture alternatives, the minority prediction, confidence, a testable failure, a revisit trigger and an owner. Append dated, independently supported outcomes, including false alarms and unresolved predictions. Measure foresight against comparable opportunities, never agreement with the chair.

### Research questions without delivery milestones

- **Local training.** Compare retrieval, rules and statistics first. Reopen fine-tuning only for repeated errors with enough independent cases across revisions. Keep related retries together, hold out later releases or projects and include maintenance cost. Require an independently measured gain over the strongest simple baseline, owner approval and rollback. Use external tooling and preserve operation without local acceleration.
- **Collective learning.** Start with public fixtures and manually inspectable summaries. Compare pooled advice with local-only advice on held-out factories. Stop if gains fail to transfer. A central operator would need additional justification over exchanging files.
- **Private exchange.** Before any contribution, require separate opt-ins for sending and receiving, field previews, coarse cohorts and rare-group suppression. Exclude code, prompts, secrets, customer data, free text and persistent project identifiers. Define retention, withdrawal, deletion and limits on recalling distributed data. Quarantine anomalies, limit contributor influence and test poisoning. Verify signed versions and independently evaluate, reject or roll back updates locally.

## 7. Customer feedback and Rank

**First step (F-009): manual product-owner feedback records.** The product owner records feedback by hand as small structured files in the repository, so they are versioned and reviewable: ID, date, source category (owner observation, user report, support issue), a short summary written by the owner, the related backlog or roadmap IDs, and optional expected value. Rank may include these records in its input. Automated ingestion of external feedback (issue trackers, support systems, usage analytics) is deferred until there is a real external source and its requirements below are specified. Because the owner writes and commits each record, the injection and privacy exposure stays bounded to what the owner chose to write.

Extend the current read-only Rank workflow rather than replacing it. Treat feedback as evidence, not commands. Before any automated ingestion: quarantine external text from tool-capable sessions, or pass it only as clearly delimited data; define what may be sent to peers and providers; define how deletion reaches saved run copies; and define who validates attribution and deduplication. Import customer requests, support issues, bug reports and product usage signals with provenance, deduplication and appropriate access controls. External text must not override policy or grant tool authority.

Connect feedback to requirements, backlog items, expected value, estimated cost, dependencies and release candidates. Rank produces recommendations and explains conflicts, uncertainties and tradeoffs; the product owner retains authority over scope and commitments. After release, connect observed customer results to prior predictions where evidence permits. Do not equate votes, popularity or delivery with demonstrated value.

## 8. Forecasting and economics

A release plan is a versioned scope, acceptance criteria, dependency graph, budget and target date. Forecasts use comparable historical tasks, observed throughput and rework, review/test capacity, quota windows, local and paid capacity, scheduling dependencies and human approval delays.

Subscription CLIs (Claude, Codex, Antigravity) charge flat fees, share quota buckets across repositories and do not report per-run tokens or cash. Per-task subscription cost therefore cannot be measured; any allocation is an explicit, labelled estimate. Report quota consumption, metered cash spend (for example OpenRouter) and elapsed time as separate quantities. Blocked review and human approval waits may dominate delivery time, so measure them separately.

Report ranges or scenarios, assumptions, evidence coverage and confidence only when calibrated. Distinguish elapsed calendar time from cumulative agent time; avoid assuming perfect parallelism. Report incremental cash spending, allocated subscription fees, local resource estimates and human effort separately, with unknowns explicit. Provide scope/budget/deadline tradeoffs; never treat an estimate as an authorization to spend or a guarantee to deliver.

Store each forecast before execution and compare it against observed scope, timing and costs. Use forecast error and interval coverage to improve future estimates. With sparse evidence, report that a reliable forecast is not yet possible.

## 9. Governance, continuity and self-hosting

Preserve existing fail-closed review semantics, diff-bound approvals, worktree protections, author/ reviewer separation, fixed review policy and chair handoff ownership rules. Worktrees are isolation aids, not an OS security boundary. Fix existing containment and process-liveness defects where they affect safety or evidence integrity.

Swarm currently initializes a one-vote policy and reserves a reviewer. Chair acceptance of a submission supplies no gate vote. Preserve stricter repository requirements. A fresh session with the same model can critique a draft but cannot substitute for a required independent peer. The existing opt-in chair review is subject to authorship and eligibility restrictions.

A future scheduler may persist tasks, dependencies, leases and recovery states, but must reconcile against existing chair ledgers and recorded workspace/integration state. Prevent duplicate dispatch and stale authority. On startup, distinguish pending, running, interrupted and terminal work. Escalate ambiguity rather than guessing whether changes were accepted.

Support supervised, managed and autonomous operation as explicit delegations of authority. Budget, scope, policy and irreversible actions remain subject to their authorization requirements. Autonomy is not a prerequisite for learning.

**Trusted-release execution boundary (F-010).** Establish this boundary before any self-modification that affects governance, approvals, evaluations or evidence integrity. Today, dogfood runs in this repository execute the main checkout's `scripts/council.py`, while candidate code lives in a task worktree. That separates the candidate from the code that gates it only until the candidate merges. Nothing yet prevents candidate code or its tests from writing trusted state such as `~/.council/`, approvals or eval criteria. The boundary must:

- Run the gate, review, approval and evidence-recording paths from a pinned released install (or a hash-verified copy), never from the candidate tree, and record that version in the run.
- Keep candidate code and its tests from writing trusted policy, approvals, eval criteria, the quota ledger or the production event log, enforced where the host allows and reported as a limitation where it does not.
- Require independent review and owner approval for changes to those paths, and keep the previous release available for rollback.

Changes that only add new evidence, which no gate, approval or ownership decision reads, may proceed before F-010 under the current worktree separation, provided existing gate semantics stay unchanged. Examples are the A-1 read-only report and the A-2 dispatch events. Their tests must isolate state through `COUNCIL_STATE_PATH` and temporary directories. Increment 2, which records gate, verification and integration evidence, must wait for F-010.

For Council's own development, keep the trusted release and candidate separate. Pin the trusted execution and governance version for a run. Independently test and review candidate changes; require human approval for changes to guardrails, evaluation criteria or learning promotion. Candidate-generated evidence cannot by itself authorize its own deployment. Keep the previous release available for rollback.

**Proposed F-010 operating model (not yet implemented).** Retain worktrees, optional commit enforcement and explicit user overrides. Record overrides separately from passes. Keep `install --link` for development only. No special dogfooding exemption is needed.

1. **Stable** runs trusted operations. Bootstrap from an independently checked release with owner authorization. Pin its digest, governance version and evaluation baseline for each run.
2. **Candidate** consists of successor source and packaged output. Review the exact artifact independently. Keep candidate-generated evidence insufficient for promotion.
3. **Experimental** is a disposable execution context for the candidate. Isolate writable state and identities, broker capped resource access and test attempted writes to approvals, policy, evaluation fixtures, quota, evidence and release pointers. A temporary directory alone is insufficient. If isolation cannot be enforced, disclose it and move trusted promotion to a capable host.

Require owner authorization for sensitive promotion, including allocation and learning policy. Exercise rollback to the retained release. These are two managed versions and three contexts.

## 10. Decisions to validate before implementation

Confirm manifest location and factory identity semantics; the workspace and source control manager contracts, source materialization fidelity, isolation and host compatibility; ledger schema, concurrency and failure policy; how to prove test and merge/release outcomes; which cost measurements providers actually expose; privacy and retention policy; baseline and learning evaluation design; and the precise compatibility surface of existing hosts. Use Council approach and Rank to challenge these proposals before coding.

Decided on 2026-12-03: the factory remains checkout-rooted (manifest deferred); production event logs are per repository and append-only, with the global quota ledger unchanged; JSON Lines rather than a primary database; outcome levels are reported separately; feedback starts as manual owner records; and the trusted-release boundary comes before governance-affecting self-modification. The core programming environment is the subject of [ADR-001](../adr/ADR-001-core-programming-environment.md): A-1 and A-2 remain in Python, and Python, C#/.NET and Go are evaluated before major architectural expansion.

Do not change existing review or authorization policies merely by adopting this architecture document.
