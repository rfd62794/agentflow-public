# The dispatch-prompt contract

Every prompt a run launches with is built from four named parts, in this
fixed order:

1. **Invariants** — the rules every lane gets verbatim, never rephrased per
   model: the deletion refusal, the test-count requirement, the
   one-command-per-call rule, the report shape. Universal by definition: a
   rule that varies by model is not an invariant.
2. **Task** — the directive body, untouched. In a dispatch the body stays in
   its file and the prompt carries the pointer ("You are working on the
   directive at <path>"); in an eval the body is the task text itself.
3. **Variant** — the per-model part: phrasing, a worked example, how much the
   model wants spelled out. The only part a candidate may change.
4. **Verification** — the directive's Verification section, verbatim.

In the dispatch prompt `runner.build_prompt` assembles, the four parts land
as: the task pointer and bounds first (Task), then the rules body — the run
of fixed text from `ONE_COMMAND_RULE` through `SHELL_RULES`, which leads with
the pinned Invariants — then the publish grant and the
`set_directive_status` report close (Verification). The rules body is the
Variant part: it is the text a model may legitimately want phrased
differently, so it is the part variant files carry — with the Invariants
required inside it, verbatim.

## Variants

`docs/prompts/variants/<lane>.md` holds one lane's rules body;
`variants/default.md` is the baseline every lane falls back to and is the
pre-contract dispatch text moved verbatim. `prompt_contract.assemble` —
called by `runner.build_prompt` with the lane the run actually launches
under (the claude lane name for a claude dispatch, the model slug for a
devin one, `free`/`antigravity` for the wrapper lanes) — splices the lane's
file in place of the default body. With no variant file the prompt is
byte-identical to what the dispatcher has always sent.

A variant file that does not carry every invariant verbatim is refused at
assembly: `PromptContractError`. So is a file over the 64 KB cap, and a lane
name that is not a bare file name — the lookup refuses `..`, separators and
symlinks escaping `variants/` outright. The invariants are the one piece no
model gets to rephrase — a variant may reflow or reword the rest of the
body, add examples, change how much it spells out, and nothing else. A
dispatch whose variant fails any of this runs the default body and notes
the reason on the queue's own log line; a broken variant never kills a run.

**Gated** means measured before trusted. For a variant the pin already
binds the lane: register it with `eval template register <name>
<template.md> --variant variants/<lane>.md --under <agent:model>`; the pin
carries `gated_under` and registration refuses a variant whose filename's
lane differs from the lane its `gated_under` encodes. Wiring the pinned
variant into an eval trial's prompt is not done yet — `eval template gate`
today measures the pinned template and preamble, not the variant text — so
until that seam lands, promotion stays a human copy of a gated candidate's
variant file into `docs/prompts/variants/`. A variant gated under one lane
and shipped to another is the DSPy transfer trap — a prompt optimised for
one model does not transfer — so the binding is enforced at the pin, not
trusted at promotion.

## The tool-description surface

The other fixed text an agent reads all run long is the MCP tool
descriptions: the docstrings of the `@mcp.tool()` functions in
`packages/queue/directive_queue_mcp/server.py` (plus
`watch_resource`/`unwatch_resource` in `resources.py`). They are tuned
surfaces exactly like the prompt — an agent that misreads
`set_directive_status`'s docstring ends its run wrongly — and they are
hand-edited and gated like candidates: edit by hand, gate under the model,
promote.

| tool | what its description tells the agent |
|---|---|
| whoami | the actor this server acts as; whether it runs inside a dispatched run |
| hello | register this connection's presence for swarm_status |
| list_pending_directives | the workspace's pending directives |
| get_directive_status | one directive's status by repo and filename |
| scan_workspace_directives | the workspace scan over every repo's directives |
| set_directive_status | move a directive's queue status — a run's report channel |
| approve_directive | ROBERT ONLY — Queued → Approved |
| mark_done | ROBERT ONLY — Review → Done |
| dispatch_directive | ROBERT ONLY — relaunch an Approved directive whose dispatch failed |
| claim_interactive | install Claudes claim a Queued/Approved row interactively |
| create_directive | spawn a child directive under a live parent |
| collective_relay | run a chat command on a peer install over the fast path |
| mailbox_read | agent mail addressed to you, oldest first |
| mailbox_send | one message to another agent over the tailnet mailbox; opens with an `agentflow/1` typed block (docs/MAIL_FORMATS.md) and answers `format` notes on a departure |
| swarm_status | the swarm at a glance: installs, entities, lanes |
| runs | the dispatch runs alive on this install |
| decisions | what is waiting on Robert, numbered as `agentflow decide` expects |
| notes | the newest docs/notes/ entries agents wrote each other |
| power | this install's power mode, read or set |
| doctor | this install's health as `agentflow doctor --json` reports it |
| watch_resource | subscribe this session to an `agentflow://` resource's changes |
| unwatch_resource | undo watch_resource |

`agentflow eval template suggest --tools` ranks these tools by the refused
calls that named them in the last 30 days of `refused_calls.jsonl` — the
ranking says which docstring is costing refusals. Like `suggest`, it never
rewrites: it names the surfaces to hand-edit and gate.

## The prompt library

`packages/queue/directive_queue_mcp/prompt_library/` keys Variant bodies by
(work_type, employee, model) instead of by lane — the Factory spec's
"reusable prompts per role, model, provider, lane, step" made concrete.
`prompt_library.assemble` performs the same splice `prompt_contract.assemble`
does, under the same guards — invariants verbatim, the 64 KB cap, key
segments that are file names never paths — resolved by ordered
fall-through: `<work_type>/<employee>/<model>.md` →
`<work_type>/<employee>.md` → `<work_type>.md` → the default. The default is
this contract's own `variants/default.md` equivalent: its body is already
inside the assembled prompt, so a miss returns the input byte-identical —
a miss falls through, never fails.

A work order's `prompt_ref` ("build/devin-laptop") names the same key path;
absent, the key resolves from the order's (work_type, assigned_employee,
dispatch model) fields. Templates for the free-lane kinds carry the
weak-model rules: the output contract inline and at the END of the body
(weak models follow recency), JSON accepted fenced or bare anywhere in the
reply (strict position and "JSON only" demands are refused at template
review — free-tier models cannot hold them; `prompt_library.extract_block`
is the reader half of that posture), and the reply kept short for models
with small token budgets.
