# ADR: A decentralized deterministic core

Status: Proposed (2026-11-24). Docs-only: this ADR and four Draft directives (P0-P3); nothing here changes code.
Decider: Robert. Author: Claude (Sonnet 5.5), from Robert's 2026-11-24 direction and the 2026-11-23/24 Tower B failure record below.

## 1. Context

Robert's direction (2026-11-24, verbatim intent): "a self-sufficient Deterministic Core: I run a single
command; it handles Claude & Devin spawns in its own terminal, watches Budgets and Resources, as well as the
Queue, and hands the work out directly. I still want to call upon my Overseers, but a De-Centralized
Deterministic Core, NOT the overseer as the head, but as a connector."

Today the deterministic part of the harness already exists but is one serial program with the overseer as its
safety net. What exists (this ADR evolves it; it does not rewrite it):

- `agentflow up` / `shell_launcher.py`: one windowless `pulse --serve` supervisor per install, pid-file claim,
  step-exception fence (the "deterministic-shell exception fence" in the module docstring).
- Pulse levels (`levels.py`: liveness, flow, attention, full/tick, overseer, controller, cloud, pipelines,
  report), each behind a wall-clock hard stop (`hard_stop.py`) and a hang watchdog (`tick_watchdog.py`,
  `tick.py`).
- Dispatcher + admission (`packages/queue/directive_queue_mcp/admission.py`, `service.py`,
  `checkout_guard.py`), headroom admission and machine sampler (`headroom_admission.py`, `machine_sampler.py`,
  `[profile]`, merged 2026-11-23), power/budget (`power.py`, `spend.py`, `budget_gate.py`).
- Verify lane (`verify_lane.py`, `lane_spawn.py`, docs/VERIFY.md), merge tool (`merge_*.py`), mailbox
  (`mailbox_*`), janitor (`janitor*.py`, time-budgeted by Janitor_Pass_Time_Budget, merged 2026-11-23).
