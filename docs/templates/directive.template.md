# <Repo>: <one-line title>

## 1. Why this exists

<What is wrong or missing today, in two or three sentences. Name the incident or the
observed gap, not an abstraction.>

## 2. Scope

Work in your dispatch worktree on this directive's branch. Never touch `main`.

<Create/Edit lists — the exact files and what changes in each.>

## Sandbox needs

<Every command this run executes beyond the base allow-list, one grant per
bullet, in devin_rules.json vocabulary — `Exec(<command prefix>)` or
`mcp__<server>__<tool>`. A dispatched run is non-interactive: a command that
hits the sandbox boundary is not a prompt, it is a refusal — and a refusal
ends the run. Think through the commands the work actually runs (version
probes, package installs, repo-specific tools) and declare each one; when in
doubt, declare it. Write `none` for a clean no-needs declaration, or delete
this section. The parser reads real bullets under this heading — rules
inside code fences declare nothing.>

- Exec(<command the run needs — e.g. Exec(uv run --no-sync python --version)>)

## 3. Rules

- `<the repo's real verification command>` green throughout; report before/after counts.
- Surgical changes only — the fix and its test, nothing adjacent.
- If this directive's code must run `git fetch`/`remote`/`rev-list` or other
  remote-touching commands, declare it here — the dispatch sandbox allowlist is narrow.
- No secrets, no new external dependencies, no commits to `main`.
- Never create a file you would need to delete; scratch goes under `.devin-scratch/` and stays.
- Run one command per call when any of them might be refused; a refusal cancels the parallel calls with it.

## 4. Completion criteria

- [ ] <verifiable outcome>
- [ ] Full suite green; real counts reported.

## 5. Next phase (self-progression)

The queue is self-refilling: if completing this directive surfaced a clear, well-scoped
follow-up (the next improvement phase, not housekeeping noise), draft it as a new
directive in `docs/directives/` with status `Draft` and name it in the report. If
nothing clear surfaced, say so — do not invent work.

## 6. Report

<what to report back>

End with a line: `Follow-ups (not in this directive): <anything you found but
did not fix, or "none">` — so a reader scanning Done rows sees what is still
open without reopening this file.

<!-- queue:start -->
## Queue

| Field | Value |
|---|---|
| Status | Draft |
| Assigned to | devin |
| Branch | - |
| Base branch | - |

**Status log**
- <date> · <author> · none → Draft — <one line: why written>
<!-- queue:end -->
