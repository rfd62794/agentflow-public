"""One heavy start at a time: the `state_dir/heavy-lease.json` lease file.

A heavy start is a verify suite or a Devin launch - each can take GB of RAM the
moment it begins, and on 2026-11-08 a verify worker spawned at 1.4 GB free took
the laptop's full test run down with it. The lease serializes those starts per
install: whoever holds it may be running something heavy; everyone else waits a
pass. It is deliberately a plain file, not a QueueLock - the lane lock already
serializes verify runs, and the lease answers the different question "is a
heavy thing in flight" across verify and dispatch.

Written atomically (temp file + os.replace, the pulse._save_seen pattern) so a
reader never sees a torn record. Every probe (clock, pid check) is injected, so
tests run on fakes; a dead pid with no live settle window is stale, so a
crashed verify never wedges the gate.

Two files, one per kind, since 2026-11-14: `heavy-lease.json` for a verify
suite, `heavy-lease-devin.json` for a Devin launch. A verify lease only needs
to cover a suite's START - once a suite has run past the warm window its RAM
is already inside the free-RAM reading heavy_gate's floor enforces, so a
Devin launch is admitted beside it into its own file and the running verify's
record is never overwritten. Verify-versus-verify exclusion and the Devin
settle window are unchanged.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

FILE_NAME = "heavy-lease.json"
DEVIN_FILE_NAME = "heavy-lease-devin.json"
GUARD_NAME = "heavy-lease.lock"
GUARD_STALE_S = 10.0        # a guard file older than this was left by a crash
GUARD_WAIT_S = 2.0          # how long a taker waits for a live guard


def _path(state_dir, kind="verify") -> Path:
    return Path(state_dir) / (DEVIN_FILE_NAME if kind == "devin" else FILE_NAME)


def _read(state_dir, kind="verify") -> dict | None:
    try:
        data = json.loads(_path(state_dir, kind).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def read(state_dir) -> dict | None:
    """The verify lease record, or None on a missing/corrupt file."""
    return _read(state_dir, "verify")


def read_devin(state_dir) -> dict | None:
    """The Devin lease record, or None on a missing/corrupt file - the second
    lease file, so a launch admitted beside a warm verify leaves the verify
    record readable here and in read() alike."""
    return _read(state_dir, "devin")


def _write(state_dir, lease: dict) -> None:
    path = _path(state_dir, str(lease.get("kind") or "verify"))
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".heavy-lease-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(lease, handle)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def live(lease, now, pid_alive, ttl_s) -> bool:
    """True while the lease still names a heavy start in flight: younger than
    `ttl_s`, and either inside its settle window or its pid is alive. A dead
    pid with no live settle window is stale - a crashed run never wedges it."""
    if not isinstance(lease, dict):
        return False
    try:
        if now - float(lease.get("since", 0)) >= float(ttl_s):
            return False
    except (TypeError, ValueError):
        return False
    settle = lease.get("settle_until")
    try:
        if settle is not None and float(settle) > now:
            return True
    except (TypeError, ValueError):
        pass
    if lease.get("kind") == "devin":
        return False            # a Devin lease is settle-only: its caller's pid
                                # (the dispatcher) says nothing about the launch
    try:
        return bool(pid_alive(int(lease.get("pid") or 0)))
    except Exception:                                           # noqa: BLE001
        return False                        # an unprovable pid reads as dead


@contextmanager
def _guard(state_dir):
    """A short O_EXCL lock file around the read-check-write of a take, so two
    processes cannot both see "free". Yields True when held, False when it
    could not be taken in GUARD_WAIT_S (the taker then refuses - the safe
    direction). A guard older than GUARD_STALE_S was left by a crash and is
    removed, so a dead taker never wedges the gate."""
    path = Path(state_dir) / GUARD_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + GUARD_WAIT_S
    held = False
    while True:
        try:
            os.close(os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            held = True
            break
        except FileExistsError:
            try:
                if time.time() - path.stat().st_mtime > GUARD_STALE_S:
                    path.unlink()
            except OSError:
                pass                # vanished, or cannot be removed: fall through
        except OSError:
            break
        # Every path reaches here: the deadline bounds the loop and the sleep
        # stops a guard that cannot be removed from busy-spinning.
        if time.monotonic() >= deadline:
            break
        time.sleep(0.02)
    try:
        yield held
    finally:
        if held:
            try:
                path.unlink()
            except OSError:
                pass


def _cold(lease, now, warm_s) -> bool:
    """A live verify lease still inside its start window: `warm_s` unset or
    non-positive means it never warms (the old whole-run block, one config
    line away); an unreadable `since` reads cold."""
    try:
        warm = float(warm_s)
    except (TypeError, ValueError):
        return True
    if warm <= 0:
        return True
    try:
        return float(now) - float(lease.get("since")) < warm
    except (TypeError, ValueError, AttributeError):
        return True


def describe(lease, now, warm_s=None) -> str:
    """The hold reason's age clause: `"{kind} start in progress"` while the
    lease is inside its start window (age under `warm_s`, `warm_s` unset, or
    an unreadable `since`); otherwise `"{kind} running {minutes} min"`, so a
    long hold names how long the holder has been at it."""
    kind = lease.get("kind") if isinstance(lease, dict) else None
    kind = kind or "heavy"
    try:
        age = float(now) - float(lease.get("since"))
    except (TypeError, ValueError, AttributeError):
        age = None
    if age is None or warm_s is None or age < float(warm_s):
        return f"{kind} start in progress"
    return f"{kind} running {int(age // 60)} min"


def acquire(state_dir, holder, kind, pid, now, pid_alive, ttl_s,
            settle_s=None, warm_s=None) -> bool:
    """Take the lease as `holder`, in `kind`'s file. A verify start is refused
    while a live verify lease names another holder or a Devin lease is inside
    its settle window - unchanged. A Devin start is refused while a live
    Devin lease names another holder, or while a live verify lease is still
    cold (`warm_s` unset, or the lease younger than `warm_s`); a warm verify
    lease does not block a launch - heavy_gate's free-RAM floor already
    measures the running suite's footprint. A refused take writes nothing;
    an accepted one writes only its own kind's file, so a launch beside a
    running verify never overwrites the verify record. The take is atomic
    (_guard). `holder` is a per-start identity (heavy_gate builds
    kind:name:pid:token), so a live lease excludes every other start. For
    `kind="devin"` the caller passes `settle_s` - the launch's RAM lands
    while the lease is still warm even after the dispatcher exits."""
    with _guard(state_dir) as held:
        if not held:
            return False
        verify_rec = read(state_dir)
        devin_rec = read_devin(state_dir)
        if live(verify_rec, now, pid_alive, ttl_s) \
                and verify_rec.get("holder") != holder:
            if kind != "devin" or _cold(verify_rec, now, warm_s):
                return False
        if live(devin_rec, now, pid_alive, ttl_s) \
                and devin_rec.get("holder") != holder:
            return False
        _write(state_dir, {
            "holder": holder, "kind": kind, "pid": int(pid), "since": float(now),
            "settle_until": (float(now) + float(settle_s)) if settle_s else None})
        return True


def release(state_dir, holder) -> None:
    """Drop the lease `holder` took - only the exact recorded holder may, so a
    slow pass can never free a newer start's lease, and releasing one kind
    never touches the other kind's file. An empty holder (a pass that took no
    lease) releases nothing."""
    if not holder:
        return
    # The guard is required, not best effort: without it the read->holder-check
    # ->unlink below is non-atomic, and an acquirer landing its _write between
    # the read() and unlink() would have its fresh lease deleted (two heavy
    # starts). A skipped release self-heals - the stale lease expires via
    # ttl/pid.
    with _guard(state_dir) as held:
        if not held:
            return
        for kind in ("verify", "devin"):
            current = _read(state_dir, kind)
            if isinstance(current, dict) and current.get("holder") == holder:
                try:
                    _path(state_dir, kind).unlink()
                except OSError:
                    pass
