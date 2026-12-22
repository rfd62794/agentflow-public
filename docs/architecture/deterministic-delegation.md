# ADR: Deterministic delegation - one pure router for agent, model and device

Status: Proposed (2026-12-01). Docs-only: this ADR, roadmap step M7.7 and three Draft directives; nothing here
changes code. Part of milestone M7 (`docs/ROADMAP.md`), beside `docs/architecture/deterministic-core.md`.
Decider: the owner. Author: Claude (Sonnet 5.5), from the owner's 2026-12-01 direction that delegation belongs
in the Deterministic Core.

## 1. Context

The core ADR moves watching, waking, limits and queue rules out of LLM overseers. One decision is still spread
across code and overseer judgment: **who does this job, on which model, on which machine.** Today that is
answered by a chain of independent gates, each local to the module that owns it, plus an overseer's reading of
`docs/DELEGATION.md`. There is no single place that says "this job goes to X because A, B, C", no record a
person or agent can replay, and no function a spawn service can ask. The owner's wording: Claude, Devin and agy
are equal members; Devin first for build work (cheapest); cloud lanes usable; subagents Sonnet or Haiku only.
Those preferences are prose in memory files and `docs/DELEGATION.md`; this ADR makes the mechanical part code.

Two things this ADR is NOT: it does not decide whether work is good, safe to merge or approved (gates and
reviews do that, unchanged), and it never calls a model to route. A model may be asked a judgment question
(an ambiguous spec, a review) only through the existing judgment tickets.

### 1.1 Inventory: what decides today (read from `origin/main`, 2026-12-01)

