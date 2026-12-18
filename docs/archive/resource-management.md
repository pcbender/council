# Council resource management

> **Archived (2026-12-18):** Deferred v0.5+ dynamic scheduling and resource catalog proposal. See [docs/README.md](../README.md) for current active documentation.

Design proposal · 16 December 2026 · Based on 0.4.0 · No runtime or spending policy changes

**Choose a qualified agent for the task, reserve its capacity, and keep enough independent capacity to verify the result.** A model can be available over several routes. Several agents can share one route. Quota, concurrency, expenditure and review authority are separate constraints.

## 1. Start with a fixed roster

Use a short, owner-readable roster while designing the scheduler. The chair assigns a role and a capability to each participant, pins the worker's model and native effort, and declines unlisted fallbacks. This was the allocation for the design run, not a persistent change to anyone's defaults.

| Agent / runtime | Capability and scope | Model | Effort | Funding and limit |
| --- | --- | --- | --- | --- |
| Codex chair | Architecture, policy, integration of design notes and direct inspection | Existing session, local default `gpt-6.3-astra` | Configured medium, session setting unverified | Existing session only |
| Gemini via Antigravity | Draft bounded scheduling scenarios from supplied evidence | `gemini-4-hydrogen-low` | Low, explicitly requested | Gemini pool, one worker slot |
| Claude Code | Reserved independent reviewer, no planned call | `sonnet` alias | Low if commissioned separately | Claude subscription, reserved only |
| OpenRouter | No assignments for this run | None | None | $0. No paid fallback |

For the next design tasks, use this roster as a ceiling. Give a narrow, testable section to the low-effort writer. Keep the chair responsible for cross-cutting decisions. Escalate only a named unresolved question with an explicit revised allocation. If the worker cannot run, queue the assignment. Do not automatically buy another attempt.

### What is static today

[Configuration loading](../../scripts/council.py) starts with built-ins, then reads the executing installation's `council.config.json`, then the user's `~/.council/council.config.json`. Running from source uses the checkout's copy. The installed runner does not automatically load a customer's repository file. Explicit task settings override tier defaults. The [shipped file](../../council.config.json) pins a model for every cloud and OpenRouter tier. In 0.4.0 it left the Codex and Gemini model IDs unset, which made identical briefs hard to compare.

**Immediate practice.** Keep a run-local roster alongside the brief, record the exact requested model and effort flags, and use the existing Swarm options. For example, the writer selection was `--member gemini --model gemini-4-hydrogen-low --effort low --tier standard`. A tier remains a preset. A pinned first choice alone does not guarantee a pinned retry. Current Swarm can reassign work. For a run that excludes OpenRouter, make the metered route unavailable to the dispatch process, including its key-file fallback. Verify eligibility before dispatch. Do not edit the shared installation to tailor one task.

## 2. Define what can be scheduled

| Concept | Meaning and example |
| --- | --- |
| Agent | One accountable execution instance with a stable ID, principal, role, session and isolated workspace. A replacement gets a new instance and attempt ID. |
| Capability | An independently checkable ability, such as editing allowed files, running confined tests, inspecting a diff or reasoning about scheduling. Track runtime support and demonstrated competence separately. |
| Runtime | The tool controlling context, permissions, tool calls and output, such as `agy`, Claude Code or Codex CLI. |
| Model | Publisher, family, requested ID, reported revision and lineage. Capture aliases and unverified identity explicitly. |
| Effort | A native setting or model variant. Preserve the requested value, CLI argument, observed value and unsupported/unknown status. |
| Route | An approved combination of runtime, endpoint, account reference, model variant, effort and execution environment. A route can offer multiple slots. |
| Funding | One or more quota pools, a credit balance, a metered account or local compute. Credentials stay outside the catalog. |
| Qualification | Evidence for a route performing a role on a task class at a given risk level, with a date, sample count, limitations and expiry. |
| Authority | What the current ledger and owner policy permit. Neither a successful test nor spare budget grants a vote. |

An example of a **proposed** roster entry follows. It is illustrative data, not a supported configuration file. It authorizes no operations.

```json
{
  "profile": "design-writer",
  "role": "worker",
  "capabilities": ["read-source", "edit-scoped-markdown"],
  "runtime": "agy",
  "accountRef": "google-primary",
  "model": "gemini-4-hydrogen-low",
  "effort": "low",
  "poolRefs": ["google-primary/gemini"],
  "maxActive": 1,
  "maxPaidUsd": 0,
  "fallbacks": []
}
```

Store approved profiles at user scope with a schema version. Keep shipped presets as defaults. A project may request a subset, narrow paths, disallow providers or lower limits. It cannot supply credentials, change a trusted executable, raise a cap or turn on external transmission. Explicit run choices select within that intersection. Reject incompatible settings with the originating file or policy and a remedy. Save the resolved roster, policy digest and catalog snapshot reference for each run. Revalidate live constraints on resume.

