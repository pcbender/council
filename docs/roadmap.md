# Council strategic roadmap

Status: proposed milestones, amended on 2026-12-03 after the Council review `20261203-factory-vision-review` and the product owner's approval with amendments. Versions below are planning labels, not release commitments or dates. The [vision](vision.md) defines the product; the [archived factory architecture](archive/factory-architecture.md) records the proposed long-term boundaries. The [archived production workspace proposal](archive/production-workspaces.md) details the separation of production from Git. The [archived 0.4-α plan](archive/0.4-alpha-evidence.md) specifies the shipped A-1/A-2 slice, and [ADR-001](adr/ADR-001-core-programming-environment.md) covers the technology stack. The [engineering backlog](backlog.md) remains authoritative for engineering items (`B-NN`) and records which of them gate strategic work.

## Strategy

**2026-12-16 update.** The owner authorized these documentation changes only. Implementation and policy changes require separate decisions. Release 0.4.0 shipped Swarm capacity routing and metered OpenRouter delegation. The 0.4 measurable-factory exit criteria below remain open. Preserve dispatch, review, quota and recovery machinery. Measure each improvement against a baseline. Learn from observed outcomes before making predictive claims. Dogfood every increment, preserve backward compatibility and fix reliability issues that threaten the next milestone.

**2026-12-18 update.** Release 0.5.0 shipped and Automatic Chairman Succession (Phases 1–2 implemented; Phase 3 items `P3-1`..`P3-4` merged) is the active engineering track ([chairman-succession.md](plans/chairman-succession.md), [phase-3-real-chairs.md](plans/phase-3-real-chairs.md)).