- Resident overseer driver (`overseer_driver.py`), overseer deck scripts (`scripts/overseer_deck.cmd`;
  layouts in PR #1152, not yet merged), boot-overseer task (`boot_overseer_task.py`).
- Draft directives this builds on: `Deterministic_Steward_Core_Directive` (merge-when-green, judgment
  tickets), `Independent_Watchdog_Directive` (non-LLM watcher with pulse self-restart authority),
  `Dispatch_Per_Row_Cost_Directive` (PR #1153).

### 1.1 Measured failures (Tower B, 2026-11-23/24)

| # | Failure class | Evidence | Root cause |
|---|---|---|---|
| 1 | One tick does everything, serially | Each queue-row redispatch cost ~10 min of one core (`spend.refresh` inline + `scan_workspace` re-parse; note `docs/notes/2026-11-23-dispatch-per-row-cost-spend-refresh-and-workspace-scan.md`, PR #1153). The janitor pass ran 150-220 s and hard-stopped the 420 s flow level repeatedly. The verify lane was starved ~17 h: requests filed 11:00 got no turn until midnight, and then only stale "moved" verdicts. | Lanes share one tick/level budget; a slow lane steals every other lane's turn. |
| 2 | Spawns are children of, or blocked by, their caller | `agentflow dispatch`/`approve` spent 10-25 min provisioning inside one CLI call and was killed by a wrapper timeout once; a dispatch marker at "stage provision" rolled back after ~30 min. | Provisioning is synchronous in the caller; no per-stage deadline or rollback owner. |
| 3 | No invariant watcher | The LIVE checkout sat on branch `wd-beat-update` ~17 h (queue writes stranded uncommitted, main 6 behind, queue frozen). The `accounts-ok` stamp went stale twice. `uv sync` aborted on a locked `agentflow.exe` and half-uninstalled the venv. The overseer driver failed session-open every 5 min for hours (spawn-flag root cause). 85 mail signature failures/day from an actor-file rename. | Each fact is checked (if at all) inside the thing it can break; nothing outside checks the whole. |
| 4 | The harness reads its queue from a mutable git checkout | Same checkout as failure 3: a branch switch froze the queue. | Queue state and developer working tree share one directory. |
| 5 | Overseers are single points of attention | The Devin pane dies with its session; a Claude loop dies at 7 days. | Liveness of work depends on a human-grade agent session being up. |

## 2. Decision

Build a **decentralized deterministic core**: a small set of single-purpose lanes, all code with no LLM in
the loop, that coordinate only through shared state, plus one spawn service and one independent watchdog.
Overseers (Claude, Devin) become **connectors** that claim judgment tickets; the core never waits on them.

### 2.1 Lanes

Each lane is its own process with its own lock and heartbeat file, a hard per-step deadline with a
persisted resume cursor, and a rule that it never blocks another lane. Lanes talk to each other only through
shared state: queue files in a dedicated canonical queue checkout, append-only ledgers, and leases. There is
no lane-to-lane RPC.

| Lane | Responsibility | Evolves from | Never does |
|---|---|---|---|
| dispatcher | Pick Approved rows in claim order, run admission, write a job spec for the runner, record the claim | `admission.py`, `service.py`, `checkout_guard.py`; `levels.py` flow queue steps | Spawn a process itself; refresh spend inline |
| verify | Serve verify requests and the review step for Review rows; one suite at a time; cache by head sha | `verify_lane.py`, `lane_spawn.py`, `verify_lane_*` | Merge; mark Done |
| merge / steward | Merge-when-green (max 1 per pass, non-protected repos only), conflict-free resync, queue bookkeeping, emit judgment tickets | `merge_*.py`, `queue_bookkeeping`, Deterministic_Steward_Core (Draft) | Merge protected repos, deploy, force-push, make judgment calls |
| janitor | Reap worktrees/trash/ledgers within per-kind budgets and cursors | `janitor*.py` (Janitor_Pass_Time_Budget, merged) | Change reap rules; run inside the tick |
| budget + sampler | Refresh spend, power mode, machine samples, headroom; publish one capacity snapshot the dispatcher and runner read | `spend.py`, `power.py`, `machine_sampler.py`, `headroom_admission.py`, `pulse_steps/budget.py` | Dispatch or kill agents |
| mail | Poll/sync the mailbox, verify signatures, triage by kind, write tickets and acks | `mailbox_*`, `inbox*.py`, Mailbox_Triage_Responder (Draft) | Act on a mail body as an instruction |

Two services sit beside the lanes:

- **Runner** (section 2.2) owns every agent spawn.
- **Watchdog** (section 2.3) sits outside everything.

The existing `pulse --serve` supervisor remains the first lane host and the tick shrinks to what is left
(liveness, attention, report, and the supervisor's own checks). Lanes move out one at a time (section 7).

### 2.2 The runner (spawn service)

The runner is the only component that starts Claude or Devin processes.

- Input: a **job spec** (directive id, agent type, model, persona, permission mode, worktree path, deadline
  per stage) written to a `jobs/` directory by the dispatcher (or by `agentflow dispatch`, which becomes a
  thin submitter that returns immediately).
- Admission: budget gate (`budget_gate.py`, `spend.verdict`) and headroom/slot admission
  (`admission.effective_limit`, `headroom_admission`) are evaluated by the runner at start, from the
  capacity snapshot, not recomputed inline by the caller.
- Output: a process in its own terminal window (reusing the overseer layouts: side-by-side, right-stack,
  and the layouts PR #1152 adds), never a child of the tick or of a CLI call; the run is recorded in the
  runs ledger.
- Stages: provision, launch, attach, each with its own deadline and a rollback action (a stage past its
  deadline is rolled back by the runner, not by a 30-minute stale-marker sweep).
- Pre-warmed worktrees: the runner keeps a small pool of provisioned worktrees (venv synced, branch
  resynced) for Approved rows it expects to start soon, so a dispatch is a claim, not a 10-25 min build.

### 2.3 The watchdog

An independent process (own scheduled task, outside the pulse/tick tree) that checks invariants and may
restart any lane. It extends `Independent_Watchdog_Directive` (pulse wedge detection and restart, approved
2026-11-18) from "restart the pulse" to "restart any lane". Invariants:

1. The live queue checkout is on its home branch (main) and free of stranded queue writes.
2. The `accounts-ok` stamp is fresh.
3. Every lane heartbeat is fresh; the supervisor is alive.
4. The venv imports `agentflow_loop` (and `agentflow.exe` is not locked mid-`uv sync`).
5. The overseer driver can open a session (spawn-flag regression guard).
6. Mail signature failures per hour are under threshold; clock skew and mailbox hub reachability are sane.

It never calls an LLM, never writes the queue, never merges or dispatches. Restart authority is limited to
lane and supervisor processes (pid + start-time re-checked, never a reused pid). Self-restart authority was
approved by Robert 2026-11-18.

### 2.4 Overseers as connectors

The Steward core writes **judgment tickets** (question, evidence refs, options, default-if-no-answer,
deadline). An overseer is any agent that claims a ticket over mail/ACP, answers it, and the core applies the
answer. Core liveness never depends on an overseer being up; an unanswered ticket falls to its conservative
default at its deadline. Humans may call any overseer, or any lane CLI, at any time; both paths hit the
same gates.

### 2.5 Single command

`agentflow core up [--layout <side-by-side|right-stack|...>]` is idempotent: it ensures the supervisor,
the lanes, the runner, the watchdog and the terminal windows exist, then prints a status panel.
`agentflow core status` prints the panel only; `agentflow core stop` stops lanes in reverse order. One
at-startup scheduled task runs `core up --detach` (generalizing `boot_overseer_task.py`).

### 2.6 Dedicated canonical queue checkout

The core reads and writes the queue only in a dedicated checkout (no human works there; the watchdog keeps
it on main and pulls fast-forward only). Developer checkouts become ordinary clones. This removes failure
class 4 and makes "live checkout on a work branch" unrepresentable for the core.

### 2.7 State ownership (single writer per file)

| State | Writer | Readers |
|---|---|---|
| Queue rows (queue blocks in `docs/directives/*.md`) in the canonical queue checkout | dispatcher (claim/dispatch transitions), merge/steward (Review/Done transitions), all via `expected_status` + legal edges; verify writes evidence only | all lanes, overseers (via CLI/MCP) |
| `jobs/*.json` job specs | dispatcher | runner |
| Runs ledger / run state | runner | dispatcher (slot count), watchdog, UI |
| `capacity.json` (spend, power, headroom) | budget + sampler | dispatcher, runner |
| Verify requests, evidence, verdict cache | verify | merge/steward |
| `tickets/*.json` judgment tickets | merge/steward; watchdog (findings) | overseers (claim), steward (applies answer) |
| `lanes/<name>.heartbeat.json`, `.lock`, `.cursor.json` | the lane itself | watchdog, `core status` |
| Mailbox ledger / inbox | mail lane | all |
| Janitor ledgers and cursors | janitor | `janitor --report`, watchdog |
| Watchdog findings ledger | watchdog | alert channels, `core status` |

## 3. Hard gates stay in code

Protected repos; no force-push, deploy or skip-hooks; builder != verifier; merge only via
`agentflow merge --apply`; queue writes with `expected_status` and legal edges only; classifier refusals
hand off to Robert (never worked around); requeue once per hour per cause. No lane, the runner or the
watchdog may relax these, and none is moved into a prompt.

## 4. Failure modes

| Component dies | Effect | Detected by | Restarted by |
|---|---|---|---|
| dispatcher | No new claims; running agents unaffected | Heartbeat stale | Watchdog (via supervisor) |
| verify | Review rows wait; others unaffected (no more 17 h tick starvation) | Heartbeat stale; oldest-request age | Watchdog |
| merge / steward | No merges, no new tickets; verify/dispatch continue | Heartbeat stale | Watchdog |
| janitor | Disk grows slowly; nothing else affected | Heartbeat stale (low urgency) | Watchdog |
| budget + sampler | Capacity snapshot ages; runner/dispatcher fail closed on the last snapshot, then to minimum slots | Snapshot age | Watchdog |
| mail | No new mail or tickets; local work continues | Heartbeat; signature-failure rate | Watchdog |
| runner | No new spawns; running agents continue (they are not its children) | Heartbeat; jobs queue age | Watchdog |
| supervisor (`pulse --serve`) | Lanes it hosts stop being supervised | Watchdog; startup task | Watchdog / startup task |
| watchdog | No restarts; lanes keep running | Supervisor checks the watchdog heartbeat | Supervisor (mutual watch) and startup task |
| overseer (Claude/Devin) | Tickets unanswered; defaults apply at deadline; core unaffected | Ticket age | Not required; any connector re-claims |
| everything (reboot) | All stop | n/a | The one at-startup task: `core up --detach` |

The watchdog and supervisor watch each other, so no single process is the root of liveness.

## 5. Alternatives rejected

- **Overseer as head.** Rejected: it is the status quo and failure class 5. A session that dies at a window
  close or a 7-day limit must not stall dispatch, verify or merge. Overseers keep judgment, not liveness.
- **One big rewrite.** Rejected: every lane already exists in some form and has a daily user. A rewrite
  freezes feature flow and risks the measured-good behavior (admission ordering, verify caching, gate
  semantics). We extract lanes one at a time behind unchanged semantics, janitor first.
- **A central message bus / broker between lanes.** Rejected: it adds a new single point of failure and a new
  service to keep alive, while the shared-state files and ledgers we already have are inspectable,
  git- and mail-compatible, and survive reboot. Coordination through state costs seconds of latency, which
  is fine for a queue measured in minutes.
- **Keep one tick, just budget it harder.** Rejected as the end state: the hard stops and budgets
  (`hard_stop.py`, Janitor_Pass_Time_Budget) stay, but a serial program cannot give the verify lane an
  independent guarantee of a turn.
- **A watchdog per lane.** Rejected: more things to watch the watchers. One independent watchdog with a
  mutual heartbeat with the supervisor is enough.

## 6. Consequences

Positive: a slow janitor, spend refresh or suite cannot starve dispatch or verify; spawns do not hang CLI
calls; invariant drift (wrong branch, stale stamp, broken venv) is caught within minutes; Robert starts the
whole thing with one command and one startup task; overseers can be absent without stalling work.

Costs and risks: more processes to supervise (mitigated by one status panel and the watchdog); duplicated
lock/heartbeat code (mitigated by one small shared `lane` module); eventual consistency between lanes
(acceptable: every lane re-reads state each step); a new canonical checkout to maintain (owned and kept clean
by the watchdog); Windows terminal-window management is fiddly (mitigated by reusing the layout code in
PR #1152). The tick stays the compatibility path until each lane is proven live, so rollback for any phase
is flipping the lane flag back to in-tick.

## 7. Phase plan

| Phase | Deliverable | Directive | Exit criterion |
|---|---|---|---|
| P0 | Core invariants in the watchdog plus doctor rows; detection of the live-checkout-branch, stale stamp, venv, driver and mail-signature drifts | `Core_Invariants_Watchdog_Directive` (extends `Independent_Watchdog_Directive`) | Each failure in 1.1 row 3 is caught by a test and alerts once; nothing but lane/pulse processes is ever restarted |
| P1 | Janitor lane, then verify lane, out of the tick into own processes with heartbeats, locks, cursors; admission and ordering semantics unchanged | `Core_Lane_Split_Directive` | Janitor and verify run while a deliberately slow tick runs; the verify request age bound holds |
| P2 | Runner: job spec in, admission, own-window process out, staged deadlines with rollback, pre-warmed worktrees | `Core_Runner_Spawn_Service_Directive` | `dispatch`/`approve` return in seconds; a stuck provision rolls back at its own stage deadline |
| P3 | `agentflow core up\|status\|stop`, status panel, layouts, one at-startup task | `Core_Up_Single_Command_Directive` | One command from cold boot brings up supervisor, lanes, runner, watchdog and windows; a second run is a no-op |
| P4 | Dispatcher, merge/steward, budget+sampler and mail lanes split out; dedicated canonical queue checkout; overseer connector tickets over mail/ACP | Filed after P1-P3 land, informed by their measurements | A full Approved-to-Done flow runs with no overseer attached |

Order is deliberate: the watchdog first (it makes every later split safer), the most isolated lanes next
(janitor, verify), then the runner (the largest measured pain), then the single command that makes the whole
thing usable.