## 3. Discover models and effort safely

Extend [existing probes](../../scripts/council_quota_probes.py) and [quota assessment](../../scripts/council_quota.py). Keep the CLI as the initial interface. No new service is required.

1. **Inventory.** Ask installed adapters for their version, authentication state, model catalog, selected default, effort choices, tool support and quota mappings. Use metadata calls only. Antigravity exposes `agy models`, `agy usage --json` and a zero-turn `/model` query. Reuse native Codex and Claude probes where supported. For Ollama, record installed model digests and hardware fit. For OpenRouter, query model and endpoint metadata, including supported parameters, context limits, price and retention controls.
2. **Normalize.** Preserve exact provider IDs. Treat IDs with embedded effort and a separate effort flag as one validated pair. Reject conflicting values. An adapter may encode effort in the ID, a flag, or both if compatible. Never guess that one provider's “high” is equivalent to another's. Preserve explicit defaults as unknown until resolved. If a task needs a specific effort and a route cannot express it, explain the exclusion.
3. **Refresh.** Timestamp each source independently. Refresh inventory on explicit request, install, login change, CLI upgrade, missing ID or expiry. Refresh quota, price and authorization before admission. Coalesce simultaneous probes per account. Honor retry delays. A failed probe preserves the last snapshot with its age and a stale marker. Absence of data cannot establish free capacity.
4. **Qualify.** Separate catalog presence, entitlement, current availability, successful invocation and role qualification. New IDs begin as candidates. Test approved candidates on bounded public fixtures with pinned scoring and a declared budget. Include tool use, policy compliance and output quality. Invalidate relevant evidence after model, runtime, permission or endpoint changes. Do not run evaluations merely because a catalog changed.
5. **Explain.** Show requested and effective settings, cost source, pool windows and reset times, active slots, reserved reviewers, evidence coverage and each exclusion. The chair should be able to preview a decision without dispatch or spending. Keep this read model independent of a future Control Room.

The Antigravity catalog in the December trial exposed Gemini and Claude variants. The third-party pool label included GPT, but no GPT ID appeared. Schedule only a discovered and permitted ID. Monitor both the runtime and actual model family when an adapter named `gemini` runs Claude.

## 4. Account for quota and concurrency independently

A quota pool describes consumption. A slot describes a concurrency limit. A lease binds one attempt to the slots and budget it reserved. For example, two Antigravity sessions using the same Gemini model each take a session slot and both consume the same account's Gemini allowance. Neither owns that allowance.

| Request path | Account and pool | Separate constraints |
| --- | --- | --- |
| Antigravity → Gemini variants | Google account / Gemini | Shared five-hour and weekly windows, runtime slots |
| Antigravity → Claude variants | Same Google account / third-party | Separate five-hour and weekly windows, same runtime slot ceiling |
| Claude Code → Claude | Native Anthropic account | Native account limits, independent of Antigravity |
| Codex → GPT | Native OpenAI account | Account and applicable model limits |
| Codex runtime → OpenRouter model | OpenRouter billing account | Cash reservations, approved endpoint and runtime limits |
| Ollama → installed model | Local compute host | Memory, context fit and measured throughput |

Use an opaque account reference plus provider bucket ID across repositories. Multiple credentials for one account do not multiply the allowance. Associate each route with **all** applicable windows and shared account, host, runtime and endpoint limits. Treat unresolved aliases conservatively. A new model does not create a new bucket. Keep separate credit pools and paid overages behind explicit approval. If a subscription can silently switch to paid usage, verify the account setting before classifying it as guaranteed zero-spend. With no trustworthy check, mark that guarantee unavailable.

**Initial limits.** Default unqualified routes to one active session. Allow an owner to enable two aggregate Antigravity sessions on the tested host for equivalent isolated workloads. This covers two Gemini sessions, Opus plus Sonnet, or a mixed pair. These experiments measured streamed activity on small prompts. They establish neither four simultaneous sessions nor safe parallel writes. Keep writes serialized until isolation and cross-worker change attribution pass. Avoid summing independent pairwise tests into a larger concurrency limit. Reduce capacity after throttling and respect provider retry times.

### Admission and recovery

Build on [Swarm capacity and assignment](../../scripts/council_swarm.py), [the existing critical quota leases](../../scripts/council.py) and [metered reservations](../../scripts/council_budget.py). Today Swarm locks a worker name across repositories. Replace that lock only after the following protocol passes offline tests. Apply the same resource accounting to direct tasks, consultations, reviews and Swarm so changing entry points cannot bypass limits.

