"""The workspace sweep behind ``directive_lint.lint_all``, with an optional
wall-clock budget.

Why this exists: a cold lint costs seconds per directive (git subprocesses,
tree lookups), so a cache miss on a few hundred active rows runs past the
pulse flow level's 300s hard stop - and a pass killed mid-sweep never reaches
the cache save, so the next pass starts cold again (2026-11-16: ~225s per
flow pass on the laptop). With ``budget_s`` the sweep lints cache misses until
the budget is spent, saves the cache, and stops; the next pass finds those
files cached and continues with the rest. Progress persistence IS the lint
cache, so a killed or partial pass still advances.

Never-linted files go first so a churning row cannot starve a new one. A file
deferred past the budget reports its last cached result (stale beats
missing: the baseline's `fixed` count must not jump) or, never linted,
is omitted until a pass reaches it. Without ``budget_s`` the behaviour is
the original full sweep.

``directive_lint`` is imported lazily inside ``sweep`` (it re-exports this
module's caller), so a test patching ``directive_lint.lint`` still applies.
"""

from __future__ import annotations

import time
from pathlib import Path

DOCTOR_BUDGET_S = 45.0


def _head_sha(seams, repo_path: Path, memo: dict) -> str | None:
    """The repo's HEAD sha through ``seams.git`` (None without seams or on a
    failed call); asked once per repo per sweep, not once per file."""
    if not seams:
        return None
    if repo_path not in memo:
        code, sha = getattr(seams, "git", lambda r, *a: (-1, ""))(repo_path, "rev-parse", "HEAD")
        lines = sha.strip().splitlines() if code == 0 else []
        memo[repo_path] = lines[0] if lines else None
    return memo[repo_path]


def sweep(workspace_root, *, protected=None, seams=None, include_done: bool = False,
          state_dir=None, budget_s: float | None = None, stats: dict | None = None,
          clock=time.monotonic) -> list:
    """Lint the workspace's directives; see ``directive_lint.lint_all``."""
    from agentflow_loop import directive_lint as dl
    from directive_queue_mcp import queue_block, scanner

    t0 = clock()
    workspace_root = Path(workspace_root)
    protected = dl._protected_default() | frozenset(protected or ())
    use_cache = bool(state_dir) and not include_done
    cache = dl._load_lint_cache(Path(state_dir)) if use_cache else {}
    # path -> its newest cached result, any mtime: what a deferred file reports.
    last_seen = {k.rsplit("|", 3)[0]: v for k, v in cache.items()} if budget_s is not None else {}
    slots: list = []                       # a LintResult, or a pending tuple
    pending: list = []
    memo: dict = {}
    for repo_path in scanner.discover_repos(workspace_root):
        if repo_path.name in protected:
            continue                                     # never read
        for p in scanner.discover_directive_files(repo_path):
            try:
                text = p.read_text(encoding="utf-8", errors="replace")
            except OSError:                              # unreadable: lint reports it
                slots.append(dl.lint(p, workspace_root=workspace_root, repo=repo_path.name,
                                     seams=seams, protected=protected))
                continue
            state = queue_block.parse(text)
            if not include_done and not dl._is_active_status(state):
                continue
            key = None
            if use_cache:
                try:
                    key = dl._cache_key(p, p.stat().st_mtime, _head_sha(seams, repo_path, memo))
                except OSError:
                    key = None                           # stat error: a miss, never cached
                if key in cache:
                    slots.append(cache[key])
                    continue
            slots.append((p, repo_path, key))
            pending.append(len(slots) - 1)
    fresh = 0
    # Never-linted files first, then stale ones (stable: file order within each).
    pending.sort(key=lambda i: str(slots[i][0]) in last_seen)
    for n, i in enumerate(pending):
        if budget_s is not None and clock() - t0 >= budget_s:
            for j in pending[n:]:                        # deferred: stale result or omitted
                p = slots[j][0]
                slots[j] = last_seen.get(str(p))
            break
        p, repo_path, key = slots[i]
        slots[i] = result = dl.lint(p, workspace_root=workspace_root, repo=repo_path.name,
                                    seams=seams, protected=protected)
        fresh += 1
        if key is not None:
            cache[key] = result
    if use_cache:
        dl._save_lint_cache(Path(state_dir), cache)
    out = [s for s in slots if s is not None]
    if stats is not None:
        deferred = len(pending) - fresh
        stats.update(total=len(slots), fresh=fresh, deferred=deferred,
                     omitted=len(slots) - len(out), partial=bool(deferred),
                     budget_s=budget_s)
    return out
