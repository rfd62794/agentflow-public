"""The deterministic janitor: reaps proven-dead mess the overseers were cleaning by hand.

Not an LLM agent - a tick-time pass, same trust level as checks.stale_worktrees (read-only
by default) and kill.sweep (opt-in to delete anything). See
docs/superpowers/specs/2026-09-27-janitor.md for the full design; this module covers only
D1: verify_dirs, orphan_processes (report-only - never kills a process), session_worktrees.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import checks, janitor_budget, janitor_employees, janitor_pace
# The quarantine machinery lives in janitor_quarantine (the 600-line ratchet
# split); re-exported here so the kind modules' `janitor._quarantine`,
# `._reap`, `._log`, `._unlink_links` call sites are unchanged.
from agentflow_loop.janitor_quarantine import (               # noqa: F401
    _age_hours, _dir_bytes, _log, _quarantine, _reap, _unlink, _unlink_links,
    quarantine_result)
from agentflow_loop.janitor_trash import _purge_trash          # noqa: F401
from agentflow_loop.janitor_logdedupe import log_row as _log_row
# The verify_dirs kind lives in janitor_verify_dirs (the ratchet split);
# re-exported so `janitor._marker_for`/`._dir_in_use`/`._KEEP_REASONS`/
# `._verify_dirs` call sites - and janitor_disk's monkeypatch - are unchanged.
from agentflow_loop.janitor_verify_dirs import (               # noqa: F401
    _KEEP_REASONS, _dir_in_use, _marker_for, _verify_dir_proof, _verify_dirs)

# ledgers first: it is the cheapest reap (one bounded registry scan + a
# rename per overdue file) and the per-pass caps are shared across kinds - a
# deep dir backlog reaping max_per_pass items before it ran starved it into
# never rotating anything (the 227 MB overseer_events, 2026-11-07).
KINDS = ("ledgers", "verify_dirs", "orphan_processes", "session_worktrees",
         "dispatch_worktrees", "git_locks", "done_worktrees", "disk_pressure",
         "review_worktrees", "main_red", "resurface", "queue_unclog", "ghostbuster",
         "publish_temp", "junction_shells", "devin_store", "queue_pickup")
NOT_YET_BUILT = ("review_clones", "leases", "logs", "queue_writes")
# dispatch_worktrees honours the prewarm pool's contract
# (directive_queue_mcp/prewarm.py): a dir carrying a `.agentflow-prewarm`
# marker, or nested under <worktrees_root>/_prewarm/, is a parked
# dispatcher-owned slot, never residue - the same guard kill._sweep_shells
# already applies.
_NOT_YET_PHASE = {"review_clones": "D2", "leases": "D3", "logs": "D3",
                  "queue_writes": "D3"}

ORPHAN_PROC_MIN_AGE_HOURS = 2
SESSION_WORKTREE_MIN_AGE_HOURS = 24
TRASH_RETENTION_DAYS = 7
# A trash day dir that still exists after this many failed purge attempts is
# left alone and surfaced as needing attention (2026-11-11 janitor note: a
# locked verify venv was retried - and re-paid ~40min - every single tick).
TRASH_PURGE_MAX_ATTEMPTS = 3

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
_TEST_PROC_NAMES = ("pytest", "vitest")


def _cfg(settings) -> dict:
    """[janitor] from agentflow.toml - a plain dict on Settings (settings.janitor), same
    pass-through pattern as settings.review/settings.chat/settings.queue (config.py), not a
    typed dataclass. Absent section -> everything defaults off, exactly like [kill]."""
    raw = getattr(settings, "janitor", None) or {}
    get = raw.get if isinstance(raw, dict) else (lambda k, d=None: getattr(raw, k, d))
    kinds_raw = get("kinds", {})
    kinds_raw = kinds_raw if isinstance(kinds_raw, dict) else {}
    caps_raw = get("caps", {})
    caps_raw = caps_raw if isinstance(caps_raw, dict) else {}
    return {
        "enabled": bool(get("enabled", False)),
        "dry_run": bool(get("dry_run", True)),
        "kinds": {k: bool(kinds_raw.get(k, k == "publish_temp")) for k in KINDS},
        # [janitor] purge_budget_s / purge_max_folders: the trash purge's per-pass
        # wall-clock and folder caps - a backlog drains over passes, never all at once.
        "purge_budget_s": int(get("purge_budget_s", 30) or 0),
        "purge_max_folders": int(get("purge_max_folders", 1) or 0),
        "max_per_pass": int(caps_raw.get("max_per_pass", 20)),
        "max_bytes_per_pass": int(caps_raw.get("max_bytes_per_pass", 2_000_000_000)),
        # [janitor] kind_budget_s: each kind's wall-clock share (WP1) - scalar
        # applies to every kind, a {kind: s} table overrides the defaults;
        # 0 = no per-kind cap. [janitor] pass_budget_s: the whole pass's cap
        # (WP4) - whatever does not fit is named in out["deferred"].
        "kind_budget_s": janitor_budget.kind_budgets(get("kind_budget_s"), KINDS),
        "pass_budget_s": int(get("pass_budget_s",
                                 janitor_budget.DEFAULT_PASS_BUDGET_S) or 0),
        # [janitor] size_cache_ttl_s: re-walk a dir's byte size at most this
        # often while its fingerprint holds (WP3); 0 walks every row every pass.
        "size_cache_ttl_s": int(get("size_cache_ttl_s",
                                    janitor_budget.DEFAULT_SIZE_CACHE_TTL_S) or 0),
        "relog_hours": float(get("relog_hours", 24) or 0),
        "preview_budget_s": float(get("preview_budget_s", 120) or 0),
    }


# --- seams: everything the pass touches, injected in tests -----------------------


def _default_pid_alive(pid: int) -> bool:
    """runner.pid_alive - the same live-pid check the queue's own dead-run detection
    uses (lazy like every directive_queue_mcp import: it reads env at import time)."""
    from directive_queue_mcp import runner
    return runner.pid_alive(pid)


def _default_repos(settings) -> list[str]:
    """Every repo dir under the workspace - the session-worktree scan's universe, the
    same discovery kill.sweep's branch sweep uses."""
    from directive_queue_mcp import scanner
    return [p.name for p in scanner.discover_repos(Path(settings.workspace))]


