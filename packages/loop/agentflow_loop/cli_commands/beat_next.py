"""`agentflow beat-next`: the adaptive overseer beat wait
(Adaptive_Overseer_Beat_Cadence_Directive).

Reads the base cadence from `power.beat_minutes`, the trailing quiet streak,
last digest runtime and last report time from the beat ledger, runs the pure
`beat_cadence.next_wait`, records the result back into the same ledger (the
`cadence` object - no new state file) and prints exactly one line
`<minutes>m <reason>` (plus ` report-due`). It changes no power mode, config,
cron or queue row - re-arming is the CALLER'S job, and the loop skills only
re-arm when the new minutes differ from the armed interval by a minute or
more.
"""

import argparse
import json
import math
import sys
from datetime import datetime

from ._shared import load_settings

NAME = "beat-next"


def _finite_float(text) -> float:
    """argparse type: a finite number, so `inf`/`nan` never reach the ledger."""
    value = float(text)
    if not math.isfinite(value):
        raise argparse.ArgumentTypeError(f"{text!r} is not a finite number")
    return value


def add_parser(sub) -> None:
    p = sub.add_parser(
        "beat-next",
        help="the adaptive beat wait: power base + the ledger's quiet streak, "
             "last digest seconds and last report time -> one line "
             "'<minutes>m <reason>' (+ ' report-due'). The caller re-arms, "
             "only on a change of a minute or more.")
    p.add_argument("--outcome", choices=("quiet", "active", "unknown"),
                   default=None,
                   help="this beat's outcome; omitted is 'unknown' - counted "
                        "as active, never as quiet")
    p.add_argument("--digest-seconds", type=_finite_float, default=None, metavar="N",
                   help="this beat's beat-digest wall seconds; default: the "
                        "last value the ledger recorded")
    p.add_argument("--reported", action="store_true",
                   help="this beat reported to Robert - resets the "
                        "report-at-least-every-15m timer")
    p.add_argument("--json", action="store_true",
                   help="print the Wait fields as JSON")


def run(settings, *, outcome=None, digest_seconds=None, reported=False,
        json_output=False, now=None, out=print) -> int:
    """The verb, given loaded settings; it NEVER raises. Any internal error
    prints a valid fallback line `<base>m error-fallback` (the base cadence,
    5m if even that cannot be read) and exits 0, after one more try at
    recording the beat. A missing/corrupt ledger reads as streak 0 and
    report-due - toward the base wait, never toward a long one."""
    try:
        return _run(settings, outcome=outcome, digest_seconds=digest_seconds,
                    reported=reported, json_output=json_output, now=now,
                    out=out)
    except Exception as exc:                                     # noqa: BLE001
        print(f"beat-next: {type(exc).__name__}: {exc}", file=sys.stderr)
        return _fallback(settings, outcome, reported, now, out, json_output)


def _fallback(settings, outcome, reported, now, out, json_output) -> int:
    base = 5.0
    try:
        from agentflow_loop import power
        base = float(power.beat_minutes(
            settings, now or datetime.now().astimezone()))
        if not math.isfinite(base) or base <= 0:
            base = 5.0
    except Exception as exc:                                     # noqa: BLE001
        print(f"beat-next: base unreadable ({exc}); using 5m", file=sys.stderr)
    try:
        from agentflow_loop import beat_ledger
        beat_ledger.record(
            settings.state_dir, "other", source="overseer",
            model_turn=outcome == "active", trigger="beat-next",
            action="error-fallback",
            cadence={"streak": 0, "wait_min": base, "digest_s": 0,
                     "reported": bool(reported)},
            now=now or datetime.now().astimezone(),
            cfg=getattr(settings, "beat_ledger", None))
    except Exception as exc:                                     # noqa: BLE001
        print(f"beat-next: could not record ({exc})", file=sys.stderr)
    if json_output:
        out(json.dumps({"minutes": base, "tier": "base",
                        "reason": "error-fallback", "report_due": True,
                        "streak": 0}, indent=1))
    else:
        out(f"{base:g}m error-fallback")
    return 0


def _run(settings, *, outcome, digest_seconds, reported, json_output, now,
         out) -> int:
    from agentflow_loop import beat_cadence, beat_ledger, beat_ledger_summary
    from agentflow_loop import power
    now = now or datetime.now().astimezone()
    base = power.beat_minutes(settings, now)
    state = beat_cadence.ledger_state(
        beat_ledger_summary.read(settings.state_dir))
    digest_s = (beat_cadence._finite(digest_seconds)
                if digest_seconds is not None else None)
    if digest_s is None:
        digest_s = state["digest_s"]
    outcome = outcome if outcome in ("quiet", "active", "unknown") \
        else "unknown"
    wait = beat_cadence.next_wait(
        base, state["streak"], outcome, digest_s,
        beat_cadence.minutes_since(state["reported_at"], now))
    beat_ledger.record(
        settings.state_dir,
        "digest-empty" if outcome == "quiet" else "other",
        source="overseer", model_turn=outcome == "active",
        trigger="beat-next",
        action=f"{outcome} -> {wait.minutes:g}m ({wait.tier})",
        cadence={"streak": wait.streak, "wait_min": wait.minutes,
                 "digest_s": digest_s, "reported": bool(reported)},
        now=now, cfg=getattr(settings, "beat_ledger", None))
    if json_output:
        out(json.dumps({"minutes": wait.minutes, "tier": wait.tier,
                        "reason": wait.reason,
                        "report_due": wait.report_due,
                        "streak": wait.streak}, indent=1))
    else:
        out(f"{wait.minutes:g}m {wait.reason}"
            + (" report-due" if wait.report_due else ""))
    return 0


def dispatch(args) -> int:
    settings = load_settings()
    if settings is None:
        return 2
    return run(settings, outcome=args.outcome,
               digest_seconds=args.digest_seconds, reported=args.reported,
               json_output=args.json)
