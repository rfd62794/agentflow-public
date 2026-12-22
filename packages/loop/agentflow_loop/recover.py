"""`agentflow recover --dry-run` and the boot report.

Safe_Reboot_And_Recovery directive, phase 0 (REPORT ONLY): the ordered steps a
post-boot recovery WOULD take, with none taken - nothing here starts or stops a
process, writes a queue row, pushes a ref, sets power, registers a task or
reboots. `dry_run` returns Step records (`would | skipped | unknown`, each with
its reason); a read that fails is `unknown` with the error, never a crash, and
the remaining steps still run. `boot_report` is the one writer: it appends a
single line to the report ledger under the state dir (`reboot-report.jsonl`,
deduped per boot) and mails the plan once, best effort. `boot_overseer` calls it
only when `[reboot] report = true` (default off); the CLI works by hand always.

Scheduled-task drift is REPORT ONLY: the exact command for Robert is printed,
never run. Every read goes through `seams`, so tests use fakes.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import ledgers
from agentflow_loop import reboot_readiness as rr

#: the ledgers.LEDGERS entry for rr.LEDGER_FILE
LEDGER_NAME = "reboot-report"


@dataclass(frozen=True)
class Step:
    name: str
    status: str            # would | skipped | unknown
    detail: str


def report_enabled(settings) -> bool:
    """[reboot] report is a true boolean; anything else (absent, 'yes') is off."""
    raw = getattr(settings, "reboot", None)
    return isinstance(raw, dict) and raw.get("report") is True


def _guard(name: str, fn):
    try:
        return fn()
    except Exception as exc:                                     # noqa: BLE001
        return Step(name, "unknown", f"{type(exc).__name__}: {exc}")


def _supervisor(settings, seams) -> Step:
    if seams.supervisor_alive():
        return Step("supervisor", "skipped", "already running")
    return Step("supervisor", "would", "start the supervisor (shell_launcher.ensure_running)")


def _lanes(settings, seams) -> Step:
    start, skip = [], []
    for name, enabled, alive in seams.lanes():
        if not enabled:
            skip.append(f"{name} (disabled in [core])")
        elif alive:
            skip.append(f"{name} (already up)")
        else:
            start.append(name)
    if not start:
        return Step("lanes", "skipped", "skipped: " + (", ".join(skip) or "none configured"))
    detail = "would start: " + ", ".join(start) + " via `core up`"
    return Step("lanes", "would", detail + ("; skipped: " + ", ".join(skip) if skip else ""))


def _reconcile(settings, seams) -> Step:
    rows = list(seams.lost_at_boot())
    if not rows:
        return Step("reconcile", "skipped", "no dead 'running' records")
    return Step("reconcile", "would",
                f"mark {len(rows)} dead run(s) lost-at-boot ({', '.join(map(str, rows[:5]))}) "
                "and requeue those whose death was a reboot")


def _overseers(settings, seams) -> Step:
    states = dict(seams.overseers())
    stale = sorted(k for k, v in states.items() if v != "live")
    if not stale:
        return Step("overseers", "skipped", "every overseer lock is live")
    return Step("overseers", "would",
                "start the launcher for: " + ", ".join(f"{k} ({states[k]})" for k in stale))


def _session(settings, seams) -> Step:
    plan = list(seams.session_plan())
    if not plan:
        return Step("session-recover", "skipped", "nothing to recover")
    return Step("session-recover", "would", "; ".join(map(str, plan)))


def _mail(settings, seams) -> Step:
    parts = []
    if not seams.mail_bridge_alive():
        parts.append("re-arm the mail bridge")
    if not seams.beat_cron_present():
        parts.append("note the beat cron is missing (the overseer re-arms it from its resume "
                     "prompt and the pre-reboot snapshot)")
    if not parts:
        return Step("mail-bridge", "skipped", "bridge up and beat cron present")
    return Step("mail-bridge", "would", "; ".join(parts))


def _drift(settings, seams) -> Step:
    cmds = list(seams.task_drift())
    if not cmds:
        return Step("task-drift", "skipped", "no scheduled-task drift")
    return Step("task-drift", "would",
                "report only, Robert runs: " + " | ".join(map(str, cmds)))


def _doctor(settings, seams) -> Step:
    return Step("doctor", "would", "run doctor, then send one boot report mail")


STEPS = (("supervisor", _supervisor), ("lanes", _lanes), ("reconcile", _reconcile),
         ("overseers", _overseers), ("session-recover", _session), ("mail-bridge", _mail),
         ("task-drift", _drift), ("doctor", _doctor))


def dry_run(settings, seams) -> list[Step]:
    """The ordered steps recover would take. Takes none."""
    return [_guard(name, lambda fn=fn: fn(settings, seams)) for name, fn in STEPS]


def render(steps) -> str:
    return "\n".join(f"{i}. {s.name}: {s.status} - {s.detail}"
                     for i, s in enumerate(steps, 1))


def _report_text(verdict, steps) -> str:
    return rr.render(verdict) + "\n\nrecover (dry run, nothing taken):\n" + render(steps)


def boot_report(settings, seams, now: float) -> str:
    """Append one boot record to the ledger and mail the plan, both once per
    boot: when the ledger already holds this boot, nothing is appended and
    nothing is mailed. Returns the report text. The ledger is the only file
    written."""
    steps = dry_run(settings, seams)
    try:
        verdict = seams.plan()
    except Exception as exc:                                     # noqa: BLE001
        verdict = rr.Verdict(rr.HOLD, (f"plan: probe error {type(exc).__name__}: {exc}",))
    text = _report_text(verdict, steps)
    boot_at = now - float(seams.uptime_s())
    path = Path(settings.state_dir) / rr.LEDGER_FILE
    seen = []
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                seen.append(float(json.loads(line).get("boot_at", -1)))
            except (ValueError, TypeError, AttributeError):
                continue
    if any(abs(t - boot_at) < 300 for t in seen):
        return text                     # this boot was already reported and mailed
    rec = {"kind": "boot", "at": now, "boot_at": boot_at, "verdict": verdict.state,
           "reasons": list(verdict.reasons),
           "steps": [{"name": s.name, "status": s.status} for s in steps]}
    ledgers.append_path(path, LEDGER_NAME, rec)       # the registered writer (v, ts)
    try:
        seams.mail(f"boot report: reboot plan {verdict.state}", text)
    except Exception:                                            # noqa: BLE001
        pass                                                     # best effort; the ledger has it
    return text


# -- the real, read-only seams -----------------------------------------------------


def real_seams(settings) -> SimpleNamespace:
    """Read-only reads; a probe that cannot answer raises (the step is `unknown`)."""
    state_dir = Path(settings.state_dir)
    readiness = rr.real_seams(settings)

    def runner():
        from directive_queue_mcp import runner as r
        return r

    def supervisor_alive() -> bool:
        from agentflow_loop import shell_liveness
        status = shell_liveness.read(state_dir)
        return bool(status.alive and not status.stale)

    def lanes() -> list:
        from agentflow_loop import core_up
        out = []
        for comp in (*core_up.LANES, core_up.RUNNER, core_up.WATCHDOG):
            pid, _ = core_up.component_pid(state_dir, comp,
                                           pid_alive=lambda p, s=None: runner().pid_alive(p, s))
            out.append((comp.name, core_up._enabled(settings, comp), pid is not None))
        return out

    def lost_at_boot() -> list:
        r = runner()
        return [f"{repo}/{file}" for (repo, file), rec in r.last_runs().items()
                if rec.get("state") == "running" and not r.record_alive(rec)]

    def overseers() -> dict:
        from agentflow_loop import overseer_driver
        pid = overseer_driver.driver_pid(settings)
        if pid is None:
            return {"devin": "missing"}
        return {"devin": "live" if runner().pid_alive(pid) else "stale"}

    def session_plan() -> list:
        from datetime import datetime, timezone
        from agentflow_loop import session_ledger as sl
        now = datetime.now(timezone.utc)
        return [f"session {sid} is dead" for sid in sl.sessions(state_dir)
                if sl.state(state_dir, sid, now=now) == "dead"
                and not sl.sessions(state_dir)[sid].get("recovered")]

    def unprobed(what: str):
        def probe():
            raise NotImplementedError(f"{what} is not probed in phase 0")
        return probe

    def mail(subject: str, body: str) -> None:
        from directive_queue_mcp import mailbox_client
        s = mailbox_client.settings(actor="boot-report")
        if s.problems:
            return
        mailbox_client.send(s.hubs, mailbox_client.token(s.token_file), "boot-report", "all",
                            f"{subject}\n{body}")

    return SimpleNamespace(
        now=time.time, uptime_s=readiness.uptime_s, supervisor_alive=supervisor_alive,
        lanes=lanes, lost_at_boot=lost_at_boot, overseers=overseers,
        session_plan=session_plan, mail_bridge_alive=unprobed("the mail bridge"),
        beat_cron_present=unprobed("the beat cron"), task_drift=unprobed("task drift"),
        mail=mail, plan=lambda: rr.evaluate(settings, readiness, time.time()),
    )