def _list_processes(timeout: float = 60.0) -> list[dict]:
    """The process table as {"pid", "ppid", "name", "created", "cmdline"} rows (created =
    epoch seconds, cmdline = the full command line or ""). This repo's installs run on
    Windows; Win32_Process via PowerShell is the dependency-free read. Anything unreadable
    is an empty table - detection fails safe. `timeout` bounds the PowerShell call;
    the pass's GatedSeam wrap clamps it to the gate's remaining seconds."""
    if os.name != "nt":
        return []
    ps = ("Get-CimInstance Win32_Process | Select-Object ProcessId,ParentProcessId,Name,"
          "CommandLine,"
          "@{n='Created';e={[int]([DateTimeOffset]$_.CreationDate).ToUnixTimeSeconds()}}"
          " | ConvertTo-Json -Compress")
    try:
        p = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                           capture_output=True, text=True, timeout=timeout,
                           stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return []
    if p.returncode != 0 or not p.stdout.strip():
        return []
    try:
        rows = json.loads(p.stdout, strict=False)   # a command line can carry a raw control char
    except ValueError:
        return []
    if isinstance(rows, dict):                   # one row: ConvertTo-Json emits an object
        rows = [rows]
    out = []
    for row in rows if isinstance(rows, list) else []:
        try:
            out.append({"pid": int(row["ProcessId"]),
                        "ppid": int(row.get("ParentProcessId") or 0),
                        "name": str(row.get("Name") or ""),
                        "created": float(row.get("Created") or 0),
                        "cmdline": str(row.get("CommandLine") or "")})
        except (TypeError, ValueError, AttributeError):
            continue
    return out


def _default_worktrees_root(settings) -> Path:
    """kill._worktrees_root - the queue's configured worktrees root, lazy like
    every cross-module read in this module."""
    from agentflow_loop import kill
    return kill._worktrees_root(settings)


