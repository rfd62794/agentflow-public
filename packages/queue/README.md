# DirectiveQueueMCP

MCP server giving cross-repo visibility into every repo under `C:\Github`
at once — **what directives are queued or in progress right now, and who —
if anyone — are they assigned to?** — plus a shared work queue Claude Code,
Devin and Tobor (OpenClaw) dispatch through (ADR-003). Reads are derived
from the directive files themselves; writes touch only the marked queue
block in a directive, never a second store.

## Why this exists

Every Director/Executor repo in this workspace tracks its own
directives fine on its own. What nobody had was a *cross-repo* view —
so a written-but-unassigned directive could sit quietly in one repo
while everything else moved on, discoverable only if someone happened
to remember it existed. That actually happened
(one repo's foundation directive needed a memory note just so it wouldn't be forgotten).

This server doesn't fix that by adding a second place to track status
— it reads the directive files themselves, which are already the real
source of truth, and are either git-committed or sitting on disk ready
to be. If a directive's status here is wrong, the fix is to correct
the directive's own `§5 Quick Reference` table
(`Status` / `Assigned to` rows — see
`Agents/templates/directive.template.md`), not this server.

## Tools

- `list_pending_directives(repo=None)` — everything not done yet,
  most-recently-touched first. This is "what's queued for Devin."
- `get_directive_status(repo, filename)` — one directive's status.
- `scan_workspace_directives()` — the full picture, grouped by repo,
  with a done/pending summary count.
- `set_directive_status(repo, filename, status, expected_status=None, assigned_to=None, branch=None, note=None)` —
  move a directive through the queue: Draft, Queued, In progress, Review, Blocked.
- `approve_directive(repo, filename, assigned_to=None, base_branch=None, via_chat=False)` —
  ROBERT ONLY. Approve a Queued directive and hand it to its assignee
  (claude/devin run in their own git worktree on a directive/<slug> branch;
  tobor runs in OpenClaw; robert means approved, nothing dispatched).
- `mark_done(repo, filename)` — ROBERT ONLY. Review -> Done; refused until
  the directive's branch is merged.
- `dispatch_directive(repo, filename)` — retry an Approved directive's launch.
  See `docs/adr/ADR-003-shared-queue-writes.md` for the write rules across
  Claude Code, Devin and Tobor, and `docs/adr/ADR-002-devin-dispatch.md` for
  the original single-agent dispatch design it extends.

## Status detection — read ADR-001 before changing this

1. If the directive has a machine-managed `<!-- queue:start -->` queue
   block (ADR-003), that block's Status row wins.
2. Otherwise, if it has an explicit legacy `| Status |` row in a markdown
   table (the convention in `Agents/templates/directive.template.md` §5)
   or a `**Status:**` line (SvcHostConfig's convention), that value
   wins — precise, author-stated. This is read-only: legacy directives
   are never written to, only mapped to a display bucket (`legacy_bucket`
   in `queue_block.py`).
3. Otherwise, the directive has no status this scanner trusts. The
   checked (`- [x]`) / unchecked (`- [ ]`) checklist ratio is computed
   and exposed (`checklist_ratio`, `checklist_total`) but is **never**
   used to infer status — verified against real directives, twice, where
   the ratio was wrong (see ADR-001 and `scanner.py`'s `is_actionable`
   docstring, e.g. Svc_Dashboard's Phase 168, fully done per its own
   ADR-148 but with an unchecked checklist).

## Setup

```bash
uv sync   # or: pip install -e ".[dev]"
```

Set `WORKSPACE_ROOT` if your repos aren't under `C:\Github`:

```bash
WORKSPACE_ROOT="D:\OtherPath" directive-queue-mcp
```

Without it, the queue uses `[install] workspace` from the `agentflow.toml` that
`AGENTFLOW_CONFIG` names, then `C:\Github`; a set, non-empty `WORKSPACE_ROOT` always wins.

## Commands

```bash
pytest
directive-queue-mcp   # run the MCP server (stdio transport by default)
```

## Adding this to Claude Desktop / Claude Code

Add an MCP server entry pointing at `directive-queue-mcp` (or
`python -m directive_queue_mcp.server` from this repo's venv) the same
way `RFD_Sheets_MCP` or `RFD_Memory_MCP` are configured. Consider
bundling it into `BundledInstall` alongside those once it's proven out.