| Piece | Decides what | Where it runs now | Deterministic or LLM |
|---|---|---|---|
| `admission.hold()` (`packages/queue/directive_queue_mcp/admission.py`), called from `service._dispatch` | May this launch start now: focus gate, running count vs `effective_limit`, budget reserve, resource floor, disk, budget lane, lane gate, self-work cap, heavy gate, Claude allowance. Returns None or one reason string | Dispatch choke point (approve, redispatch, tick) | Deterministic; mixed: fails CLOSED when the running count is unreadable ("cannot verify how many agents are running"), fails OPEN on unreadable budget meters (`_budget_hold`, `_claude_allowance_hold`, `_budget_reserve`) |
| `admission.effective_limit()`, `_ram_slots`, `_cpu_slots`, `_typical_cost` | How many agents the measured RAM and CPU support under `max_concurrent_agents`; 1 inside `solo_hours` | Same | Deterministic |
| `headroom_admission.apply()` / `tighten_for_headroom()` (`packages/loop/agentflow_loop/headroom_admission.py`) | Tightens `min_free_ram_gb` and slots from a profiled running app; opt-in `[profile] admission` | Inside `power.mode_limits()` | Deterministic |
| `budget_gate.hold()` (`directive_queue_mcp/budget_gate.py`), `agentflow_budget.gates.check` | Spawn-time est-USD caps per tree and per actor | create, approve, dispatch | Deterministic; fails open |
| `admission._budget_hold`, `spend.latest/verdict`, `devin_meter.is_free_model`, `policy.free_patterns` (default `swe-2-*`) | Pause a lane (devin or claude) on its quota; a free Devin model skips the paid-quota pause | Dispatch | Deterministic |
| `lane_gate.hold()` (`directive_queue_mcp/lane_gate.py`), `agentflow_budget.lane_limit.classify_spawn_death` | Hold a dispatch whose provider lane (devin:free, devin:paid, claude) is blocked by a limit read from a dead run's text; lifts at `blocked_until` | Dispatch; dry-run by default | Deterministic |
| `_claude_allowance_hold`, `agentflow_budget.allowance.compute` | How many sonnet and haiku subagents may run, from the 5 hour and 7 day windows plus RAM | Dispatch and in-session gate (`agent_gate.py`) | Deterministic; used-fraction only, no burn-vs-time (that is `Adaptive_Consumption_Pacing`) |
| `service._launch_model`, `_policy_lane_model`, `_model_row_error`, `config.default_model/cheap_model/claude_slug_for` | Which model slug a launch uses: row `Model` > policy floor > `[dispatch]` default/cheap > account default; refuses a slug missing from the catalog snapshot | `service._dispatch` | Deterministic |
| `agentflow_models.registry.refusal()`, `defs/models.toml`, `changes.py`, `defs/free_offers.toml`, `inventory.py` | Which model may carry which lane; quarantine; price and free-offer end-date changes | Lane resolution (`call_model_for`); `models changes` CLI | Deterministic |
| `agentflow_free.routing.order()`, `limits.py`, `budget.py` | Free-lane provider order by task shape, context fit, daily-quota fill, measured quality; learned caps and 429 exhaustion | The free lane's `client.ask` | Deterministic |
| `[install] exclude_repos`: `core/domain/repo_exclusion.decide`, `directive_queue_mcp/repo_guard.check/offerable` | An install can never claim, dispatch, approve, requeue or review a row in an excluded repo; malformed list fails closed; audit line `repo_exclusion.jsonl` | Every queue entry point, before any side effect | Deterministic; fail closed |
| `[repos] protected` (`audit._protected`, `auto_approve._protected`, `cloud_agents/pilot.pilot_gate`, `merge_defer`) | Protected repos are never dispatched into or merged | Several callers, each reads config itself | Deterministic (no single predicate) |
| `focus_gate._focus_hold` | A hard or hyper focus holds work outside the focus family; follows a peer's published focus | `admission.hold`, first gate | Deterministic |
| `_host_scope_error`, `claim_order.claim_order()`, `balance.headroom` | Host-scoped assignees refuse on the wrong install; which install wins a pooled claim, by published headroom | `service` approve/dispatch; pool claim | Deterministic |
| Mailbox: `mailbox_identity`, `queue_block.INSTALL_SUFFIXES`, `Mailbox.presence` (`mailbox.py`) | Which actor name a process mails as; scoped overseer names per install; presence rows carry `capabilities` (strings, TTL-leased) | Mailbox client and hub | Deterministic. Recipient choice is the sender's: no router |
| `agent_types.py`, `agentflow_agents.catalog` | A directive's `Agent type` and `Persona`; the type's `needs` checked against the install's grants | `service._dispatch` | Deterministic; `needs` is grants and env names, not docker/gpu/browser |
| `cloud_agents/select.choose_where()` and `cloud_agents/lane.evaluate()` | Local or a cloud provider by role; protected repos never cloud; admission over Claude windows and the Devin quota cache; every reason collected; unreadable meter HOLDS (fail closed) | Cloud dispatch branch of `service._dispatch` (`Execute-On`) | Deterministic (`Cloud_Agents_Admission_Lane`, Done) |
| `failover.lease_states()` / `decide()` / `beat()` (`packages/loop/agentflow_loop/failover.py`) | Which overseer holds authority per install: home, takeover, stand-in, none, from presence rows and miss counts | Tick hook | Deterministic; one hardcoded `STAND_IN_ACTOR` |
| `Overseer_Admission_Proof_And_Ordered_Failover` (Draft) | Admit an overseer only after a real queue call; ordered any-agent stand-in list | Not built | Will be deterministic |
| `Adaptive_Consumption_Pacing` (parent: spend.cfg narrowing and `allowance` reason text built; `__1` Queued, `__2` Draft) | Pace ratio per window; reroute between Devin and Claude/free is ADVISORY text only; nothing consumes it | Parent row is Blocked (its pace narrowing and reason text are on main); reroute not built | Deterministic when built |
| `Core_Runner_Spawn_Service` (P2, Approved) | Job spec in, admission, own-window process out | Not built (`runner_jobs.py`, `runner.py` are new files in that directive) | Deterministic |
| `dispatch_txn` markers, `runner.record_run`, `runs.jsonl` | Staged dispatch survives a kill; run ledger | Dispatch | Deterministic |
| Overseer reading of `docs/DELEGATION.md`, `[delegate]` envelope (`config._parse_delegate_envelope`, `service._approve_envelope`) | What an actor may approve or merge. Which agent and model suits a job, in practice | The envelope is code; the "which agent" choice is the overseer's | Envelope deterministic; agent choice is an LLM overseer's judgment |