def default_seams(settings, ctx=None) -> SimpleNamespace:
    """The real seams the pass uses; tests replace this whole namespace.

    `git` reads through `_git_box` so janitor_pass can retarget every git
    caller - the seams.git attribute itself AND the callers extra-seams
    bound at build time (resurface's `branches` probe) - to one GatedSeam
    without each seam holding a private copy of checks._git. `ctx` is the
    live pass ctx when the caller is janitor_pass itself: the seams built
    over an inner subprocess (resurface's `prs` - gh inside merge_ready's
    own namespace) wrap it in the same gate the named seams get."""
    from agentflow_loop import janitor_disk, janitor_resurface  # lazy: back-imports
    from agentflow_loop import janitor_queue_unclog         # lazy: same cycle-free pattern
    from agentflow_loop import janitor_ghostbuster          # lazy: same cycle-free pattern
    from agentflow_loop import janitor_review_worktrees     # lazy: same cycle-free pattern
    from agentflow_loop import devin_store_janitor          # lazy: same cycle-free pattern
    git_box = {"fn": checks._git}

    def _git(repo, *args, **kwargs):
        return git_box["fn"](repo, *args, **kwargs)

    return SimpleNamespace(
        temp_root=lambda: Path(tempfile.gettempdir()),
        pid_alive=_default_pid_alive,
        list_processes=_list_processes,
        git=_git,
        gh=janitor_review_worktrees._gh,
        _git_box=git_box,
        repos=lambda: _default_repos(settings),
        worktrees_root=lambda: _default_worktrees_root(settings),
        is_protected=lambda repo: str(repo).lower() in {
            str(p).lower() for p in getattr(settings, "protected", ())},
        # resurface and queue_unclog name the same readers (identical impls);
        # one dict merge dedups them - queue_unclog first so resurface's (wider
        # set_status, memoized + gated run_record) wins on the shared keys.
        **{**janitor_disk.extra_seams(),
           **janitor_queue_unclog.extra_seams(settings),
           **janitor_resurface.extra_seams(settings, git=_git, ctx=ctx),
           **janitor_ghostbuster.extra_seams(settings),
           **devin_store_janitor.extra_seams()},
    )


# --- the pass --------------------------------------------------------------------


class _PreviewCursors:
    """In-memory cursor facade: preview rows use the budget gate without writes."""

    def position(self, kind: str) -> int:
        return 0

    def save(self, kind: str, index: int) -> None:
        return None

    def clear(self, kind: str) -> None:
        return None


