# Mail formats: how every agent writes swarm mail

Every overseer and agent reads every message addressed to it, usually inside a model turn.
In the 7 days to 2026-12-06 the relay carried **1,735 messages, about 400K tokens**
(`python -m agentflow_loop.mail_audit`). None used the typed block below, so the router
(`mail_route`) could not hand a single one to a digest instead of a model. A quarter of the
characters were older messages on a topic the same sender later replaced, 7% were session
stamps, and 283 messages over 1,500 characters held 36% of the total.

Rewriting 15 real messages to this format cut their text by 24% and, because 15 of the
28 typed parts route to `digest`, cut what a model must read from about 14.9K characters to
about 6.3K (58%).

This page is the format. It builds on the `agentflow/1` block that `mail_block.py` already
parses and `mail_route.py` already routes; it adds no new transport.

## The rule

1. **Block first.** Open every message with one `agentflow/1` block. The block holds the
   facts as `key: value` lines; a reader routes on `type` and can stop there.
2. **Body second, and short.** Prose under the block says only what a field cannot. Each
   type has a body cap (table below). Over the cap, put the detail in a repo file (a
   `docs/notes/` note, the PR body, an evidence record) and give its path.
3. **Point, don't paste.** PR `#1293`, short sha (8 to 12 chars), file path, mail `mid`,
   evidence ref. Never paste logs, diffs, test output or another agent's message.
4. **Deltas only.** A status says what changed since your last message on that topic.
   Nothing changed: send nothing.
5. **Always set `--topic`.** One topic per piece of work (`af-1293`, `ei-lanes`). Readers
   see only the newest message per (from, to, topic), so a topic makes your old mail free.
6. **No self-introduction.** The envelope already says who sent it, from where and when.
   Don't open with your own name, machine, model or the owner's whereabouts (a rename is
   the exception: there the name is the news).
7. **Work someone must do is never a digest type.** Unpushed branches, a task handed over,
   a question: use `assign`, `handback`, `blocked`, `question` or `answer`, which surface.
8. **Fields hold ids and short values.** A block over 600 characters gets a note; sentences
   belong in the body or a repo file.

### One message or several

Split only where routing differs: a request and an fyi go as two messages, because the fyi
may be folded unread. Items that route the same stay in one message, as fields or a short
list in the body. Each split part gets its own topic, named for its ref (`af-1300`), so the
newest-per-topic view never hides one part behind another. Every send carries a session
stamp (about 60 characters), so don't split for neatness.

`agentflow mailbox send` and `mailbox relay send` write the block for you:

```
uv run agentflow mailbox send --to devin-laptop-overseer --topic af-1293 \
  --type verify_request -f repo=AgentFlow -f ref=#1293 -f sha=4b28dc05 -f tier=docs
```

`--type` sets `--kind` from the table and refuses a block that would not route. A hand-written
block sent with no kind (CLI or MCP) takes its type's kind too. Every send
prints `format:` notes on stderr when the text departs from this page; `mailbox_send` (MCP)
returns them as `format`. Notes never stop a send.

## The types

Required keys must be present. Optional keys are the usual ones; any `key: value` may ride
along (at most 12 keys, 300 chars a line, 1,500 chars for the block).

| Type | Use it for | Required | Optional | Kind | Body cap |
|---|---|---|---|---|---|
| `status` | a beat or lane update | `state` (say working, idle, waiting or done) | `repo`, `ref`, `delta`, `next` | fyi | 300 |
| `claim` | taking a PR, branch or row | `repo`, `ref` | `sha`, `until` | fyi | 200 |
| `release` | giving a claim back | `repo`, `ref` | `why` | fyi | 200 |
| `handback` | returning work to its owner | `repo`, `ref`, one of `pr`/`sha` | `to`, `left` | handoff | 600 |
| `delivered` | work finished and pushed | `repo`, `ref`, one of `pr`/`sha` | `tests` | fyi | 600 |
| `verify_request` | asking for a verify run | `repo`, `ref`, `sha` | `tier`, `by` | request | 300 |
| `verify_result` | a verify or review verdict | `repo`, `ref`, `sha`, `safe` (true/false) | `tier`, `outcome`, `evidence`, `tests` | verdict | 300 |
| `assign` | handing over work not started yet | `repo`, `ref`, `ask` | `to`, `by`, `spec` | handoff | 600 |
| `answer` | replying to a question or request | `re` | `a`, `repo`, `ref` | handoff | 400 |
| `decision` | a call you made (logged, reversible) | `repo`, `ref`, `choice` | `log`, `reverse` | fyi | 600 |
| `question` | an open question to one agent | `repo`, `ref`, `q` (200 chars) | `options`, `rec` | request | 400 |
| `needs_decision` | a call only Robert or an owner can make | `repo`, `ref`, `q` | `options`, `rec` | request | 800 |
| `blocked` | you cannot go on | `repo`, `ref`, `cause` | `unblock` | hold | 600 |
| `ack` | received, nothing to add | `re` (the mid) | | fyi | 120 |
| `plan_queued` | a directive queued | `repo`, `ref` | | fyi | 300 |

`ref` is the thing the message is about: `#1293`, a branch, a directive path, or a mail
id (the hub number `#8692` or the `mid`). Several refs go comma-separated: `#1280,#1281`.
A merge is `delivered` with `merged: <sha>`. A verify that could not decide is
`safe: false` with `outcome: inconclusive`. A message with no block at all is capped at
800 characters.

**Verify results from the verify lane** keep their own machine form: the text is
`{"evidence_ref": "<repo>__<head>"}` plus its fields (`evidence.ref_text`). Format notes
leave that form alone and `mail_audit` counts it as `machine_verdicts`; the router still
labels it `needs-model`, because `evidence.read_ref` is what reads it. An agent's own review verdict uses `verify_result`, with
`evidence:` when a record exists.

## Examples

A status beat, 114 characters (the average message was 928):

````
```agentflow/1
type: status
state: working
repo: ElderIchor
ref: #258
delta: rebased on a42ad4a2, gate running
```
````

A handback with a short body, 214 characters (the prose original was 1,026):

````
```agentflow/1
type: handback
repo: RFDGameStudio
ref: #323
sha: 36dfbefb
to: devin-home-overseer
left: 2 miyoo-host failures
```
golden::battle_frames and the scrapyard move list; detail in the PR body
````

## Reading

- Read with `mailbox triage` or `mode="digest"`: the newest message per topic, and every
  `request`, `hold`, `handoff` and `verdict`. Skip bodies of `digest`-routed types
  (`status`, `claim`, `release`, `delivered`, `decision`, `ack`, `plan_queued`) unless the
  block names you in `to:` or answers your mail in `re:`.
- `mail_route.route()` labels each message `digest`, `evidence`, `surface` or
  `needs-model`. Only `needs-model` needs a full read.

## Measuring

`uv run python -m agentflow_loop.mail_audit --days 7` prints counts only (no text):
messages, estimated tokens, `typed_pct`, `lint_clean`, superseded same-topic mail and
session-stamp characters. Run it before and after a change to the format.

## Known gap: the session stamp

`[session ...]` lines are 7% of all mail text, and every split part pays one. The fix is
to carry the stamp in the envelope (a `session` field next to `from`) instead of the text;
it touches signing (`session_identity.stamp_text`, `session_stamp`) and is filed as
`docs/notes/2026-12-06-session-stamp-in-envelope.md`.

## Decisions

Recorded as K-01 to K-10 in `docs/decisions/standing-grants-and-decisions-register.md`,
each with how to reverse it.