What the inventory shows. Every constraint already exists as deterministic code, but (1) each gate answers
yes/no for ONE already-chosen agent, so the choice itself (agent, model, device) is made earlier, by the row's
`Assigned to` and `Model` fields or by an overseer; (2) the answer is one reason string, not a record; (3)
unreadable inputs fail closed for the running count in `admission`, open for its budget meters, and closed in the cloud lane, with no stated rule; (4) protected-repo and
exclusion checks are repeated in many callers; (5) free-vs-paid is known for Devin (`swe-2-*`) and the free
lane but not for agy or Claude buckets in one place; (6) nothing models install capability beyond
`capabilities` strings in presence rows, and nothing models job needs (docker, gpu, browser, secrets tier).

## 2. Decision

Add a **pure router**: one function, no I/O, no clock, no model call.

```
route(job: JobSpec, state: RouterState) -> Decision
```

in a new module `packages/loop/agentflow_loop/delegation/router.py` (types in `types.py`; pure rule modules
beside it). A thin shell (`delegation/snapshot.py`) builds `RouterState` from the data that already exists and
a ledger writer (`delegation/ledger.py`) records every decision. Everything else asks the router; nothing else
chooses an agent, model or device.

### 2.1 Inputs

`JobSpec` (from the queue row and its directive; missing fields take conservative defaults):

