"""Trajectory harvester (silver spec §3.9, rollout D0): the whole run, not just
the summary row.

`agentflow eval rows` (silver.py) emits one *summary* per dispatch attempt;
distilling a harness model needs the full step-by-step trajectory linked to
its outcome. This module builds that record per attempt: the silver row plus
the directive text at the dispatch's base commit, the complete normalized
step list (Claude transcript, Devin node tree or free-lane run lines), the
final diff, review findings, the merge sha and the closing note - written as
one gzipped JSON record under <state_dir>/evals/trajectories/, beside
coordinator/ (interactive overseer sessions), pairs.jsonl (rejected/chosen
attempt pairs) and manifest.json (counts, bytes, oldest transcript mtime,
secret-pattern warning count, per-record content hashes).

Claude Code deletes transcripts older than cleanupPeriodDays (default 30) and
sessions.db's retention is unknown, so the harvest runs nightly from the tick
as well as on demand: data lost to the cleanup cannot be recovered.

Read-only everywhere except the staging dir: the queue is parsed, never
written; protected repos are never read (silver.rows already excludes them);
sessions.db is only ever read through silver's read-only seams. Redaction is
a later directive (D1): secret-shaped text is counted for the manifest's
warning field here, never removed or masked.

The record assembly - transcript/node/free-lane step normalization, the
queue-log materials, the outcome chain and the preference pairs - lives in
trajectory_records.py; this file keeps the staging dir, the manifest, the
nightly gate and the entry points (the 600-line architecture ratchet split
it, one direction only: trajectory -> trajectory_records).
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import time
from datetime import datetime
from pathlib import Path

from agentflow_loop import scorecard, silver, tick_watchdog
from agentflow_loop import trajectory_records as _records

_project_name = _records._project_name     # tests use trajectory._project_name

STAGING = Path("evals") / "trajectories"
COORDINATOR_DIR = "coordinator"
MANIFEST = "manifest.json"
PAIRS_FILE = "pairs.jsonl"
_MARKER = "trajectory-day.txt"


# ---- small shared helpers ----------------------------------------------------


def _expand(p) -> Path:
    """One claude_roots entry -> a Path. `~` expands through Path.home() (the
    doctor tests' fake-home seam) - a bare expanduser() reads os.environ and
    would bypass the patch to reach the real home dir."""
    p = os.path.expandvars(str(p))
    if p == "~":
        return Path.home()
    if p.startswith("~/") or p.startswith("~\\"):
        return Path.home() / p[2:]
    return Path(p).expanduser()


def claude_roots(settings) -> list[Path]:
    """Transcript roots: [budget] claude_roots, else ~/.claude/projects - the
    same list spend.cfg() builds."""
    b = dict(getattr(settings, "budget", None) or {})
    raw = b.get("claude_roots") or ["~/.claude/projects"]
    return [_expand(p) for p in raw]


def _read_jsonl(path: Path) -> list[dict]:
    try:
        lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


# ---- io ----------------------------------------------------------------------------


_HASH_KEYS = ("attempt_id", "session_id", "file", "directive_text",
              "final_diff", "outcome", "accepted", "ended", "merge_sha",
              "outcome_note", "source_size", "source_mtime", "data_class")


def _content_hash(record: dict) -> str:
    """Stable-inputs hash for idempotency: ids, directive text, final diff,
    step count, the outcome fields (an outcome flip open -> Done must rewrite
    the file), the data_class stamp (an install rename must restamp) and, for
    coordinator records, the source file's size+mtime (a still-active session
    keeps appending)."""
    h = hashlib.sha256()
    for key in _HASH_KEYS:
        h.update(json.dumps(record.get(key), sort_keys=True,
                            default=str).encode("utf-8"))
        h.update(b"\x00")
    h.update(str(len(record.get("steps") or [])).encode())
    return h.hexdigest()


def _write_gz(path: Path, record: dict) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps(record, ensure_ascii=False, default=str)
               + "\n").encode("utf-8")
    with gzip.open(path, "wb") as fh:
        fh.write(payload)
    return path.stat().st_size


def _load_manifest(out_dir: Path) -> dict:
    try:
        obj = json.loads((out_dir / MANIFEST).read_text(encoding="utf-8"))
        if isinstance(obj, dict):
            return obj
    except (OSError, ValueError):
        pass
    return {}


def _write_pairs(path: Path, pairs) -> None:
    text = "".join(json.dumps(p, sort_keys=True) + "\n" for p in pairs)
    try:
        if path.read_text(encoding="utf-8") == text:
            return
    except OSError:
        pass
    path.write_text(text, encoding="utf-8")


def _safe_relpath(rel: str) -> str:
    return "/".join(_records._safe_name(part) for part in rel.split("/"))


def _stage_file(out_dir: Path, key: str, name: str, record: dict,
                manifest: dict, stats: dict, *, coordinator=False):
    """Hash-gated write: an unchanged record is skipped, a changed one is
    rewritten and rehashed - never silently overwritten. `key` is the record's
    identity (the exact attempt_id, or coordinator/<relpath>); `name` is the
    filename under out_dir. If a filename is already claimed by a different
    record, a content-independent id suffix disambiguates it."""
    hashes = manifest.setdefault("hashes", {})
    files = manifest.setdefault("files", {})
    owner = files.get(name)
    if owner is not None and owner != key:
        stem = name[: -len(".jsonl.gz")]
        name = (f"{stem}--{hashlib.sha1(key.encode()).hexdigest()[:8]}"
                ".jsonl.gz")
    path = out_dir / name
    h = _content_hash(record)
    if hashes.get(key) == h and path.exists():
        stats["coordinator_skipped" if coordinator else "skipped"] += 1
        return name
    record["content_hash"] = h
    stats["bytes_written"] += _write_gz(path, record)
    hashes[key] = h
    files[name] = key
    stats["coordinator_written" if coordinator else "written"] += 1
    return name


def _install_name(install):
    """The install whose coordinator sessions these are: the caller's name,
    else AGENTFLOW_CONFIG's [install].name - "" (fails closed to team)
    when neither is readable."""
    if install is not None:
        return install
    try:
        from directive_queue_mcp import config as qconfig
        return qconfig.install_name()
    except Exception:                                           # noqa: BLE001
        return ""


# ---- the harvest --------------------------------------------------------------------


def harvest(workspace_root, state_dir, seams, *, since=None,
            projects_roots=None, dispatch_log_dir=None, now=None,
            install=None, deadline=None, clock=time.monotonic) -> dict:
    """Stage every attempt trajectory + every coordinator session. Returns the
    updated manifest (also written to <out_dir>/manifest.json). `install` names
    the install for the coordinator records' data_class stamp.

    `deadline` (a `clock()` value, None = unbounded) is the tick's bound: past it
    the pass stops, beats stop being owed, and `last_run["deferred"]` is True.
    Attempt rows resume from `manifest["resume"]` (same day only) so a deferred
    pass makes progress each tick instead of redoing the same prefix; the
    coordinator files are gated on size+mtime, so they restart cheaply."""
    workspace_root = Path(workspace_root)
    state_dir = Path(state_dir)
    out_dir = state_dir / STAGING
    out_dir.mkdir(parents=True, exist_ok=True)
    if projects_roots is None:
        projects_roots = [Path.home() / ".claude" / "projects"]
    projects_roots = [Path(r) for r in projects_roots]
    if dispatch_log_dir is None:
        try:
            from directive_queue_mcp import config as qconfig
            dispatch_log_dir = qconfig.DISPATCH_LOG_DIR
        except Exception:
            dispatch_log_dir = Path.home() / ".agentflow" / "dispatch_logs"
    dispatch_runs = _read_jsonl(Path(dispatch_log_dir) / "runs.jsonl")
    free_runs = _read_jsonl(state_dir / "free" / "runs.jsonl")
    manifest = _load_manifest(out_dir)
    stats = {"written": 0, "skipped": 0, "coordinator_written": 0,
             "coordinator_skipped": 0, "errors": 0, "bytes_written": 0,
             "deferred": False}
    mtimes: list[float] = []
    warnings = 0

    rows = silver.rows(workspace_root, seams, since=since)
    cache: dict = {}
    today = (now or datetime.now()).strftime("%Y-%m-%d")
    resume = manifest.get("resume") or {}
    start = int(resume.get("row") or 0) if resume.get("day") == today else 0
    deferred = False
    manifest.pop("resume", None)
    for index, row in enumerate(rows):
        if index < start:
            continue
        if index % 10 == 0:
            tick_watchdog.note_step("trajectory harvest")
        if deadline is not None and clock() >= deadline:
            deferred = True
            manifest["resume"] = {"day": today, "row": index}
            break
        try:
            mat = _records._materials(workspace_root, row, cache)
            record = _records._attempt_record(
                row, mat, _records._claim_mark(mat, row),
                seams=seams, state_dir=state_dir,
                projects_roots=projects_roots,
                dispatch_runs=dispatch_runs,
                free_runs=free_runs, mtimes=mtimes)
        except Exception as exc:                                # noqa: BLE001
            stats["errors"] += 1
            record = {**row, "kind": "attempt",
                      "data_class": _records._data_class(row.get("repo") or ""),
                      "steps": [],
                      "gaps": list(row.get("gaps") or [])
                      + [f"harvest error: {exc}"]}
        warnings += _records._secret_hits(record)
        try:
            aid = str(record["attempt_id"])
            _stage_file(out_dir, aid,
                        f"{_records._safe_name(aid)}.jsonl.gz", record,
                        manifest, stats)
        except Exception:                                       # noqa: BLE001
            stats["errors"] += 1

    data_class = _records._install_data_class(_install_name(install))
    sources = manifest.setdefault("coordinator_sources", {})
    for pdir, files in _records._coordinator_files(projects_roots,
                                                   workspace_root):
        if deferred:
            break
        for f in files:
            if deadline is not None and clock() >= deadline:
                deferred = True
                break
            tick_watchdog.note_step("trajectory harvest")
            rel = f.relative_to(pdir).with_suffix("").as_posix()
            key = f"{COORDINATOR_DIR}/{rel}"
            try:
                st_ = f.stat()
                mtimes.append(st_.st_mtime)
                size, mtime = st_.st_size, st_.st_mtime
            except OSError:
                size = mtime = None
            # Size+mtime gate before the parse: an unchanged transcript was
            # staged last run, so re-reading it only to hit the hash gate is
            # wasted work. Its recorded secret count keeps the warning stable.
            prev = sources.get(key) or {}
            if (size is not None and prev.get("size") == size
                    and prev.get("mtime") == mtime
                    and prev.get("data_class") == data_class
                    and (out_dir / str(prev.get("name"))).exists()):
                stats["coordinator_skipped"] += 1
                warnings += int(prev.get("secret_hits") or 0)
                continue
            try:
                steps = _records._claude_steps(f)
                ts_values = [t for t in (_records._iso_local(s.get("ts"))
                                         for s in steps)
                             if t is not None]
                record = {"kind": "coordinator", "session_id": f.stem,
                          "file": rel, "data_class": data_class,
                          "started": min(ts_values).isoformat()
                          if ts_values else None,
                          "ended": max(ts_values).isoformat()
                          if ts_values else None,
                          "source_size": size, "source_mtime": mtime,
                          "steps": steps, "gaps": []}
            except Exception as exc:                            # noqa: BLE001
                stats["errors"] += 1
                record = {"kind": "coordinator", "session_id": f.stem,
                          "file": rel, "data_class": data_class,
                          "source_size": size, "source_mtime": mtime,
                          "steps": [], "gaps": [f"harvest error: {exc}"]}
            hits = _records._secret_hits(record)
            warnings += hits
            try:
                name = _stage_file(out_dir, key,
                                   f"{COORDINATOR_DIR}/{_safe_relpath(rel)}.jsonl.gz",
                                   record, manifest, stats, coordinator=True)
                if not record["gaps"]:
                    sources[key] = {"size": size, "mtime": mtime, "name": name,
                                    "data_class": data_class, "secret_hits": hits}
            except Exception:                                   # noqa: BLE001
                stats["errors"] += 1

    pairs = _records._pairs(rows)
    _write_pairs(out_dir / PAIRS_FILE, pairs)

    now = now or datetime.now().astimezone()
    n_attempt = len([f for f in out_dir.glob("*.jsonl.gz")])
    n_coord = len(list((out_dir / COORDINATOR_DIR).rglob("*.jsonl.gz"))) \
        if (out_dir / COORDINATOR_DIR).is_dir() else 0
    bytes_total = sum(f.stat().st_size for f in out_dir.rglob("*")
                      if f.is_file() and f.name != MANIFEST)
    oldest = min(mtimes) if mtimes else None
    manifest.update({
        "version": 1,
        "updated": now.isoformat(timespec="seconds"),
        "attempt_records": n_attempt,
        "coordinator_records": n_coord,
        "pairs": len(pairs),
        "bytes_total": bytes_total,
        "oldest_transcript_mtime": (
            datetime.fromtimestamp(oldest).isoformat(timespec="seconds")
            if oldest is not None else None),
        "secret_pattern_warnings": warnings,
        "last_run": {"at": now.isoformat(timespec="seconds"),
                     **{**stats, "deferred": deferred}},
    })
    (out_dir / MANIFEST).write_text(
        json.dumps(manifest, indent=2, sort_keys=True, default=str) + "\n",
        encoding="utf-8")
    return manifest


# ---- the nightly gate + entry points -------------------------------------------


def _marker_path(state_dir) -> Path:
    return Path(state_dir) / "evals" / _MARKER


def due(settings, now) -> bool:
    """Once-per-day gate, board.due's shape minus the time-of-day knob - the
    harvest runs at the first tick of a new day (the transcripts it protects
    can be deleted at any hour, so earlier is strictly better)."""
    try:
        return _marker_path(settings.state_dir).read_text(
            encoding="utf-8").strip() != now.strftime("%Y-%m-%d")
    except OSError:
        return True


def mark_done(settings, now) -> None:
    m = _marker_path(settings.state_dir)
    m.parent.mkdir(parents=True, exist_ok=True)
    m.write_text(now.strftime("%Y-%m-%d"), encoding="utf-8")


def run(settings, now=None, *, deadline=None, clock=time.monotonic) -> dict:
    """The tick's nightly pass: the same full harvest `eval harvest-runs`
    runs, driven off the install's settings (`deadline`: the tick's bound)."""
    return harvest(settings.workspace, Path(settings.state_dir),
                   silver.default_seams(), projects_roots=claude_roots(settings),
                   now=now, install=getattr(settings, "name", None),
                   deadline=deadline, clock=clock)


def oldest_transcript_mtime(settings, roots=None) -> float | None:
    """Oldest mtime (epoch seconds) across every transcript under roots -
    [budget] claude_roots by default. The doctor retention check's horizon
    probe; it passes an explicit root list when its settings path is an
    injected test seam (the seam's parent stands in for ~/.claude)."""
    oldest = None
    for root in (claude_roots(settings) if roots is None else roots):
        try:
            for f in root.rglob("*.jsonl"):
                try:
                    m = f.stat().st_mtime
                except OSError:
                    continue
                oldest = m if oldest is None else min(oldest, m)
        except OSError:
            continue
    return oldest


def main(args) -> int:
    from agentflow_loop import eval_run
    settings = eval_run._settings()
    state_dir = Path(settings.state_dir) if settings is not None else \
        eval_run._state_dir()
    manifest = harvest(scorecard.workspace(getattr(args, "workspace", None)),
                       state_dir, silver.default_seams(),
                       since=getattr(args, "since", None),
                       projects_roots=(claude_roots(settings)
                                       if settings is not None else None),
                       install=getattr(settings, "name", None))
    r = manifest["last_run"]
    out_dir = state_dir / STAGING
    print(f"harvest: {r['written']} attempt record(s) written, "
          f"{r['skipped']} unchanged; "
          f"{r['coordinator_written']} coordinator record(s) written, "
          f"{r['coordinator_skipped']} unchanged; "
          f"{manifest['pairs']} pair(s); "
          f"{manifest['secret_pattern_warnings']} secret-pattern warning(s)"
          + (f"; {r['errors']} error(s)" if r["errors"] else "")
          + f" -> {out_dir}")
    return 0