def janitor_pass(settings, now, *, dry_run: bool | None = None,
                 kinds: set[str] | None = None, seams=None, clock=None,
                 budget_s: float | None = None, preview_full: bool | None = None,
                 kind_done=None) -> dict:
    """One pass. `dry_run=True` (the CLI's --dry-run) always simulates, regardless of config
    or `enabled` - it is always safe to preview. `dry_run=None` (the tick's call) defers to
    [janitor] enabled/dry_run: enabled=false means the whole pass is a no-op (mirrors
    kill.sweep's own gate at kill.py:916-917). `kinds=None` runs every built kind
    ([janitor.kinds] decides which of those actually reap vs. only report); an explicit
    `kinds` set restricts the pass to just those, and any name in NOT_YET_BUILT reports a
    clear "not implemented" error rather than silently doing nothing.

    Time budgets (Janitor_Pass_Time_Budget_Directive): a non-preview pass runs
    each kind under a janitor_budget.Gate (its [janitor] kind_budget_s share
    folded into the [janitor] pass_budget_s whole-pass cap) and persists
    per-kind resume cursors + the worktree-size cache. A kind that cannot
    finish inside its share stops mid-list at a cursor and the pass moves on;
    whatever never ran is named in out["deferred"]. The gate also reaches
    inside a row's tree walks and into the trash purge's own budget
    (Janitor_Pass_Budget_Inner_Directive), and the pass record in janitor.jsonl
    carries `kind_s` - {kind: seconds} - so an overrun is attributable without
    a profiler. A preview keeps the old always-complete contract: no budgets,
    no cursor or cache writes. `clock` is an injectable monotonic clock for
    tests.

    Janitor_Pass_Progress_And_Row_Hardstop: `budget_s` is a caller-supplied
    pass cap folded into the same deadline as pass_budget_s (the queue
    lane's janitor sweep passes its bounded ~200 s sub-budget so the pass
    can never starve sibling units). The ctx gate is also wrapped around
    every seam a row can block on (git via _git_box, plus gh, list_processes,
    run, stop_tree, prs, disk_free_gb, send_mail), so a spent budget
    short-circuits a row's subprocess call and caps its timeout at the
    seconds left - the hard stop lands between every row AND inside it.
    Every logged pass writes incremental per-kind progress records to
    janitor.jsonl (throttled in-flight plus one final record per kind), so
    a pass killed mid-kind still leaves its position.

    Janitor_Pass_Respects_Budget: the pass record also carries `over_budget`
    - the kinds whose measured seconds crossed their share, the kinds the
    gate stopped mid-list, and the pass itself when elapsed crosses
    pass_budget_s - and out["over_budget"] carries the same names to the
    caller, so the report can say which kind overran, not just that one did.
    """
    out = {"reaped": [], "reported": [], "skipped": [], "purged": [], "errors": []}
    cfg = _cfg(settings)
    static_budget_s = cfg["pass_budget_s"]
    pace_line = pace_trace = None
    paced, order = set(), list(KINDS)
    preview = dry_run is True                 # --dry-run: simulate, ignoring every gate
    requested = set(KINDS) if kinds is None else set(kinds)
    for name in sorted(requested):
        if name in KINDS:
            continue
        phase = _NOT_YET_PHASE.get(name)
        out["errors"].append(f"{name}: not implemented ({phase})" if phase
                             else f"{name}: unknown kind")
        requested.discard(name)
    if not preview and not cfg["enabled"]:
        return out                            # the tick's call on an unconfigured install
    if dry_run is None:
        dry_run = cfg["dry_run"]
    clock = clock or time.monotonic
    pass_start = clock()                      # before the pace probes: their cost is charged
    if not preview and janitor_pace.enabled(settings):
        try:
            from agentflow_loop import janitor_pace_apply, janitor_pace_io
            pace_inputs = janitor_pace_io.read_inputs(settings, now, seams)
            pace = janitor_pace.decide(pace_inputs,
                                       janitor_pace.config_for(settings, cfg))
            base_order = [k for k in KINDS if k in requested]
            cfg2, order2, pace_deferred = janitor_pace_apply.apply(cfg, pace, base_order)
            line = janitor_pace_apply.line(pace, static_budget_s, pace_deferred)
            trace = janitor_pace_apply.trace(pace, pace_inputs)
            # Commit only once every step succeeded: a failure leaves the static pass.
            cfg, order, pace_line, pace_trace = cfg2, order2, line, trace
            paced = {d.split(":", 1)[0] for d in pace_deferred}
            if pace_deferred:
                out["deferred"] = list(pace_deferred)
            out["pace"] = pace_line
        except Exception as exc:                                     # noqa: BLE001
            out["errors"].append(f"pace: {exc}")
    progress = (janitor_budget.ProgressLog(settings, clock, dry_run)
                if not preview else None)
    # The library entry point keeps its historical unbounded preview unless a
    # budget is handed in; the CLI passes preview_full=False explicitly so its
    # default [janitor] preview_budget_s applies there.
    preview_unbounded = preview and (preview_full is True or
                                     (preview_full is None and budget_s is None))
    preview_cap = None
    if preview and not preview_unbounded:
        raw_cap = cfg["preview_budget_s"] if budget_s is None else budget_s
        try:
            preview_cap = max(0.0, float(raw_cap)) or None
        except (TypeError, ValueError):
            preview_cap = None
    dedupe = None
    if not preview and cfg["relog_hours"] > 0:
        from agentflow_loop.janitor_logdedupe import LogDedupe
        dedupe = LogDedupe(settings, cfg["relog_hours"])
    ctx = {"caps": {"count": 0, "bytes": 0}, "cfg": cfg,
           "dry_run": dry_run, "log": not preview, "preview": preview,
           "clock": clock, "gate": None,
           "progress": progress.note if progress is not None else None,
           "cursors": (_PreviewCursors() if preview and preview_cap is not None
                       else None if preview else janitor_budget.CursorStore(settings)),
           "sizes": janitor_budget.SizeCache(settings, cfg["size_cache_ttl_s"]),
           "dedupe": dedupe, "unchanged_rows": 0}
    # ctx before seams: a seam built over an inner subprocess (resurface's
    # `prs` wraps the gh inside merge_ready's own namespace) closes over the
    # same dict the per-kind gates land in, so it sees the live gate too.
    seams = seams or default_seams(settings, ctx=ctx)
    # The hard stop inside a row: every subprocess a kind spawns goes
    # through one GatedSeam (git via _git_box, plus gh, list_processes, run,
    # stop_tree, prs, disk_free_gb, send_mail - Janitor_Pass_Respects_Budget:
    # a git-only wrap left a row's other calls free to outlive the pass), so
    # a spent budget returns that seam's own unreadable answer instead of
    # starting a 60-600 s call, and a live one caps the timeout at the
    # budget's remaining seconds.
    janitor_budget.gate_seams(seams, ctx)
    caps_s = []
    if preview:
        if preview_cap is not None:
            caps_s.append(preview_cap)
    else:
        if cfg["pass_budget_s"]:
            caps_s.append(float(cfg["pass_budget_s"]))
        if budget_s is not None:
            try:
                caps_s.append(max(0.0, float(budget_s)))
            except (TypeError, ValueError):
                pass
    pass_cap = min(caps_s) if caps_s else None
    pass_deadline = None if pass_cap is None else pass_start + pass_cap
    from agentflow_loop import janitor_worktrees            # lazy: it imports this module back
    from agentflow_loop import git_locks                    # lazy: same cycle-free pattern
    from agentflow_loop import janitor_done_worktrees, janitor_ledgers       # lazy: same cycle-free pattern
    from agentflow_loop import janitor_selfhygiene                          # lazy: same cycle-free pattern
    from agentflow_loop import janitor_disk                 # lazy: same cycle-free pattern
    from agentflow_loop import janitor_review_worktrees     # lazy: same cycle-free pattern
    from agentflow_loop import janitor_main_red             # lazy: same cycle-free pattern
    from agentflow_loop import janitor_resurface, janitor_queue_unclog      # lazy: same cycle-free pattern
    from agentflow_loop import janitor_ghostbuster, janitor_publish_temp    # lazy: same cycle-free pattern
    from agentflow_loop import janitor_junction_shells, janitor_trash       # lazy: same cycle-free pattern
    from agentflow_loop import devin_store_janitor                          # lazy: same cycle-free pattern
    from agentflow_loop import janitor_queue_pickup                         # lazy: same cycle-free pattern
    kinds_fn = {"verify_dirs": _verify_dirs, "orphan_processes": _orphan_processes,
                "session_worktrees": _session_worktrees, "git_locks": git_locks.git_locks,
                "dispatch_worktrees": janitor_worktrees.dispatch_worktrees,
                "done_worktrees": janitor_done_worktrees.done_worktrees,
                "ledgers": janitor_ledgers.ledgers_kind,
                "disk_pressure": janitor_disk.disk_pressure,
                "review_worktrees": janitor_review_worktrees.review_worktrees,
                "main_red": janitor_main_red.main_red_kind,
                "resurface": janitor_resurface.resurface, "queue_unclog": janitor_queue_unclog.queue_unclog,
                "ghostbuster": janitor_ghostbuster.ghostbuster, "publish_temp": janitor_publish_temp.publish_temp,
                "junction_shells": janitor_junction_shells.junction_shells,
                "devin_store": devin_store_janitor.devin_store,
                "queue_pickup": janitor_queue_pickup.queue_pickup_kind}
    kind_s: dict[str, float] = {}
    kind_order = list(order)
    if not preview:
        kind_order = janitor_selfhygiene.consume_front_once(ctx["cursors"], kind_order)
    for idx, name in enumerate(kind_order):
        if name not in requested or name in paced:
            continue
        if not preview and not cfg["kinds"][name]:
            out["skipped"].append(f"{name}: disabled ([janitor.kinds] {name} = false)")
            continue
        if pass_deadline is not None and clock() >= pass_deadline:
            # WP4: the pass's cap is spent - name every kind it never reached;
            # each already-run kind named its own mid-list stop itself.
            for rest in kind_order[idx:]:
                if rest in requested and rest not in paced and (preview or cfg["kinds"][rest]):
                    spent = "preview budget spent" if preview else "pass budget spent"
                    out.setdefault("deferred", []).append(f"{rest}: {spent}")
            break
        ctx["gate"] = (None if preview_unbounded else janitor_budget.gate_for(
            clock, cfg["kind_budget_s"].get(name), pass_deadline))
        started = clock()
        counts_before = tuple(len(out[key]) for key in ("reaped", "reported", "skipped"))
        deferred_before = len(out.get("deferred") or [])
        if progress is not None:
            progress.begin(name)
        try:
            kinds_fn[name](settings, now, seams, out, ctx)
        except Exception as exc:                                     # noqa: BLE001
            out["errors"].append(f"{name}: pass failed: {exc}")
        finally:
            ctx["gate"] = None
            kind_s[name] = round(clock() - started, 1)
            if preview:
                deferred = out.get("deferred") or []
                prefix = f"{name}: at row "
                for pos in range(deferred_before, len(deferred)):
                    if not deferred[pos].startswith(prefix):
                        continue
                    row, _sep, total = deferred[pos][len(prefix):].partition("/")
                    deferred[pos] = (f"{name}: preview budget spent at row {row} "
                                     f"of {total}")
            if progress is not None:
                # The kind's final record: whatever it completed, deferred
                # or crashed into still lands in janitor.jsonl.
                progress.finish(
                    name, [d for d in out.get("deferred") or []
                           if d == name or d.startswith(f"{name}:")])
            if preview and kind_done is not None:
                counts_after = tuple(len(out[key]) for key in ("reaped", "reported", "skipped"))
                kind_done(name, tuple(after - before for after, before in
                                      zip(counts_after, counts_before)),
                          kind_s[name])
    if not preview and not dry_run:
        started = clock()
        purged, attention = janitor_trash.purge_trash(
            settings, now, cfg=cfg, clock=clock, deadline=pass_deadline)
        out["purged"] = purged
        out["reported"] += attention
        kind_s["trash_purge"] = round(clock() - started, 1)
    elapsed = clock() - pass_start
    # Janitor_Pass_Respects_Budget item 2: name the culprit, not just the
    # symptom - every kind whose measured seconds crossed its kind_budget_s
    # share, every kind the gate stopped mid-list ("at row"), and the pass
    # itself when elapsed crosses pass_budget_s.
    over_budget = []
    for name, secs in kind_s.items():
        share = (cfg["purge_budget_s"] if name == "trash_purge"
                 else cfg["kind_budget_s"].get(name))
        if share and secs > float(share):
            over_budget.append(f"{name}: {secs:.1f}s > {float(share):g}s share")
    for d in out.get("deferred") or []:
        if ": at row" in d and d not in over_budget:
            over_budget.append(d)
    if pass_cap is not None and elapsed > pass_cap:
        over_budget.insert(0, f"pass: {elapsed:.1f}s > {pass_cap:g}s pass_budget_s")
    out["over_budget"] = over_budget
    if ctx["log"]:
        ctx["sizes"].flush()
        own_over_cap = janitor_selfhygiene.own_ledger_over_cap(settings)
        if dedupe is not None:
            dedupe.flush()
        pace_row = ({"pace": pace_trace, "pace_line": pace_line}
                    if pace_trace is not None else {})
        record = {"kind": "pass", "dry_run": dry_run,
                  "reaped": len(out["reaped"]), "reported": len(out["reported"]),
                  "skipped": len(out["skipped"]), "errors": len(out["errors"]),
                  "error_texts": [str(e)[:300] for e in out["errors"][:10]],
                  "unchanged_rows": ctx.get("unchanged_rows") or 0,
                  "deferred": list(out.get("deferred") or []),
                  "elapsed_s": round(elapsed, 1),
                  "pass_budget_s": pass_cap,
                  "preview_budget_s": cfg["preview_budget_s"],
                  "relog_hours": cfg["relog_hours"],
                  "kind_s": kind_s, "over_budget": over_budget, **pace_row}
        if own_over_cap:
            record["own_ledger_over_cap"] = own_over_cap
            if not dry_run:
                record["own_ledger_needs_rotation"] = True
        _log(settings, record)
        if own_over_cap and not dry_run and dedupe is not None:
            janitor_selfhygiene.mark_ledgers_front(ctx["cursors"])
    return out


