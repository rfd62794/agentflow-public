"""The verify VM on demand (Robert, 2026-12-13 01:03Z/01:04Z: "Yes we need to make sure that
there's no more idle costs." / "I'm not saying stop to verifying I'm saying don't let it run
when it's not being used"; RULES.md, "Idle by default, cheapest first", register F-19).

The requester side of `docs/runbooks/verify-vm-on-demand.md`, behind
`agentflow verify cloud vm-up|vm-status|vm-stop-if-idle` (and `vm-ensure-for-queue`, in
`verify_vm_queue.py`). None of it uses ssh: the VM's idle watcher publishes each decision as
the guest attribute `agentflow/idle`, and this side reads it with the read-only
`gcloud compute instances get-guest-attributes`.

- `vm-up` starts the VM only when it is stopped and waits for RUNNING, starting it again if
  it falls back to TERMINATED while it waits (spot preemption). It refuses a VM the budget
  guard stopped (label `cost-guard-stopped`).
- `vm-status` prints the instance status, its labels and the watcher's last decision.
- `vm-stop-if-idle` stops the VM only when the watcher's fresh decision says idle past the
  limit. It never stops a VM with a gate running, nor one whose decision is stale or missing.

Config is `[verify.cloud.gcp]` in agentflow.toml (project, zone, instance, allow). Every
call refuses an instance that is not on `allow` (default-deny) or whose name matches a
never-touch pattern (`bcl-*`, `*emberhold*`: the live game). gcloud runs through `run`,
which tests replace with a fake; nothing here holds a credential.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime

from agentflow_loop import procs

NEVER_TOUCH = ("bcl-*", "*emberhold*")      # the same two the compute guard never stops
NAME_RE = re.compile(r"[a-z]([-a-z0-9]{0,61}[a-z0-9])?")
STOPPED = ("TERMINATED", "STOPPED")
#: The label the budget guard sets when it stops a VM for the month's budget (value: the
#: month, `yyyymm`). While it is on the instance nothing here starts it; an overseer removes it
#: after review. The guard (`infra/modules/compute_guard/function/main.py`) does not set it
#: yet: a follow-up (docs/runbooks/verify-vm-on-demand.md, "Known limits").
BUDGET_LABEL = "cost-guard-stopped"
GUEST_PATH = "agentflow/"
GUEST_KEY = "idle"
DECISION_FRESH_S = 180       # the watcher decides every 2 min + up to 30 s jitter (+30 s slack)
BOOT_SLACK_S = 120.0                        # boot_at against lastStartTimestamp (clock skew)
RESTART_AFTER_S = 30.0                      # TERMINATED this long after a start: start again
MAX_STARTS = 3
GCLOUD_TIMEOUT_S = 60.0
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)   # no console flash on Windows


class VmConfigError(ValueError):
    """`[verify.cloud.gcp]` is missing, malformed, or names an instance we may not touch."""


@dataclass(frozen=True)
class VmConfig:
    project: str
    zone: str
    instance: str
    start_timeout_s: float = 300.0

    def __post_init__(self):
        # Defense in depth: whoever builds a config, a never-touch name is never acted on.
        why = refuse_reason(self.instance, [self.instance])
        if why:
            raise VmConfigError(f"refused: {why}")


def refuse_reason(name: str, allow) -> str | None:
    """Why `name` may not be touched, or None. Never-touch patterns win over the allow-list."""
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        return f"{name!r} is not an instance name"
    for pat in NEVER_TOUCH:
        if fnmatch.fnmatchcase(name, pat):
            return f"{name} matches never-touch pattern {pat}"
    allowed = [a for a in allow if isinstance(a, str)] if isinstance(allow, (list, tuple)) else []
    if name not in allowed:
        return f"{name} is not in [verify.cloud.gcp] allow (default-deny)"
    return None


def gcp_table(settings) -> dict:
    from agentflow_loop.verify_cloud_lane import _cloud
    gcp = _cloud(settings).get("gcp")
    return gcp if isinstance(gcp, dict) else {}


def load_config(settings) -> VmConfig:
    """`[verify.cloud.gcp]` from the permissive `[verify]` dict. Raises VmConfigError."""
    from agentflow_loop.verify_cloud_lane import _cloud
    gcp = _cloud(settings).get("gcp")
    if not isinstance(gcp, dict):
        raise VmConfigError("no [verify.cloud.gcp] in agentflow.toml "
                            "(docs/runbooks/verify-vm-on-demand.md)")
    vals = {k: gcp.get(k) for k in ("project", "zone", "instance")}
    missing = [k for k, v in vals.items() if not isinstance(v, str) or not v.strip()]
    if missing:
        raise VmConfigError(f"[verify.cloud.gcp] needs {', '.join(missing)}")
    for key in ("project", "zone"):
        if not re.fullmatch(r"[a-z][-a-z0-9]{1,62}", vals[key]):
            raise VmConfigError(f"[verify.cloud.gcp] {key} {vals[key]!r} is malformed")
    why = refuse_reason(vals["instance"], gcp.get("allow"))
    if why:
        raise VmConfigError(f"refused: {why}")
    raw = gcp.get("start_timeout_s", 300.0)
    timeout = float(raw) if isinstance(raw, (int, float)) and not isinstance(raw, bool) \
        and raw > 0 else 300.0
    return VmConfig(vals["project"], vals["zone"], vals["instance"], timeout)


def run_gcloud(args: list[str], timeout_s: float) -> dict:
    """The one place gcloud runs. Tests pass their own `run` instead. On Windows `gcloud` is
    `gcloud.cmd`, and its python grandchild holds the pipes: `subprocess.run(timeout=)` kills
    only cmd.exe and then waits on those pipes. So a timeout kills the whole tree
    (`procs._kill_tree`) and drains for a bounded time. stdout and stderr stay apart, since
    `describe` parses stdout as JSON."""
    argv = [shutil.which("gcloud") or "gcloud", *args]
    try:
        proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL,
                                env=dict(os.environ, CLOUDSDK_CORE_DISABLE_PROMPTS="1"),
                                creationflags=_NO_WINDOW,
                                start_new_session=os.name != "nt")   # one group for killpg
    except OSError as exc:
        return {"rc": -1, "out": "", "err": f"{type(exc).__name__}: {exc}"}
    try:
        out, err = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        procs._kill_tree(proc)
        try:
            proc.communicate(timeout=procs._DRAIN_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            pass                                # give up on the pipes rather than hang again
        return {"rc": -1, "out": "", "err": f"timed out after {timeout_s:.0f}s; process tree "
                                            "killed"}
    return {"rc": proc.returncode, "out": out or "", "err": (err or "")[-600:]}


def _where(cfg: VmConfig) -> list[str]:
    return [cfg.instance, "--project", cfg.project, "--zone", cfg.zone]


def _err(out: dict) -> str:
    return (out.get("err") or out.get("out") or "").strip()[-300:]


def describe(cfg: VmConfig, run=run_gcloud, timeout_s: float = GCLOUD_TIMEOUT_S) -> dict:
    """{"status", "labels", "last_start"} of the instance; status `ERROR: <why>` on failure.
    Plain `--format=json`, fields picked here: a projection's parentheses can trip Windows
    cmd.exe when gcloud runs through its .cmd shim."""
    out = run(["compute", "instances", "describe", *_where(cfg), "--format=json"], timeout_s)
    if out["rc"] != 0:
        return {"status": f"ERROR: {_err(out)}", "labels": {}, "last_start": None}
    try:
        data = json.loads(out["out"] or "")
    except ValueError:
        return {"status": "ERROR: describe output is not JSON", "labels": {}, "last_start": None}
    if not isinstance(data, dict) or not isinstance(data.get("status"), str):
        return {"status": "ERROR: empty status", "labels": {}, "last_start": None}
    labels = data.get("labels") if isinstance(data.get("labels"), dict) else {}
    start = data.get("lastStartTimestamp")
    return {"status": data["status"], "labels": labels,
            "last_start": start if isinstance(start, str) else None}


def instance_status(cfg: VmConfig, run=run_gcloud) -> str:
    """RUNNING, TERMINATED, STOPPING, ... or `ERROR: <why>`."""
    return describe(cfg, run)["status"]


def epoch(stamp) -> float | None:
    """An RFC 3339 time (`lastStartTimestamp`) as epoch seconds, or None."""
    if not isinstance(stamp, str) or not stamp.strip():
        return None
    try:
        t = datetime.fromisoformat(stamp.strip())
    except ValueError:
        return None
    return t.timestamp() if t.tzinfo is not None else None


def budget_stopped(info: dict) -> str | None:
    """The budget guard's label value when it is on the instance, else None."""
    labels = info.get("labels") or {}
    return str(labels[BUDGET_LABEL]) if BUDGET_LABEL in labels else None


