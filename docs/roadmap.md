# Council strategic roadmap

Status: proposed milestones for review, December 2026. Versions below are planning labels, not release commitments or dates. The [vision](vision.md) defines the product; the [factory architecture](factory-architecture.md) defines the proposed boundaries. The [engineering backlog](backlog.md) remains authoritative for outstanding engineering items until explicitly reprioritized.

## Strategy

Evolve Council from v0.3.0 without replacing its working dispatch, review, quota and recovery machinery. Measure before learning; learn before making strong predictive claims. Dogfood every increment, retain backward compatibility, and fix reliability issues that threaten the next milestone.

A milestone is complete when its exit criteria are demonstrated, not when its features have merely been coded. Do not block useful early forecasting experiments or provisioning inventory on arbitrary version numbers.

| Milestone | Objective | Demonstrable exit criteria |
| --- | --- | --- |
| 0.3 — Seed | Existing distributed engineering | Establish baseline using supported current workflows; document gaps rather than assume full reliability. |
| 0.4 — Measurable factory | Factory identity, readiness, structured observations and reports | Initialize Council itself; record complete lifecycle evidence for representative production tasks and failed/interrupted attempts; reports reconcile to source artifacts. |
| 0.5 — Learning factory | Competency and workflow profiles, advisory then bounded adaptive routing | Compare recommendations with existing routing on comparable cases; show uncertainty, sample coverage and safety constraints; retain rollback. |
| 0.6 — Product-aware factory | Customer feedback, Rank, requirements and release traceability | Trace an actual or explicitly simulated feedback item from intake through ranking, approved scope, implementation, verification and post-release outcome. |
| 0.7 — Predictive factory | Scope/cost/deadline forecasting | Record forecasts before work; compare against actual delivery and cost; demonstrate calibration or explicitly report insufficient data. |
| 0.8 — Self-provisioning factory | Product-specific toolchain and capability provisioning | Demonstrate a new and existing project initialization with an approved provisioning plan, readiness checks, safe repeat execution and missing-prerequisite handling. |
| 0.9 — Continuous factory | Durable scheduling and controlled operations | Recover from interruption, quota exhaustion and chair changes without duplicate execution or loss of policy; demonstrate authorization and budget limits. |
| 1.0 — Integrated factory | Coherent user experience and self-hosting | Demonstrate the end-to-end lifecycle, publish measured dogfood results with limitations, preserve portability, security, recovery and supported host compatibility. |

## Immediate strategic backlog: 0.4

The first eight items are ordered by dependency for the initial milestone, subject to Council Rank and owner approval. They are not a replacement for existing engineering work.

| ID | Work item | Acceptance criteria / dependencies |
| --- | --- | --- |
| F-001 | Establish product vision and architectural principles | Review and approve vision, architecture and this roadmap; resolve or explicitly defer open decisions. |
| F-002 | Define factory manifest and identity | Versioned schema; stable identity; clone/worktree behavior defined; separate portable configuration from local state. Depends on F-001. |
| F-003 | Implement idempotent factory initialization | Standalone CLI entry point and existing host compatibility; no silent overwrites; clear readiness and failure reporting; new/existing repo and rerun tests. Depends on F-002. |
| F-004 | Define production-event schema | Versioned events, stable IDs, task/attempt/review distinctions, provenance, prediction vs actual, missing data and privacy rules. Depends on F-002. |
| F-005 | Implement durable evidence ledger | Local transactional storage, duplicate prevention, schema migration, export/restore, concurrency and crash recovery tests. Depends on F-004. |
| F-006 | Instrument existing execution and review commands | Record assignment, usage, test/review, gate and terminal outcome evidence; failed and superseded attempts represented; no change to gate semantics; fixture tests and artifact reconciliation. Depends on F-005. |
| F-007 | Introduce status and metrics | Report factory readiness, history and metrics with denominators, coverage and unknowns; filter by resource, task category and release; human-readable and machine-readable outputs. Depends on F-003 and F-006. |
| F-008 | Dogfood Council as factory zero | Initialize the Council checkout with the trusted release; run representative real work within a declared budget, record baseline and limitations, publish a sanitized report and rank follow-up work. Depends on F-007. |