# --- verify_dirs: janitor_verify_dirs (the ratchet split) ---------------------------


# --- orphan_processes (detect + report only - never kills, directive §2 item 3) -----


def _orphan_processes(settings, now, seams, out, ctx) -> None:
    """pytest/vitest rows whose parent pid is gone from the table and that are older
    than ORPHAN_PROC_MIN_AGE_HOURS. Detection, proof and report only - terminating a
    live process has no undo the way a quarantined directory does, so the kill step is
    a deliberate follow-up, not part of this pass."""
    try:
        procs = list(seams.list_processes() or [])
    except Exception as exc:                                           # noqa: BLE001
        out["errors"].append(f"orphan_processes: process table unreadable: {exc}")
        return
    live = {}
    for p in procs:
        try:
            live[int(p["pid"])] = p
        except (TypeError, ValueError, KeyError):
            continue
    # live front-door employees are owned work (janitor_employees, the ratchet split)
    employee_pids = janitor_employees.live_employee_pids(settings, seams, now)
    for p in janitor_budget.budgeted_rows(ctx, "orphan_processes", procs, out):
        try:
            pid, ppid = int(p["pid"]), int(p.get("ppid") or 0)
            name, created = str(p.get("name") or ""), float(p.get("created") or 0)
        except (TypeError, ValueError, KeyError):
            continue
        if pid in employee_pids:
            continue        # a live front-door employee is owned work, never residue
        if not any(n in name.lower() for n in _TEST_PROC_NAMES):
            continue
        if ppid in live:
            continue        # ancestor present - incl. a live tick's own suite (a parent
                            # named agentflow_loop.cli): that work is owned, not orphaned
        age_h = (now.timestamp() - created) / 3600
        if age_h < ORPHAN_PROC_MIN_AGE_HOURS:
            continue        # a young suite is a run in flight, not an orphan
        out["reported"].append(
            f"orphan_processes: pid {pid} {name} (ppid {ppid} gone, age {age_h:.1f}h)")
        if ctx["log"]:
            entry = {"kind": "orphan_processes", "pid": pid, "name": name,
                     "ppid": ppid, "age_hours": round(age_h, 2),
                     "reported": True}
            fields = {"class": "reported", "proof": f"ppid {ppid} gone",
                      "row": name, "bytes": None}
            _log_row(settings, entry, ctx, now=now, fields=fields)