Build trustworthy evidence in the checkout-rooted factory first. Telemetry can proceed independently of factory identity and workspace separation. Keep the [profiling trigger](archive/production-workspaces.md#investigation-trigger) for investigating workspace changes.

A milestone is complete when its exit criteria are demonstrated, not when its features have merely been coded. Do not block useful early experiments on arbitrary version numbers.

| Milestone | Objective | Demonstrable exit criteria |
| --- | --- | --- |
| 0.3 — Seed | Existing distributed engineering | Establish a baseline using supported current workflows; document gaps rather than assume full reliability. |
| 0.4 — Measurable factory | Durable per-repository production evidence, outcome-level reports, evidence integrity, trusted-release boundary | A-1 and A-2 accepted; increment 1 reliability and baseline work done; F-010 boundary in place; lifecycle evidence (through integration) recorded for representative real tasks, including failed and interrupted attempts; reports reconcile to source artifacts. |
| 0.5 — Learning factory | Descriptive competency and workflow profiles; advisory recommendations, then bounded adaptive routing | Observation checkpoint at 30 recorded dogfood runs (not a statistical threshold); advisory notes compared with existing routing on predeclared comparable cases; adaptive routing only with adequate cohort samples, difficulty adjustment, safety constraints and rollback. |
| 0.6 — Product-aware factory | Owner feedback, Rank, requirements and release traceability | Trace a manual owner feedback record (F-009) from entry through ranking, approved scope, implementation, verification and post-release observation. Automated external ingestion only after its privacy and injection requirements are specified and a real source exists. |
| 0.7 — Predictive factory | Scope/cost/deadline forecasting | Record forecasts before work; compare them with actual delivery, quota and metered cost; demonstrate calibration or explicitly report insufficient data. Depends on 0.4 telemetry, not on 0.6. |
| 0.8 — Self-provisioning factory | Product-specific toolchain and capability provisioning | Strategic objective, evidence-gated. Demonstrate new and existing project initialization with an approved provisioning plan, readiness checks, safe repeat execution and missing-prerequisite handling. |
| 0.9 — Continuous factory | Durable scheduling and controlled operations | Strategic objective, evidence-gated. Recover from interruption, quota exhaustion and chair changes without duplicate execution or loss of policy; demonstrate authorization and budget limits. Requires B-07 takeover provenance. |
| 1.0 — Integrated factory | Coherent user experience and self-hosting | Demonstrate the end-to-end lifecycle, publish measured dogfood results with limitations, preserve portability, security, recovery and supported host compatibility. |

## 0.4-α: evidence you can trust

Approved for preparation by the product owner on 2026-12-03 as two separate, independently reviewed changes. Full specification and acceptance criteria are in the [archived 0.4-α plan](archive/0.4-alpha-evidence.md). **Both merged on 2026-12-03:** A-2 in [PR #30](https://github.com/pcbender/council/pull/30) (follow-ups in backlog B-26) and A-1 in [PR #31](https://github.com/pcbender/council/pull/31) (merged under a user-approved gate override after a chair handoff; follow-up in backlog B-27). "Accepted" for the 0.4 exit criteria still requires demonstrating them on real dogfood work (F-008).

| ID | Work item | Summary | Dependencies |
| --- | --- | --- | --- |
| A-2 | Durable per-repository production events | Append schema-versioned dispatch and task-classification events, linked to run, task and operation IDs, to `<main checkout>/.council/events/production-v1.jsonl`. Handles concurrent writes, duplicate events, schema evolution and observable write failures. The global quota ledger is unchanged. | None. Additive; no gate, approval or ownership change. Merged first, because history is still being pruned. |
| A-1 | Read-only `council report` | Aggregates run artifacts and, when present, the A-2 event log from one consistent snapshot. Reports the outcome levels separately, with `n=` and `unknown=` on every figure and source references for every outcome. | None for run artifacts; reads A-2 events once A-2 merges. |

Neither change modifies gate, review, approval or chair-ownership semantics, and neither needs F-010 first (see [governance](archive/factory-architecture.md#9-governance-continuity-and-self-hosting)).

## Increments after 0.4-α

| Order | Increment | Contents | Gate to start |
| --- | --- | --- | --- |
| 1 | Evidence integrity and baseline | B-04 process containment; W-001 profiling (Git share of real task time, fixture overhead); W-002 merged with B-12 (fast and full test commands); B-22 eval baseline; label or resolve B-02/B-03 false violations. Items can run in parallel where paths are disjoint. **Next** (gate met 2026-12-03); order in the [December 3 ranking](archive/backlog-history.md#recommended-execution-order). | A-1 merged (the report shows what must be protected) |
| 2 | Live lifecycle instrumentation | Slimmed F-005/F-006: attempt IDs; versioned task and gate schemas; trusted test-run evidence bound to the candidate; integration (merge) events; crash recovery between an operation and its evidence write; export and restore of the event log. | Increment 1, F-010 |
| 3 | Workspace investigation | Apply the W-001 investigation trigger. Decide between in-place worktree and fixture optimization, a W-003 pilot behind an opt-in flag, or deferral, with evidence. | W-001 profile |
| 4 | Advisory routing and predictions | Record predicted duration and review rounds in task briefs; at the 30-run observation checkpoint, review cohort coverage and decide next measurements; shadow-mode advisory notes in `check` and synthesis, with no automatic overrides. | Increment 2 |
| 5 | Owner feedback in Rank | F-009 manual feedback records included in Rank input; trace one record end to end. | A-1 |

### Evidence and usability trials

- **Increment 1.** Specify runtime identity and distinguish configured models from observed versions. Inventory gaps between Swarm status, budget records and reports. This B-29 planning work can run alongside the ranked queue and does not gate increment 1 exit.
- **F-010 and increment 2.** After B-13 and B-14, demonstrate pinned execution, isolation and rollback under F-010. Address B-26 under that boundary before expanding the writer. Resolve B-27 before mixed-version trials. After both increment 1 and F-010, link Swarm offers, retries, returns, approvals and charges to attempts and verification. Reconcile failures, interruption, replay and restore without duplicate claims.
- **F-008 extension.** Retain the Council baseline. Add one owner-approved maintenance fixture with a seeded regression and hidden tests. Compare a native agent, a single subscription and multiple resources on the same revision, rubric, toolchain and budgets. Record correctness, rework, elapsed time, quota, charges, human intervention and missed defects. Score a correctly blocked gate separately from delivery. Keep pre-boundary observations labeled.
- **Control Room before 1.0.** After the baseline, render a static local view from report and Swarm status. Compare time and accuracy identifying blockers on completed and interrupted runs against the CLI. Expand only if it helps. Revisit authorized controls alongside recovery and budget tests at 0.9.


### Factory items

IDs are stable. Statuses reflect the 2026-12-03 decisions.

| ID | Work item | Status and acceptance criteria |
| --- | --- | --- |
| F-001 | Establish product vision and architectural principles | **Done (2026-12-03).** Approved in principle with amendments; open decisions are recorded in the architecture's decisions section. |
| F-002 | Define factory manifest and identity | **Deferred (strategic).** Revisit when a second checkout, a multi-repository product or a recovery workflow creates a concrete identity requirement. Must define clone, linked-worktree and restored-copy behavior. No longer depends on W-001. |
| F-003 | Implement idempotent factory initialization | **Deferred (strategic, 0.8).** Depends on F-002. |
| F-004 | Define production-event schema | **Split.** The dispatch and task-classification event schema shipped in A-2; lifecycle events (attempt, verification, gate, integration, release) in increment 2. No longer depends on F-002. |
| F-005 | Implement durable evidence ledger | **Split.** Durable append, duplicate handling, schema versioning and failure visibility shipped in A-2; export/restore and crash recovery in increment 2. JSON Lines, not a primary database. |
| F-006 | Instrument existing execution and review commands | **Split.** Dispatch and task classification shipped in A-2; gate, verification and integration in increment 2 (after F-010). |
| F-007 | Introduce status and metrics | **Became A-1** (read-only report; shipped in PR #31). Factory readiness reporting stays with F-003. |
| F-008 | Dogfood Council as factory zero | **Open.** Run representative real work with A-1/A-2 in place, record the baseline and limitations, publish a sanitized report and rank follow-up work. Depends on A-1, A-2 and increment 1. |
| F-009 | Manual product-owner feedback records | **New.** Versioned, owner-written records (ID, date, source category, summary, related IDs, optional expected value) that Rank may read. Automated external ingestion stays deferred. Depends on A-1. |
| F-010 | Trusted-release execution boundary | **New.** Gate, review, approval and evidence-recording paths run from a pinned released install that the run records; candidate code and tests cannot write trusted policy, approvals, eval criteria, the quota ledger or the event log (enforced where the host allows, reported where not). Required before any self-modification affecting governance, approvals, evaluations or evidence integrity, including increment 2. Depends on B-13 and B-14. |
| F-011 | ADR-001: Core programming environment and technology stack | **New (proposed ADR).** A-1 and A-2 stay in Python. Evaluate Python, C#/.NET and Go against the ADR's criteria before major architectural expansion (W-003 or later, a scheduler, or a broad module split). |

Implement in small, reviewable changes. Avoid making broad refactors a prerequisite to collecting evidence.

### Workspace separation track

The goal is to avoid Git worktree and subprocess churn for ordinary production while preserving authoritative source history, isolation and review guarantees. See [archived production workspace architecture](archive/production-workspaces.md). The track remains a strategic objective; its implementation items start only through the investigation trigger.

| ID | Work item | Acceptance criteria / dependencies |
| --- | --- | --- |
| W-001 | Define workspace and source control manager boundaries | Increment 1 delivers the profiling half: Git share of median task wall time per platform, fixture overhead, subprocess counts, with sample counts. The boundary design (Git dependencies, change-set lifecycle, threat model, host compatibility, migration) follows only if the investigation trigger fires. No longer a dependency of F-002 or F-004. |
| W-002 | Separate Git-independent tests and profile fixtures | Merged with B-12 (increment 1). Classify pure unit, production integration and real Git integration tests; provide repeatable fast/full commands; preserve coverage and test isolation; record comparable runtime and subprocess counts. |
| W-003 | Introduce a workspace abstraction | Adapt existing worktree behavior behind a narrow interface with unchanged gates, ledgers, permissions and recovery. Add contract tests; retain legacy compatibility. Depends on the W-001 investigation recommending it, and on ADR-001 being decided. |
| W-004 | Prototype Git-free production and change sets | Materialize pinned source into an external isolated filesystem workspace; capture validated additions, edits, deletions and supported metadata; reject unsafe paths or unsupported repository features; run representative workers and tests without access to the authoritative repository. Depends on W-003 and B-04. |
| W-005 | Controlled Git integration and review parity | Apply validated change sets to a clean isolated integration candidate, handle stale bases/conflicts, run final tests, bind independent review to exact staged diff and base, publish only with current authority under the publish-recovery contract. Exercise failure, retry and recovery. Depends on W-004 and F-010. |
| W-006 | Dogfood both backends and decide promotion | Compare equivalent tasks and test coverage using the existing worktree backend and filesystem candidate. Report setup, scans, subprocess counts, test time, disk use, cleanup, total acceptance time, failures and review parity. Keep the new backend opt-in until measured benefit and safety are demonstrated. Depends on W-002, W-005 and increment 2 telemetry. |

### Reliability and compatibility dependencies

The [backlog's factory alignment](backlog.md#factory-roadmap-alignment) records which engineering items gate which strategic work. In particular, B-04 process containment gates scoring of live outcomes; B-13 and B-14 gate F-010; B-07 takeover provenance gates any scheduler. Do not reopen every old design decision.

Do not relax gate requirements to collect more telemetry or make the baseline look better. Missing independent review remains a blocked verification state when policy requires it.

## Later work packages

**0.5:** define task classification and comparable cohorts; build competency summaries; capture workflow variables; evaluate predictions against observed outcomes; introduce advisory recommendations and controlled experiments; evaluate any adaptive routing change against the existing policy. The 30-run mark is an observation checkpoint: review coverage and decide what to measure next, rather than treating it as sufficient evidence.

Begin with a curated resource catalog, role-specific evidence and a decision log including dissent. Record advice before outcomes. Compare the capacity rule with a simple statistical alternative on matched tasks under approved time, quota and cash limits. Predeclare worthwhile rework reduction and quality, cost and latency bounds. Use independent scoring and stop on policy violations. Shadow predictions alone cannot establish what an unchosen worker would have done. Apply the same safeguards to adaptive membership.

**Dynamic resource fitting (0.5).** Use the [archived resource management design](archive/resource-management.md) to compare recommendations with the static tier presets. Record requested and observed models, effort, runtime, funding source and quota pool separately. Qualify each combination by task and role, including Claude through Antigravity as a separate access path. Keep related model families visible to independence checks.

First explain eligible choices and exclusions without dispatching. Then run a shadow scheduler against real assignments, accounting for shared quotas, concurrent sessions, reviewer capacity, local hardware and spending limits. Compare accepted outcomes, rework, cost and latency with the static baseline in controlled trials. Require independent evaluation, explicit approval, atomic reservations and a tested return to static presets before enabling automatic selection. Preserve the trusted-release boundary throughout.

**0.6:** build on F-009 manual owner feedback records; define requirement identities; extend Rank with feedback evidence, cost, deadlines and dependencies; connect released features to post-release signals; keep prioritization and acceptance separate. Automated import (for example GitHub issues) only after its quarantine, privacy, deletion and attribution requirements are specified and a real external source exists.

Trial a guided one-subscription handoff with a novice. Compare the brief and acceptance examples with a native CLI session. Show missing reviewers before dispatch. Defer solo draft writes until the owner defines permitted scope and the trial demonstrates value. Preserve all existing gates.

**0.7:** define release plans, quota and metered-cost units and forecast snapshots; build a simple dependency-aware estimation baseline; expose scenarios for scope, budget and deadline; log actuals and calibrate uncertainty; report when evidence is insufficient. Do not report per-task subscription cost as measured.

**0.8 (evidence-gated):** build a capability registry and inventory; propose product-specific provisioning; approve changes; verify installed versions and test readiness; ensure safe reruns and recovery. Prefer integrations with existing build and CI tools. Includes F-002 and F-003.

**Automatic chairman succession (owner priority, 2026-12-16).** Brought forward from 0.9 as an opt-in track. See the [succession plan](plans/chairman-succession.md). Unattended use on real work still waits for F-010 and B-04.

**0.9 (evidence-gated):** establish durable queue and task dependencies, resource leases and scheduling; define supervised/managed/autonomous authorization; recover interrupted operations using the existing ownership ledger; enforce budget and time constraints; test failure paths.

**1.0:** integrate the experience across supported hosts; document operations, security, privacy and migration; evaluate real dogfooding results and compare with baseline alternatives. Expand distribution and adoption only where supported by evidence.

## Metrics and validation

Before behavior changes, capture the baseline for the current trusted Council. Report each [outcome level](vision.md#three-kinds-of-institutional-intelligence) separately; never infer a higher level from a lower one. For each release record:

- First-pass acceptance: accepted on the first completed review/test cycle divided by comparable tasks with known outcomes; report blocked/unknown counts separately.
- Delivery speed: elapsed time from task start or readiness to verified acceptance, integration and release; report these boundaries explicitly.
- Rework: attempts and review cycles, including failed and abandoned work.
- Economics: quota consumption, measured incremental cash spend and human/local compute estimates as separate quantities; cost per accepted unit only over clearly defined comparable work, and never from allocated subscription fees presented as measured.
- Quality and intervention: confirmed defects, regressions, human approvals and corrective interventions, with an agreed observation period.
- Forecast calibration: error and coverage of predicted ranges; customer outcomes: observed evidence versus the expected value recorded before implementation.
- Workspace performance: Git subprocess counts and elapsed time, snapshot/materialization and change detection, test fixture setup, integration and cleanup durations, disk consumption, throughput, failures and false violations, grouped by backend and environment.

Do not optimize a single metric at the expense of correctness or value. Compare cohorts, disclose sample sizes and missing evidence, and avoid asserting causality from simple before/after changes. Early baseline collection is an experiment, not a promise of a particular performance improvement.

## Council deliberation record

**[2026-12-16 strategic review](archive/2026-12-16-strategic-review.md) (run `20261216-0711-vision`).** Claude opposed numbered Intelligence or Network milestones. Gemini favored mapping responsibilities onto the existing ladder and keeping Network beyond 1.0 at earliest. Retain 0.5 advisory work and leave local training and centralized collection unscheduled. Reopen only under the [research criteria](archive/factory-architecture.md#research-questions-without-delivery-milestones). Both reviewers favored a static first view. The tagline expresses the destination.

**2026-12-03, `council approach` (run `20261203-factory-vision-review`).** Chair claude; voting members codex and gemini, each writing an independent assessment before synthesis. Consensus: the direction is sound as a supervised experiment, but the architecture was over-scoped for the evidence that exists. Build trustworthy evidence over the existing factory before the institution. Preserved disagreements: whether the first step records new telemetry (codex favored a read-only report first), whether reliability work must precede the report (gemini), storage form, and early customer-feedback tracing (codex). The product owner approved the direction with eight amendments, reflected in these documents: preserve the long-term vision; separate outcome levels; per-repository authoritative event logs with the global quota ledger preserved; the 10% Git threshold as an investigation trigger; manual owner feedback records; the trusted-release boundary before governance-affecting self-modification; ADR-001; and 30 runs as an observation checkpoint.

**Done since:** the amendments and the [archived 0.4-α plan](archive/0.4-alpha-evidence.md) were reviewed (`20261203-factory-amendments-review`, merged with findings logged as backlog B-25, now resolved), and A-2 and A-1 merged as separate reviewed changes (PRs #30 and #31).

**Next:** see [chairman-succession.md](plans/chairman-succession.md) and [phase-3-real-chairs.md](plans/phase-3-real-chairs.md) for active Phase 3 work, and the [December 3 ranking](archive/backlog-history.md#recommended-execution-order) for increment 1. Use `council rank backlog docs/roadmap.md` for later read-only re-ranking of the strategic items against the engineering backlog. Record participating reviewers, disagreement, revised priorities and the owner's decision.

This proposal itself is the first strategic input to the factory, not evidence that the future capabilities already exist.
