"""OpenCode lane owner controls: config, pause marker, lock, counters, doctor rows.

State lives under `<state_dir>/opencode/`: `lane.paused` (marker file),
`lane.lock` (pid + timestamp), `lane-state.json` (last pass, reject streak,
alert flag). The lane's own ledger rows (written by the lane step, never by the
launcher) carry `lane: true` and a `lane:<slug>` task; only those are counted
toward the daily cap. Reversal: `agentflow opencode lane pause` stops it at once;
`[opencode.lane] enabled = false` turns it off; open lane PRs are closed by hand;
a merged lane test file reverts with `git revert` of its PR.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime
from pathlib import Path

from agentflow_loop import opencode_agent
from agentflow_loop.opencode_lane_plan import lane_limits

DEFAULTS = {"enabled": False, "rung": 1, "owner_decision": "", "max_open_lane_prs": 3,
            "cpu_max_percent": 70.0, "reject_pause_after": 3, "batch_size": 1}
PREFIX = "opencode lane:"


def _num(value, default, lo, hi):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return max(lo, min(hi, value))


def lane_cfg(settings) -> dict:
    """The `[opencode.lane]` table with wrong types folded to the safe defaults.
    `allowed_repos` is copied from `[opencode]` (read only, never widened)."""
    oc = getattr(settings, "opencode", None)
    oc = oc if isinstance(oc, dict) else {}
    raw = oc.get("lane") if isinstance(oc.get("lane"), dict) else {}
    cfg = dict(raw)
    cfg["allowed_repos"] = opencode_agent.normalise_config(oc)["allowed_repos"]
    od = raw.get("owner_decision")
    cfg.update({
        "enabled": raw.get("enabled") is True,
        "rung": int(_num(raw.get("rung"), DEFAULTS["rung"], 1, 9)),
        "owner_decision": od.strip() if isinstance(od, str) else "",
        "max_open_lane_prs": int(_num(raw.get("max_open_lane_prs"),
                                      DEFAULTS["max_open_lane_prs"], 0, 20)),
        "cpu_max_percent": float(_num(raw.get("cpu_max_percent"),
                                      DEFAULTS["cpu_max_percent"], 1, 100)),
        "reject_pause_after": int(_num(raw.get("reject_pause_after"),
                                       DEFAULTS["reject_pause_after"], 1, 20)),
        "batch_size": 1,    # bundling is not built yet: one file per PR (Q2 default)
    })
    cfg.update({k: v for k, v in lane_limits(cfg).items() if k != "protected_globs"})
    cfg["protected_globs"] = list(raw.get("protected_globs") or []) \
        if isinstance(raw.get("protected_globs"), list) else []
    return cfg


def effective_rung(cfg: dict) -> int:
    """Rung above 3 needs `owner_decision` naming the decision row, else it is 3."""
    rung = cfg.get("rung", 1)
    return rung if rung <= 3 or cfg.get("owner_decision") else 3


def folder(state_dir) -> Path:
    return Path(state_dir) / "opencode"


def pause_path(state_dir) -> Path:
    return folder(state_dir) / "lane.paused"


def is_paused(state_dir) -> bool:
    return pause_path(state_dir).exists()


def pause(state_dir, why: str = "owner") -> None:
    """Write the pause marker. Pause is COOPERATIVE: new passes refuse at once, and a
    running child checks the marker between phases (before each git/gh/pytest/launcher
    call) and stops at the next boundary; it does not kill a call already in flight
    (the launcher's own timeout and the wall-clock guard bound that call)."""
    pause_path(state_dir).parent.mkdir(parents=True, exist_ok=True)
    pause_path(state_dir).write_text(f"{why}\n", encoding="utf-8")


def resume(state_dir) -> None:
    pause_path(state_dir).unlink(missing_ok=True)
    save_state(state_dir, {**load_state(state_dir), "rejects": 0, "alerted": False})


# One lane pass is bounded by the step's own wall-clock guard (WALL_CLOCK_CAP_S); a lock
# older than that plus slack is stale whatever its pid says (pid reuse, no psutil).
WALL_CLOCK_CAP_S = 2700
LOCK_MAX_AGE_S = WALL_CLOCK_CAP_S + 300
PID_REUSE_SLACK_S = 5
SPAWN_MIN_INTERVAL_S = 300       # pulse spawns the detached child at most this often
PR_COUNT_TTL_S = 600             # the pulse pre-check calls gh at most this often


def _psutil():
    try:
        import psutil
        return psutil
    except Exception:                                                    # noqa: BLE001
        return None


def pid_state(pid, lock_ts=None):
    """True alive, False dead (or the pid was reused after the lock was written),
    None when this host cannot tell (no psutil)."""
    ps = _psutil()
    if ps is None:
        return None
    try:
        pid = int(pid)
        if not ps.pid_exists(pid):
            return False
        if lock_ts is not None and ps.Process(pid).create_time() > float(lock_ts) + PID_REUSE_SLACK_S:
            return False         # the pid now belongs to a process born after the lock
    except Exception:                                                    # noqa: BLE001
        return None
    return True


def boot_time():
    ps = _psutil()
    try:
        return float(ps.boot_time()) if ps else None
    except Exception:                                                    # noqa: BLE001
        return None


def lock_is_stale(held, now_ts: float, pid_alive=None) -> bool:
    """Is a parsed lock document recoverable? Stale when it is unreadable, older than
    LOCK_MAX_AGE_S, written before the last boot, or its pid is dead / reused. Without
    psutil a pid is NOT assumed alive: only the age bound can then free the lock.
    `pid_alive(pid)` is the injectable seam (a plain bool answer)."""
    try:
        ts, pid = float(held.get("ts")), held.get("pid")
    except (TypeError, ValueError, AttributeError):
        return True
    if now_ts - ts > LOCK_MAX_AGE_S:
        return True
    boot = boot_time()
    if boot is not None and ts < boot:
        return True                                  # the lock predates this boot
    state = pid_alive(pid) if pid_alive else pid_state(pid, ts)
    return state is False


def lock_state(state_dir, now_ts: float, pid_alive=None) -> str:
    """'free' (no lock), 'held' (live child) or 'stale' (recoverable by acquire_lock)."""
    path = folder(state_dir) / "lane.lock"
    if not path.exists():
        return "free"
    try:
        held = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        held = None
        age = _age(path)
        if age is not None and age < LOCK_GRACE_S:
            return "held"                 # an unreadable lock this young is being written
    return "stale" if lock_is_stale(held, now_ts, pid_alive) else "held"


_TOKENS: dict = {}            # lock path -> the token THIS process wrote (release checks it)
_WARNED: set = set()          # release-by-non-owner is logged once per path
STALE_SWEEP_S = 300           # leftover `.stale-*` / `.new-*` / `.takeover.dead-*` are swept
TAKEOVER_TTL_S = 30           # a takeover mutex older than this belongs to a crashed taker
LOCK_GRACE_S = 5              # an unreadable lock younger than this is being written: HELD


def _read_doc(path):
    """(raw text, parsed dict or None); (None, None) when the file is gone or unreadable."""
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None, None
    try:
        doc = json.loads(raw)
    except ValueError:
        return raw, None
    return raw, doc if isinstance(doc, dict) else None


def _age(path):
    """Seconds since the file was last written, or None when it is gone."""
    try:
        return time.time() - path.stat().st_mtime
    except OSError:
        return None


def _unlink(path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def _sweep_stale(path) -> None:
    """Remove orphans (a crash after a rename or before a link) older than STALE_SWEEP_S."""
    try:
        for pattern in (".stale-*", ".new-*", ".takeover.dead-*"):
            for leftover in path.parent.glob(path.name + pattern):
                age = _age(leftover)
                if age is not None and age > STALE_SWEEP_S:
                    _unlink(leftover)
    except OSError:
        pass


def _create_exclusive(path, doc: dict) -> bool:
    """Exclusive create with the COMPLETE document: write a private file, then hard-link it
    to `path` (atomic, fails if `path` exists), so no reader ever sees a half-written lock.
    Without hard links, `os.rename` of the finished file (it refuses an existing target on
    Windows); only where neither is exclusive does open('x') run, and a half-written lock
    there is read as HELD for LOCK_GRACE_S. Never raises."""
    import secrets
    tmp = path.with_name(f"{path.name}.new-{os.getpid()}-{secrets.token_hex(4)}")
    try:
        tmp.write_text(json.dumps(doc), encoding="utf-8")
        try:
            os.link(tmp, path)
            return True
        except (FileExistsError, PermissionError):
            return False                         # the other acquirer won, back off
        except OSError as exc:
            if getattr(exc, "winerror", None) in (5, 32, 80, 183):
                return False
        if os.name == "nt":
            try:
                os.rename(tmp, path)             # atomic and exclusive on Windows
                return True
            except OSError:
                return False
        try:
            with open(path, "x", encoding="utf-8") as handle:
                json.dump(doc, handle)
            return True
        except OSError:
            return False
    except OSError:
        return False
    finally:
        _unlink(tmp)


def _take_mutex(path):
    """Exclusive-create `lane.lock.takeover` (O_EXCL): only its holder may rename a lock
    aside. Returns the holder token, or None when another taker holds it. A mutex older
    than TAKEOVER_TTL_S (a crashed taker) is moved aside and retried once."""
    import secrets
    mutex = path.with_name(path.name + ".takeover")
    token = secrets.token_hex(8)
    for _ in range(2):
        try:
            fd = os.open(str(mutex), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            pass
        except OSError:
            return None
        else:
            try:
                os.write(fd, json.dumps({"pid": os.getpid(), "token": token}).encode("utf-8"))
            finally:
                os.close(fd)
            return token
        age = _age(mutex)
        if age is None:
            continue                              # vanished meanwhile: retry the create
        if age <= TAKEOVER_TTL_S:
            return None                           # a live taker holds it: back off
        dead = mutex.with_name(f"{mutex.name}.dead-{os.getpid()}-{secrets.token_hex(4)}")
        try:
            os.rename(mutex, dead)
        except OSError:
            return None
        again = _age(dead)
        if again is not None and again <= TAKEOVER_TTL_S:      # a FRESH mutex was moved
            try:
                os.link(dead, mutex)
            except OSError:
                pass
            _unlink(dead)
            return None
        _unlink(dead)
    return None


def _release_mutex(path, token) -> None:
    mutex = path.with_name(path.name + ".takeover")
    _raw, doc = _read_doc(mutex)
    if doc is not None and doc.get("token") == token:
        _unlink(mutex)


def _restore(moved, path) -> None:
    """Put a lock that was moved aside by mistake back, never over an existing lock."""
    try:
        os.link(moved, path)
    except OSError:
        try:
            if not path.exists():
                os.rename(moved, path)
                return
        except OSError:
            return
    _unlink(moved)


def _take_over(path, raw, now_ts, pid_alive) -> str:
    """Under the mutex: re-read, re-judge, rename the stale lock aside and confirm it is the
    document that was judged. 'free' = the path is now empty and ours to create, 'lost' =
    somebody else holds or replaced it."""
    import secrets
    raw2, held2 = _read_doc(path)
    if raw2 is None:
        return "free" if not path.exists() else "lost"
    if raw2 != raw or not lock_is_stale(held2, now_ts, pid_alive):
        return "lost"                             # changed since we judged it
    mine = path.with_name(f"{path.name}.stale-{os.getpid()}-{secrets.token_hex(4)}")
    for attempt in range(3):                      # a reader may hold the file for a moment
        try:
            os.rename(path, mine)
            break
        except FileNotFoundError:
            return "free"
        except OSError:                           # PermissionError, winerror 5/32, ...
            time.sleep(0.05 * (attempt + 1))
    else:
        return "free" if not path.exists() else "lost"
    got, _doc = _read_doc(mine)
    if got != raw:                                # a fresh lock was moved: give it back
        _restore(mine, path)
        return "lost"
    _unlink(mine)
    return "free"


def acquire_lock(state_dir, now_ts: float, pid: int, pid_alive=None) -> bool:
    """Take `lane.lock` ({pid, ts, token, pid_created}). A stale lock (see `lock_is_stale`)
    is taken over under the `lane.lock.takeover` mutex (exclusive create, bounded TTL, token):
    only the mutex holder renames a lock aside, it re-reads and re-judges the lock first,
    and after the rename it confirms the moved file is the stale document it judged (else it
    gives the fresh lock back and backs off). An unreadable lock younger than LOCK_GRACE_S
    is HELD (it is being written). Every Windows lock or permission error means "lost the
    race": return False, never raise."""
    import secrets
    path = folder(state_dir) / "lane.lock"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        _sweep_stale(path)
    except OSError:
        return False
    token = secrets.token_hex(16)
    created = None
    ps = _psutil()
    if ps is not None:
        try:
            created = float(ps.Process(int(pid)).create_time())
        except Exception:                                                # noqa: BLE001
            created = None
    doc = {"pid": pid, "ts": now_ts, "token": token, "pid_created": created}
    for _ in range(3):
        if _create_exclusive(path, doc):
            _TOKENS[str(path)] = token
            return True
        raw, held = _read_doc(path)
        if raw is None:
            if not path.exists():
                continue                              # freed meanwhile: just try again
            return False                              # unreadable right now (sharing): back off
        age = _age(path)
        if held is None and age is not None and age < LOCK_GRACE_S:
            return False                              # half-written: HELD, not stale
        if not lock_is_stale(held, now_ts, pid_alive):
            return False
        mutex = _take_mutex(path)
        if mutex is None:
            return False                              # another taker is at work
        try:
            if _take_over(path, raw, now_ts, pid_alive) != "free":
                return False
            if _create_exclusive(path, doc):
                _TOKENS[str(path)] = token
                return True
            return False                              # a plain acquirer created it first
        finally:
            _release_mutex(path, mutex)
    return False


def release_lock(state_dir, token=None) -> None:
    """Remove `lane.lock` only when it carries THIS holder's token. A non-owner (or a
    holder whose lock was taken over as stale) is a no-op, logged once. The check and the
    unlink run under the takeover mutex when it is free (a short bounded wait)."""
    path = folder(state_dir) / "lane.lock"
    key = str(path)
    want = token or _TOKENS.get(key)
    mutex = None
    for _ in range(5):
        mutex = _take_mutex(path)
        if mutex is not None:
            break
        time.sleep(0.05)
    try:
        _raw, doc = _read_doc(path)
        if doc is None:
            _TOKENS.pop(key, None)
            return
        if not want or doc.get("token") != want:
            if key not in _WARNED:
                _WARNED.add(key)
                import logging
                logging.getLogger(__name__).warning(
                    "opencode lane: release_lock ignored, %s is held by another owner", path)
            return
        _TOKENS.pop(key, None)
        _unlink(path)
    finally:
        if mutex is not None:
            _release_mutex(path, mutex)


def cached_open_prs(state_dir, now_ts: float):
    """The open lane PR count when it was read within PR_COUNT_TTL_S, else None."""
    st = load_state(state_dir)
    try:
        if now_ts - float(st.get("open_prs_ts")) <= PR_COUNT_TTL_S and st.get("open_prs") is not None:
            return int(st["open_prs"])
    except (TypeError, ValueError):
        pass
    return None


def remember_open_prs(state_dir, count: int, now_ts: float) -> None:
    save_state(state_dir, {**load_state(state_dir), "open_prs": count, "open_prs_ts": now_ts})


def spawn_due(state_dir, now_ts: float) -> bool:
    """False when a child was spawned less than SPAWN_MIN_INTERVAL_S ago."""
    try:
        return now_ts - float(load_state(state_dir).get("last_spawn_ts")) >= SPAWN_MIN_INTERVAL_S
    except (TypeError, ValueError):
        return True


def load_state(state_dir) -> dict:
    try:
        data = json.loads((folder(state_dir) / "lane-state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_state(state_dir, state: dict) -> None:
    try:
        folder(state_dir).mkdir(parents=True, exist_ok=True)
        (folder(state_dir) / "lane-state.json").write_text(json.dumps(state), encoding="utf-8")
    except OSError:
        pass


def read_lane_rows(settings) -> list[dict]:
    """Ledger rows the lane step itself wrote (agent opencode, lane true)."""
    try:
        lines = Path(settings.ledger_file).read_text(encoding="utf-8").splitlines()
    except (OSError, AttributeError):
        return []
    rows = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("agent") == "opencode" and row.get("lane") is True \
                and str(row.get("task", "")).startswith("lane:"):
            rows.append(row)
    return rows


RAN = ("accept", "reject", "fail")


def count_today(rows, now: datetime) -> int:
    day = now.strftime("%Y-%m-%d")
    return sum(1 for r in rows if r.get("outcome") in RAN and str(r.get("ts", ""))[:10] == day)


def reject_rate(rows, last: int = 20) -> str:
    ran = [r for r in rows if r.get("outcome") in RAN][-last:]
    bad = sum(1 for r in ran if r.get("outcome") != "accept")
    return f"{bad}/{len(ran)}"


def record_row(settings, slug: str, outcome: str, reason: str, output: str = "",
               extra: dict | None = None) -> None:
    """The lane's own ledger row: lengths and hashes only, never model text."""
    import hashlib
    from agentflow_loop import ledger
    entry = {"agent": "opencode", "lane": True, "task": "lane:" + slug[-15:].strip("-")  # <16 chars: longer reads as a token to the ledger scrub
             , "outcome": outcome,
             "reason": reason[:200], "output_len": len(output),
             "output_sha256": hashlib.sha256(output.encode("utf-8")).hexdigest(),
             "cost_basis": "subscription-flat", **(extra or {})}
    try:
        ledger.LocalLedger(settings).record(entry)
    except Exception:                                                    # noqa: BLE001
        pass


def checks(settings, now: datetime, *, open_prs=None, usage_percent=None) -> list[tuple[bool, str]]:
    """The doctor rows: enabled/paused, last pass, tasks today vs cap, reject rate,
    open PRs vs cap, usage%. Never red just for being off."""
    cfg = lane_cfg(settings)
    state_dir = getattr(settings, "state_dir", None)
    if not cfg["enabled"]:
        return [(True, f"{PREFIX} disabled ([opencode.lane] enabled = false)")]
    paused = bool(state_dir) and is_paused(state_dir)
    rows = read_lane_rows(settings)
    state = load_state(state_dir) if state_dir else {}
    open_prs = state.get("open_prs") if open_prs is None else open_prs
    usage_percent = state.get("usage") if usage_percent is None else usage_percent
    prs = "unknown" if open_prs is None else str(open_prs)
    usage = "unknown" if usage_percent is None else f"{float(usage_percent):g}%"
    text = (f"{PREFIX} enabled, {'PAUSED' if paused else 'running'}, rung "
            f"{effective_rung(cfg)}, last pass {state.get('last_pass') or 'never'}, tasks "
            f"today {count_today(rows, now)}/{cfg['per_day']}, reject rate "
            f"{reject_rate(rows)}, open PRs {prs}/{cfg['max_open_lane_prs']}, usage {usage}")
    return [(not paused, text)]
