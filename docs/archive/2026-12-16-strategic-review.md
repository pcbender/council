# Council — The learning software factory

> **Archived (2026-12-18):** Historical strategic review consultation record against v0.4.0. See [docs/README.md](../README.md) for current active documentation.

Strategic review · 16 December 2026 · Codex chair · Claude and Gemini consulted independently

**Historical consultation record** against f757866, release 0.4.0. The current [vision](../vision.md), [architecture](factory-architecture.md), [roadmap](../roadmap.md) and [backlog](../backlog.md) supersede these proposals where they differ.

**Adopt the ambition. Make the first proof a better engineering decision.** Ask the owner to identify a recurring source of rework, change one briefing or assignment practice based on linked evidence, then measure the next comparable cases. If the evidence changes no decision, investigate why before investing in prediction. If a decision changes but outcomes do not improve, report both facts.

## Proposed amendment to [the vision](../vision.md)

> Council helps a team organize the AI resources it has to deliver software it can verify. Its ambition is to make sound engineering practice accessible from a first project through a distributed team. The owner keeps control of the work, evidence, spending and release decisions. Council should learn which practices improve delivery locally and let owners choose whether to learn from other factories.

Preserve subscription efficiency as the immediate buying reason and the maintainer as the first test user. Define provider independence as the ability to change eligible resources without rewriting policy. Hosts still differ. Treat progressive access as a commitment to useful work at each resource level, with every missing assurance visible before work begins. Keep product, production and institutional intelligence as the three questions about value, delivery and retained judgment. The four proposed domains describe who does the work. Keep music and other industries outside the software roadmap until a second domain demonstrates a concrete reusable need.

## Gap analysis

