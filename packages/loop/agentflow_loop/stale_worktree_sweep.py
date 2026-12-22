"""The merged-and-clean worktree scan behind ``checks.stale_worktrees``, bounded.

Why this exists: the scan cost one ``git merge-base --is-ancestor`` per worktree per
branch (two when unmerged) plus one ``git status`` per merged worktree. With ~150
registered worktrees that is ~220 + ~80 subprocesses, 0.3-0.4s each on a busy Windows
box: 100s+ per pulse pass inside the flow level's 300s hard stop (2026-11-16).

What changed, without changing what is reported:

* Merged-ness comes from ONE ``git rev-list`` per base ref (``main``, ``origin/main``);
  a worktree's HEAD is merged exactly when its sha is in that set (the same
  ancestry fact ``merge-base --is-ancestor`` answers, minus ~220 forks).
* The costly leg, ``git status --porcelain``, is cached per worktree in
  ``stale-worktrees.json`` under state_dir, keyed by path + HEAD sha with a TTL.
* ``budget_s`` bounds the status leg by wall clock: oldest-checked first, the
  cache is saved, and the next pass continues (round-robin by age, so a churning
  worktree cannot starve the rest). A deferred worktree reports its last cached
  verdict for the same HEAD (stale beats missing, so debounce state does not
  flap) or, never checked, is omitted until a pass reaches it.

Read-only except the cache file (tmp + replace). A corrupt cache is a cold pass.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

CACHE_FILE = "stale-worktrees.json"
STATUS_TTL_S = 300.0       # a clean verdict is re-checked after this long
DEFAULT_BUDGET_S = 45.0    # pulse pass: leaves the rest of the 300s flow cap alone


def _load_cache(state_dir: Path) -> dict:
    """{path: {"head": sha, "clean": bool, "at": epoch}}; {} when absent or corrupt."""
    try:
        data = json.loads((state_dir / CACHE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {p: e for p, e in data.items()
            if isinstance(e, dict) and isinstance(e.get("head"), str)
            and isinstance(e.get("clean"), bool) and isinstance(e.get("at"), (int, float))}


def _save_cache(state_dir: Path, cache: dict) -> None:
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        target = state_dir / CACHE_FILE
        tmp = target.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(cache, indent=1), encoding="utf-8")
        os.replace(tmp, target)
    except OSError:
        pass  # cache failures are silent: the next pass is just colder


def merged_shas(repo: Path, git) -> set[str]:
    """Every commit reachable from local ``main`` or ``origin/main`` (one call each;
    a base ref that does not exist contributes nothing)."""
    shas: set[str] = set()
    for ref in ("main", "origin/main"):
        code, out = git(repo, "rev-list", ref)
        if code == 0:
            shas.update(out.split())
    return shas


def sweep(repo: Path, entries, *, git, state_dir: Path | None = None,
          budget_s: float | None = None, ttl_s: float = STATUS_TTL_S,
          stats: dict | None = None, clock=time.monotonic,
          now=time.time) -> list[tuple[str, str | None]]:
    """(path, branch) per entry whose HEAD is merged into main and whose tree is clean.

    ``entries`` is ``checks._worktree_list``'s (path, head, branch) rows. Order of the
    result follows ``entries``. ``stats`` (optional) receives total/checked/cached/
    deferred/omitted/partial/budget_s/deferred_paths."""
    t0 = clock()
    merged = merged_shas(repo, git) if entries else set()
    candidates = [(p, h, b) for p, h, b in entries if h is not None and h in merged]
    cache = _load_cache(state_dir) if state_dir is not None else {}
    loaded = len(cache)
    t_now = now()

    verdict: dict[str, bool] = {}
    todo: list[tuple[str, str]] = []                    # (path, head) needing a status
    for path, head, _branch in candidates:
        e = cache.get(path)
        if e is not None and e["head"] == head and 0 <= t_now - e["at"] < ttl_s:
            verdict[path] = e["clean"]
        else:
            todo.append((path, head))
    cached = len(verdict)
    # Never-checked first, then oldest verdict first (round-robin across passes).
    todo.sort(key=lambda ph: cache.get(ph[0], {}).get("at", 0.0))

    checked = 0
    deferred: list[str] = []
    omitted = 0
    for n, (path, head) in enumerate(todo):
        if budget_s is not None and clock() - t0 >= budget_s:
            for dpath, dhead in todo[n:]:
                deferred.append(dpath)
                e = cache.get(dpath)
                if e is not None and e["head"] == dhead:
                    verdict[dpath] = e["clean"]          # stale beats missing
                else:
                    omitted += 1
            break
        code, out = git(Path(path), "status", "--porcelain")
        clean = code == 0 and out == ""
        verdict[path] = clean
        cache[path] = {"head": head, "clean": clean, "at": t_now}
        checked += 1
    if state_dir is not None:
        live = {p for p, _, _ in entries}
        kept = {p: e for p, e in cache.items() if p in live}
        if checked or len(kept) != loaded:          # progress made, or gone worktrees pruned
            _save_cache(state_dir, kept)
    if stats is not None:
        stats.update(total=len(candidates), checked=checked, cached=cached,
                     deferred=len(deferred), omitted=omitted, partial=bool(deferred),
                     budget_s=budget_s, deferred_paths=deferred)
    return [(p, b) for p, h, b in candidates if verdict.get(p)]


def partial_text(stats: dict) -> str:
    """One line for a partial pass ('' when the pass completed)."""
    if not stats.get("partial"):
        return ""
    return (f"stale worktrees: partial (budget {stats['budget_s']:g}s, "
            f"{stats['deferred']} of {stats['total']} merged worktree(s) not re-checked "
            f"this pass)")
