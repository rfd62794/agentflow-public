"""The digest-gated overseer driver (Digest_Gated_Overseer_Directive, roadmap P2).

An OS-level scheduled task (`agentflow install-task overseer-gate` prints the
registration line; a human applies it) runs `agentflow overseer-gate` every
5 minutes. One tick spends no model turn: it runs the two cheap checks -
`wake.should_run_model` and `beat_digest.digest` - feeds them to the pure
`decide()`, and launches a `claude -p` overseer session only when there is
something to decide or the safety timer fires. That is the spend the in-session
cron `/loop` could never skip: a cron fires inside the model, so the gate has
to live outside the session.

All behaviour sits under the existing `[wake]` table and defaults to inert:
`gate_enabled` (false) arms the driver, `gate_dry_run` (true) logs the wake it
would have made, `gate_safety_minutes` (60) is the forced-wake floor and
`gate_mode` ("handoff") picks fresh-with-resume-brief versus `--resume`. The
gate only ever starts the session - the beat contract bounds what it may do.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import beat_digest, controller_beat, wake

LOG_FILE = "overseer-gate.jsonl"        # one line per tick, under the state dir
STAMP_FILE = "overseer-gate-wake.json"  # the last model wake the gate launched
CHECK_FAILED = "check failed - waking rather than sleeping through it"

MODE_HANDOFF = "handoff"
MODE_RESUME = "resume"
MODES = (MODE_HANDOFF, MODE_RESUME)

DEFAULT_SAFETY_MINUTES = 60.0


@dataclass(frozen=True)
class Decision:
    """What one gate tick concluded: wake the model or stay quiet, and why."""
    wake: bool
    reason: str


def decide(wake_run: bool, digest_text: str | None, last_wake_ts,
           now: datetime, safety_minutes: float) -> Decision:
    """The pure decision - no I/O, no clock read, no subprocess.

    `digest_text` is the rendered beat-digest output; None means a check
    errored, which never counts as quiet. `last_wake_ts` is when the gate last
    launched a model wake; None (never, or an unreadable stamp) wakes on the
    safety timer. Rules, in order: a non-empty digest wins over everything,
    then a wake-file reason, then the safety floor, else quiet.
    """
    if digest_text is None:
        return Decision(True, CHECK_FAILED)
    text = digest_text.strip()
    if text != beat_digest.NOTHING_NEW:
        first = (text.splitlines() or [""])[0]
        return Decision(True, f"digest: {first}")
    if wake_run:
        return Decision(True, "wake file")
    if last_wake_ts is None \
            or now - last_wake_ts >= timedelta(minutes=safety_minutes):
        return Decision(True, "safety timer")
    return Decision(False, "quiet")


def _flag(cfg: dict, key: str, default: bool) -> bool:
    """A [wake]-table boolean; toml hands us real bools but a hand-edited
    'true'/'false' string is read the way it was meant."""
    value = cfg.get(key)
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def _record(state_dir, *, at, decision: str, reason: str, mode: str,
            dry_run: bool, launched: bool) -> None:
    """Append the tick line to overseer-gate.jsonl; a write failure never
    raises into the tick (fail-soft, same as controller_beat.emit)."""
    rec = {"ts": at.isoformat(timespec="seconds") if isinstance(at, datetime)
           else str(at),
           "decision": decision, "reason": str(reason)[:500], "mode": mode,
           "dry_run": bool(dry_run), "launched": bool(launched)}
    try:
        path = Path(state_dir) / LOG_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(rec, default=str) + "\n")
    except OSError:
        pass


def _last_wake(state_dir) -> datetime | None:
    """When the gate last launched a wake; None when the stamp is missing or
    unreadable - which decide() then reads as a safety-timer wake."""
    data, _err = wake._json_at(Path(state_dir) / STAMP_FILE)
    return wake._parse((data or {}).get("last_wake"))


def _stamp_wake(state_dir, at: datetime) -> None:
    try:
        wake._write_json(Path(state_dir) / STAMP_FILE,
                         {"last_wake": wake._iso(at)})
    except OSError:
        pass


def _digest_text(result) -> str:
    """The rendered digest output - what `agentflow beat-digest` would print."""
    if isinstance(result, dict):
        lines = result.get("lines")
        if isinstance(lines, list):
            return "\n".join(str(line) for line in lines)
    return str(result)


def _brief_text(settings) -> str:
    """The handoff brief for a fresh session ('' when none exists yet)."""
    from agentflow_loop import handoff_brief
    try:
        path = handoff_brief.resume_brief(settings, str(settings.workspace))
        return Path(path).read_text(encoding="utf-8") if path else ""
    except Exception:                                            # noqa: BLE001
        return ""


def _argv(settings, mode: str, seams) -> list[str]:
    """The `claude -p` argv via controller_beat's own builder. handoff: the
    resume brief as the prompt and no --resume; resume: the beat contract with
    the stored session id."""
    if mode == MODE_RESUME:
        prompt, session = seams.prompt(), str(seams.session_id() or "")
    else:
        prompt = str(seams.brief() or "").strip() or seams.prompt()
        session = ""
    return controller_beat._argv(settings, prompt, session)


def _launch(settings, mode: str, seams) -> bool:
    """Run the model session through the launch seam; True only when it
    actually started (a CompletedProcess came back and nothing raised)."""
    try:
        argv = _argv(settings, mode, seams)
        proc = seams.launch(argv, Path(settings.workspace), seams.env())
    except Exception as exc:                                    # noqa: BLE001
        seams.log(f"overseer-gate: launch failed: {exc}")
        return False
    if proc is None:
        seams.log("overseer-gate: launch returned without starting")
        return False
    return True


def _guarded_launch(settings, mode: str, seams, now) -> tuple[bool, str | None]:
    """Launch behind the same two guards `controller_beat.beat` applies: the
    claude budget gate, then the controller lease. Returns (launched,
    hold_reason); hold_reason is set when a guard stopped the launch. The guards
    fail closed - an error in either means no launch (unlike the digest/wake
    check, where an error wakes). The lease is released once the session ends."""
    try:
        if not seams.claude_ok():
            return False, "budget: claude budget gate"
    except Exception as exc:                                     # noqa: BLE001
        return False, f"budget: check failed ({exc!r:.100})"
    try:
        holder = seams.held()          # re-read: the tick's first read is stale by now
        if holder:
            return False, f"lease held by {holder}"
        seams.claim()
    except Exception as exc:                                     # noqa: BLE001
        return False, f"lease held by unknown (claim failed: {exc!r:.100})"
    try:
        launched = _launch(settings, mode, seams)
        if launched:
            try:
                seams.record_wake(now)
            except Exception:                                  # noqa: BLE001
                pass
        return launched, None
    finally:
        try:
            seams.release()
        except Exception:                                      # noqa: BLE001
            pass


def _budget_ok(settings) -> bool:
    """The claude half of tick.budget_gates, as beat's seam asks it - but with
    no blanket except: controller_beat._claude_ok answers True on any error, and
    this launch must fail closed."""
    from agentflow_loop import tick
    return bool(tick.budget_gates(settings, datetime.now().astimezone(),
                                  lambda *a, **k: "noted")[0])


def default_seams(settings) -> SimpleNamespace:
    """The real platform calls; tests substitute the whole namespace. Argv,
    env and the blocking run are controller_beat's own plumbing, so a
    gate-launched session is indistinguishable from a beat-launched one."""
    from directive_queue_mcp import runner
    cfg = wake._cfg(settings)
    return SimpleNamespace(
        clock=lambda: datetime.now(timezone.utc),
        log=lambda line: print(line, flush=True),
        held=lambda: controller_beat.controller_held(settings.state_dir,
                                                     runner.pid_alive),
        claude_ok=lambda: _budget_ok(settings),
        claim=lambda: controller_beat.claim(
            settings.state_dir, f"overseer-gate:{os.getpid()}", pid=os.getpid()),
        release=lambda: controller_beat.release(settings.state_dir,
                                                pid=os.getpid()),
        digest=lambda: beat_digest.digest(settings),
        wake_check=lambda verdict, now: wake.should_run_model(
            settings.state_dir, verdict, enabled=bool(cfg.get("enabled")),
            force_every_min=wake._num(cfg, "force_every_min",
                                      wake.DEFAULT_FORCE_EVERY_MIN),
            now=now),
        last_wake=lambda: _last_wake(settings.state_dir),
        record_wake=lambda at: _stamp_wake(settings.state_dir, at),
        session_id=lambda: str(controller_beat._load_state(settings)
                               .get("session_id") or ""),
        prompt=lambda: controller_beat.prompt_text(settings),
        brief=lambda: _brief_text(settings),
        env=lambda: controller_beat._env(settings),
        launch=lambda argv, cwd, env: controller_beat._run_claude(
            argv, cwd, env, timeout_s=controller_beat.RUN_TIMEOUT_S),
    )


def run_once(settings, seams=None) -> dict:
    """One gate tick: flags, lease, the two cheap checks, decide(), log line,
    launch. A gate that is off exits before touching a single seam."""
    cfg = wake._cfg(settings)
    if not _flag(cfg, "gate_enabled", False):
        print("overseer-gate: off", flush=True)
        return {"wake": False, "reason": "off", "launched": False}

    seams = seams or default_seams(settings)
    dry_run = _flag(cfg, "gate_dry_run", True)
    mode = str(cfg.get("gate_mode") or MODE_HANDOFF)
    if mode not in MODES:
        mode = MODE_HANDOFF
    safety = wake._num(cfg, "gate_safety_minutes", DEFAULT_SAFETY_MINUTES)

    now = seams.clock()
    holder = seams.held()
    if holder:
        reason = f"lease held by {holder}"
        seams.log(f"overseer-gate: {reason}")
        _record(settings.state_dir, at=now, decision="hold", reason=reason,
                mode=mode, dry_run=dry_run, launched=False)
        return {"wake": False, "reason": reason, "launched": False}

    try:
        digest_text = _digest_text(seams.digest())
        verdict = {"nothing_new": digest_text.strip() == beat_digest.NOTHING_NEW}
        wake_run = bool(seams.wake_check(verdict, now))
    except Exception:                                            # noqa: BLE001
        digest_text, wake_run = None, False

    decision = decide(wake_run, digest_text, seams.last_wake(), now, safety)
    launched = False
    if not decision.wake:
        seams.log("overseer-gate: quiet")
    elif dry_run:
        seams.log(f"overseer-gate: would wake: {decision.reason}")
    else:
        seams.log(f"overseer-gate: wake: {decision.reason} ({mode})")
        launched, hold = _guarded_launch(settings, mode, seams, now)
        if hold:
            seams.log(f"overseer-gate: {hold}")
            _record(settings.state_dir, at=now, decision="hold", reason=hold,
                    mode=mode, dry_run=dry_run, launched=False)
            return {"wake": False, "reason": hold, "launched": False}
    _record(settings.state_dir, at=now,
            decision="wake" if decision.wake else "quiet",
            reason=decision.reason, mode=mode, dry_run=dry_run,
            launched=launched)
    return {"wake": decision.wake, "reason": decision.reason,
            "launched": launched}


def main(settings, seams=None) -> int:
    """`agentflow overseer-gate`: one tick; the worker must never die silently."""
    try:
        run_once(settings, seams=seams)
        return 0
    except Exception as exc:                                    # noqa: BLE001
        print(f"overseer-gate: tick crashed: {exc}", flush=True)
        return 1
