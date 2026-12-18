# ADR-001: Council core programming environment and technology stack

- **Status:** Proposed (the evaluation is open; the interim decision is in effect)
- **Date:** 2026-12-03
- **Deciders:** product owner, with Council review
- **Related:** [vision](../vision.md), [factory architecture (archived)](../archive/factory-architecture.md), [roadmap](../roadmap.md) (F-011), [0.4-α plan (archived)](../archive/0.4-alpha-evidence.md)

## Context

*2026-12-18 note:* the v0.3.0 / Pi snapshot below is historical context from when this ADR was written (v0.5.0+ retired Pi tools and added sessions, Swarm, OpenRouter, and A-1/A-2 in Python); the interim decision below remains in effect.

Council v0.3.0 is about 9,800 lines of Python under `scripts/`: `council.py` (~5.5k), `policy_gate.py`, the quota modules, the Pi chair tools and the installer. The eval harness is another Python package (`evals/`), and the tests use `unittest`. The runtime uses only the standard library, plus optional `pywinpty` on Windows for Antigravity's non-TTY fallback. It is distributed as a skill: the installer copies an allowlisted set of files (`RELEASE_FILES` in `scripts/council_install.py`) into each host's skill directory. Hosts (Claude Code, Codex, Antigravity, Pi) invoke it as `python scripts/council.py ...`.

The factory direction adds durable evidence, reporting, and possibly later a workspace and source-control service, a scheduler, process containment (Windows Job Objects, POSIX process groups), concurrency and remote workers. Some of these stress Python's strengths less than its weaknesses: single-file distribution, startup time, typed contracts across a growing codebase, and native process and filesystem control on Windows.

Changing language is expensive: a rewrite or a dual-language period, re-proving security-critical path and process handling, and retraining every host integration. It should be decided on evidence and before, not during, a major expansion.

## Decision (interim)

1. **A-1 and A-2 stay in Python**, standard library only, following existing patterns: the `_file_lock` helper, JSON artifacts and `unittest`. New code goes in focused modules (for example `scripts/council_events.py` and `scripts/council_report.py`) rather than growing `council.py`, and each new module is added to the installer's release allowlist.
2. **Evaluate Python, C#/.NET and Go before major architectural expansion.** Expansion here means any of: starting W-003 or later workspace work, a durable scheduler or daemon (0.9), remote workers, or a module split of `council.py` beyond adding focused modules.
3. Until this ADR is accepted, do not introduce a second implementation language or a third-party runtime dependency in the core.

## Options to evaluate

| Option | Expected strengths | Expected costs and risks |
| --- | --- | --- |
| **Python** (stay; optionally modularize and add type checking) | No migration; existing tests, evals and installer; stdlib-only distribution; widely understood by all coding agents; fast iteration | Weak static contracts as the code grows; Windows process containment through `ctypes`; startup cost per invocation; interpreter version drift on user machines |
| **C#/.NET** | Strong typing; first-class Windows APIs (Job Objects, ACLs, file handles); mature async and concurrency; single-file self-contained publish | Large runtime or bundle; a different contributor and agent skill profile; rewrite and dual-maintenance cost; less natural as a skill script on macOS and Linux hosts |
| **Go** | Static single binary on every platform; fast startup; strong concurrency; simple deployment for remote workers | Rewrite cost; Windows process control less ergonomic than .NET's; an error-handling and abstraction style different from the current code; eval harness and tests stay in Python or are ported |

Hybrid options are allowed. For example: keep the Python orchestrator and add a small compiled helper for process containment, or keep Python while porting a narrowly bounded service.

## Evaluation criteria

Score each option against measured evidence where possible:

1. **Security-critical primitives:** process-tree containment and liveness (B-04), safe path handling (symlinks, junctions, alternate data streams, case collisions, TOCTOU), and atomic file and ref operations on Windows, macOS and Linux.
2. **Distribution:** how the skill installs into each host, offline installation, size, platform matrix, and update and rollback, including the trusted-release pinning in F-010.
3. **Host integration:** spawning and supervising Claude Code, Codex, Antigravity and Pi CLIs, PTY handling, and Windows quoting.
4. **Correctness at scale:** typed contracts for the evidence schema, workspace and source-control interfaces; testability; test-suite speed (B-12, W-002).
5. **Concurrency and durability:** file locking, append semantics, and a later scheduler and remote transport.
6. **Agent and contributor proficiency:** how reliably the council's own coding agents produce reviewed, correct changes in the language. Where practical, measure this with the eval harness.
7. **Migration cost and risk:** lines and behaviors to port, the length of any dual-language period, and preservation of the on-disk compatibility contracts and existing run ledgers.
8. **Startup and per-invocation overhead**, measured on the commands chairs run most often.

## Evaluation method

A Council `approach` run with independent assessments, informed by small timed spikes. For example, implement process-tree containment plus one event append in each candidate. Record results and dissent in this ADR. The product owner accepts or rejects. A decision to change languages needs a migration plan that preserves the CLI and on-disk contracts and keeps a working rollback.

## Consequences

- A-1 and A-2 can proceed immediately without waiting for this evaluation.
- The evaluation must finish before the roadmap items named above start, so expansion is not built twice.
- If Python is retained, the ADR should still record the constraints that make that choice safe, such as module boundaries, type checking and a containment helper.
