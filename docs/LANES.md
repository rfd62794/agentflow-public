# Model lanes

Which model a piece of work runs on, and how that is decided. The table is the
merged view of `config.CLAUDE_LANES` + `config.CLAUDE_KIND_LANES`
(`packages/queue/directive_queue_mcp/config.py`) — the code is the source of
truth; this page is the readable copy.

## The lanes

| Lane | Slug | Who runs it | How it is chosen |
|---|---|---|---|
| `haiku` | `claude-haiku-4-5-20251001` | queue-dispatched claude, in-session Agent children | `Model | haiku`, or a `Kind` default below |
| `sonnet` | `claude-sonnet-5` | same | `Model | sonnet`, a `Kind` default, or `claude_default_lane` (the default) |
| `opus` | `claude-opus-5-5` | same | `Model | opus` only — never a default |
| `fable` | `claude-fable-5-1` | same | `Model | fable` only — never a default |
| `cheap` | `[dispatch] cheap_model` | devin | a `backlog_policy.yaml` `lane: cheap` entitlement, or a `Kind` the install lists in `[dispatch] cheap_kinds` |
| `strong` | the account default | devin | fallback when nothing else names a model |
| `default` | `[dispatch] default_model` | devin | opt-in: every rowless devin dispatch |
| `free` | `[free] code_models`, in order | aider | `assigned_to: aider*` — the wrapper picks |

A devin dispatch whose resolved model is paid and whose only hold is the devin
budget pause retries once on `[dispatch] free_fallback_model` when that slug is
itself listed in `[budget] devin_free_models` and in the models catalog
snapshot (the same catalog check a devin `Model` row gets; an unlisted slug or a
missing snapshot keeps the hold, and the hold text says why the fallback was
skipped) — paid default, free fallback.
An explicit `Model` row keeps the hold: the row opted into paid. So does a
`backlog_policy.yaml` entry that names a slug (`lane: <slug>`, lane `policy`):
the entry chose that model. So does a lane
the `[dispatch.escalation]` policy chose (a measured floor, or the order's
bottom): the floor means the family needs at least that model, so the free
fallback never runs below it. `lane: cheap` and `[dispatch] cheap_kinds` do fall
back: they ask for the cheap role, not a particular model (an entry naming the
`cheap_model` slug itself counts as `cheap`). A rowless
devin dispatch with no `[dispatch] default_model` resolves to `strong` (empty
model, the account default) and does not fall back either: `strong` is also
where an `Escalated` bump and an unlisted `Model` row land, and those are never
quietly downgraded. An install that wants rowless runs to degrade sets
`default_model`. A fallback launch's note leads with
`lane=free-fallback; model=<free slug>; paid lane paused (was <paid slug>)`, so
the scorecard counts it under the free model. When the free retry is itself
held by another gate, the row stays Approved and the hold names that gate first,
then the paid pause.

`[dispatch.claude_lanes]` may repoint a lane's slug or add a lane alias per
install; `[dispatch] claude_default_lane` chooses the default lane (sonnet or
haiku — opus/fable are refused there even when configured).

A `Model` row on a claude assignee accepts a lane name or one of the table's
full model IDs; anything else is refused at the queue-write edge. On a devin
assignee the row keeps its old meaning: a catalog slug.

## Lane defaults by step kind

A spawned child with no `Model` row takes its `Kind` row's lane
(`inventory|verify|mechanical|merge|resync|rebase|docs|lint|size|review|spec|debug|plan|build`):

| Kind | Lane | What it covers |
|---|---|---|
| `inventory` | haiku | search sweeps, git status, "what exists" passes |
| `verify` | haiku | running a suite and reporting the tail, re-verification |
| `mechanical` | haiku | edits with an exact spec, commit messages |
| `merge` | haiku | mechanical merge/rebase carries |
| `resync` | haiku | merging the base into a branch, resolving bookkeeping conflicts |
| `rebase` | haiku | replaying a branch onto a new base |
| `docs` | haiku | docs-only edits |
| `lint` | haiku | lint and format fixes |
| `size` | haiku | splitting a file that crossed the 600-line limit |
| `review` | sonnet | first review of a diff |
| `spec` | sonnet | writing a directive or spec from settled requirements |
| `debug` | sonnet | debugging a test failure |
| `plan` | — | no default: planning wants an explicit `opus`/`fable` row |
| `build` | — | no default: self-contained build work stays on devin/free lanes |

An unknown kind means no default — the child then launches on the install's
`claude_default_lane`, capped by the parent's lane (below).

