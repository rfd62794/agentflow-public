"""POST /claim's lease store: `<state_dir>/claims.json`.

A small map keyed by "kind:key" -> {kind, key, holder, ttl_s, claimed_at,
expires_at} (epoch seconds), atomically rewritten on every mutation. Expired
entries are dropped on every read, so the file is self-cleaning: nothing ever
has to sweep it. The leases are advisory and same-install only - mutual
exclusion across installs stays on the git-plane remote vote; an unreadable or
corrupt file reads as empty rather than blocking on its own bookkeeping.

(Not agentflow_loop.claims: that module is `agentflow claim`/`done`, the
STATUS.md In-flight table - a different, git-plane claim mechanism.)
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

CLAIMS_FILE = "claims.json"
DEFAULT_TTL_S = 300
MAX_TTL_S = 3600
# `agentflow claim-draft` records draft:<file> leases measured in hours (default
# 6 h) - drafting outlives the 1 h cap the server's other lease kinds keep. The
# server's clamp applies DRAFT_MAX_TTL_S to this kind only.
DRAFT_KIND = "draft"
DRAFT_MAX_TTL_S = 48 * 3600

def clamp_ttl(ttl_s, *, cap: int = MAX_TTL_S) -> int:
    """One TTL clamp for every claims.json writer: a missing or non-numeric
    value means DEFAULT_TTL_S; the granted lifetime is [1, cap] seconds (the
    server's draft kind passes DRAFT_MAX_TTL_S - drafting legitimately outlives
    the 1 h ceiling the entity and review leases keep)."""
    try:
        ttl = int(ttl_s)
    except (TypeError, ValueError):
        ttl = DEFAULT_TTL_S
    return min(max(ttl, 1), cap)


# Re-entrant so locked() can run load()'s expired-entry rewrite and the caller's
# save() without self-deadlocking.
_LOCK = threading.RLock()

# Cross-process exclusion for the same file: claims.json is shared between the
# lease HTTP server and separate `agentflow claim-draft`/`agentflow verify`
# CLI invocations, which a threading lock cannot serialize. The lock file is
# claimed with os.O_CREAT|os.O_EXCL - the same atomic-claim pattern
# directive_queue_mcp.store.QueueLock uses for the queue's git mutations - and
# records the holder's pid so a dead holder's lock is stolen rather than
# waited out forever.
LOCK_FILE = CLAIMS_FILE + ".lock"
FILE_LOCK_TIMEOUT_S = 60.0
FILE_LOCK_POLL_S = 0.05
# path -> (pid, thread ident, depth): the holder's own nested acquire takes a
# counted fast path (save() inside locked() takes the lock again); a different
# thread still serializes on the file itself.
_FILE_HELD: dict[Path, tuple[int, int, int]] = {}


def claims_path(state_dir: Path) -> Path:
    return Path(state_dir) / CLAIMS_FILE


def _lock_path(state_dir: Path) -> Path:
    return Path(state_dir) / LOCK_FILE


def _pid_alive(pid: int) -> bool:
    try:
        from directive_queue_mcp import runner
        return runner.pid_alive(pid)
    except Exception:                                   # noqa: BLE001
        return True            # cannot prove it dead - never steal


def _steal_stale(path: Path) -> bool:
    """True (and the stale lock removed) when the pid the lock names is dead.
    False - never fight a lock we cannot prove is dead - when the file is
    missing (a peer just released it), unreadable, or mid-write."""
    try:
        pid = int(path.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return False
    if _pid_alive(pid):
        return False
    try:
        path.unlink()
    except OSError:
        return False
    return True


@contextmanager
def file_locked(state_dir: Path, *, timeout: float = FILE_LOCK_TIMEOUT_S):
    """The claims.json cross-process lock: serialize a whole read-decide-write
    against other PROCESSES sharing this state_dir, exactly as _LOCK does for
    threads. locked() holds both; callers needing only the file exclusion can
    use this directly."""
    path = _lock_path(Path(state_dir))
    held = _FILE_HELD.get(path)
    if held and held[:2] == (os.getpid(), threading.get_ident()):
        _FILE_HELD[path] = (held[0], held[1], held[2] + 1)
        try:
            yield
        finally:
            depth = _FILE_HELD[path][2] - 1
            if depth:
                _FILE_HELD[path] = (held[0], held[1], depth)
            else:
                _FILE_HELD.pop(path, None)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    while True:
        try:
            fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            if _steal_stale(path):
                continue
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"claims lock {path} still held past {timeout}s")
            time.sleep(FILE_LOCK_POLL_S)
            continue
        except OSError:
            # a read-only or absent state_dir: degrade to the thread lock
            # rather than refuse every claim on bookkeeping
            yield
            return
        with os.fdopen(fd, "w", encoding="ascii") as handle:
            handle.write(str(os.getpid()))
        _FILE_HELD[path] = (os.getpid(), threading.get_ident(), 1)
        try:
            yield
        finally:
            _FILE_HELD.pop(path, None)
            try:
                path.unlink()
            except OSError:
                pass
        return


def load(state_dir: Path, *, now: float | None = None) -> dict:
    """The live claims keyed by "kind:key". Entries whose expires_at has passed
    are dropped - and the file rewritten without them when it shrank, so a stale
    claim never lingers on disk. Any read failure is an empty map."""
    now = time.time() if now is None else now
    path = claims_path(state_dir)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    out = live_entries(raw, now)
    if len(out) != len(raw):
        save(state_dir, out)
    return out


def live_entries(raw: dict, now: float) -> dict:
    """The unexpired entries of a raw claims map - load()'s own filter, pure (no
    read, no rewrite), so a read-only consumer (reboot_readiness) judges liveness
    by exactly the same `expires_at` rule and the two cannot drift."""
    out = {}
    for ck, entry in raw.items():
        if not isinstance(entry, dict):
            continue
        try:
            if float(entry.get("expires_at") or 0) <= now:
                continue
        except (TypeError, ValueError):
            continue
        out[ck] = entry
    return out


def save(state_dir: Path, claims: dict) -> bool:
    """Atomically rewrite claims.json; False on a filesystem failure, so a
    caller can answer 500 rather than pretend the lease was recorded."""
    state_dir = Path(state_dir)
    try:
        with _LOCK, file_locked(state_dir):
            state_dir.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=state_dir, suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(json.dumps(claims, indent=1, default=str) + "\n")
                os.replace(tmp, claims_path(state_dir))
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
    except OSError:
        return False
    return True


@contextmanager
def locked(state_dir: Path, *, now: float | None = None):
    """The live claims map under _LOCK for a whole load-decide-save.

    The server is a ThreadingHTTPServer, so a bare load() -> decide -> save()
    is a check-then-act race: two concurrent POST /claim for the same key could
    both be granted, or one claim could overwrite another's write. Mutate the
    yielded dict and call save() inside the block; _LOCK is re-entrant so the
    nested save() (and load()'s own expired-entry rewrite) is safe.

    file_locked() runs inside it too: a second PROCESS (a `claim-draft` CLI
    racing this server, say) shares claims.json and would otherwise race the
    same load-decide-save on the same file.
    """
    with _LOCK, file_locked(state_dir):
        yield load(state_dir, now=now)