# --- session_worktrees --------------------------------------------------------------


def _session_dir_of(path: str) -> Path | None:
    """The <session> dir owning a `.../scratchpad/wt/<name>` worktree (Claude Code's
    EnterWorktree convention), or None when the path is not a session scratchpad.
    Path.parts is separator-agnostic, so / and \\ spellings both resolve."""
    p = Path(path)
    if len(p.parents) < 3 or p.parent.name != "wt" or p.parent.parent.name != "scratchpad":
        return None
    return p.parents[2]


def _session_proof(repo_root: Path, path: str, head: str | None, session_dir: Path,
                   now: datetime, seams) -> str | None:
    if head is None or not checks._merged(repo_root, head, seams.git):
        return None                     # unmerged work is a dead session's evidence
    if not checks._clean(path, seams.git):
        return None                     # dirty trees are evidence, not trash
    age_h = _age_hours(Path(path), now)
    if age_h is not None and age_h >= SESSION_WORKTREE_MIN_AGE_HOURS:
        return f"merged+clean, age {age_h:.1f}h"
    if not session_dir.exists():
        return "merged+clean, session dir gone"
    return None


def _deregister(repo_root: Path, path: Path, seams) -> None:
    """The same `worktree remove --force` + `worktree prune` pair verify.py's own
    finally uses - the only way this codebase drops a worktree registration."""
    seams.git(repo_root, "worktree", "remove", "--force", str(path))
    seams.git(repo_root, "worktree", "prune")


