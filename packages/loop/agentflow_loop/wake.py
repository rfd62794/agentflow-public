"""The no-model event watcher that tells an overseer beat whether a model turn
is worth spending (Event_Wake_Overseers_Directive).

`agentflow wake watch` is a small foreground process - no model, stdlib only -
that polls the hub inbox for this install's mailbox names (the same list
`mail_beat.names` computes) and each configured peer's `GET /head`, and writes
`<state_dir>/wake.json` the moment anything new arrives. `agentflow wake check`
reads that file plus `wake_probe`'s quiet read of the digest's own sources
(the watcher's `wake-health.json` upgrades the wake file to a live signal when
one is healthy) and prints RUN or SKIP; SKIP is the rare answer and only
when every signal is quiet. `agentflow wake ack` clears reasons up to the seq
the beat saw, so a message that lands mid-beat keeps the file non-empty.

The wake file is a hint - kinds and ids, never message bodies. The mailbox
read inside the beat is still the source of truth, and anything unreadable
(wake file, health file, digest) means RUN, never SKIP.
"""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

# The "is the lock-holder dead" helpers — _utc/_parse/STALE_ROUNDS/
# watcher_healthy/_pid_alive/lock_alive — moved to wake_lock.py so this file
# stays under the 600-line ratchet; re-exported here for existing callers and
# tests (wake.watcher_healthy, wake._parse, ...).
from agentflow_loop.wake_lock import (  # noqa: F401
    STALE_ROUNDS, _parse, _pid_alive, _utc, lock_alive, watcher_healthy)

WAKE_FILE = "wake.json"
HEALTH_FILE = "wake-health.json"
PEERS_FILE = "wake-peers.json"        # last-seen peer fingerprints + events sig
CURSOR_DIR = "wake-mail"            # the watcher's own per-name cursors
CHECK_FILE = "wake-check.json"      # when `wake check` last answered RUN
LOCK_FILE = "wake-watch.lock"       # the single-instance guard: one watcher per state dir
DIGEST_FILE = "beat-digest.json"    # beat_digest's stored record (verdict key added there)
EVENTS_FILE = "peer-events.jsonl"   # peer_events.EVENTS_FILE; read by name only

MAX_REASONS = 500                   # the file is a hint, not a store - bound it

DEFAULT_MAIL_INTERVAL_S = 5.0       # hub poll when there is no server-side wait
DEFAULT_PEER_INTERVAL_S = 30.0
DEFAULT_FALLBACK_INTERVAL_S = 180.0
DEFAULT_MAX_BACKOFF_S = 120.0
DEFAULT_FORCE_EVERY_MIN = 30.0

_SKIP, _RUN = 10, 0                 # wake check's exit codes


def _cfg(settings) -> dict:
    block = getattr(settings, "wake", None)
    return block if isinstance(block, dict) else {}


def _num(cfg: dict, key: str, default: float) -> float:
    try:
        value = float(cfg.get(key))
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def _iso(now: datetime) -> str:
    return _utc(now).isoformat(timespec="seconds")


def _write_json(path: Path, data: dict) -> None:
    """tmp-then-replace, like mail_beat._save_json: a reader never sees half a file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def _json_at(path: Path) -> tuple[dict | None, str]:
    """(data, "") | (None, "missing") | (None, "corrupt") - the caller must not
    have to tell 'no file' (a quiet state) from 'a file that cannot be read'
    (fail toward RUN)."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, "missing"
    except (OSError, ValueError):
        return None, "corrupt"
    return (data, "") if isinstance(data, dict) else (None, "corrupt")


# --- wake.json: append-only hint merging, seq-bounded ack ---------------------


def wake_path(state_dir) -> Path:
    return Path(state_dir) / WAKE_FILE


def read_wake(state_dir) -> tuple[dict | None, str]:
    return _json_at(wake_path(state_dir))