1. Resolve task ID, attempt, ownership epoch, allowed paths, required capabilities, risk, confidentiality, deadline, permitted funding and review policy. Identify a feasible set of eligible reviewers before assigning an author. Reserve reviewer capacity without consuming a running session until needed.
2. Filter for authority, qualified capability, tool confinement, model and effort compatibility, data destination, budget and capacity. Reject overlapping writable scopes. Prefer the least expensive qualified option that meets delivery constraints. Among otherwise comparable options, use expected rework, quota pressure, reset times and stable route ID. Start with explicit preferences where comparative data is missing. Never lower a required capability to fill a slot.
3. Refresh volatile inputs outside locks. Under one machine-wide admission transaction, recheck epoch, roster, snapshot freshness and existing claims. Claim slots and budget together using a unique attempt key. Repeated submission of the same key returns its existing state. If using separate ledgers, journal the intent first and require all reservations to be durably confirmed before launch. Reconcile partial reservations after a crash. Never hold the admission lock during inference.
4. Create a unique workspace, isolated session state and output path per attempt. Restrict brokered credentials to the approved channel. Record PID plus process creation identity, lease owner, policy digest, chosen route and quota observations. Register the worker before it can write. On a retry, issue a new attempt ID under the original task and cost history. A fallback must pass the full selection process again.
5. Release slots after verified termination. Reconcile charges independently. On crash, expiry or chair transfer, fence stale operations, verify process-tree exit and inspect evidence before reclaiming capacity or replaying work. Hold ambiguous claims for reconciliation. A heartbeat timeout alone never releases a writer. Preserve the original gate and author history.

**Headroom.** Never sum percentages across windows. An exhausted applicable window blocks the route. Keep exclusive use at critical headroom, including when a previously healthy worker is still active. A fresh rate-limit failure overrides a healthy-looking meter. Delay retries, refresh and distinguish endpoint throttling from confirmed pool exhaustion. Do not increase parallelism on stale, oscillating or unmapped quota. Preserve existing single-worker policy only when independently allowed. If safe reservations cannot be obtained, queue. A machine-local lock cannot guarantee global exclusion on another host. Require partitioned allowances or a shared coordinator before scheduling the same account across machines.

**Independence.** Count voters by the ledger's eligible identities, never by process count. A change of runtime or endpoint does not erase authorship. Retain fixed votes, exclusions, named reviewers, stricter repository rules, exact-diff binding and chair-transfer semantics. For work requiring cross-family review, reject common or unknown lineage. In particular, a Claude model behind `agy` must not masquerade as an independent Gemini family. Until such checks exist, use non-native routes only for production or advisory work when their independence cannot be established.

## 5. OpenRouter policy

**Price and permission are different from competence.** A premium model through OpenRouter may qualify for difficult work. A cheaper model may also qualify if it meets the same rubric. Compare matched tasks on correctness, rework, tooling, latency, confidentiality and total cost. Include a native route as a baseline. Treat API compatibility, agent behavior and review authority as distinct checks.

Today the [Windows relay](../../scripts/council_openrouter.py) defaults to DeepSeek V4 Pro, accepts explicit provider/model slugs and checks returned model identity. Swarm can automatically select it. It is a non-voting worker. Swarm forwards `--effort` to it. Current [budget code](../../scripts/council_budget.py) applies $1 input and $4 output ceilings per million tokens, a zero request-fee ceiling and limits of $3 per task, $10 per run, $15 per local day, $50 per rolling week and $50 per calendar month with a $5 balance floor. The relay sets price filters. Those filters do not guarantee zero retention.

### Proposed guardrails

| Owner mode | Eligible work |
| --- | --- |
| Off | Default for new projects. No paid inference, offers, retries, evaluation or fallback. |
| Explicit | Only a specifically approved task, route, data scope and maximum spend. |
| Budgeted automatic | Approved routes may compete from the start inside the project envelope. No universal subscription exhaustion prerequisite. |

- **Consent.** Require an owner-approved, repository-bound policy outside candidate control. Preview the model, actual permitted serving providers, content categories, retention terms, estimated maximum charge and remaining allowances. Include prompts, tool results and context beyond the writable paths. Enforce read and outbound scope separately. Block secrets and disallowed data. Require verified zero-retention endpoints when specified. Reject unsupported controls and unapproved provider fallback.
- **Pricing.** Keep existing ceilings until changed by the owner. Permit different approved price ceilings by endpoint and model. Update reservation arithmetic and request filters together. Compute the rounded-up maximum from bounded input including framing, maximum billed output including reasoning, request fees and other billable units. Reject missing prices, unbounded usage or unsupported billing types. Fetch a fresh balance. Apply the tightest project, task, run, account, calendar and balance constraints across all pending, uncertain and settled charges.
- **Example.** For illustrative approved prices of $2/M input and $8/M output, 20,000 bounded input tokens plus 5,000 total billed output tokens and no other charges reserve $0.08. This route exceeds today's price filters. With $0.12 left, simultaneous $0.08 requests can admit only one. A new task ID cannot erase prior spend.
- **Execution.** Reserve each paid request before sending, including offers, revisions and retries. Require response identity and an allowed endpoint. Charge or hold uncertain spend even on mismatch or interruption. Stop at the cap or a disputed settlement. Keep an owner-visible kill switch and a provider-side key limit. Disable unapproved overages even when the requested model stays the same.
- **Roles.** First support qualified implementation and advisory analysis. Add native reasoning controls only when the endpoint supports them and bills them predictably. A future governance change may admit qualified reviewers or chairs through an authorized runtime with independent identity, confinement and auditability. That requires separate owner approval and gate tests. Do not grant votes by renaming a delegate.

