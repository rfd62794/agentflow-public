"""Alert triage command execution: runs a runbook's fixed read-only argv lists
(locally or through gcloud compute ssh), scrubs the output, and (phase 2)
runs a signed-off runbook's fixed `fix` argv lists under a scrubbed
environment (split out of alert_triage.py to keep modules small)."""

from __future__ import annotations

import os
import re
import shlex
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

from agentflow_loop.alert_triage_runbooks import (
    RUN_TAG_GCS,
    RUN_TAG_LOCAL,
    DiagnoseStep,
    _is_gcs_rm,
)


def _ssh_argv(host: str, cfg: dict, remote: tuple[str, ...]) -> list[str]:
    """host-1 (or any host tag) runs through gcloud compute ssh: the fixed
    runbook argv is shlex-joined for the remote shell. Only runbook text ever
    crosses the wire - alert fields never do."""
    argv = ["gcloud", "compute", "ssh", host, "--zone", cfg["ssh_zone"],
            "--quiet", "--command", shlex.join(remote)]
    if cfg["ssh_project"]:
        argv[1:1] = ["--project", cfg["ssh_project"]]
    return argv


def _wrap(step: DiagnoseStep, cfg: dict) -> tuple[list[str], str]:
    """(argv to run locally, where-label). gcs/tower run verbatim; any other
    tag is a host name routed through gcloud compute ssh."""
    if step.where in (RUN_TAG_LOCAL, RUN_TAG_GCS):
        return list(step.argv), step.where
    return _ssh_argv(step.where, cfg, step.argv), f"{step.where} via gcloud compute ssh"


def _run_one(argv: list[str], timeout_s: float, env: dict | None = None,
             *, tail: int | None = None) -> dict:
    """Run one argv. `tail` overrides the 800-char evidence tail on stdout -
    the guarded delete's `ls -l` listing must return WHOLE (the size-bound
    cap counts objects; a truncated listing would silently under-delete).
    tail<=0 keeps the full output."""
    keep = 800 if tail is None else tail
    try:
        proc = subprocess.run(argv, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout_s,
                              stdin=subprocess.DEVNULL, env=env,
                              creationflags=(subprocess.CREATE_NO_WINDOW
                                             if os.name == "nt" else 0))
        out = proc.stdout or ""
        return {"rc": proc.returncode,
                "out": out if keep <= 0 else out[-keep:],
                "err": (proc.stderr or "")[-400:]}
    except subprocess.TimeoutExpired:
        return {"rc": -1, "out": "", "timed_out": True}
    except (OSError, ValueError) as exc:
        return {"rc": -1, "out": f"{type(exc).__name__}: {exc}"}


# The delete guard's listing tail: big enough that the size-bound cap (200
# objects default, more if a runbook names it) can actually fire - the
# evidence tail of 800 chars holds ~8 `ls -l` lines and silently truncated
# every real listing (review blocker on PR #1034).
GUARD_LIST_TAIL = 1_000_000


def _run_listing(run, argv: list[str], timeout_s: float, env: dict) -> dict:
    """Run the guard's read-only listing with the big tail. Injected test
    runners without a `tail` kwarg get the plain three-arg call."""
    try:
        return run(argv, timeout_s, env, tail=GUARD_LIST_TAIL)
    except TypeError:
        return run(argv, timeout_s, env)


def _scrub(text: str) -> str:
    """Best-effort secret scrub before evidence rides the log or Slack."""
    try:
        from agentflow_loop import scrub
        fn = getattr(scrub, "scrub", None) or getattr(scrub, "scrub_text", None)
        if fn:
            return str(fn(text))
    except Exception:                                               # noqa: BLE001
        pass
    return re.sub(r"(?i)(token|bearer|secret|password|api[_-]?key)[=:]\s*\S+",
                  r"\1=<redacted>", text)


