# Production workspaces and source control separation

> **Archived (2026-12-18):** Deferred W-003–W-006 workspace separation proposal, gated on W-001 profiling. See [docs/README.md](../README.md) for current active documentation.

Status: proposed architecture and experiment, December 2026. On 2026-12-03 the product owner kept it as a strategic objective, gated on profiling (see [Investigation trigger](#investigation-trigger)). Companion to [factory architecture](factory-architecture.md) and [strategic roadmap](../roadmap.md#workspace-separation-track).

## Motivation

The factory owns production; Git owns the product's version history.

In v0.3.0, Council creates a linked Git worktree and branch for each worker task, snapshots the main checkout before and after execution, checks staged and unstaged changes, untracked and ignored files, Git configuration, hooks, refs and governance artifacts, and removes worktree registrations at cleanup. See [council.py](../../scripts/council.py), especially snapshot(), _cmd_task(), worktree_changes(), staged_fingerprint() and cleanup. These checks serve real integrity and review purposes, but couple routine production to Git's internal state.

The [engineering backlog](../backlog.md) reports a roughly nine-minute Windows full suite (281 tests at the time of that observation), attributing much of the overhead to Git subprocesses and worktree setup. [test_task_mode.py](../../tests/test_task_mode.py) also initializes and commits a fixture repository in per-test setup. This is a historical report, not a new benchmark. Separate two concerns: Git churn during actual worker operations, and Git fixture churn in Council's own tests. Merely moving directories will not solve the latter.

## Target workflow

```mermaid
flowchart TD
    Git[Authoritative Git repository] --> Export[Trusted source manager exports pinned revision]
    Export --> Base[Verified immutable source snapshot]
    Base --> A[Worker A: ordinary files]
    Base --> B[Worker B: ordinary files]
    A --> CA[Validated change set A]
    B --> CB[Validated change set B]
    CA --> I[Trusted isolated Git integration candidate]
    CB --> I
    I --> V[Final tests and independent diff-bound review]
    V -->|Approved, current base and authority| Git
    V -->|Revise or conflict| R[New attempt / rebase / reconcile]
    R --> Export
```

Ordinary worker editing, builds, tests and retries do not require Git registration, shared indexes, branch creation or authoritative repository scans. A worker returns a change set, not a commit. Git remains involved when acquiring source and when integrating or publishing accepted results.

A directory outside a Git repository is not a security sandbox. The authoritative repository, control state, approval files, other tasks and credentials must be protected by enforced access controls. Keep the existing worktree backend available for Git-dependent tools, tests and host workflows.

## Component contracts (proposed)

| Component | Responsibility |
| --- | --- |
| Workspace | Materialize a declared source view; provide task directory, baseline identity and approved task scope; manage retries, freeze, recovery and cleanup. |
| GitWorktreeWorkspace | Adapter for the existing behavior and compatibility baseline. |
| FilesystemWorkspace | Ordinary external directory with no inherited Git repository; immutable base and independent writable copy. |
| ChangeSet | Immutable, versioned result tied to factory, task, attempt, author(s), baseline revision, manifest and current operation authority. |
| SourceControlManager | Trusted Git access, source extraction, validation, isolated candidate construction, staged diff and approval binding, authorized publication. |
| TestRunner | Execute allowed tests in an appropriately isolated environment; collect reproducible evidence against identified source/candidate content. |

Names are illustrative. Introduce narrow contracts and avoid a broad rewrite. The chair requests source operations through the trusted service; it does not delegate publication credentials to workers. Human direct repository use remains possible under policy, and unexpected concurrent changes must be detected at integration.

## Source materialization and change detection

1. Resolve an explicit base commit and source tree from the authoritative repository. Never silently include dirty or untracked local files; if needed, define a separately approved, reproducible input snapshot.
2. Materialize a faithful declared source view. A first prototype may use a full tracked tree with a trusted exporter, e.g. git archive where appropriate; account for archive attributes, line endings, filters, executable bits, symlinks, submodules, LFS and generated/version metadata. Unsupported features must be reported and routed to the existing backend rather than silently omitted.
3. Store an immutable manifest of relative paths, content hashes, supported file types and modes, with a digest of the manifest itself. Use independent copies for worker writes; never hard-link mutable worker files to the trusted baseline or another task. Cache immutable source snapshots only after measuring whether caching helps.
4. Keep build products, dependency caches and test fixtures in declared scratch/output locations where feasible. Define explicit exclusions and distinguish publishable generated source from ephemeral outputs. Never allow exclusions to conceal protected-path writes or a workspace escape.
5. Once work stops, validate the complete filesystem change set: added, modified and deleted files, mode/type changes, binary contents and any supported metadata. Treat a rename as delete/add if necessary. Include content or immutable content references; a textual patch alone is insufficient for arbitrary files. Human-readable diffs may use difflib or git diff --no-index; final Git diff remains authoritative.
6. Reject unsafe or ambiguous paths, traversal, absolute paths, case collisions, symlinks/junctions/reparse points, hardlinks, NTFS alternate data streams and aliases, unsupported file types and unapproved scope. For a first prototype, reject changed symlinks/submodules and other unsupported entries. Validate with no-follow or equivalent safe file operations and address time-of-check/time-of-use races. Do not trust worker-written manifests or evidence.

Preserve change-set provenance across retries and chair takeover. After a worker finishes, stop its process tree and freeze or copy the validated result into trusted storage before integration; never consume mutable worker files after validation. Hashes establish content identity, not authenticity or authorization.

## Integration and review

The source manager owns the authoritative repository operations. It can use a small number of trusted integration worktrees or isolated clones; these are not the worker environments.

- Require an identified base revision and validated change set. Check task identity, author history, allowed/protected paths, current chair epoch and review policy before applying.
- Apply into a clean, isolated candidate with the correct base. Use deterministic integration and explicit handling of conflicts or stale bases; never overwrite unrelated edits, blindly apply a patch to a different tree, or silently rebase approved content.
- Stage only approved-scope changes, confirm the staged result corresponds to the validated candidate, and produce a canonical, binary-capable Git diff under the existing fingerprint policy. Keep the authoritative staged diff and base binding used by the current review gate.
- Run final tests against the exact integration candidate or a demonstrably identical source snapshot. Test execution must be independently recorded by the trusted runner; a worker's report alone does not prove it. Prevent mutable output or subsequent edits from invalidating that evidence.
- Obtain independent review from the eligible reviewers, excluding authors as required. If integration, rebasing or fixes change the candidate or base, invalidate affected approvals and re-test/re-review as required. Revalidate authority, expected refs and approval immediately before publication; use guarded atomic ref updates or equivalent mechanisms to prevent stale publication.
- Journal integration and publish transitions for recovery and idempotency. Preserve conflicts and failed candidates for inspection without publishing them. Handle concurrent workers, overlapping edits, superseded operations and interrupted integrations without duplicate application.

Define one publish-recovery contract before W-005. Today the review binds HEAD and the staged diff, and the optional commit hook checks the approval stamp separately. A source manager must never carry an approval across an intervening ref or authority change.

- **Before the ref update,** durably journal the chair epoch, the target ref and its expected old value, the candidate digest, the approval it relies on, and the **intended commit identity** (the exact commit object to publish, created before the update).
- **Fence the update** against both the expected ref value (a guarded compare-and-swap ref update) and the current chair authority (epoch and operation still current under the ledger lock).
- **After the update,** journal a publish receipt.
- **On recovery,** read the journal and the actual ref state and the ref's history. The attempt is *published* if the intended commit is reachable from the ref as a result of this attempt. It is *not published* only if the ref still holds the expected old value, the intended commit is unreachable, **and** durable evidence (for example, a reflog entry or a journal receipt naming this attempt) shows that this attempt's ref update never happened. A ref that holds its old value is not such evidence by itself: a ref restored to its old value after an unreceipted update is *indeterminate*. Otherwise, for example when another publisher advanced the ref before recovery, it is also *indeterminate*: surfaced to a human, never resolved by guessing or by re-applying the change.
- **Test** a crash before the receipt is written, followed by another ref update; a crash after the ref update but before the receipt, followed by a rollback of the ref to its expected old value (recovery must report *indeterminate*, not *not published*); and the simple crash cases.

Do not introduce a parallel approval mechanism that bypasses the current gate. Any evolution of fingerprinting, approval records or hooks requires explicit compatibility and governance review.

## Isolation and security

Removing Git metadata is useful for reducing accidental mutations, not for preventing malicious or faulty processes from reaching sibling directories. Verify the actual execution boundary for each supported host. Workers and their test subprocesses must not have write access to the authoritative repository, control database, approvals, immutable base or other workers. Restrict source and credential exposure according to task and policy. Environment and working directory changes are not sufficient isolation by themselves.

Keep trusted control artifacts out of worker-writable trees. Do not expose the repository as an ancestor or shared writable mount. Remove or control inherited Git environment variables where appropriate. Test that workers cannot access the authoritative repository through filesystem aliases, subprocesses or configured tools; handle child-process liveness and cleanup explicitly. Where the host cannot enforce the proposed boundary, report the limitation and block that backend for tasks requiring it; do not claim equivalent confinement from a before/after hash alone.

This separation also creates a potential transport boundary for future remote workers: export authorized source, deliver a scoped task, receive a validated artifact. Network execution, data transfer, remote trust and authentication remain separate design work, not part of the initial local pilot.

## Council's test strategy

| Test layer | Default environment |
| --- | --- |
| Pure unit tests | No Git: task planning, policy decisions, manifest comparison, evidence models, routing, learning and forecasting. |
| Production integration | Ordinary temporary directories and stub workers: dispatch, test execution, artifact collection, retries and recovery. |
| Source control integration | Real isolated Git repositories: export fidelity, staging, conflicts, fingerprinting, hooks, refs and publish/recovery. |
| End-to-end / compatibility | Both backends where supported; real Git behavior for Git-dependent hosts or products. |

Profile fixture setup, repeated subprocesses, filesystem scans and cleanup independently. Reuse immutable fixture seeds or lightweight copies only where isolation is preserved; do not share mutable test state. Establish explicit fast and full test commands and maintain coverage of existing failure modes. Tests that deliberately exercise Git still need Git even when the product workspace is Git-free; moving test execution outside the checkout will not eliminate those subprocesses.

## Benchmark and promotion

Use Factory Zero to compare the existing worktree backend and the filesystem candidate on equivalent pinned inputs, task scope, tool versions, test coverage and acceptance criteria. Record the platform, filesystem, Git version, machine resources, concurrency, model/tier where relevant, and warm/cold cache status. Repeat representative small and larger tasks; use stub workers to isolate infrastructure overhead and a declared-budget real-worker subset to measure end-to-end behavior.

Measure:

- Git subprocess count and elapsed time, including fixture setup and source integration.
- Source materialization, manifest/diff scans, worker startup, build/test, integration and cleanup durations.
- Disk use, peak concurrent workspace footprint, total elapsed time and throughput.
- Failed cleanup, false violations, blocked/failed tasks, conflict handling, recovery and reviewer/test evidence parity.

Report distributions and sample counts rather than a single best run. Record unknowns and tradeoffs, including full-tree copy overhead, tools that require Git and final integration cost. Set a meaningful performance target after the baseline is measured; do not claim a speedup before evidence exists.

### Investigation trigger

The review proposed building a filesystem backend only if Git worktree overhead reached 10% of real task wall time. The product owner adopted that figure as an **investigation trigger, not an absolute architectural gate**. If the W-001 profile shows Git operations (worktree creation, snapshots, scans, cleanup) at 10% or more of median task wall time on any supported platform, a design investigation starts. Below 10%, the backend may still be justified by any of the following:

- **Throughput:** total accepted work per hour when several workers run at once.
- **Reliability:** failed cleanups, false violations, lock contention or index corruption that are attributable to shared Git state.
- **Concurrency:** limits on parallel workers imposed by shared refs, worktree registration or index locks.
- **Distributed execution:** remote or sandboxed workers that cannot or should not receive a Git checkout or repository credentials.

Each of these needs a measured or demonstrated case, not a projection. An investigation recommends one of three outcomes (optimize worktrees and fixtures in place, pilot W-003, or defer) with its evidence. Promotion still follows the steps below, and a host must be proven to enforce the isolation the backend requires.

Adopt the new backend incrementally: baseline and contract tests, compatibility adapter, opt-in local pilot, independent safety review, dogfood comparison, then owner-approved promotion if results justify it. Keep the existing backend and rollback path; never silently switch an active task or loosen its governance to gain performance.

See W-001 through W-006 in the [roadmap](../roadmap.md#workspace-separation-track).