| Area | Evidence today | Extension or new requirement |
|---|---|---|
| Production and governance | [README](../../README.md) and [skill](../../SKILL.md) cover consultation, Rank, tasks, worktrees, independent review, chair transfer and Swarm. Swarm acceptance and integration approval are separate. | Extend role selection to competencies and reviewer diversity. Preserve eligibility, fixed votes, required identities, ownership epochs and exact-change review. |
| Capacity and economics | [Swarm](../../scripts/council_swarm.py) balances capacity and reserves a reviewer. Tier mapping, per-task overrides, [metered delegation](../../scripts/council_openrouter.py) and [spending controls](../../scripts/council_budget.py) exist. | Extend to versioned discovery, hardware fit, qualification, expiry and workload-specific recommendations. A quoted price, a reservation, a settled charge and subscription utilization answer different questions. |
| Evidence | [A-2](../../scripts/council_events.py) records dispatch and classification. [A-1](../../scripts/council_report.py) counts records. Neither establishes end-to-end acceptance. | Finish F-004–006. Reconcile Swarm submissions, returns, checkpoints and cost records with attempts. A missing result stays unknown. |
| Accessibility | Current setup calls for a chair and a voting peer. [Ledger creation](../../scripts/council.py#L3289) requires at least one vote. | Guided one-resource planning and a truthful stopping point are new. Requirements, provisioning and forecasting already have roadmap homes. |
| Visibility | CLI status and JSON reports exist. | New local presentation layer. Remote control, a server and live streaming each need separate justification. |
| Learning | [Architecture §§5–8](factory-architecture.md) already anticipates profiles, evidence quality, forecasting and verified findings. Evaluations exist. | Extend to budgeted experiments, decision histories and prospective comparisons. Local weight updates are a separate research question. |
| Collective experience | [Vision](../vision.md) already allows optional sanitized sharing. | A central operator, consent lifecycle, comparable cohorts, abuse controls and a trusted distribution channel would be new responsibilities. |
| Self-development | Worktrees, [linked installs](../../scripts/council_install.py#L55), release packaging and optional commit enforcement exist. F-010 specifies separation. | Enforce the boundary, isolate experiments, test promotion and rollback. Extend F-008 beyond Council itself. |

## Proposed architecture amendments

Keep the existing CLI and skills as clients. Add a responsibility table to [the architecture](factory-architecture.md), with no implied process split, new storage engine or mandatory network connection.

| Domain | Owns | Boundary |
|---|---|---|
| Core | Work, authoritative state, resource inventory, eligibility, approvals, reservations and integration | Enforces current policy at action time. Continues without any optional domain. |
| Intelligence | Local derived profiles, decision retrieval, recommendations and bounded experiments | Can abstain. Cannot grant eligibility, spend, change evaluation rules or promote itself. |
| Control Room | Read-only projections first | Show source, scope, freshness and unknowns. Later commands invoke the same Core checks as CLI commands, including stale-state rejection. |
| Network | Optional exchange of evaluated evidence | No participation requirement, production credentials, voting authority or automatic update rights. |

**Resource decision.** The chair states role, difficulty, risk, privacy, deadline, budget and review requirements. Core filters permissions and reserves feasible review capacity. Intelligence compares eligible worker/reviewer combinations by observed outcomes, cost and uncertainty. Core rechecks before dispatch. If the only eligible reviewer would become the author, return a blocked plan. Discovery alone grants no repository access. Record provider, requested and observed model/version, effort, role, environment, time, source and sample coverage. Keep aliases with unknown versions explicit. Requalify after drift. Never equate effort labels across providers.

**One Gemini subscription.** Offer a future guided brief, acceptance examples, readiness check and exportable handoff. Display tests run, fresh-session critique, eligible independent votes and release authority separately. A second session can catch mistakes but shares failure modes. Show “0 eligible independent votes · integration blocked” when appropriate. A non-voting local worker adds production capacity. Explicit chair review has narrow authorship and policy conditions and cannot supply a required peer identity. Defer solo writes until the owner defines the permitted draft boundary and a trial shows value over the native CLI. No silent quorum change.

**First view.** Render a static local snapshot from report and Swarm status on a completed and an interrupted run. Answer “What is waiting, what evidence is missing and what did we spend?” Keep authoritative gate state separate from recorded observations. Show unavailable joins explicitly. Test whether a maintainer identifies the blocker faster than with the CLI. Add planning, research and memory views only as decisions demand them. No daemon needed for this test.

## What the evidence can support

Claude raised attribution as the first blocker. I checked the local production log before counting this review's two consultations. Four runs produced 12 dispatch completions and three task classifications. Nine of the 12 dispatches had no model recorded. Even a populated [model_used](../../scripts/council.py#L1116) can reflect configuration. The [event writer](../../scripts/council_events.py) reads VERSION, which cannot distinguish a modified checkout from released bytes. These counts describe one installation. They support an instrumentation decision and no model ranking.

### Local learning without a training commitment

1. Retrieve dated provider claims and independent benchmarks separately from local observations and imported results. Start with a curated inventory. Automate discovery when stale entries cause documented mistakes.
2. Group by role, task difficulty, environment and model revision. Publish sample size, missingness, uncertainty and exclusions. Preserve failed attempts. Compare the existing capacity rule with a simple lookup or statistical estimate. Record advice before outcomes. Shadow predictions alone cannot show how the unchosen worker would have performed.
3. Replay matched tasks with pinned inputs, independent scoring and approved time, quota and cash limits. Set the minimum worthwhile reduction in rework and acceptable quality, latency and cost bounds before testing. Include confirmed defects and human effort. Stop on policy violations. If results are inconclusive, collect better examples or abstain.
4. Reopen local fine-tuning only for a repeated decision where retrieval and statistics leave measurable errors and enough independent examples survive a version change. Hold out later projects or releases, keep related retries together and test against the strongest simple baseline including maintenance cost. Use an external training tool if warranted. Require owner-approved, reversible promotion. A factory without local acceleration must remain useful.

### Shared learning without a collection commitment

Start with public fixtures and independently prepared, manually inspectable summaries. Claude suggests three independent owners as a recruitment test, never a statistical threshold. Compare pooled advice against local-only advice on each held-out factory. If gains disappear outside the source project, stop. Even a positive result establishes transfer value only. Require an additional case for operating a central service over exchanging versioned files.

Before any private contribution, require separate opt-ins for sending and receiving, field previews, coarse cohorts and suppression of rare combinations. Exclude prompts, code, credentials, customer data, free text and persistent project identifiers. Specify retention, revocation, deletion and the limits of withdrawing already redistributed results. Quarantine anomalies, limit contributor influence and test manipulated submissions. Verify signed versions, independently evaluate locally, allow rejection and rollback. A valid signature proves origin, not usefulness. Keep shared evidence out of policy.

### Institutional memory and dissent

Start with a short entry in each synthesis linked to an ADR for consequential decisions. Record the alternatives, evidence, minority prediction, confidence, observable failure, revisit trigger and responsible owner. Append a dated outcome with independent supporting evidence, including unresolved or contradicted predictions. Index only when retrieval becomes burdensome. Track confirmed concerns and false alarms with comparable opportunities. Agreement, persuasiveness and raw PASS rates are poor measures of foresight.

## Dogfooding decision

**Retain the practice, replace checkout-based trust.** I found no dedicated dogfooding flag in the current CLI or configuration, or in searches of locally reachable Git history for dogfood, self-host and related switch spellings. This cannot exclude an external wrapper or an unrelated historical name. [Linked installation](../../scripts/council_install.py#L55) changes what the host runs. [Commit enforcement and the user override](../../scripts/policy_gate.py#L1039) govern commits. Neither establishes runtime trust. Add no special bypass.

- **Stable** runs reviews, gates, approvals and trusted recording from a verified released artifact. Pin its digest, policy version and evaluation baseline at run creation. Preserve the prior release.
- **Candidate** is source and packaged output in isolated worktrees. Keep linked installs for iteration and label their observations. A worktree alone does not protect shared state.
- **Experimental** is a disposable execution environment for that candidate. Use isolated identities and writable state with brokered, capped resource access. A temporary directory alone cannot confine a process with the same permissions. Test attempted changes to approvals, policy, evaluation fixtures, quota, evidence and release pointers. Report unsupported isolation and withhold trusted promotion there.

Bootstrap F-010 through an independently checked release and explicit owner decision. Require fresh independent review of the exact artifact and protected evaluation results, plus owner authorization for sensitive promotion, including allocation and intelligence policy. Exercise rollback and retain evidence of overrides separately from passes. A candidate cannot promote itself. Defer a runtime command family until the installer and recovery drill expose missing operations.

## Proposed [roadmap](../roadmap.md) and [backlog](../backlog.md) edits

Release 0.4.0 shipped. The measurable-factory milestone still has exit criteria. Label these separately throughout the documents.

| Order | Proposed work and dependency | Exit evidence |
|---|---|---|
| Now | Reconcile B-09 against the shipped metered delegate, splitting unmatched requirements from delivered behavior. Retire stale Pi module references, preserve historical notes, add Swarm and budget modules to architecture §2. Document its one-vote default and check how it was authorized relative to F-010. | README, module map and backlog agree. Record the owner's policy decision. No retroactive inference of approval. |
| Increment 1 | Keep B-04 first. Profile W-001 before B-12/W-002. Label or resolve B-02/B-03. In parallel prepare B-13 and B-14 separately. Pin B-22 before changing skill or cases and score live after containment and integrity work. | Reproducible baseline with failures and false violations visible. Specify runtime and model provenance fields now. |
| Trust and baseline | B-13 + B-14 unlock F-010. Run F-008 after A-1/A-2 and increment 1, labeling pre-boundary limitations. Address B-26 under the boundary before expanding the writer and settle B-27 before mixed-version trials. | Demonstrate isolation and rollback. Reconcile real reports to source records. |
| Increment 2 | Require increment 1 **and** F-010. Extend F-005/006 to bind attempts, Swarm offers, retries, returns, approvals, verification, gates, charges and integration. Keep dispatch, test, gate, merge, release and customer outcomes distinct. | Reconcile interrupted, failed and successful runs including replay, deduplication and restore. No double-counting reserved spend. |
| Before 1.0 | Prototype the static view on A-1/status data after baseline. Expand as linked evidence arrives. Keep W-001's investigation trigger and [ADR-001](../adr/ADR-001-core-programming-environment.md) before major expansion. | Operator finds a real blocker. Evaluate the stack before committing to a daemon. |
| 0.5 | After increment 2, add role profiles, predictions and shadow advice. Use 30 dogfood runs to inspect coverage only. | Owner decision recorded. Require matched evidence, constraints and rollback before adaptive routing or dynamic membership. |
| 0.6–1.0 | F-009 can start after A-1. Trace manual feedback through Rank and release at 0.6. Test guided planning here. Keep 0.7 forecasting dependent on 0.4 evidence independently of 0.6. Keep F-002/003 provisioning at 0.8 and B-07 before 0.9 scheduling. | Calibrated forecasts or explicit insufficiency. Rehearse recovery and authorized controls before the 1.0 integrated demonstration. |

**Reference trial for F-008.** Keep Factory 000 separate. Add one owner-approved non-Council maintenance fixture with a seeded regression and hidden acceptance tests. Run the same change with multiple resources and with one subscription. Pin the starting revision, rubric, budgets and toolchain. Compare against the native single-agent workflow on correctness, elapsed time, rework, quota, metered charges, intervention and missed defects. Score a correctly blocked gate separately from delivery. Add greenfield, desktop and local-only cases only when they test a distinct uncertainty.

**Suggested assignments after approval.** One standard-tier chair-authored documentation reconciliation with Claude and Gemini reviewing. Keep B-04 and F-010 as separate deep-tier engineering changes with independent review and owner oversight. Use a standard-tier worker for later read-only fixtures. Preserve the existing gate for every change.

## Proposed [README](../../README.md) opening

Historical draft from the consultation. The [current README](../../README.md) supersedes this wording, including the review quorum and automatic OpenRouter data transfer disclosures.

> # Council
>
> Council helps you put spare AI subscription capacity to work and get an independent review of your code. Start in Claude Code, Codex or Antigravity. The agent you’re using chairs the work and calls other signed-in tools.
>
> **Today** you can compare independent plans, delegate bounded changes in Git worktrees and require reviewers to approve the exact staged change. Swarm assigns work by available capacity and holds back review capacity. Optional Ollama and metered OpenRouter workers can contribute work without voting. Check your routing and spending settings before dispatch.
>
> For the standard workflow, sign in to your chair and at least one voting peer. Some assignments need more reviewers. One subscription alone cannot provide independent cross-provider review.
>
> **Next** we’re working toward reports that connect assignments to tests, reviews and integration so you can see where work had to be repeated. Current reports count records and leave unproven outcomes unknown.
>
> **Our goal is Council — The learning software factory.** We want Council to show which engineering practices improve delivery, explain the evidence and leave you in control. Guided single-resource workflows and optional learning across projects are longer-term goals.

Keep the existing usage examples and setup below this opening. Replace overlapping introductory copy. Avoid advertising automatic learning until a prospective comparison shows improvement.

## Independent opinions and chair rulings

| Question | Claude | Gemini | Chair ruling and revisit trigger |
|---|---|---|---|
| How much deserves a milestone? | Explicit dissent against numbered Intelligence or Network milestones. Keep the present headline until advice beats routing. | Map the domains onto the existing ladder, with Network beyond 1.0 at earliest. | Retain 0.5 advisory work. Keep training and central operations unscheduled. Use the exact tagline in the vision and README goal. Revisit public positioning after measured improvement. |
| When should identity land? | Add observational identity now under the additive-data exception. | Prioritize reconciliation and finish reliability and trust work before domain expansion. | Specify now. Permit an isolated descriptive field earlier only if no authority consumes it. Place trusted identity and approval events behind F-010. |
| What is a solo experience? | Test whether novices are a distinct market. Preserve a separate same-model outcome. | Explore isolated work and tests with explicit limits on independent verification. | First test a guided handoff with a novice. Revisit draft writes only if this saves effort and preserves blocked gates. |
| How many environments? | Two managed versions and disposable candidate state. | Formalize three logical contexts. | Use two managed versions and three contexts. Require actual isolation for trusted promotion. |

Both peers favor a static first view and simpler analytical baselines. Neither endorsed immediate training or centralized collection. This was an advisory consultation, with no implementation vote.

**Owner decisions still open.** Confirm the intended scope of Swarm's one-vote default and any stricter repository rules. Select the first external workload and target user. Define the minimum improvement worth paying for and the maximum acceptable quality loss before trials. Decide who may authorize sensitive promotions on hosts that cannot enforce isolation. My recommendation there is to move verification to a capable host.

The original independent opinions and chair's pre-deliberation note are preserved locally in the ignored run directory `.council/runs/20261216-0711-vision/` alongside the submitted brief.