Implement in small, reviewable changes. F-003 and F-004 can be developed independently after F-002 if their contracts are agreed. Avoid making broad refactors a prerequisite to collecting initial evidence.

### Reliability and compatibility dependencies

Use the existing backlog to rank blockers alongside F-001–F-008. In particular, process-tree containment, chair continuity and reconciliation, takeover provenance, reliable review policy, packaging, and reproducible test/evaluation baselines can affect the integrity of production measurements. Determine which are genuine prerequisites rather than reopening every old design decision.

Do not relax gate requirements to collect more telemetry or make the baseline look better. Missing independent review remains a blocked verification state when policy requires it.

## Later work packages

**0.5:** define task classification and comparable cohorts; build competency summaries; capture workflow variables; evaluate predictions against observed outcomes; introduce advisory recommendations and controlled experiments; evaluate any adaptive routing change against the existing policy.

**0.6:** define feedback and requirement identities; import a minimal source such as GitHub issues or an approved local file; preserve provenance and deduplicate; extend Rank with customer evidence, cost, deadlines and dependencies; connect released features to post-release signals; keep prioritization and acceptance separate.

**0.7:** define release plans, cost/capacity units and forecast snapshots; build a simple dependency-aware estimation baseline; expose scenarios for scope, budget and deadline; log actuals and calibrate uncertainty; report when evidence is insufficient.

**0.8:** build a capability registry and inventory; propose product-specific provisioning; approve changes; verify installed versions and test readiness; ensure safe reruns and recovery. Prefer integrations with existing build and CI tools.

**0.9:** establish durable queue and task dependencies, resource leases and scheduling; define supervised/managed/autonomous authorization; recover interrupted operations using the existing ownership ledger; enforce budget and time constraints; test failure paths.

**1.0:** integrate the experience across supported hosts; document operations, security, privacy and migration; evaluate real dogfooding results and compare with baseline alternatives. Expand distribution and adoption only where supported by evidence.

## Metrics and validation

Before behavior changes, capture the baseline for the current trusted Council. For each release record:

- First-pass acceptance: accepted on the first completed review/test cycle divided by comparable tasks with known outcomes; report blocked/unknown counts separately.
- Delivery speed: elapsed time from task start or readiness to verified acceptance and release; report these boundaries explicitly.
- Rework: attempts and review cycles, including failed and abandoned work.
- Economics: measured incremental cash spend, separately reported subscription usage and human/local compute estimates; cost per accepted unit only over clearly defined comparable work.
- Quality and intervention: confirmed defects, regressions, human approvals and corrective interventions, with an agreed observation period.
- Forecast calibration: error and coverage of predicted ranges; customer outcomes: observed evidence versus the expected value recorded before implementation.

Do not optimize a single metric at the expense of correctness or value. Compare cohorts, disclose sample sizes and missing evidence, and avoid asserting causality from simple before/after changes. Early baseline collection is an experiment, not a promise of a particular performance improvement.

## First Council deliberation

Once the documents are reviewed by the product owner, invoke the existing Council workflow from the repository, using the host's supported invocation prefix. For example, in Codex:

```text
$council approach Review docs/vision.md, docs/factory-architecture.md and docs/roadmap.md against the current implementation and docs/backlog.md. Challenge the factory abstraction, scope, evidence schema and safety boundaries. Propose the smallest 0.4 increment and identify necessary prerequisites. Do not implement until approved.
```

Then create a consolidated planning input containing F-001–F-008 and only the relevant outstanding engineering backlog items, preserving their IDs or names and source references. Use:

```text
$council rank backlog docs/roadmap.md
```

for a read-only ranking of the proposed strategic work, or rank the consolidated input when comparing engineering dependencies. Record participating reviewers, disagreement, revised priorities, and the owner's decision. Convert approved work into concrete backlog entries only after this deliberation.

This proposal itself is the first strategic input to the factory, not evidence that the future capabilities already exist.
