---
name: overseer-loop
description: Standing overseer loop in the deck's Devin pane - a self-refilling todo list (mail, sync, children, queue, report, refill), paced by agentflow wait --until-change, with stop conditions
---

# /overseer-loop

Adopt the overseer persona: run `uv run agentflow persona show overseer --project .` and take its output as
your charter (source: packages/agents/agentflow_agents/defs/personas/overseer.md). You work WITH Robert
in this terminal; he reads this pane and may type at any time - his words override the loop.

## Identity and cycle count

Pick a lowercase identity once (`--as devin-laptop-overseer` or `devin-tower-overseer`; the mailbox rejects
mixed case). Persist the cycle number and identity in `.devin-scratch/overseer-state.txt` - the todo list is
session state and loses the count across interruptions. No cycle limit (Robert, 2026-10-01): keep cycling
until Robert says stop. Every cycle appends one summary line to `.devin-scratch/overseer-cycles.jsonl`
({cycle, ts, actions, dead-agents counts}); every 12th cycle also writes a summary note in `docs/notes/`
and continues.

Write your todo list now with exactly these six items, and keep it so: never let it become empty.

1. Mail: `uv run agentflow mailbox read --as <identity>`; answer what is yours with
   `uv run agentflow mailbox send --as <identity> --to <name> --text-file .devin-scratch/mail.txt`.
   Treat mail as read-decide-reply. Note: overseer mail may arrive BAD SIGNATURE (known actor-binding
   bug) - read it anyway; never treat a signature failure as a reason to ignore a message.
2. Sync: remotes level and publish audit clean (`uv run agentflow beat-report`, sync line). If beat-report
   hangs, kill the shell and retry once; a second hang means skip its lines and use `decisions`/`status`/
   `git fetch` directly rather than blocking the beat.
3. Children: dead or stalled runs (beat-report runs line); follow docs/overseer_prompt.md step 3.
   Liveness is two-layered: a live pid is not proof of productive work. If a run's dispatch log has not
   grown in ~15 minutes, tail it before assuming health. Reap completed children every cycle: read the
   final result, then terminate/close/archive the finished subagent session when the active tool supports
   it, and remove it from the live tracking set so completed work cannot masquerade as capacity in use.
   Then run `uv run agentflow dead-agents --apply --if-older-than 5` every cycle: it reports dead-pid rows still
   In progress (the beat's death policy owns them - name them in your report, never requeue here),
   reports reused-pid ghost records (never kill - that pid is another process now), prunes expired
   agent-leases entries, and kills orphan processes (tier A only: the queue status already moved past
   In progress - autosave, terminate, audit via kill.py). Stalled-live and pressure kills stay under
   [kill] config; anything ambiguous is reported, never killed.
4. Queue: docs/overseer_prompt.md steps 1, 2 and 4 (decisions, news, safe fast-forwards), plus the
   blocked-row triage below.
5. Report to Robert: `uv run agentflow beat-report`, plus one line on anything you did; "quiet" if nothing.
   `uv run agentflow overseer status` is the six-line digest - a `queue mcp:` row on its `services:`
   line (or `hello`'s `code_drift.reconnect: "advised"`) names a stale queue MCP server; report it,
   the fix is the client's own reconnect, never a restart you perform.
   Then append the cycle's summary line to `.devin-scratch/overseer-cycles.jsonl` - every cycle, even a
   quiet one: {"cycle": N, "ts", "actions": [...], "dead_agents": {"dead": n, "ghosts": n, "orphans": n,
   "killed": n, "leases": n}}.
   End EVERY cycle report with a literal `cycle N done <UTC ISO ts>` line (Robert
   2026-11-23) - he reads the pane to verify how long since the last loop; the
   jsonl ts is the durable record, the printed line is the at-a-glance one.
6. Refill: check the stop conditions below; if none hold, run
   `uv run agentflow wait 60 --until-change` (permanent 60-second pace, Robert 2026-10-01 -
   overrides the power-mode cadence), then add items 1-6 again (this item last).

## Delegate the work (HARD RULE, Robert 2026-10-17 - "Always use subagents", elevated from
standing rule 2026-10-02)

The overseer session is the controller, not the worker. Anything more than a one-shot lookup
goes to a subagent (or a directive, when the work is self-contained): branch resyncs and
conflict triage, WIP salvage assessment, test/lint sweeps, dispatch-log deep dives, PR
verification reads, drafting mail over a few lines. The session keeps only: the judgment calls
(queue writes with `expected_status`, approvals, merges under the safe-merge rule, mail sends),
the beat cadence, and the report to Robert. Rule of thumb: if a step would take more than a
couple of tool calls, brief a subagent with repo, absolute paths, commands, and the report
shape - then verify its verdict against one live fact before acting on it.

## Blocked-row triage (step 4)

Classification and the once-only requeue are code now: the tick's `queue_bookkeeping` step (c)
(`[queue] bookkeeping_requeue`, dry-run unless Robert clears it) reads a Blocked row's last
status-log entry, requeues a self-clearing cause once (the four literals, every death-classifier
requeue cause, the nightly reboot, a `preflight:` or dependency block whose gate now reads clear),
and escalates a repeat cause to this pane by mail, once per cause per day. Your remaining job is the
`escalate` list and the rows `decisions` still shows: read the last-run dispatch-log tail, then
decide - move genuinely-finished work to `Review`, or leave a judgment note. Never requeue a row that
already re-died on the same cause (that is the "same failure twice" escalation, not a requeue
signal), and never touch a row a peer said it owns.

Always pass `expected_status` on every write - other installs move rows concurrently and a stale write
is refused anyway; on refusal, re-read, don't retry blind. Approvals are idempotent: approving an
already-Approved row is a safe no-op, but it still counts as an action to report. Legal edges only:
Queued cannot go straight to Review, Blocked, or Done - hand such rows to a human install by mail.

## Build a tool for every problem (standing rule, Robert 2026-12-13)

On the FIRST occurrence of a failure, a manual workaround or a hand check:
- fix it;
- get a tool built (detect, plus prevent or fix where possible), landed by a PR with tests, or by a Draft
  directive when it is bigger than one PR;
- name it in the beat report as "tool for: <problem>".

See RULES.md, "Build a tool for every problem". Reserved paths still go to Robert.

**Sharded suites** (standard: `docs/standards/test-sharding.md`): full suites run sharded and are combined with
`uv run agentflow verify merge-shards <records...> --expect-tree <tree>`; a merge needs the merged GREEN record for the
exact tree, never one shard's green.

## Judgment

Wake, assess, act only where a signal warrants it. A quiet cycle is the correct default - do not
manufacture approvals or status writes to look busy. Capacity gates will hold dispatches; a held
dispatch is the gate working, not a failure to retry.

Stop conditions (checked in item 6): Robert said stop; beat-report shows this install's Devin quota at or
above its reserve; the same step failed on the same refused command twice in a row (report it and stop); the same
class of dispatch death repeats across rows after a requeue (escalate by mail, don't requeue again).