def _num(v) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def watcher_state(cfg: VmConfig, run=run_gcloud, now=None) -> dict | None:
    """The watcher's last decision from the guest attribute `agentflow/idle`, with `age_s`
    added; None when it cannot be read. Read-only gcloud; no ssh."""
    out = run(["compute", "instances", "get-guest-attributes", *_where(cfg),
               f"--query-path={GUEST_PATH}", "--format=json"], 60)
    if out["rc"] != 0:
        return None
    try:
        rows = json.loads(out["out"] or "")
    except ValueError:
        return None
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or row.get("key") != GUEST_KEY:
            continue
        try:
            data = json.loads(str(row.get("value") or ""))
        except ValueError:
            return None
        if not isinstance(data, dict) or data.get("action") not in ("stay", "shutdown"):
            return None
        at = data.get("checked_at")
        fresh = isinstance(at, (int, float)) and not isinstance(at, bool)
        data["age_s"] = max(0.0, (now or time.time()) - at) if fresh else float("inf")
        return data
    return None


def ensure_up(cfg: VmConfig, run=run_gcloud, sleep=time.sleep, clock=time.monotonic,
              say=print) -> int:
    """Start the VM if it is stopped and wait for RUNNING. 0 when RUNNING."""
    info = describe(cfg, run)
    status = info["status"]
    deadline = clock() + cfg.start_timeout_s
    while status == "STOPPING" and clock() < deadline:
        sleep(5)
        info = describe(cfg, run)
        status = info["status"]
    if status.startswith("ERROR"):
        say(f"vm-up: {cfg.instance}: {status}")
        return 1
    stopped_by = budget_stopped(info)
    if stopped_by is not None and status != "RUNNING":
        say(f"vm-up: refused: {cfg.instance} carries {BUDGET_LABEL}={stopped_by} (the budget "
            "guard stopped it); an overseer removes the label after review")
        return 2
    starts, started_at = 0, None
    if status in STOPPED:
        say(f"vm-up: {cfg.instance} is {status}; starting it")
    elif status not in ("RUNNING", "PROVISIONING", "STAGING"):
        say(f"vm-up: {cfg.instance} is {status}; not handled here (see the runbook)")
        return 1
    while status != "RUNNING":
        if status in STOPPED and (started_at is None or clock() - started_at >= RESTART_AFTER_S):
            if starts >= MAX_STARTS:
                say(f"vm-up: {cfg.instance} fell back to {status} after {starts} starts "
                    "(spot capacity?); giving up")
                return 1
            out = run(["compute", "instances", "start", *_where(cfg), "--async"], 120)
            if out["rc"] != 0:
                say(f"vm-up: start failed: {_err(out)}")
                return 1
            starts, started_at = starts + 1, clock()
        if clock() >= deadline:
            say(f"vm-up: {cfg.instance} not RUNNING after {cfg.start_timeout_s:.0f}s "
                f"(last {status})")
            return 1
        sleep(5)
        status = instance_status(cfg, run)  # TERMINATED for a moment after an async start
        if status.startswith("ERROR"):
            say(f"vm-up: {cfg.instance}: {status}")
            return 1
    say(f"vm-up: {cfg.instance} RUNNING; its idle watcher allows 20 minutes from boot or the "
        "last gate before it powers off")
    return 0