def diagnose(steps: tuple[DiagnoseStep, ...], cfg: dict, *,
             run=_run_one) -> dict:
    """Run a runbook's fixed argv lists: ≤ cfg['concurrency'] at once, each
    under cfg['timeout_s']. Returns {evidence, rcs, timed_out, commands}.
    `commands` records what ran (argv shape, never alert data) for the log."""
    jobs = [_wrap(step, cfg) for step in steps]
    evidence, rcs, commands = [], [], []
    timed_out = False
    if not jobs:
        return {"evidence": "", "rcs": [], "timed_out": False, "commands": []}
    with ThreadPoolExecutor(max_workers=max(1, int(cfg["concurrency"]))) as pool:
        results = list(pool.map(lambda j: run(j[0], cfg["timeout_s"]), jobs))
    for (argv, label), res in zip(jobs, results):
        commands.append({"run": label, "argv": argv})
        rcs.append(int(res.get("rc") if res.get("rc") is not None else -1))
        out = _scrub(str(res.get("out") or "")).strip()
        if res.get("timed_out"):
            timed_out = True
        if out:
            evidence.append(f"$ {shlex.join(argv)}\n{out}")
    return {"evidence": "\n".join(evidence)[:3000], "rcs": rcs,
            "timed_out": timed_out, "commands": commands}


# --- phase 2: the fix executor -------------------------------------------------
#
# Fixed argv lists only, run in order under a timeout and an environment
# scrubbed of secrets. A `gcloud storage rm`/`gsutil rm` step carrying
# older_than_days resolves its glob against a live `ls -l` and deletes only
# the objects older than the named age ("delete only objects the runbook
# names by prefix and age"), capped at the runbook's size bound.

# The scrubbed fix environment: process plumbing only. Secrets ride the
# install's own mechanisms (gcloud's config dir, ssh agent), not env vars -
# anything a specific command needs beyond this is named in the runbook's
# `fix_env` list.
_FIX_ENV_KEEP = frozenset({
    "PATH", "PATHEXT", "HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH",
    "SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP", "TMPDIR",
    "LANG", "LC_ALL", "LC_CTYPE", "TZ", "CLOUDSDK_CONFIG",
    "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "APPDATA", "LOCALAPPDATA",
})

_LS_LINE = re.compile(
    r"^\s*\d+\s+(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z?)\s+(gs://\S+)\s*$")

MAX_DELETE_OBJECTS = 200     # hard cap when a runbook's size_bound has no number


def _fix_env(extra_names) -> dict:
    """Minimal env for fix commands: PATH/HOME-shaped plumbing plus the env
    var NAMES the runbook's fix_env declares. Everything else - tokens,
    proxies, agent env - stays out of the child."""
    env = {k: v for k, v in os.environ.items() if k.upper() in _FIX_ENV_KEEP}
    for name in extra_names or ():
        if name in os.environ:
            env[name] = os.environ[name]
    return env


def _ls_argv(rm_argv: list[str]) -> list[str]:
    """`gcloud storage rm gs://p/**` -> `gcloud storage ls -l gs://p/**`
    (same pattern, read-only)."""
    if rm_argv[:1] == ["gsutil"]:
        return ["gsutil", "ls", "-l"] + [a for a in rm_argv[2:]
                                         if not a.startswith("-")]
    return ["gcloud", "storage", "ls", "-l"] + [a for a in rm_argv[3:]
                                              if not a.startswith("-")]


def _rm_argv(rm_argv: list[str], name: str) -> list[str]:
    """The rm argv with its gs:// pattern replaced by one concrete object
    name - the same verb and flags, the listing's own names."""
    return [name if a.startswith("gs://") else a for a in rm_argv]


def _parse_ls(text: str) -> list[tuple[datetime, str]]:
    """(mtime, object name) pairs out of an `ls -l` listing."""
    out = []
    for line in (text or "").splitlines():
        m = _LS_LINE.match(line)
        if not m:
            continue
        try:
            dt = datetime.fromisoformat(m.group(1).replace("Z", "+00:00"))
            out.append((dt.replace(tzinfo=None), m.group(2)))
        except ValueError:
            continue
    return out


def _size_cap(size_bound: str) -> int:
    """The first integer in `size_bound` ("50 objects") as the delete cap;
    MAX_DELETE_OBJECTS when the bound names no number."""
    m = re.search(r"\d+", size_bound or "")
    return int(m.group(0)) if m else MAX_DELETE_OBJECTS