| Field | Meaning |
|---|---|
| `repo`, `directive`, `kind` | Where, which, and build / fix / review / verify / research / mechanical |
| `size` | S, M, L (the directive's size) |
| `risk` | low, normal, high (from touched paths, protected-adjacent, hold paths; derived, not asked of a model) |
| `needs` | A set: `docker`, `gpu`, `browser`, `network`, `secrets:<tier>` (tier 0 none, 1 shared-by-default devices, 2 owner-only) |
| `builder` | The actor that built this change, for review/verify jobs (builder is never reviewer) |
| `data_class` | public, private, employer or credentialed (section 2.8) |
| `pinned` | Optional forced agent, model or device from the row (`Assigned to`, `Model`, `Execute-On`), kept as a constraint, never ignored |

`RouterState` (a frozen snapshot with `as_of`; the shell fills it, the router never reads files):

| Part | Source today |
|---|---|
| Installs and devices: name, class (laptop, home server, work server, cloud), `exclude_repos`, `domain` (work or personal), `secrets_tier`, capabilities, free RAM/CPU slots, `up`, `last_seen` | `[install]` config, `docs/identity/*.actors`, presence rows (`Mailbox.presence`, `capabilities`), `balance.headroom`, `machine_sampler` and `effective_limit` |
| Agents and models: agent in {claude, devin, agy, free-lane providers}, model slug, lane, `free` flag with `free_until`, quarantine, catalog presence | `agentflow_models.registry`, `changes.load_offers`, `policy.free_patterns`, `agentflow_free` limits |
| Quota windows per (agent, model-family): `used_pct` and `resets_at` for 5 hour, day, week and month, each `fresh` or `stale` or `unknown`; recent pace ratio | `spend.latest`, `devin_meter` cache, `allowance` inputs, `limits.exhausted_until`, future `pace.py` |
| Hard-rule data: protected repos, exclusions, focus, work/personal domains, work-only install lane rule, one-builder-per-area claims (open runs and leases by repo and touched path), subagent model ceiling | `[repos] protected`, `repo_guard`, `focus_gate`, `runs.jsonl`, `leases` |
| Failover order and authority: ordered stand-in list, who is admitted | `failover.decide`, `Overseer_Admission_Proof` |
| Pacing and headroom: slots free per device, `effective_limit`, pace ratios | `admission`, `headroom_admission` |

### 2.2 Algorithm: veto first, then score

1. **Enumerate** candidate triples (agent, model, device) from `RouterState`. Fixed iteration order (sorted by
   a stable key), so enumeration itself is deterministic.
2. **Hard rules (veto only).** Each rule is a small pure function `(job, candidate, state) -> None | Reason`.
   A reason code removes the candidate and is recorded. A rule can never add or reorder candidates.
   Initial rule set, all already enforced somewhere and now stated once:
   `R-PROTECTED` (protected repo: nothing is routed, the Decision is a refusal), `R-EXCLUDED` (install
   `exclude_repos`; malformed list vetoes all), `R-DOMAIN` (work and personal separation; an install marked
   work-only gets only work-domain repos, and a personal repo never routes to it), `R-SECRETS` (job `secrets:<tier>`
   exceeds the device's tier, or the tier-2 owner-only rule), `R-NEEDS` (device lacks docker, gpu or browser),
   `R-DOWN` (device stale past TTL, or agent not admitted), `R-BUILDER` (reviewer or verifier equals builder
   or builder's actor), `R-ONE-BUILDER` (another builder holds the repo area), `R-SUBAGENT` (a subagent kind
   only on Sonnet or Haiku), `R-QUOTA` (window exhausted; free exhausted until a time), `R-STALE-FREE` (a
   "free" claim whose offer is expired or whose catalog is stale: priced as paid, and vetoed if paid is not
   allowed), `R-SLOTS` (no slot on the device), `R-REGISTRY` (model quarantined or not carrying the lane), `R-DATA-CLASS` and `R-BILLING` (section 2.8),
   `R-FOCUS` (outside the focus family).
3. **Fail-closed vs fail-open is a table, not an accident.** An unreadable running count or slot probe
   vetoes (`R-SLOTS`, as `admission.hold` does today). An unreadable meter vetoes any candidate that
   spends paid quota or money (`R-METER`, as the cloud lane does today) and is neutral for free and local
   candidates (as `admission`'s budget gates do today). The table is part of the ledger's `rules_version`.
4. **Score the survivors** by a lexicographic key, not a weighted sum with tunable magic numbers:
   (a) pinned match, (b) free before paid, (c) lower role fit rank (job kind and size to agent/model tier:
   Devin first for build, mechanical and bulk; a Claude or agy reviewer for review; cheapest capable tier),
   (d) lower pace ratio (preference ordering only, never a stop), (e) local device before cloud unless the job
   needs cloud, (f) more headroom, (g) **stable tie-break:** lexicographic `(agent, model, device)`. The
   `role fit` table and pace thresholds are config data with a version; the function holds none.
5. **Decision** is the first survivor, plus the **fallback list** (the remaining survivors in order, bounded to
   a configured length), plus an `unroutable` outcome with reason codes when nobody survives (the job waits;
   waiting is never failure, matching `admission`'s posture).

```
Decision = {
  decision_id, job_id, rules_version, as_of,
  outcome: "route" | "hold" | "refuse",
  agent, model, device,                      # null unless outcome == route
  reasons: [codes that decided: e.g. "FREE-PREFERRED", "ROLE-FIT:build>devin"],
  vetoed: [{candidate, code}],               # why others lost
  fallback: [{agent, model, device}, ...],
  evidence: { quota: {...windows used, resets_at, freshness}, devices: {...slots, up, tier}, hard: {...},
              inputs_digest: "sha256 of the canonical RouterState+JobSpec" }
}
```

### 2.3 Worked decision table (illustrative numbers)

Job: repo `app`, kind build, size M, risk normal, needs docker, secrets tier 1. State: three devices, two
agents with windows.

| Candidate (agent / model / device) | Verdict | Code |
|---|---|---|
| devin / swe-2-high / work-server | veto | `R-DOMAIN` (work-only install, personal repo) |
| devin / swe-2-high / laptop | veto | `R-NEEDS` (no docker) |
| devin / swe-2-high / home-server | survives | free, pace 0.6 |
| claude / sonnet / home-server | survives | paid, 5 hour window 41% used |
| claude / opus / home-server | veto | `R-QUOTA` weekly 94% |
| agy / gemini-pro / home-server | veto | `R-METER` (paid bucket unreadable, fail closed) |

Result: route to devin / swe-2-high / home-server (reasons `FREE-PREFERRED`, `ROLE-FIT:build>devin`);
fallback `[claude/sonnet/home-server]`.

### 2.4 The ledger and replay

Every call to `route()` that is acted on (and every shadow call) appends one JSON line to
`<state_dir>/delegation/decisions.jsonl`: the Decision plus the canonical `JobSpec` and the `RouterState`
(or a content-addressed reference to it, stored once per `inputs_digest`). Append-only, one writer function,
same atomic-append style as `repo_exclusion.jsonl` and `runs.jsonl`; a record is never edited. Replay:
`agentflow delegation replay <decision_id>` loads the stored inputs, calls the current `route()` and diffs the
result against the record (same inputs and same `rules_version` must give the same Decision; a differing
`rules_version` reports "rules changed", not a bug). A second command, `agentflow delegation explain <job>`,
prints the table in 2.3 from a dry run on live state without writing anything.

### 2.5 Where it plugs in

- **Runner (P2).** The spawn service reads a job spec (`runner_jobs.py`), builds `RouterState` from the
  capacity snapshot it already reads, calls `route()`, and launches exactly the returned (agent, model, device).
  The runner keeps provision/launch/attach stages and rollback; the router only chooses. A job pinned by its
  row stays pinned: the router checks the pin against the hard rules and refuses with a code rather than
  silently rerouting.
- **Dispatcher.** Until the runner exists, `service._dispatch` calls the router in **shadow mode**: it logs
  the router's Decision beside the choice it actually made, and acts on its own. Nothing changes.
- **Mid-job death.** The runner (or the watchdog) notices a death: an agent process gone, a device whose
  presence lapsed past TTL, or a `lane_limit` event. It writes a `reroute` request naming the dead
  (agent, device) and the cause. The runner calls the SAME `route()` with a state in which the dead device
  is `down` and the exhausted window is `exhausted`, and the job's `attempt` counter incremented. The existing
  rule stays: requeue once per directive per hour per cause; uncommitted work is salvaged to its branch first
  (`docs/DELEGATION.md` section 1) and the router never touches a worktree. The new Decision links to the old
  one by `parent_decision_id`, so the ledger shows the whole chain.
- **Failover and overseers.** `failover.decide` stays the authority for who is the overseer; the router reads
  its output as `RouterState.authority` and treats an overseer as one more candidate agent for judgment
  tickets only.
- **Mail.** Unchanged. The router returns a device and agent; a notice to an overseer remains the existing
  mailbox with scoped names.

### 2.6 What it deliberately does NOT do

- It never merges, approves, marks Done, reviews, pushes, deploys or edits config or queue rows.
- It changes no gate: protected repos, builder != verifier, merge only via `agentflow merge --apply`, full
  suite before merge, `expected_status` and legal edges, classifier refusals. The router can only make a
  job wait or refuse; it cannot make anything allowed that a gate refuses. A gate still runs after it.
- No model call, no network call, no clock read inside `route()`; `as_of` is an input.
- It does not measure anything: quota, headroom and presence are read by the existing meters and passed in.
- It does not pick judgment: an ambiguous spec or a review verdict goes to a judgment ticket (an LLM), and
  the router then only chooses who may answer it.
- It does not wake agents (that is `Overseer_Admission_Proof_And_Ordered_Failover`) or provision
  worktrees (that is the runner).

### 2.7 Modes and the automatic promotion gate (the owner, 2026-12-01)

"I want them all enabled, shadow mode needs to auto turn off or enable." Shadow mode is therefore not a manual
switch. Every deterministic component with a shadow phase (the router first; any new lane or decision function
after it) has a **mode**: `shadow | live | pinned-shadow | pinned-live`. A small shared library,
`packages/loop/agentflow_loop/promotion_gate.py`, holds one pure function
`evaluate(mode_record, ledger_summary, criteria, now) -> ModeChange | None` plus a writer that appends the
change. No model is involved; inputs are the component's own ledger and a clock passed in.

**Promotion (shadow to live), all evaluated by code from the ledger.** Defaults, all configurable under `[core]`:

| Criterion | Default |
|---|---|
| Minimum decisions observed | 200 |
| Minimum observation window | 7 days (spans one weekly quota reset) |
| Hard-rule violations (a decision that broke a rule the incumbent path enforces) | 0 |
| Agreement with the incumbent path | at least 95 percent, OR every disagreement carries a reason code in the owner pre-approved class list (default: `FREE-PREFERRED` cheaper free model, `QUOTA-HEADROOM`) |
| Unrouteable jobs (outcome hold with no cause the incumbent also held on) | 0 |
| Replay check: a sample of N decisions re-run through `route()` gives the same Decision | 20 sampled, 100 percent equal |
| Inputs fresh (quota and presence data not stale) over the whole window | yes |

**Demotion (live to shadow), immediate and fail closed to the incumbent path.** Triggers: any hard-rule
violation; a decision later found wrong (a job failed on the routed agent for a routing reason, recorded by the
death classifier with the `decision_id`); a ledger write failure (a decision that cannot be recorded is not
acted on); inputs unavailable (quota or presence data stale past its bound). The incumbent dispatcher's own
choice is used from that moment. **Re-promotion** after a demotion needs a fresh observation window: counters
restart at the demotion record, not at the old promotion.

**Owner pin.** `[core] router_mode = "auto" | "shadow" | "live"`, default `"auto"`. `shadow` and `live` become
`pinned-shadow` and `pinned-live`, which override the gate in both directions; a pin is the only thing that can
keep a demotion trigger from demoting, and a pinned-live component still refuses to act on a decision whose
ledger write failed (the hard-rule vetoes are not mode-dependent).

**Visibility.** Every mode change is itself a ledger record (`kind: "mode"`, old and new mode, the criteria and
numbers that triggered it, `rules_version`). `agentflow core status` and `agentflow doctor` show each
component's mode, since when, and how far it is from promotion (for example "shadow, 143 of 200 decisions,
day 4 of 7").

**Reuse by lanes.** The same library serves the P1 and P2 lanes: an "armed" lane (janitor, verify, runner)
auto-enables when its own health criteria hold (heartbeat fresh, no starvation, N clean passes over its
window) and falls back to the in-tick path automatically on failure (stale heartbeat, a step past its deadline,
oldest-request age over its bound). The lane supplies its own criteria and ledger summary; the library supplies
the state machine, the pin handling and the mode record.

**What the automation can never do.** It changes only a component's own mode between the router or lane and
its incumbent. It can never change merge or approval gates, protected-repo rules, secrets-tier rules,
exclusions, the subagent model ceiling, or any spending limit or budget cap, and it never edits config: the
mode lives in a state file, the pin in config. A promoted component is still bound by every hard rule and every
downstream gate.

### 2.8 Additional providers and the data-class rule (the owner, 2026-12-01)

The owner wants OpenRouter (free plan) and an OpenCode Go subscription ($10 per month) available as extra
model and agent sources. They enter as **providers** in `RouterState`, like Claude, Devin and agy, not as
special cases. Each provider record carries: `kind` (agent CLI or API), `free` or `paid`, quota windows (5 hour,
daily, weekly, monthly, or `unknown, header-reported` as `agentflow_free.limits` already learns from rate
headers), `health`, `billing` (`none`, `subscription`, `per-token`), `automation_allowed` and its
`data_policy`. Their terms and limits are being researched separately (a note at
`2026-12-01/openrouter-opencode-go-research.md` in the owner's archive, not present when this was written); the
router takes terms as provider data and nothing in this ADR assumes them.

**Data class.** A `JobSpec` carries `data_class`: `public`, `private`, `employer` (work, employer or client
content) or `credentialed` (touches secrets). It is derived from the repo's domain and the job's `needs`, never
guessed by a model, and the strictest applicable class wins. New hard rule `R-DATA-CLASS` vetoes any provider
whose logging and training policy is not cleared for the job's class. Free and third-party-logging providers
are cleared for `public`, non-sensitive repos only; employer, client and credentialed content never routes to
them. A provider with no recorded policy is cleared for nothing (fail closed).

**Spending.** New hard rule `R-BILLING`: a provider with per-token billing is not a candidate unless an
owner-approved budget for it exists in config (and the existing `budget_gate` caps still apply); a subscription
the owner already holds is a candidate only inside its included limits and only if `automation_allowed` is
recorded true from its terms. The router never raises a limit or approves spend.

**Keys.** A provider key never appears in the repo, the ledger, a decision's evidence or mail. Records name a
key by an alias only. The owner supplies a new key, and it moves between personal devices by sealed identity
only (the existing `identity seal` path), never to a work install. A provider whose key is absent on a device is
not a candidate there.

## 3. Built and gaps

| Capability | Status |
|---|---|
| Hard-rule predicates (exclusion, protected, focus, domain host-scope, lane gate, resource and slot gates, builder != verifier) | Built, scattered; each must be re-exposed as a pure `(job, candidate, state)` rule without changing behavior |
| Model resolution and registry refusal, catalog, free offers, changes | Built (`service._launch_model`, `registry.refusal`, `changes.py`) |
| Free-vs-paid for Devin and the free lane | Built; **agy and Claude free/paid buckets: gap** |
| Quota windows | 5 hour and 7 day Claude, Devin day and week built; **month and per-model-family agy buckets: gap** (M7.4) |
| Pace as preference | Pace ratios built; reroute is advisory text; `__1`/`__2` pending |
| Install and device capability | Presence `capabilities` strings only; **no schema for docker/gpu/browser, secrets tier or domain: gap** |
| Job `needs` (docker, gpu, browser, secrets tier) | **Gap**; agent-type `needs` covers grants and env names only |
| One builder per area | Partial: claims and leases exist; no single predicate by repo area |
| Cloud admission | Built (`cloud_agents/lane.py`, `select.py`) and fail-closed; to be wrapped, not rewritten |
| Overseer admission proof, ordered failover | Draft (`Overseer_Admission_Proof_And_Ordered_Failover`); M7.5 |
| Runner / spawn service | Approved, not built (P2); M7.2 |
| Decision ledger and replay | **Gap** (this ADR) |
| Mode and promotion gate (shadow to live, automatic) | **Gap** (this ADR, slice 1); `hard_stop`, `core_lane` heartbeats and `lane_limit` supply some lane health inputs |
| Router itself | **Gap** (this ADR) |

## 4. Slices, smallest first

**Slice 1, the promotion gate library** (`Promotion_Gate_Library_Directive`): `promotion_gate.py` with the mode
record, `evaluate()`, pin handling, the mode ledger record, and fake-clock tests. Small, testable on its own,
and reused by the router and the lanes.

**Slice 2, router in shadow for model choice, free vs paid and exclusions**
(`Delegation_Router_Shadow_Slice_Directive`). `route()` decides model and agent only (device is the job's
install for now), over existing data: `registry.refusal`, `changes` offers, `policy.free_patterns`,
`spend.latest` windows already read by `admission`, `repo_exclusion`, protected repos, focus. Called from
`service._dispatch` after the existing choice, it writes its Decision beside the dispatcher's actual choice
(`actual_agent`, `actual_model`, `agree`) in `decisions.jsonl` and decides nothing while in `shadow`. It
registers with the promotion gate, so it enables itself once the criteria in 2.7 hold (by default after about a
week of dispatches) and demotes itself on the triggers there. `agentflow delegation report` prints agreement
and each disagreement with its reason codes. The evidence record `docs/evidence/m7/M7.7.md` is written by
someone other than the builder.

**Slice 3, devices and `needs`** (`Delegation_Router_Devices_Needs_Slice_Directive`): the `JobSpec` and install
capability schema (docker, gpu, browser, secrets tier, domain), device veto rules, which join shadow under the
same gate before they decide.

**Slice 4, decide, re-route and runner hook:** the runner (P2) asks the router, and a mid-job death calls it
again. Filed after slices 1 to 3 land and P2 exists.

## 5. Alternatives rejected

- **Let the overseer pick (status quo).** It is the failure class the core ADR removes: it cannot be replayed,
  and it stops when the session does.
- **A model-assisted router with guardrails.** A guardrail that must catch a model's mistake is a rule that
  could have vetoed first. Routing is a small enumerable choice, so no model is needed and none is allowed.
- **Weighted scoring.** A weighted sum hides why a job went where it did and is hard to replay after a weight
  edit. Lexicographic order with versioned data is explainable in one line.
- **Many routers, one per concern** (a model router, a device router). Rejected: the questions interact
  (a free model may only exist on one device). One function, one ledger.
- **Rewrite admission.** Rejected: `admission.hold` has daily users and measured behavior. The router starts
  beside it in shadow mode; admission keeps the last word on whether a launch may start.

## 6. Consequences

Positive: one place and one record answers "why did this job go there"; a dead device re-routes with the same
function that routed it; the free-versus-paid and one-builder rules stop depending on an overseer remembering
them; adding an agent or device is data (a candidate and its capabilities), not new branches.

Costs and risks: the router duplicates rule logic until the old checks are retired (shadow mode and the
disagreement report exist to catch drift); a state snapshot can be stale (every input carries freshness and
unknown never vetoes a free local candidate but does veto a paid one); the ledger grows (one line per
dispatch, prunable by the janitor with a retention setting); role-fit data needs the owner's agreement once
and is then versioned data.

## 7. Open points for the owner

- Role-fit table (which agent first for which kind) is stated in policy prose today; slice 1 ships it as
  data seeded from `docs/DELEGATION.md` and the standing "Devin first for build" preference, for the owner to
  edit.
- Whether a month window exists for each agent depends on what each CLI exposes; unknown windows are neutral.
- Whether agy buckets can be read without a network call (M7.3, M7.4); until then agy paid candidates fail
  closed in slice 1.