def status_text(cfg: VmConfig, run=run_gcloud, now=None) -> str:
    info = describe(cfg, run)
    line = f"verify VM {cfg.instance} ({cfg.project}/{cfg.zone}): {info['status']}"
    if info["last_start"]:
        line += f"  last start {info['last_start']}"
    stopped_by = budget_stopped(info)
    if stopped_by is not None:
        line += f"\n  {BUDGET_LABEL}={stopped_by}: the budget guard stopped it; nothing starts it"
    w = watcher_state(cfg, run, now)
    if w is None:
        return line + "\n  idle watcher: no decision published (not installed, or guest " \
                      "attributes off)"
    age = "?" if w["age_s"] == float("inf") else f"{w['age_s'] / 60:.0f} min ago"
    return line + f"\n  idle watcher ({age}): {w['action']}: {w.get('reason', '')}"


def stop_if_idle(cfg: VmConfig, run=run_gcloud, say=print, now=None) -> int:
    """Stop the VM only when its watcher's fresh decision says idle past the limit.
    The decision must also be from this boot: checked after the instance's last start (and,
    when the record carries `boot_at`, its boot not before that start), so a previous boot's
    "shutdown" can never stop a fresh start.
    0 = stopped or already stopped, 3 = left running (busy, recent, stale), 1 = error."""
    info = describe(cfg, run)
    status = info["status"]
    if status in STOPPED:
        say(f"vm-stop-if-idle: {cfg.instance} is already {status}")
        return 0
    if status != "RUNNING":
        say(f"vm-stop-if-idle: {cfg.instance} is {status}; leaving it")
        return 1 if status.startswith("ERROR") else 3
    w = watcher_state(cfg, run, now)
    if w is None or w["age_s"] > DECISION_FRESH_S:
        why = "no decision published" if w is None else \
            f"its last decision is {w['age_s'] / 60:.0f} min old"
        say(f"vm-stop-if-idle: leaving {cfg.instance} running: {why} (the watcher is what "
            "proves no gate runs)")
        return 3
    started = epoch(info.get("last_start"))
    boot = _num(w.get("boot_at"))
    if started is None or w["checked_at"] <= started \
            or (boot is not None and boot < started - BOOT_SLACK_S):
        why = "the instance's last start time is unreadable" if started is None else \
            "its last decision is from before the latest start (a previous boot)"
        say(f"vm-stop-if-idle: leaving {cfg.instance} running: {why}")
        return 3
    if w.get("action") != "shutdown" or w.get("busy") is not False:
        say(f"vm-stop-if-idle: leaving {cfg.instance} running: {w.get('reason', '')}")
        return 3
    out = run(["compute", "instances", "stop", *_where(cfg)], 300)
    if out["rc"] != 0:
        say(f"vm-stop-if-idle: stop failed: {_err(out)}")
        return 1
    say(f"vm-stop-if-idle: stopped {cfg.instance} ({w.get('reason', '')})")
    return 0


ACTIONS = ("vm-up", "vm-status", "vm-stop-if-idle", "vm-ensure-for-queue")


def main(action: str, settings, run=run_gcloud, ledger=None) -> int:
    if action == "vm-ensure-for-queue":
        from agentflow_loop import verify_vm_queue
        return verify_vm_queue.main(settings, ledger, run=run)
    try:
        cfg = load_config(settings)
    except VmConfigError as exc:
        print(f"verify cloud {action}: {exc}")
        return 2
    if action == "vm-up":
        rc = ensure_up(cfg, run)
        if rc == 0:
            from agentflow_loop import verify_vm_queue
            verify_vm_queue.clear_stall(settings)   # an explicit start acknowledges a stall
        return rc
    if action == "vm-status":
        print(status_text(cfg, run))
        return 0
    return stop_if_idle(cfg, run)