def _guarded_delete(step: DiagnoseStep, argv: list[str], label: str, cfg: dict,
                    env: dict, run, now: datetime, cap: int) -> dict:
    """Resolve a guarded rm glob: list the matching objects, keep the ones
    older than older_than_days, delete each with the runbook's own rm verb.
    The listing failing (or matching more than the size bound) refuses the
    whole step - a delete it cannot account for does not run."""
    commands = []
    list_step = DiagnoseStep(where=step.where, argv=tuple(_ls_argv(argv)))
    largv, llabel = _wrap(list_step, cfg)
    res = _run_listing(run, largv, cfg["timeout_s"], env)
    out = _scrub(str(res.get("out") or ""))
    commands.append({"run": llabel, "argv": largv, "rc": res.get("rc"),
                     "out": out[-400:], "guard": "list"})
    if res.get("timed_out"):
        return {"commands": commands, "ok": False, "timed_out": True,
                "blocked": "delete guard: listing timed out"}
    if res.get("rc") is None or int(res["rc"]) != 0:
        return {"commands": commands, "ok": False,
                "blocked": "delete guard: could not list the prefix"}
    objs = _parse_ls(out)
    cutoff = now - timedelta(days=step.older_than_days)
    old = [(dt, n) for dt, n in objs if dt <= cutoff]
    fresh = len(objs) - len(old)
    commands[-1]["objects"] = len(objs)
    if len(old) > cap:
        commands[-1]["blocked"] = (f"{len(old)} stale objects over the "
                                   f"{cap} size bound")
        return {"commands": commands, "ok": False,
                "blocked": f"delete guard: {len(old)} objects over size bound {cap}"}
    for _, name in old:
        rargv, rlabel = _wrap(
            DiagnoseStep(where=step.where, argv=tuple(_rm_argv(argv, name))), cfg)
        res = run(rargv, cfg["fix_timeout_s"], env)
        commands.append({"run": rlabel, "argv": rargv, "rc": res.get("rc"),
                         "out": _scrub(str(res.get("out") or ""))[-400:],
                         "guard": "delete", "skipped_fresh": fresh})
        if res.get("timed_out"):
            return {"commands": commands, "ok": False, "timed_out": True}
        if res.get("rc") is None or int(res["rc"]) != 0:
            return {"commands": commands, "ok": False}
    return {"commands": commands, "ok": True,
            "deleted": len(old), "skipped_fresh": fresh}


def run_fix(steps: tuple[DiagnoseStep, ...], cfg: dict, *, env_names=(),
            size_bound: str = "", run=_run_one, now: datetime | None = None,
            dry_run: bool = False) -> dict:
    """Run a signed-off runbook's fix list in order. Each step is argv under
    cfg['fix_timeout_s'] and the scrubbed env; command, exit code and output
    tail all ride `commands` for the audit log. Stops at the first failed
    step. dry_run runs only the read-only listings and reports what it
    would do."""
    env = _fix_env(env_names)
    now = now or datetime.now()
    cap = _size_cap(size_bound)
    commands: list[dict] = []
    out = {"commands": commands, "ok": True, "timed_out": False,
           "dry_run": dry_run, "blocked": ""}
    for step in steps:
        argv, label = _wrap(step, cfg)
        if dry_run:
            entry = {"run": label, "argv": argv, "dry_run": True}
            if step.older_than_days and _is_gcs_rm(list(argv)):
                # the listing is read-only - safe to resolve for the report
                list_step = DiagnoseStep(where=step.where,
                                         argv=tuple(_ls_argv(list(argv))))
                largv, _ = _wrap(list_step, cfg)
                res = _run_listing(run, largv, cfg["timeout_s"], env)
                cutoff = now - timedelta(days=step.older_than_days)
                objs = [(dt, n) for dt, n in _parse_ls(str(res.get("out") or ""))
                        if dt <= cutoff]
                entry["would_delete"] = [n for _, n in objs][:cap]
                entry["would_delete_over_cap"] = max(0, len(objs) - cap)
            commands.append(entry)
            continue
        if step.older_than_days and _is_gcs_rm(list(argv)):
            res = _guarded_delete(step, argv, label, cfg, env, run, now, cap)
            commands.extend(res["commands"])
            if res.get("blocked"):
                out["ok"] = False
                out["blocked"] = res["blocked"]
                return out
            if not res["ok"]:
                out["ok"] = False
                out["timed_out"] = bool(res.get("timed_out"))
                return out
            continue
        res = run(argv, cfg["fix_timeout_s"], env)
        commands.append({"run": label, "argv": argv, "rc": res.get("rc"),
                         "out": _scrub(str(res.get("out") or ""))[-400:],
                         "err": _scrub(str(res.get("err") or ""))[-400:]})
        if res.get("timed_out"):
            out.update(ok=False, timed_out=True)
            return out
        if res.get("rc") is None or int(res["rc"]) != 0:
            out["ok"] = False
            return out
    return out