## 6. Evidence and rollout

Record the chosen route, declined alternatives and reasons, requested and observed model/effort, opaque bucket references, freshness, queue time, attempt outcome, verification, confirmed rework and actual or uncertain cost. Never claim that a quota delta is a task price. Do not copy prompts or credentials into the inventory. Recommendations use these observations read-only. A policy change requires independent evaluation and explicit promotion.

| Step | Deliverable | Exit criterion |
| --- | --- | --- |
| 0 | Static roster and explicit dispatch, as above | Every assignment has a named capability, funding path, effort and fallback policy. |
| 1 | Read-only inventory and decision preview | Explain configuration precedence, unsupported effort, missing entitlement, shared windows and why a task would queue. No paid calls. |
| 2 | Shadow scheduler on recorded and synthetic cases | Reproduce current choices where required, show proposed differences and preserve a feasible reviewer set. No production decisions. |
| 3 | Opt-in session leases | Pass contention, duplicate claim, stale host, crash, handoff and independent review cases. Demonstrate isolation before parallel writes. Keep legacy locking as rollback after draining leases. |
| 4 | Owner-approved metered profiles | Demonstrate zero unauthorized egress, no concurrent overspend and conservative settlement using a mock relay. Approve a separate capped live qualification only if needed. |
| 5 | Competency-based routing | Beat a predeclared baseline on held-out comparable work without breaching quality, cost or review constraints. Retain a pinned fallback policy. |

Keep [roadmap](../roadmap.md) reliability work intact. Respect F-010 before protected evidence, authority or governance changes and ADR-001 before a major split. Coordinate lease recovery with B-04 containment and B-07 ownership provenance, paid policy with B-09, review rules with B-28 and attribution with B-29. No scheduler service, training stack or central telemetry is required.

### Offline acceptance matrix

Adapted from the Gemini Swarm submission. Use deterministic fake clocks, provider snapshots, processes and budget responses. These are proposed tests. The December 16 CLI observations were two Neon High sessions overlapping 7.862 seconds, Opus 5.5 Low and Sonnet 5.5 Low overlapping 2.053 seconds, and Neon High plus Sonnet Low overlapping 1.549 seconds. Each pair returned separate correct answers. Gemini readings fluctuated. No larger test is implied.

| Setup and action | Required result |
| --- | --- |
| Two Gemini sessions consume the last two host slots. Sonnet requests a slot with a full third-party pool. | Queue Sonnet. Different quota cannot increase host concurrency. |
| One Gemini and one Sonnet request arrive with two slots free and healthy distinct pools. | Admit both under different session IDs. Account for each pool independently. |
| Two attempts race for one slot. Replay the winner's claim. | One lease, one launch, no duplicate reservation. |
| Quota oscillates or a fresh throttle contradicts a cached 100% reading. | Freeze expansion, apply cooldown and refresh. Never infer a cash overage entitlement. |
| Two runtimes expose the same family and a cross-family review is required. | Reserve an eligible different family or block. Do not count duplicate sessions as new votes. |
| Expired lease, interrupted writer, stale chair and an uncertain paid request. | Fence stale authority. Reclaim the slot only after verified exit. Hold the charge until reconciled. |
| Two simultaneous paid offers exceed remaining funds together. A free worker is busy. | Only one affordable offer is admitted under an approved paid policy. With paid fallback disabled, overflow queues without a charge. |
| Model disappears, effort conflicts with its ID, or endpoint changes its retention policy. | Explain the changed constraint. Reject the affected route and never silently downgrade or transmit. |

**Six-agent planning example.** One Codex chair, one native Claude reviewer, two isolated Antigravity Gemini writers and two independently qualified OpenRouter writers could work on disjoint tasks. Require two approved metered slots, sufficient cash, host capacity, separate workspaces and a reviewer eligible for each reviewed artifact. If a writer shares the reviewer's lineage and cross-family review is required, reserve a different eligible reviewer or defer that task. Six active agents imply neither six votes nor six simultaneous authors. This is a planning case, not a measured maximum or a spending authorization.
