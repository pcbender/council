# Council documentation index

> **Doc organization (2026-12-18):** Active plans, strategy, decisions, and open backlog items live in `docs/`; shipped plans, historical records, and deferred architectural proposals live in `docs/archive/`.

## Authoritative spec

- **[spec.md](spec.md)**: Authoritative system specification of the implemented behavior on `main` (v0.5.0 + Phase 3 items `P3-1`–`P3-4`). Usage guides live in [README.md](../README.md) and [SKILL.md](../SKILL.md).

## Active plans (`docs/plans/`)

Only active, unshipped implementation work belongs in `docs/plans/`:

| Document | Scope | Current status |
| --- | --- | --- |
| [chairman-succession.md](plans/chairman-succession.md) | Automatic chairman succession across quotas and failures | Phases 1–2 done; Phase 3 in progress; Phases 4–5 open |
| [phase-3-real-chairs.md](plans/phase-3-real-chairs.md) | Real provider chair hosts (`P3-1`..`P3-6`) | `P3-1`..`P3-5` and the code of `P3-6` merged to `main`; live handovers remaining |

## Strategy, decisions, and backlog

| Document | Role |
| --- | --- |
| [vision.md](vision.md) | Long-term direction and seven outcome levels |
| [roadmap.md](roadmap.md) | Milestones (`0.3`–`1.0`), factory items (`F-001`–`F-011`), workspace track (`W-001`–`W-006`) |
| [backlog.md](backlog.md) | Current open/partly-done `B-NN` engineering items and dependency alignment |
| [ADR-001](adr/ADR-001-core-programming-environment.md) | Core programming environment and stack evaluation (interim Python decision active) |

## Archive (`docs/archive/`)

Historical, shipped, or deferred documents kept for reference (non-authoritative):

| Document | Why archived |
| --- | --- |
| [0.4-alpha-evidence.md](archive/0.4-alpha-evidence.md) | Shipped in PR #30 (`A-2`) and PR #31 (`A-1`) |
| [2026-12-16-strategic-review.md](archive/2026-12-16-strategic-review.md) | Historical consultation record against v0.4.0 |
| [factory-architecture.md](archive/factory-architecture.md) | Deferred long-term factory architecture proposal |
| [production-workspaces.md](archive/production-workspaces.md) | Deferred `W-003`–`W-006` workspace separation proposal, gated on `W-001` |
| [resource-management.md](archive/resource-management.md) | Deferred v0.5+ dynamic scheduling & resource catalog proposal |
| [history.md](archive/history.md) | Early design notes from Cantor to Council |
| [notes.md](archive/notes.md) | Local Windows Git performance tips |
| [backlog-history.md](archive/backlog-history.md) | Resolved `B-25`, decided `B-10`/`B-11`, frozen Dec 3 ranking, and historical shipped log |

## Doc hygiene rules

- **One canonical home per topic**: keep current shipped behavior, active plans, and open backlog items in separate places instead of duplicating specs across files.
- **Archive shipped plans on merge**: when a plan in `docs/plans/` completes, add an archive banner and move it to `docs/archive/`.
- **Keep `docs/backlog.md` for active items**: move resolved items, superseded rankings, and shipped changelogs to `docs/archive/backlog-history.md`.
