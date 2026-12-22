# AgentFlow standards: commits, branches, timestamps, status mail

*(Policy doc proposed by `docs/directives/Commit_And_Timestamp_Standards_Directive.md`;
needs Robert's sign-off - not yet binding, same standing as the convention
paragraphs in `COLLABORATION.md`.)*

One page for the small conventions agents kept having to rediscover: what a
commit message must carry, how branches and PRs are named, how timestamps
are written, and how status mail is shaped.

## Commit-message trailers

Agent-authored commits end with trailer lines:

- `Co-Authored-By: <agent name/version> <noreply@...>` - who wrote it
  (`Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>`,
  `Co-Authored-By: Devin <158243242+devin-ai-integration[bot]@users.noreply.github.com>`).
- `Claude-Session: <session URL>` - the session that produced it, on
  Claude-authored commits
  (`Claude-Session: https://claude.ai/code/session_0193qSwYqAhBJgCnpktd1FGq`).
- `Unsigned-Reason: <allowed reason>; <who approved>` - on every commit with
  no `gpgsig` header, placed above the attribution lines.

Signed commits are the default. When an install cannot sign
(`commit.gpgsign` off, or the signing helper broken - `agentflow doctor`'s
`commit signing:` row probes this), commit with `git -c commit.gpgsign=false`
and add the trailer. An unsigned commit without it is indistinguishable from
a mistake, so `agentflow verify` / `merge-ready` flag it as a finding - a
warn, never a refusal. The allowed reasons:

- `signing-helper outage`
- `no signing key on this install`
- `automation without a key`

`agentflow_loop.commit_trailers.check_message(text, unsigned=...)` lists the
required trailers a message lacks; `missing_trailer_message(sha)` is the
finding line verify prints for a trailer-less unsigned commit.

## Branches and PRs

- `directive/<slug>` - the branch the queue creates for a dispatched
  directive: one directive, one branch, one worktree.
- `directive-fix/<slug>` - a follow-up branch that fixes a directive branch.
- `feature/<topic>` - anything else. Never feature work straight on `main`;
  only small doc and status updates go there directly
  (`COLLABORATION.md` section 3).

PRs open on `rfd62794/AgentFlow` against `main` (or the queue row's base
branch). A directive PR's title is the directive stem and its body names the
directive file (`Directive: docs/directives/<stem>.md` - the pulse's
review-pr step poses exactly that). Hand-posed work keeps the same shape: a
one-line title, a Summary of what changed, and the verification that ran.

## Timestamps

Every NEW ledger or log timestamp is ISO-8601 with an explicit offset -
`2026-10-18T09:30:00-04:00` or `2026-10-18T13:30:00Z` - never naive local
time. Existing entries are not rewritten; the rule binds new lines only.

Why: mailbox `at` stamps are UTC (`datetime.now(timezone.utc)`), while queue
status logs and ledgers have been writing local EDT - agents comparing the
two have misread the order of events. An explicit offset makes every stamp
comparable. Local-time stamps stay allowed, they just carry their offset
(`datetime.now().astimezone().isoformat(timespec="seconds")`).

## Status mail

One topic per status mail. `kind="status"` mail carries a `topic`; the hub
and the relay refuse one without (`status mail needs a topic`), and a new
status on the same (from, to, topic) replaces the old one in place. A status
is current state that supersedes itself - send a fresh one per topic, never
a bundle of several topics in one mail. Events that happened stay `fyi`;
things that need an answer stay `request`.