Devin has no kind table of its own. An install can send routine kinds to its
cheap model with `[dispatch] cheap_kinds = ["resync", "rebase", "docs", "lint", "size"]`
(register PC-03): a devin directive with one of those `Kind` rows and no `Model`
row then launches on `[dispatch] cheap_model`. The install authorises the kinds,
not the directive. Unlike a policy `lane: cheap` entry, no `max_files` bound applies,
so list only kinds whose work is small and checked by a command; the review
pre-check and the merge gate still apply. The run logs `lane=cheap` like any
cheap dispatch, so the usage ledger can price it. With `[dispatch.escalation]` on,
a review that sends it back stamps the requeue `Escalated`, and a stamped requeue
with no `Model` row launches on the strong model, as for a policy cheap run.

## The ceiling

Lanes rank haiku < sonnet < opus < fable. A spawned child's lane may sit at or
below its parent's, never above: a `Model` row that would outrank the parent is
refused (opus/fable children need an opus/fable parent), a `Kind` default above
the parent caps down to it, and a rowless child under a haiku parent is stamped
`haiku` so the sonnet default cannot slip it past.

## Admission and budget

Queue-dispatched claude runs count toward `max_concurrent_agents` the same way
devin runs do, and sonnet/haiku dispatches share the allowance the in-session
agent gate (`agentflow_loop.agent_gate`) computes: live leases plus live
dispatched claude runs feed `allowance.compute()` on both sides, so a queue
full of sonnet steps holds a sonnet dispatch with `held: sonnet full` exactly
the way the hook holds an in-session sonnet spawn.

## The verify lane and the heavy-suite slot

Every full suite (the verify lane, `agentflow verify`, the merge gate's verify
and post-merge base re-verify, the pre-check re-run) takes one of
`[verify.heavy_slot] slots` machine-wide slots and waits for it before the suite's
own timeout starts, so queue time never counts against a suite. While headroom
admission says the box is busy (`[profile] admission = true`, a running profiled
app, non-low confidence; never a clock window) only `busy_slots` (default 1)
indices are offered: a second suite waits for the first, a suite already running
on a higher index is left alone, and a busy signal that cannot be read counts as busy (fail closed). Waiters
are served first come, first served and keep waiting while a live holder is inside
the suite limit it declared. On a box with a profiled app open all day the
effective count is `busy_slots` most of the time and a scoped verify takes the
same slot (a tier bypass for light runs within headroom is a follow-up). The
doctor row `heavy suites: <holders>/<effective> (busy=<bool>)` goes red when more
suites run than the box admits.

## Evidence: the eval ladder

Lane assignments are policy; `agentflow eval ladder` is the measurement that
backs them. It reads `evals.jsonl` and reports, per task family, each measured
config's fair pass@1 [Wilson 95%], pass^3, infra share, cost per resolved
trial and median minutes — cheapest first — and marks the *floor*: the
cheapest config whose Wilson lower bound clears 50% at ≥6 fair trials. A
family with no floor needs a frontier model (or more trials); the report says
so rather than promoting the least-bad rung. `agentflow eval ladder run
--configs <a,b,c>` fills gaps inside the same D1 eval share, under one shared
scaffold (a mixed template refuses — a different prompt is a different eval,
not another rung).

A lane change should cite this table. The ladder measures; it changes no lane
itself — turning a measured floor into policy is a separate directive.

## Specialist ladder: cheap first, step up on a failed contract

`[agents.ladder]` (`packages/agents/agentflow_agents/ladder.py`) lets a
specialist try cheaper lanes first and climb only when an answer breaks its
output contract, errors or times out:

```toml
[agents.ladder]
default  = ["free", "cheap"]            # every free/cheap specialist
verifier = ["free", "cheap", "strong"]  # a named row wins over default
```

No ladder means one rung on the specialist's own lane. `default` never reaches
a strong specialist. Rungs must climb free < cheap < strong with no repeats. A
rung that does not resolve is skipped; all rungs failing is one refusal naming
each. Every attempt lands in `<state_dir>/agents/lane_records.jsonl`
(scrubbed, capped; `[agents] record = false` turns it off) - the evidence for
moving a lane and, later, training data. Design:
`docs/notes/2026-12-06-cheap-lane-agents.md`.

**Contract re-ask on the free lane (opt-in).** `[agents] contract_retry = N`
(default 0, off; at most 3) re-asks a native free-lane rung up to N times with the
validation error before the ladder steps up. The check is plain pydantic
(`contract_retry.py`); no extra package. Every re-ask goes through `free_persona_call`
and `client.ask`, so the scrub, the guard, the usage row and the quotas apply to it; a
402, 429 or guard refusal is never re-asked. Paid lanes are untouched. Instructor was
trialled for this and not adopted: `docs/notes/2026-12-13-instructor-contract-trial.md`.
