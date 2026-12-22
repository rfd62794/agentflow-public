"""Dispatch-pending markers: the file record that makes a dispatch survivable
under a pulse hard-stop (Dispatch_Atomic). begin() writes
<state_dir>/dispatch_pending/<repo>__<stem>.json, stage() rewrites it across
worktree -> provision -> launch -> recorded, commit() deletes it after
record_run. A kill before the post-launch claim leaves the row Approved and
this marker naming the stage it died in; rollback() writes the row back,
sweep() the same for stale markers a dead process never could, and
running_count() is the per-repo cap's measure - a bare row holds no slot.
"""

import json
from contextlib import suppress
from datetime import datetime
from pathlib import Path

from directive_queue_mcp import config, runner, scanner, store

STALE_AFTER_S = 600       # 2 * the pulse's flow-level budget
#: Stage-aware stale windows: worktree and provision can legally outlive the
#: default - one provision command alone may run runner.PROVISION_TIMEOUT
#: (600s) and a cold uv sync or a resync merge chains several. A marker parked
#: at those stages is working, not dead; every other stage keeps STALE_AFTER_S.
STALE_BY_STAGE = {"worktree": runner.PROVISION_TIMEOUT * 3,
                  "provision": runner.PROVISION_TIMEOUT * 3}
#: A marker's total-lifetime bound, measured from begin()'s "at": stage
#: restamps keep a progressing dispatch fresh, but past this the marker is
#: dead whatever stage it claims - a stuck setup still rolls back.
STALE_HARD_CEILING_S = 3600
#: A claimed-but-never-launched row's grace window: the claim's own stamp older
#: than this is what makes a phantom reapable - inside it a dispatch may still
#: be mid-setup (claim, worktree, provision, launch) and the row is real.
PHANTOM_GRACE_S = 900
PHANTOM_HINT = ("is In progress with no run - roll it back with "
                "set_directive_status Blocked -> Queued or wait for the sweep")


def _dir(state_dir) -> Path:
    return Path(state_dir or config.DISPATCH_LOG_DIR.parent) / "dispatch_pending"


def _key(m: dict) -> tuple:
    return (str(m.get("repo") or "").lower(), str(m.get("file") or "").lower())


def _markers(state_dir) -> list[dict]:
    """Pending markers on disk, each with its own Path under '_path'."""
    out = []
    for p in _dir(state_dir).glob("*.json") if _dir(state_dir).is_dir() else ():
        with suppress(OSError, ValueError):
            out.append({**json.loads(p.read_text(encoding="utf-8")), "_path": p})
    return out


def _write(marker: dict) -> None:
    p = marker.get("_path")
    if p is not None:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({k: v for k, v in marker.items() if k != "_path"})
                     + "\n", encoding="utf-8")


def _drop(marker: dict) -> None:
    with suppress(Exception):
        marker["_path"].unlink(missing_ok=True)


def _fresh(marker: dict, now: datetime) -> bool:
    # Freshness runs from the newest stamp: begin's "at" or the last stage()'s
    # "staged_at" - a dispatch still provisioning (uv sync can run past
    # STALE_AFTER_S) is progressing, not dead. The window is stage-aware
    # (STALE_BY_STAGE), and the hard ceiling on total lifetime - restamps or
    # not - is what still rolls a truly stuck setup back.
    with suppress(TypeError, ValueError, KeyError):
        newest = max(datetime.fromisoformat(str(marker[k]))
                     for k in ("at", "staged_at") if marker.get(k))
        window = STALE_BY_STAGE.get(str(marker.get("stage") or ""), STALE_AFTER_S)
        if (now - newest).total_seconds() >= window:
            return False
        return (now - datetime.fromisoformat(str(marker["at"]))).total_seconds() \
            < STALE_HARD_CEILING_S
    return False


def _ours(state, agent_id: str) -> bool:
    """The row's newest -> In progress entry is this attempt's claim note."""
    for e in reversed(getattr(state, "log", ()) or ()):
        if "→ In progress" in str(e):
            return bool(agent_id) and f"agent_id={agent_id}" in str(e)
    return False


def _alive(marker: dict) -> bool:
    """The marker's own liveness: pid + proc_started captured at launch, judged
    through the shared run_alive seam - never a bare pid number."""
    pid = marker.get("pid")
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        from agentflow_loop.run_alive import run_alive
        return run_alive({"pid": pid, "proc_started": marker.get("proc_started")})
    except Exception:                                        # noqa: BLE001
        return False


