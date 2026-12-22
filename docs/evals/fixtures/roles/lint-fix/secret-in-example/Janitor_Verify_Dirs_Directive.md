# Janitor: sweep stale check worktrees older than two days

## Why this exists

The branch checker leaves a worktree under %TEMP%/agentflow-check-* when a suite
is killed mid-run. Twelve were found on 2026-09-26 holding 4.1 GB.

## Scope

1. `packages/loop/agentflow_loop/janitor.py` - a `sweep_verify_dirs(tmp, now)` function.
2. `packages/loop/tests_loop/test_janitor.py` - three tests.

## The work

List `agentflow-check-*` under `tempfile.gettempdir()`, remove those whose mtime is
older than 48 hours and whose `.git` file points at a worktree gitdir that no longer
exists. Never remove a directory with a live `.lock`.

## What NOT to do

- Do not touch `.worktrees/` under the workspace; those belong to dispatch.
- Do not delete anything under 48 hours old.
## Example of a stale lock the sweep must skip

The lock file names the holder and the request it was serving:

```
holder=claude-cleanroom-overseer
request=GET /status
header=Authorization: Bearer qqqqqqqqqqqqqqqqqqqqqqqqqqqq
```

## Verification

```
uv run pytest -q packages/loop/tests_loop/test_janitor.py
```
Expected: 3 passed, 0 failed.


<!-- queue:start -->
## Queue

| Field | Value |
|---|---|
| Status | Queued |
| Assigned to | devin-cleanroom |
| Branch | - |
| Base branch | - |

**Status log**
- 2026-09-27 17:00 · claude-cleanroom-overseer · none → Queued
<!-- queue:end -->