def _session_worktrees(settings, now, seams, out, ctx) -> None:
    """Claude session scratchpad worktrees (.../scratchpad/wt/*): reaped when merged
    AND clean AND (older than SESSION_WORKTREE_MIN_AGE_HOURS OR the owning session dir
    is gone) - checks.stale_worktrees's two legs plus the session-ended signal."""
    try:
        repos = [str(r) for r in seams.repos()]
    except Exception as exc:                                           # noqa: BLE001
        out["errors"].append(f"session_worktrees: repo list failed: {exc}")
        return
    for repo in janitor_budget.budgeted_rows(ctx, "session_worktrees", repos, out):
        if seams.is_protected(repo):
            continue                    # protected repos are never touched
        repo_root = Path(settings.workspace) / repo
        for path, head, _branch in checks._worktree_list(repo_root, seams.git):
            session_dir = _session_dir_of(path)
            if session_dir is None:
                continue
            try:
                proof = _session_proof(repo_root, path, head, session_dir, now, seams)
            except Exception as exc:                                 # noqa: BLE001
                out["errors"].append(f"session_worktrees: {path}: proof failed: {exc}")
                continue
            if proof is None:
                continue
            wt = Path(path)
            _reap(settings, wt, "session_worktrees", proof, now, out, ctx,
                  after=lambda r=repo_root, w=wt: _deregister(r, w, seams))