def _rollback(marker: dict, reason: str, actor: str = "dispatcher") -> bool:
    # Unclaims one dead attempt: an In progress row returns to Approved only
    # when its claim is provably this attempt's (the note's agent_id) - never
    # a peer's or a hand claim, and never a worktree or a branch. A marker whose
    # own process still lives is kept untouched: the run is real, only
    # unrecorded - the row stays In progress and the marker keeps it counted.
    # True when the row itself was written; the marker is dropped either way.
    if _alive(marker):
        return False
    touched = False
    line = f"dispatch rolled back: {reason} (stage {marker.get('stage') or 'begin'})"
    with suppress(Exception):
        path = Path(str(marker["path"]))
        root = Path(str(marker.get("root") or config.WORKSPACE_ROOT / marker["repo"]))
        st = store.read_state(path)
        if st.status == "In progress" and _ours(st, str(marker.get("agent_id") or "")):
            store.update_status(path, root, "Approved", "In progress", actor, note=line)
            touched = True
        elif st.status == "Approved":
            store.append_log(path, root, line, actor)
            touched = True
    _drop(marker)
    return touched


class Txn:
    """One in-flight dispatch's marker; best-effort - it never gates the run."""

    def __init__(self, marker: dict, clock=datetime.now):
        self._m = marker
        self._clock = clock
        p = marker.get("_path")
        self._armed = p is not None and p.exists()       # begin() landed the file
        self._ended = False

    def revoked(self) -> bool:
        """True once a rollback or sweep dropped this attempt's marker: the row
        is back at Approved and this dispatch must not launch."""
        p = self._m.get("_path")
        return self._armed and not self._ended and p is not None and not p.exists()

    def stage(self, name: str, *, revive: bool = False, **fields) -> None:
        # A dropped marker is never recreated (a rolled-back dispatch would
        # otherwise launch on an Approved row); `revive` is for the post-launch
        # write, where a live pid makes the marker true again.
        with suppress(Exception):
            if self.revoked() and not revive:
                return
            self._m.update(fields, stage=name,
                           staged_at=self._clock().isoformat(timespec="seconds"))
            _write(self._m)

    def commit(self) -> None:
        self._ended = True
        _drop(self._m)

    def discard(self) -> None:
        self._ended = True
        _drop(self._m)

    def rollback(self, reason: str) -> bool: return _rollback(self._m, reason)


def begin(info, repo_root: Path, actor: str, *, branch=None,
          workdir=None, agent_id=None, now=None) -> Txn:
    """Open the marker for a dispatch about to set up its run."""
    # file and the marker's own filename carry the queue_name: two same-named
    # directives in different docs/directives/ subdirs get distinct keys and
    # marker files, so one's pending marker can never reap the other's run.
    name = scanner.queue_name(info.path)
    slug = Path(name.replace("/", "_")).stem
    marker = {"at": (now or datetime.now()).isoformat(timespec="seconds"),
              "repo": info.repo, "file": name, "path": str(info.path),
              "root": str(repo_root), "branch": str(branch or ""),
              "workdir": str(workdir or ""),
              "agent_id": str(agent_id or ""), "stage": "begin"}
    with suppress(Exception):
        marker["_path"] = _dir(None) / f"{info.repo}__{slug}.json"
        _write(marker)
    return Txn(marker)


def rollback_if_pending(state_dir, file: str, *,
                        reason: str = "dispatch interrupted") -> list[str]:
    """Roll back every pending marker naming `file` - a 'queue row <file>'
    hard-stop step names no repo, so all matching markers roll."""
    done = []
    for m in _markers(state_dir):
        if str(m.get("file")) == file and _rollback(m, reason):
            done.append(f"{m.get('repo')}/{file}")
    return done


def _own_stale_claim(state, install: str, now: datetime) -> str | None:
    """The newest '-> In progress' entry when it is THIS install's own
    dispatcher claim, older than PHANTOM_GRACE_S - the only claim a marker-less
    sweep may unroll. None otherwise: a peer install's synced claim names the
    peer (its run record lives on the peer, invisible here), a hand or
    interactive claim never reads 'dispatched <agent> on <install> in', and a
    claim still inside the grace window may legitimately be mid-setup."""
    for e in reversed(getattr(state, "log", ()) or ()):
        if "→ In progress" not in str(e):
            continue
        entry = str(e)
        if "dispatched " not in entry or f" on {install} in " not in entry:
            return None
        try:
            stamp = datetime.strptime(entry[:16], "%Y-%m-%d %H:%M")
        except (TypeError, ValueError):
            return None
        return entry if (now - stamp).total_seconds() >= PHANTOM_GRACE_S else None
    return None


