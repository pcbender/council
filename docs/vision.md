# Council — The learning software factory

*Incremental progress toward the ideal.*

Most AI companies are trying to build a better worker. Council is trying to build a better organization.

Our motto guides how we pursue this vision. Each increment should solve a real problem and give us evidence to decide what to improve next. What we learn may change our understanding of the ideal itself.

Status: product direction approved in principle by the product owner on 2026-12-03, with amendments, after the Council review `20261203-factory-vision-review`. See [archived factory architecture](archive/factory-architecture.md), [strategic roadmap](roadmap.md) and [ADR-001](adr/ADR-001-core-programming-environment.md).

On 2026-12-16 the owner authorized documentation amendments after independent Claude and Gemini consultation. Implementation decisions remain separate. The vision below describes our long-term goal. See the [README](../README.md) for what ships today. Factory provisioning, Git-free production workspaces, adaptive routing, automated feedback ingestion, forecasting, continuous operation and cross-factory learning remain future objectives to pursue when evidence warrants them. The first user remains a maintainer making better use of existing subscriptions. The first proof of learning is an improvement in a real engineering decision.

## The proposition

Council turns a software concept into a persistent, governed production environment that uses the AI subscriptions, local models, computing resources and development tools available to its owner. The factory learns from actual production and customer outcomes, and uses that experience to make better decisions about what to build, how to build it, and what it will cost to deliver.

The product owner defines the desired outcomes and retains authority over consequential commitments. Agents are replaceable participants in a durable factory, not the owners of its knowledge or state.

We measure progress by the value we deliver to customers, the reliability of that delivery and how well we understand costs and respect constraints. More code, agent activity or autonomy alone cannot demonstrate progress.

Provider independence means the owner can change eligible resources without rewriting the rules for verification or release. The owner keeps control of spending, evidence and any sharing. Software engineering is the proving ground. Expansion into other industries would need a demonstrated use case.

## The user experience

A developer opens a coding agent or a standalone Council interface in a new or existing project directory and invokes `council init`. Council establishes a factory identity, inventories resources, elicits the product concept and constraints, and proposes the tools and capabilities needed to produce, verify and deliver the product. Missing tools and permissions are surfaced; provisioning that changes the environment requires appropriate authorization. A factory may be initialized before all resources are ready.

The user can return through a different supported agent without losing the product definition, work history, decisions or production state. A factory can operate under direct supervision or within delegated budgets and policies. It must remain useful even with one available coding provider, while honestly reporting any independent verification it cannot perform.

A beginner with one Gemini subscription should be able to turn a request into a scoped brief, acceptance examples and a handoff. Show missing capabilities before dispatch. Distinguish tests, fresh-session critique, independent votes and release authority. If required reviewers are unavailable, explain what is blocked and how to resume. Extra resources expand what the factory can verify and deliver.

Examples of questions a mature factory should answer:

- What should we build next, based on customer feedback, product goals and dependencies?
- Which available model, tools and workflow are most effective for this assignment, and why?
- How much will it cost to deliver version 2.1 by January 1, and how confident are we?
- What scope can we deliver within a fixed budget and deadline?
- What did we learn from the last release, and what should we change in our process?

## Value beyond agent orchestration

Parallel agents, persistent memory, tool use and multi-provider routing are increasingly common. Council should not claim uniqueness for those features alone. Hermes, OpenClaw, native coding-agent subagents and other software factories are relevant alternatives or potential integration surfaces.

Council's differentiation is a product hypothesis to prove through use: a portable, evidence-driven production institution that gets better at employing intelligence over time. It combines product prioritization, governed delivery, resource economics, empirical learning and calibrated forecasting. The value lies in demonstrably better outcomes rather than the number of agents or tools it integrates.

Where an existing system supplies a useful capability, prefer integration over duplicating it. Council is not intended to become a general personal assistant, a model inference engine, a new chat platform, a billing platform, or a replacement for Git, CI or the coding agents themselves.