def _int(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _reason_key(reason: dict) -> tuple:
    return (reason.get("kind"), reason.get("who"), reason.get("id"))


def write_wake(state_dir, reasons: list[dict], *, now: datetime) -> dict | None:
    """Merge `reasons` into the pending wake file under one bumped seq. Each new
    reason is stamped with the write's seq so `ack(seq)` can keep anything that
    arrived after the beat's read. A corrupt file is replaced, not fatal."""
    if not reasons:
        return None
    existing, _err = read_wake(state_dir)
    existing = existing or {}
    seq = _int(existing.get("seq")) + 1
    merged = [r for r in existing.get("reasons") or [] if isinstance(r, dict)]
    known = {_reason_key(r) for r in merged}
    for reason in reasons:
        key = _reason_key(reason)
        if key in known:
            continue
        known.add(key)
        merged.append({"kind": str(reason.get("kind") or "?"),
                       "who": str(reason.get("who") or "?"),
                       "id": reason.get("id"), "seq": seq})
    data = {"at": _iso(now), "reasons": merged[-MAX_REASONS:], "seq": seq}
    _write_json(wake_path(state_dir), data)
    return data


def ack(state_dir, seq: int) -> bool:
    """Drop reasons stamped at or before `seq` - the seq the beat read. Reasons
    that arrived after (a mid-beat message) keep the file non-empty. Returns
    True when a file remains."""
    data, _err = read_wake(state_dir)
    if not isinstance(data, dict):
        return False                                            # nothing to clear
    keep = [r for r in data.get("reasons") or []
            if isinstance(r, dict) and _int(r.get("seq")) > seq]
    if not keep:
        try:
            wake_path(state_dir).unlink(missing_ok=True)
        except OSError:
            pass
        return False
    data["reasons"] = keep
    _write_json(wake_path(state_dir), data)
    return True


# --- watcher health ------------------------------------------------------------


def health_path(state_dir) -> Path:
    return Path(state_dir) / HEALTH_FILE


def read_health(state_dir) -> tuple[dict | None, str]:
    return _json_at(health_path(state_dir))


def _write_health(state_dir, *, ok: bool, mode: str, last_error: str,
                  interval_s: float, now: datetime) -> None:
    _write_json(health_path(state_dir),
                {"ok": ok, "last_round": _iso(now), "mode": mode,
                 "last_error": last_error, "interval_s": interval_s})


# --- the stored digest verdict ---------------------------------------------------


def read_last_digest(state_dir) -> dict | None:
    """The verdict beat_digest last stored (`nothing_new` in beat-digest.json);
    None when the file is missing, corrupt or predates the verdict key. The
    loop treats None as RUN - a digest that never answered cannot quiet it."""
    data, _err = _json_at(Path(state_dir) / DIGEST_FILE)
    if not isinstance(data, dict) or not isinstance(data.get("nothing_new"), bool):
        return None
    return {"nothing_new": data["nothing_new"], "at": data.get("at")}


# --- wake check -------------------------------------------------------------------


def _stamp_run(state_dir, now: datetime) -> None:
    try:
        _write_json(Path(state_dir) / CHECK_FILE, {"last_run": _iso(now)})
    except OSError:
        pass                                # the verdict matters, the stamp is a nicety


def _probe_changed(probe) -> bool:
    """The probe verdict as a bool: a ProbeResult's `changed`; a legacy
    `{nothing_new}` dict (digest_gate's seam still builds one from the digest
    it just ran) maps to its inverse; anything missing or shapeless counts as
    changed - RUN never sleeps blind."""
    if probe is None:
        return True
    changed = getattr(probe, "changed", None)
    if changed is not None:
        return bool(changed)
    if isinstance(probe, dict):
        return probe.get("nothing_new") is not True
    return True


def should_run_model(state_dir, probe, *, enabled: bool = True,
                     force_every_min: float = DEFAULT_FORCE_EVERY_MIN,
                     now: datetime | None = None) -> bool:
    """RUN unless every signal is quiet: no pending wake reasons and the
    probe's `changed` False - fully read, nothing moved - and even then the
    `force_every_min` floor forces RUN once a period. `enabled=False` (the
    explicit opt-out; a missing key is ON in probe mode) and every unreadable
    input mean RUN. A True verdict stamps wake-check.json for the floor."""
    now = _utc(now or datetime.now(timezone.utc))

    def run() -> bool:
        _stamp_run(state_dir, now)
        return True

    if not enabled:
        return run()
    wake, err = read_wake(state_dir)
    if err == "corrupt":
        return run()
    if wake and any(isinstance(r, dict) for r in wake.get("reasons") or []):
        return run()
    if _probe_changed(probe):
        return run()
    # Everything quiet - the floor still says a missed event costs at most
    # `force_every_min` minutes. A `last_run` in the future (a clock that
    # moved back, or a forged stamp) is not quiet: RUN and let run() re-stamp
    # it (review #1624 — the negative delta used to swallow the floor).
    if force_every_min > 0:
        stamp, _ = _json_at(Path(state_dir) / CHECK_FILE)
        last = _parse((stamp or {}).get("last_run"))
        if last is None or now - last < timedelta(0) \
                or now - last >= timedelta(minutes=force_every_min):
            return run()
    return False


# --- the watcher ----------------------------------------------------------------


def _cursor_file(state_dir, name: str) -> Path:
    safe = "".join(c for c in str(name) if c.isalnum() or c in "-_")[:80] or "unknown"
    return Path(state_dir) / CURSOR_DIR / f"{safe}.json"


def _peer_fp(body: dict) -> tuple:
    """The change signal the spec names: the peer's repo heads, its live run
    count and its newest event id (updated_at/queue_counts are volatile)."""
    head = body.get("head")
    runs = body.get("runs")
    events = body.get("recent_events")
    last = events[-1] if isinstance(events, list) and events else None
    last_id = last.get("id") if isinstance(last, dict) else None
    return (json.dumps(head, sort_keys=True, default=str) if isinstance(head, dict)
            else str(head),
            len(runs) if isinstance(runs, list) else -1,
            last_id)


def _peer_reason_id(body: dict) -> str:
    events = body.get("recent_events")
    if isinstance(events, list) and events and isinstance(events[-1], dict):
        eid = events[-1].get("id")
        if eid is not None:
            return str(eid)
    head = body.get("head")
    if isinstance(head, dict) and head:
        return "head " + ",".join(f"{k}={str(v)[:10]}" for k, v in sorted(head.items()))
    return str(len(body.get("runs") or []))


def _events_sig(state_dir) -> tuple[int, int]:
    """(mtime_ns, size) of the local peer-events log - a change means a pushed
    announce landed; cheap, no parsing."""
    try:
        st = (Path(state_dir) / EVENTS_FILE).stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return (0, 0)


def _load_peers_state(state_dir) -> dict:
    data, _ = _json_at(Path(state_dir) / PEERS_FILE)
    return data if isinstance(data, dict) else {}


def _default_names(settings, env) -> list[str]:
    from agentflow_loop import mail_beat
    return mail_beat.names(mail_beat._block(settings), env)


def _default_mail_read(settings, env):
    """read(name, since) -> [message dicts] through the same plumbing the beat
    uses; the watcher's own cursor dir keeps the shared read cursor untouched."""
    from directive_queue_mcp import mailbox_client
    from agentflow_loop import mail_beat, mailbox_relay
    block = mail_beat._block(settings)

    def read(name: str, since: int) -> list[dict]:
        local = dict(env)
        local["AGENTFLOW_AGENT"] = name
        s = mailbox_client.settings(local, block=block)
        _via, msgs, _why = mailbox_relay.read_any(s, block, since)
        return msgs if isinstance(msgs, list) else []
    return read


def _default_peer_read(settings):
    """() -> ({install: /head body}, [unreachable installs]) via the fastpath's
    own peer_url/peer_token/request plumbing - no token is logged or stored."""
    conf = getattr(settings, "collective", None) or {}

    def read() -> tuple[dict, list]:
        from directive_queue_mcp import relay as fastpath
        views, failed = {}, []
        for spec in conf.get("peers") or []:
            if not isinstance(spec, dict):
                continue
            install = str(spec.get("install") or spec.get("repo") or "?")
            try:
                url = fastpath.peer_url(spec)
                token = fastpath.peer_token(spec, conf)[0] if url else None
                if not url or not token:
                    continue
                status, body = fastpath.request(
                    url.rstrip("/") + "/head", token,
                    timeout=fastpath.PROBE_TIMEOUT_S)
            except Exception:                                        # noqa: BLE001
                failed.append(install)
                continue
            if status == 200 and isinstance(body, dict):
                views[install] = body
            else:
                failed.append(install)
        return views, failed
    return read


def watch(settings, *, env: dict | None = None, seams: dict | None = None) -> int:
    """The foreground watcher loop; returns when the `stop` seam says so (or on
    KeyboardInterrupt). Every external effect is a seam so tests drive it with
    fakes and tmp_path: `clock`, `sleep`, `stop`, `log`, `names`, `mail_read`
    (name, since) -> [msgs], `peer_read` () -> ({install: body}, [failed]),
    `events_sig` (state_dir) -> comparable, `pid_alive` (pid) -> bool.
    A second watcher exits 1 immediately: the state dir's wake-watch.lock
    carries the running pid (review #1624)."""
    seams = seams or {}
    env = dict(os.environ if env is None else env)
    clock = seams.get("clock") or (lambda: datetime.now(timezone.utc))
    sleep = seams.get("sleep") or time.sleep
    stop = seams.get("stop") or (lambda: False)
    log = seams.get("log") or (lambda line: print(line, flush=True))
    names = seams.get("names")
    if names is None:
        names = _default_names(settings, env)
    mail_read = seams.get("mail_read") or _default_mail_read(settings, env)
    peer_read = seams.get("peer_read") or _default_peer_read(settings)
    events_sig = seams.get("events_sig") or _events_sig

    cfg = _cfg(settings)
    state_dir = Path(settings.state_dir)
    # One watcher per state dir: a live lock from another pid means exit,
    # never double-poll (review #1624). A dead or unreadable lock is taken.
    pid_alive = seams.get("pid_alive") or _pid_alive
    lock = state_dir / LOCK_FILE
    other = _json_at(lock)[0] or {}
    other_pid = _int(other.get("pid"))
    # A health stamp belonging to THIS lock holder that has gone stale means
    # a dead watcher — take the lock even if its pid still probes alive, the
    # pid may have been recycled (review #1631).
    health, _herr = read_health(state_dir)
    if lock_alive(other, health, _utc(clock()), own_pid=os.getpid(),
                  pid_alive=pid_alive):
        log(f"wake: watcher already running (pid {other_pid}) - exiting")
        return 1
    try:
        _write_json(lock, {"pid": os.getpid(), "at": _iso(_utc(clock()))})
    except OSError:
        pass
    mail_iv = _num(cfg, "mail_interval_s", DEFAULT_MAIL_INTERVAL_S)
    peer_iv = _num(cfg, "peer_interval_s", DEFAULT_PEER_INTERVAL_S)
    fallback_iv = _num(cfg, "fallback_interval_s", DEFAULT_FALLBACK_INTERVAL_S)
    max_backoff = _num(cfg, "max_backoff_s", DEFAULT_MAX_BACKOFF_S)

    peers_state = _load_peers_state(state_dir)
    fps = {k: tuple(v) for k, v in (peers_state.get("fps") or {}).items()
           if isinstance(v, list)}
    cursors = {}
    for name in names:
        data, _ = _json_at(_cursor_file(state_dir, name))
        cursors[name] = _int((data or {}).get("since"))
    last_peer_poll: datetime | None = None
    last_sig = tuple(peers_state.get("events_sig") or events_sig(state_dir))
    fail_streak = 0
    mode = "event"
    next_fallback: datetime | None = None

    def _persist_peers() -> None:
        try:
            _write_json(Path(state_dir) / PEERS_FILE,
                        {"fps": {k: list(v) for k, v in fps.items()},
                         "events_sig": list(last_sig)})
        except OSError:
            pass

    while not stop():
        now = _utc(clock())
        reasons: list[dict] = []
        errors: list[str] = []

        for name in names:
            try:
                msgs = mail_read(name, cursors.get(name, 0)) or []
            except Exception as exc:                                 # noqa: BLE001
                errors.append(f"mail {name}: {exc}")
                continue
            fresh = [(m, _int(m.get("id"))) for m in msgs if isinstance(m, dict)]
            fresh = [(m, mid) for m, mid in fresh
                     if mid > cursors.get(name, 0)]
            if fresh:
                cursors[name] = max(mid for _m, mid in fresh)
                try:
                    _write_json(_cursor_file(state_dir, name), {"since": cursors[name]})
                except OSError:
                    pass
                reasons += [{"kind": "mail", "who": name, "id": mid}
                            for _m, mid in fresh]

        if last_peer_poll is None or (now - last_peer_poll).total_seconds() >= peer_iv:
            last_peer_poll = now
            try:
                views, failed = peer_read()
            except Exception as exc:                                 # noqa: BLE001
                views, failed = {}, [f"peers: {exc}"]
            for install in failed:
                errors.append(f"peer {install}: unreachable")
            for install, body in (views or {}).items():
                if not isinstance(body, dict):
                    continue
                fp = _peer_fp(body)
                if install in fps and fps[install] != fp:
                    reasons.append({"kind": "peer", "who": install,
                                    "id": _peer_reason_id(body)})
                fps[install] = fp

        sig = events_sig(state_dir)
        if sig != last_sig:
            reasons.append({"kind": "peer", "who": "peer-events",
                            "id": f"sig {sig[0]}:{sig[1]}"})
            last_sig = sig
        _persist_peers()

        if errors:
            fail_streak += 1
            if mode != "timer":
                mode = "timer"
                next_fallback = now + timedelta(seconds=fallback_iv)
                log(f"wake: {'; '.join(errors)[:200]} - timer mode, "
                    f"backing off")
            # 2**fail_streak overflows a float around ~1024 dead rounds (a ~34h
            # outage at 120s); the exponent caps at 6 so the growth tops at
            # 64x the mail interval before max_backoff binds (review #1624).
            delay = min(mail_iv * (2 ** min(fail_streak - 1, 6)), max_backoff)
            if next_fallback is not None and now >= next_fallback:
                reasons.append({"kind": "timer", "who": "fallback",
                                "id": int(now.timestamp())})
                next_fallback = now + timedelta(seconds=fallback_iv)
        else:
            if mode != "event":
                log("wake: hub and peers reachable - event mode")
            mode = "event"
            fail_streak = 0
            next_fallback = None
            delay = mail_iv

        try:
            write_wake(state_dir, reasons, now=now)
        except OSError as exc:
            errors.append(f"wake file: {exc}")
        try:
            _write_health(state_dir, ok=not errors, mode=mode,
                          last_error="; ".join(errors)[:200],
                          interval_s=delay, now=now)
        except OSError:
            pass
        sleep(delay)
    return 0


# --- doctor: one registered line ------------------------------------------------


def doctor_check(state_dir, settings, *, now: datetime | None = None) -> list:
    """The single `wake: <event|timer|off>, last round <age>` line. Warns only
    when [wake] enabled is true and the watcher is stale; an unreadable health
    file reports 'unknown' (and warns when enabled)."""
    cfg = _cfg(settings)
    enabled = bool(cfg.get("enabled"))
    if not enabled:
        return [(True, "wake: off ([wake] enabled is false)")]
    now = _utc(now or datetime.now(timezone.utc))
    health, err = read_health(state_dir)
    if not isinstance(health, dict):
        detail = "unreadable" if err == "corrupt" else "never ran"
        return [(False, f"wake: enabled but watcher {detail} - start it with "
                        "`agentflow wake watch` beside the overseer")]
    mode = str(health.get("mode") or "event")
    if mode not in ("event", "timer"):
        mode = "event"
    last = _parse(health.get("last_round"))
    age = "unknown" if last is None else f"{int(max(0, (now - last).total_seconds()))}s ago"
    ok = watcher_healthy(health, now)
    line = f"wake: {mode}, last round {age}"
    if not ok:
        line += " - stale: restart `agentflow wake watch` beside the overseer"
    return [(ok, line)]


# --- CLI entry points (cli_commands/wake.py is the thin shell) --------------------


def main_watch(settings, *, env=None, seams=None) -> int:
    return watch(settings, env=env, seams=seams)


def main_check(settings, *, now: datetime | None = None, out=print,
               seams=None) -> int:
    cfg = _cfg(settings)
    # Default flip (Adaptive_Overseer_Beat_Cadence): a missing `[wake] enabled`
    # key is ON - probe mode needs no watcher. Only an explicit
    # `enabled = false` keeps the old always-RUN gate, and then the probe does
    # not run at all (unconditional, and it saves the network phase).
    enabled = cfg.get("enabled") is not False
    probe = None
    if enabled:
        from agentflow_loop import wake_probe
        try:
            probe = wake_probe.probe(
                settings, seams, now=now,
                budget_s=_num(cfg, "probe_budget_s",
                              wake_probe.DEFAULT_BUDGET_S))
        except Exception as exc:                                 # noqa: BLE001
            probe = None   # no verdict reads as changed -> RUN, never a crash
            print(f"wake check: probe failed ({type(exc).__name__}: {exc})",
                  file=sys.stderr)
    run = should_run_model(settings.state_dir, probe, enabled=enabled,
                           force_every_min=_num(cfg, "force_every_min",
                                                DEFAULT_FORCE_EVERY_MIN),
                           now=now)
    out("RUN" if run else "SKIP")
    return _RUN if run else _SKIP


def main_ack(settings, *, seq: int | None = None) -> int:
    data, _ = read_wake(settings.state_dir)
    if seq is None:
        seq = int((data or {}).get("seq") or 0)
    remaining = ack(settings.state_dir, seq)
    left = 0
    if remaining:
        data, _ = read_wake(settings.state_dir)
        left = len((data or {}).get("reasons") or [])
    print(f"wake: acked through seq {seq}"
          + (f" - {left} reason{'s' if left != 1 else ''} pending" if remaining
             else " - file cleared"))
    return 0
