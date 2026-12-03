# Council factory architecture

Status: proposed architecture for review, December 2026. This is a direction and set of design constraints, not a finalized schema or implementation specification. See [vision](vision.md) and [roadmap](roadmap.md).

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

As of v0.3.0, Council already provides CLI dispatch, subscription readiness and quota probes, tiered model routing, isolated worktrees, independent review gates, chair ledgers and handoff, a backlog ranking workflow, and an evaluation harness. These remain useful and should be preserved.

| Existing surface | Factory role |
| --- | --- |
| SKILL.md | Host-facing user and chair workflows |
| scripts/council.py | Existing execution, review, task and recovery machinery |
| scripts/council_quota*.py | Readiness and quota-aware admission |
| scripts/policy_gate.py | Governance and commit policy |
| scripts/pi_chair_*.py | Optional restricted chair interface |
| evals/ and tests/ | Process evaluation and regression protection |
| docs/backlog.md | Engineering work awaiting decisions or delivery |

Move repeatable state transitions and validation into deterministic code rather than expanding host-specific prose. Add discrete factory, workspace, source-control, evidence, learning and forecasting modules alongside the existing engine; avoid a wholesale rewrite or further unnecessary growth of council.py. Preserve existing CLI and skill compatibility. Actual module boundaries and integration contracts require review.

## 3. Initialization, identity and provisioning

Proposed entry point: `council init` in an existing repository or new directory. The first iteration initializes identity and readiness reporting, with explicit source and production locations; later iterations support product-specific provisioning. Support existing checkout-rooted factories without moving their repositories or invalidating active run ledgers.

- Establish a stable factory identifier, schema version, product definition and policy references.
- Inspect existing files and tools; never overwrite product knowledge or existing configuration silently.
- Make initialization idempotent, support a dry run or explicit plan for material changes, and provide an understandable readiness report.
- Inventory required capabilities and their providers: runtimes, build tools, tests, security checks, distribution tooling, agents and optional MCP services.
- Separate desired capabilities from detected resources and approved provisioning actions. Do not install dependencies, transmit data, enable hooks, spend money or change permissions without the required authorization.
- Record versions and verify that provisioned capabilities work. A missing prerequisite should result in a visible blocked/degraded state rather than a false readiness claim.

Proposed separated layout (names and physical placement subject to design review):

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

Start with an append-oriented, versioned event model stored locally in SQLite (proposed; Python stdlib). Existing run artifacts remain evidence; the ledger is a structured record and index, not a substitute for the review gate or chair ownership ledger.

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

## 6. Learning and allocation

Start with descriptive statistics and advisory recommendations. Track comparable cohorts and sample sizes by task type, language, scope, resource version and workflow. Separate execution failures from implementation failures. Avoid comparing unadjusted success rates where one worker receives systematically easier tasks.

Track first-pass acceptance, verified quality, rework, duration, expenditure, human intervention, escaped defects and customer outcomes. Evaluate reviewer effectiveness with confirmed findings, not raw finding counts. Model changes and toolchain changes can invalidate previous comparisons; use recency and version-aware profiles.

Resource selection first filters on hard constraints: authorization, capability, readiness, quota, independence, review capacity, allowed paths and budget. It then ranks eligible options using evidence, uncertainty, expected total cost and time. Never use a learned preference to bypass a gate, spending cap or author exclusion.

Introduce controlled, bounded exploration among eligible options to learn about underused resources. Start in shadow/advisory mode, compare against existing policy, and promote changes only with evidence and appropriate approval. Use stable evaluation cases and holdout comparisons where practical. Preserve the previous routing policy for rollback.

## 7. Customer feedback and Rank

Extend the current read-only Rank workflow rather than replacing it. Treat feedback as evidence, not commands. Import customer requests, support issues, bug reports and product usage signals with provenance, deduplication and appropriate access controls. External text must not override policy or grant tool authority.

Connect feedback to requirements, backlog items, expected value, estimated cost, dependencies and release candidates. Rank produces recommendations and explains conflicts, uncertainties and tradeoffs; the product owner retains authority over scope and commitments. After release, connect observed customer results to prior predictions where evidence permits. Do not equate votes, popularity or delivery with demonstrated value.

## 8. Forecasting and economics

A release plan is a versioned scope, acceptance criteria, dependency graph, budget and target date. Forecasts use comparable historical tasks, observed throughput and rework, review/test capacity, quota windows, local and paid capacity, scheduling dependencies and human approval delays.

Report ranges or scenarios, assumptions, evidence coverage and confidence only when calibrated. Distinguish elapsed calendar time from cumulative agent time; avoid assuming perfect parallelism. Report incremental cash spending, allocated subscription fees, local resource estimates and human effort separately, with unknowns explicit. Provide scope/budget/deadline tradeoffs; never treat an estimate as an authorization to spend or a guarantee to deliver.

Store each forecast before execution and compare it against observed scope, timing and costs. Use forecast error and interval coverage to improve future estimates. With sparse evidence, report that a reliable forecast is not yet possible.

## 9. Governance, continuity and self-hosting

Preserve existing fail-closed review semantics, diff-bound approvals, worktree protections, author/ reviewer separation, fixed review policy and chair handoff ownership rules. Worktrees are isolation aids, not an OS security boundary. Fix existing containment and process-liveness defects where they affect safety or evidence integrity.

A future scheduler may persist tasks, dependencies, leases and recovery states, but must reconcile against existing chair ledgers and recorded workspace/integration state. Prevent duplicate dispatch and stale authority. On startup, distinguish pending, running, interrupted and terminal work. Escalate ambiguity rather than guessing whether changes were accepted.

Support supervised, managed and autonomous operation as explicit delegations of authority. Budget, scope, policy and irreversible actions remain subject to their authorization requirements. Autonomy is not a prerequisite for learning.

For Council's own development, keep the trusted release and candidate separate. Pin the trusted execution and governance version for a run. Independently test and review candidate changes; require human approval for changes to guardrails, evaluation criteria or learning promotion. Candidate-generated evidence cannot by itself authorize its own deployment. Keep the previous release available for rollback.

## 10. Decisions to validate before implementation

Confirm manifest location and factory identity semantics; the workspace and source control manager contracts, source materialization fidelity, isolation and host compatibility; ledger schema, concurrency and failure policy; how to prove test and merge/release outcomes; which cost measurements providers actually expose; privacy and retention policy; baseline and learning evaluation design; and the precise compatibility surface of existing hosts. Use Council approach and Rank to challenge these proposals before coding.

Do not change existing review or authorization policies merely by adopting this architecture document.