## Foundational principles

1. **Self-provisioning.** Establish the production capabilities required by a particular product; verify readiness, not merely configuration.
2. **Distributed.** Allocate work among eligible heterogeneous resources based on task fit, evidence, availability, quota, cost and policy.
3. **Governed.** Separate responsibilities where independence matters. Verify work against explicit requirements and preserve human authority, auditability and approval gates.
4. **Learning.** Record predictions and observable outcomes. Improve both what the factory produces and how it produces it.
5. **Predictive.** Make evidence-based, uncertainty-aware forecasts of scope, cost, capacity and delivery; distinguish estimates from approved commitments.
6. **Self-hosting.** Use Council to manufacture Council. The first factory is the Council repository itself.

## Three kinds of institutional intelligence

**Product intelligence** learns what is valuable. Customer feedback, support reports, usage evidence and business objectives inform Rank and release scope. Expected value is compared with actual customer outcomes.

**Production intelligence** learns how to deliver. Assignment outcomes, tests, reviews, rework, time and resource consumption inform model selection, task granularity, context preparation, toolchains and verification strategies.

**Institutional intelligence** connects the two. Record consequential predictions before execution and compare them with reality afterward. Preserve the reasons for decisions, not merely their results. Learn across releases; optionally share sanitized production experience across factories without sharing product knowledge or source code.

A model's claim of success is not proof of success. Neither a passing review nor a merged patch necessarily demonstrates customer value. Measurement must preserve these distinctions, and unknown evidence must remain unknown.

Council distinguishes seven outcome levels. Each is a separate claim that needs its own evidence, and reaching one never implies the next:

1. **Worker completion**: the worker process ended and reported a result.
2. **Integrity validation**: Council's post-run checks found the work within its allowed scope, without protected-path, checkout or commit violations.
3. **Verification**: tests run by a trusted runner and independent review agree that the change meets its stated requirements.
4. **Acceptance**: the review gate passed under the run's recorded policy, and any required human approval was given.
5. **Integration**: the exact accepted change was merged into the target branch.
6. **Release**: the integrated change shipped in a published version.
7. **Demonstrated customer value**: observed evidence after release shows the intended outcome for users.

The [archived factory architecture](archive/factory-architecture.md#5-production-evidence-and-traceability) defines the trusted evidence for each level.

## First user and value hypothesis

The first user is Council's product owner, developing Council with Council. Dogfooding can show value to a maintainer; it cannot by itself show value to other customers or a general routing advantage.

The first falsifiable hypothesis: durable, linked production evidence lets the owner answer delivery questions (for example, how often a task passes its first gate, and which member most often needs a second review round) without reading raw run files, and those answers change at least one routing, briefing or prioritization decision. If the evidence changes no decision, the learning investment should be reconsidered before it grows.

Follow the changed decision into the next comparable cases. For example, if unclear acceptance criteria caused repeated reviews, try a revised brief and measure rework, elapsed time and escaped defects. Report inconclusive or adverse results. A changed decision alone does not demonstrate better delivery.

## Dogfooding as a development strategy

Council's current implementation is the seed factory. Each useful increment should be used to develop the next increment as early as practical. Record the baseline before changing behavior; use independent evaluations and measurable outcomes to judge improvements.

The trusted released factory builds a candidate successor. A candidate must not approve itself, weaken its own safeguards, or redefine the success criteria against which it is evaluated. Changes to governance, permissions, evidence integrity and learning policies require independent review and appropriate human approval. Preserve a rollback path.

Success is demonstrated by trends in accepted work, total cost, delivery time, rework, human intervention, escaped defects, forecast calibration and observed customer value, with uncertainty and tradeoffs visible. These are goals and measures, not claims about current performance.

Compare Council’s own work with a reproducible external workload before generalizing. The [strategic roadmap](roadmap.md) sets evidence requirements for each step, and the [engineering backlog](backlog.md) tracks outstanding implementation and reliability work.