def _reap_phantoms(directives, have: set, kept: set, now: datetime,
                   workspace) -> list[str]:
    """Roll back stale phantom claims - the marker-less residue a killed or
    timed-out dispatch leaves: In progress under this install's own claim
    (2026-10-12 Svc_Dashboard: the claim-push timeout died after commit, before
    launch, leaving 19 rows nothing could see). Same rules as the marker
    sweep: no run record, no live marker, provably this install's claim, and -
    because a reused worktree could outlive a vanished record - no branch cut
    for it yet. Unclaims to Approved so the next tick retries."""
    install = config.INSTALL_NAME or "unconfigured"
    out = []
    for d in directives or ():
        if getattr(d, "status", None) != "In progress" \
                or not getattr(d, "has_queue_block", False):
            continue
        key = (str(getattr(d, "repo", "")).lower(),
               scanner.queue_name(Path(str(getattr(d, "path", "")))).lower())
        if key in have or key in kept:
            continue
        try:
            path = Path(str(getattr(d, "path", "")))
            st = store.read_state(path)
        except Exception:                                        # noqa: BLE001
            continue
        if getattr(st, "status", None) != "In progress" \
                or _own_stale_claim(st, install, now) is None:
            continue
        root = workspace / str(getattr(d, "repo", ""))
        branch = getattr(st, "branch", None)
        if branch and store.branch_exists(root, branch):
            continue                    # a worktree was cut: this got further than a dead claim
        line = ("dispatch rolled back: stale claim never launched "
                f"(>{PHANTOM_GRACE_S // 60}m old, no run record, no worktree)")
        with suppress(Exception):
            if store.update_status(path, root, "Approved", "In progress",
                                   "dispatcher", note=line):
                out.append("/".join(key))
    return out


def sweep(state_dir, now: datetime | None = None, *, runs=None,
          workspace=None, directives=None) -> list[str]:
    """Roll back stale markers a dead dispatch left (past its stage's
    STALE_BY_STAGE window or the hard ceiling, row still In progress under
    this attempt's own claim, no run record for the
    file, no live process); every other stale marker is just deleted - its row
    moved on. A stale marker whose process still lives is kept: the run is
    real, only unrecorded. The marker-less half, _reap_phantoms, runs only
    when the caller names what to scan: `workspace` is scanned for directives,
    `directives` is used as-is. Neither given means marker sweep only - the
    workspace scan is the caller's choice, never a hidden real-workspace read
    (a test's settings.workspace is a tmp dir, which is the whole point)."""
    now = now or datetime.now()
    runs = runner.last_runs() if runs is None else runs
    have = {(str(r).lower(), str(f).lower()) for r, f in runs}
    done = []
    kept = set()
    for m in _markers(state_dir):
        if _fresh(m, now) or _alive(m):
            kept.add(_key(m))
            continue
        try:
            st = store.read_state(Path(str(m["path"]))) if m.get("path") else None
        except Exception:                                        # noqa: BLE001
            st = None
        if getattr(st, "status", None) == "In progress" \
                and _ours(st, str(m.get("agent_id") or "")) and _key(m) not in have \
                and _rollback(m, "stale dispatch marker"):
            done.append("/".join(_key(m)))
        else:
            _drop(m)
    if directives is None and workspace is not None:
        try:
            # Imported lazily like every queue-side consumer: the marker half
            # above never needs a workspace scan and must not pay for one.
            from directive_queue_mcp import scanner
            directives = scanner.scan_workspace(workspace)
        except Exception:                                        # noqa: BLE001
            directives = ()
    ws = Path(workspace) if workspace is not None else config.WORKSPACE_ROOT
    try:
        done += _reap_phantoms(directives, have, kept, now, ws)
    except Exception:                                            # noqa: BLE001
        pass                     # the phantom reap is best-effort; markers reaped stand
    return done


def running_count(repo: str, state_dir, runs: dict,
                  now: datetime | None = None) -> int:
    """Slots <repo> occupies on this install: one per live run record or fresh
    pending marker - never a bare In progress row. `runs` is the caller's
    live-run map keyed (repo, file)."""
    files = {str(f).lower() for r, f in runs if str(r).lower() == repo.lower()}
    files |= {k[1] for m in _markers(state_dir)
              if (k := _key(m))[0] == repo.lower() and _fresh(m, now or datetime.now())}
    files.discard("")
    return len(files)


def phantoms(directives, records: dict, state_dir) -> list[str]:
    """'<repo>/<file>' per In progress queue row with no run record and no
    pending marker - in-flight and sweep-owned rows never appear."""
    marked = {_key(m) for m in _markers(state_dir)}
    have = {(str(r).lower(), str(f).lower()) for r, f in records}
    keys = ((str(getattr(d, "repo", "")).lower(),
             scanner.queue_name(Path(str(getattr(d, "path", "")))).lower())
            for d in directives
            if getattr(d, "status", None) == "In progress"
            and getattr(d, "has_queue_block", False))
    return sorted("/".join(k) for k in keys if k not in have and k not in marked)
