"""One command that says whether this install is ready to run unattended.

The capability report (``--capabilities``, also appended to the normal run) is
the degraded-install view: what exists rather than what is missing. A Newcomer
install with no agent CLIs still gets the queue, board, web UI, pulse and
deterministic work - the agents and paid lanes bolt on when they appear.
"""

from __future__ import annotations

import csv
import dataclasses
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from agentflow_loop import (accounts, accounts_stamp, boot_overseer_task, core_task, default_base, hard_stop,
                            rejection_telemetry, secrets_cmd, tick_watchdog,
                            verify_deps, verify_recipe)

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


#: The quality cache is "not working" past this age: the detached worker
#: refreshes suites daily, so a week-old entry means it is not getting through.
QUALITY_STALE_FAIL = timedelta(days=7)


def quality_cache_checks(settings, now: datetime | None = None) -> list[tuple[bool, str]]:
    """The doctor row for the backlog quality cache (cache age, never-measured
    repos and why - a dirty checkout is never measured), or [] when every
    measurement is fresh. Not-ok only when something is a week stale."""
    from agentflow_loop import backlog, quality
    policy = backlog.load_policy(settings.backlog_policy)
    status = backlog.quality_status(settings.workspace, policy, settings.state_dir,
                                    now or datetime.now())
    line = quality.format_status(status)
    if line is None:
        return []
    oldest = max([a for _r, _k, a in status["stale"]], default=0)
    return [(not (oldest > QUALITY_STALE_FAIL.total_seconds()), line)]


def _NO_REFETCH(repo):                                                   # noqa: N802
    """The pulse's identity refetch seam: never fetches. A hung ssh fetch on
    the `watch` path is what ate the flow level's whole hard-stop budget
    (Pulse_Watch_Stall WP1); the hand-run `agentflow doctor` keeps the real
    peer_seen.remote_directory self-heal."""
    return None

# Free-tier keys the wizard detects/offers. A key in the environment or in the
# install's secrets file lights the "free" lane.
KEY_VARS = ("OPENROUTER_API_KEY", "GROQ_API_KEY", "GEMINI_API_KEY",
            "AI_GATEWAY_API_KEY")

AGENT_CLIS = ("claude", "devin", "openclaw", "gh", "antigravity")
AGENT_HINTS = {
    "claude": "install Claude Code and `claude auth login`, then re-run `agentflow setup`",
    "devin": "not found; set [cli] devin or add devin to PATH",
    "openclaw": "optional - only for the OpenClaw relay",
    "gh": "winget install GitHub.cli",
    "antigravity": "not found; set [cli] antigravity or ANTIGRAVITY_CLI_PATH",
}


def read_mcp_registration(settings) -> dict | None:
    """The `mcpServers.directive-queue` object from `~/.claude.json` (user scope), or
    None - not `claude mcp get`'s text (it omits command/args/env on some versions
    and misreads a correct registration); the stored config is authoritative."""
    path = Path.home() / ".claude.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data.get("mcpServers", {}).get("directive-queue")


def mark_done_check(reg_env: dict) -> tuple[bool, str]:
    """Can the registered directive-queue session mark Done? Derived from its
    DQ_ACTOR against the queue's own actor tables: ok when human-shaped
    (robert-claude*, tobor-chat, robert-slack) or a delegate on an install with
    [queue] delegate = true; warn otherwise with mark_done's one-sentence fix
    (the 2026-09-28 cleanroom overseer hit the first refused Done). The config
    read uses the registration's AGENTFLOW_CONFIG; only the actor name is
    printed, never a token."""
    from directive_queue_mcp import config as qconfig, queue_block as qb
    env = {k: str(v) for k, v in (reg_env or {}).items()}
    env.setdefault("AGENTFLOW_CONFIG", os.environ.get("AGENTFLOW_CONFIG", ""))
    actor = env.get("DQ_ACTOR") or "unknown"        # service.current_actor's stdio default
    if actor in qb.HUMAN_ACTORS or actor.startswith("robert-claude-"):
        return True, f"mcp directive-queue: mark Done - {actor} is Robert at the keyboard"
    try:
        delegates = qconfig.delegate_actors(env)
    except ValueError as exc:
        return False, f"mcp directive-queue: mark Done - {exc}"
    if actor in (delegates | qb.OVERSEER_ACTORS) and qconfig.delegate_enabled(env):
        return True, f"mcp directive-queue: mark Done - {actor} is a delegate (merged work only)"
    return False, (f"mcp directive-queue: mark Done - this session ({actor}) cannot; "
                   f"{qconfig.done_path_fix(actor)}")


def _norm(value) -> str:
    return str(value).replace("/", "\\").lower()


def running_python_processes() -> list[tuple]:
    """(ExecutablePath, CommandLine, ProcessId, ParentProcessId) per running python*, via CIM."""
    cmd = ("Get-CimInstance Win32_Process -Filter \"Name like 'python%'\" "
           "| Select-Object ExecutablePath,CommandLine,ProcessId,ParentProcessId | ConvertTo-Json")
    r = subprocess.run(["powershell", "-NoProfile", "-Command", cmd], capture_output=True,
                       text=True, timeout=30, stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    if r.returncode != 0 or not r.stdout.strip():
        return []
    data = json.loads(r.stdout)
    rows = data if isinstance(data, list) else [data]
    return [(str(row.get("ExecutablePath") or ""), str(row.get("CommandLine") or ""),
             row.get("ProcessId"), row.get("ParentProcessId"))
            for row in rows if isinstance(row, dict)]


def running_processes() -> list[tuple]:
    """(Name, CommandLine, ProcessId, ParentProcessId) per running process, via CIM -
    running_python_processes's unfiltered sibling: the overseer ACP check watches
    devin.exe, which is not a python process."""
    cmd = ("Get-CimInstance Win32_Process "
           "| Select-Object Name,CommandLine,ProcessId,ParentProcessId | ConvertTo-Json")
    r = subprocess.run(["powershell", "-NoProfile", "-Command", cmd], capture_output=True,
                       text=True, timeout=30, stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    if r.returncode != 0 or not r.stdout.strip():
        return []
    data = json.loads(r.stdout)
    rows = data if isinstance(data, list) else [data]
    return [(str(row.get("Name") or ""), str(row.get("CommandLine") or ""),
             row.get("ProcessId"), row.get("ParentProcessId"))
            for row in rows if isinstance(row, dict)]


def _proc_row(row) -> tuple:
    """Normalize a process-list row to (name, command_line, pid, ppid, env). The
    seam accepts (name, cmd, pid, ppid[, env]) tuples/lists or dicts with
    name/command_line/pid/ppid plus an optional `env` text - env is what a test
    injects to show DQ_ACTOR/AGENTFLOW_AGENT, which Win32_Process cannot read."""
    if isinstance(row, dict):
        return (str(row.get("name") or row.get("Name") or ""),
                str(row.get("cmd") or row.get("command_line") or row.get("CommandLine") or ""),
                row.get("pid", row.get("ProcessId")),
                row.get("ppid", row.get("ParentProcessId")),
                str(row.get("env") or ""))
    parts = list(row) + [None] * (5 - len(row))
    return (str(parts[0] or ""), str(parts[1] or ""), parts[2], parts[3],
            str(parts[4] or ""))


def _is_devin_acp(name: str, cmd: str) -> bool:
    """A `devin acp` process: the devin binary (name or command line) with `acp`
    as an argument - not a `devin -p` print run and not an unrelated 'acp'
    substring."""
    text = f"{name} {cmd}".lower()
    return "devin" in text and re.search(r"(?:^|[\s/\\])acp(?:\s|$)", text) is not None


def _overseer_install_of(text: str, settings) -> str:
    """The install a devin-acp overseer process belongs to, in the canonical
    short-suffix form so `devin-tower-overseer` and the driver's own unattributed
    child land in the same `tower` bucket: the mailbox name's suffix when the
    row shows one, else this install's name - an unattributed overseer session
    still counts against the install doctor is checking."""
    from directive_queue_mcp import queue_block as qb
    match = re.search(r"devin-([a-z0-9]+)-overseer", text.lower())
    install = match.group(1) if match \
        else str(getattr(settings, "name", "") or "this install")
    return qb.INSTALL_SUFFIXES.get(install, install)


def overseer_acu_dedup_checks(settings=None, *, lister=None) -> list[tuple[bool, str]]:
    """overseer_acu_dedup: exactly one resident overseer driver per install owns
    the ACU budget - one `devin acp` session (multi-instance spec §12). A second
    acp process attributable to the overseer actor means two beat loops are
    burning for one install; warn with the pids so the stale one can be killed.

    A session counts as the overseer's when its environment or command line
    shows the overseer actor (DQ_ACTOR=devin-overseer, AGENTFLOW_AGENT=
    devin-<install>-overseer), when overseer-driver.json recorded its pid, or
    when it descends from a live `overseer-driver` process. `lister` is the
    process-list seam (see _proc_row for the row shape); an unreadable list is
    the check's honest unknown - it never crashes doctor."""
    try:
        rows = (lister or running_processes)()
    except (OSError, ValueError, subprocess.SubprocessError):
        rows = None
    if not rows:
        return [(True, "overseer acu: process list unreadable or empty - skipped")]
    recs = [_proc_row(row) for row in rows]
    driver_pids = {pid for _name, cmd, pid, _ppid, _env in recs
                   if pid is not None and "overseer-driver" in cmd.lower()}
    acp_pid = _overseer_acp_pid(settings)
    by_install: dict[str, list] = {}
    for _name, cmd, pid, ppid, env in recs:
        if not _is_devin_acp(_name, cmd):
            continue
        text = f"{cmd} {env}"
        if pid is None:
            continue
        if pid == acp_pid or ppid in driver_pids or "overseer" in text.lower():
            by_install.setdefault(_overseer_install_of(text, settings), []).append(pid)
    out = [(False, f"overseer acu: {len(pids)} devin acp overseer sessions on "
                   f"{install} (pids {', '.join(str(p) for p in pids)}) - one resident "
                   "driver per install owns the ACU budget; kill the extra before it "
                   "burns a second beat")
           for install, pids in sorted(by_install.items()) if len(pids) > 1]
    if out:
        return out
    total = sum(len(pids) for pids in by_install.values())
    if total == 1:
        label = "one resident overseer session"
    elif total:
        label = f"{total} overseer sessions across installs - one per install"
    else:
        label = "no devin acp overseer session seen"
    return [(True, f"overseer acu: {label}")]


def _queue_servers(lister=None) -> list[tuple] | None:
    """(ExecutablePath, CommandLine, ProcessId, ParentProcessId) per live
    `directive_queue_mcp.server` process - the filtered set both server checks
    read. None when the process list could not be read.

    A venv's python.exe on Windows is a launcher that starts the base interpreter as its child
    with the same command line. That child is the same server, not a second install
    (2026-09-21: this false alarm blocked `install-task pulse`).
    """
    try:
        rows = (lister or running_python_processes)()
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    servers = [(tuple(r) + (None, None))[:4] for r in rows if "directive_queue_mcp.server" in str(r[1])]
    server_pids = {pid for _, _, pid, _ in servers if pid is not None}
    return [s for s in servers if s[3] is None or s[3] not in server_pids]


def _install_root(exe) -> str:
    norm = _norm(exe)
    marker = "\\.venv\\scripts\\"
    return norm.split(marker)[0] if marker in norm else norm


def queue_server_installs(lister=None) -> list[str] | None:
    """Distinct install roots currently serving `directive_queue_mcp.server`.

    None when the process list could not be read — an honest "unknown", never a silent
    pass. Two live servers (a stale DirectiveQueueMCP-repo one ran beside this install's
    on 2026-09-21) write run records to two different log dirs, and which one a dispatch
    lands in depends on which client approved it.
    """
    servers = _queue_servers(lister)
    if servers is None:
        return None
    return sorted({_install_root(exe) for exe, _, _, _ in servers})


def queue_server_pids(lister=None) -> dict[str, int] | None:
    """{install_root: pid} for the same filtered set queue_server_installs reports.

    Same None-on-unreadable contract; a row whose pid the lister did not
    provide contributes nothing (its start time cannot be measured).
    """
    servers = _queue_servers(lister)
    if servers is None:
        return None
    return {_install_root(exe): pid for exe, _, pid, _ in servers if pid is not None}


def _queue_head_timestamp(repo_root) -> int | None:
    """Newest commit touching `packages/queue` in `repo_root`, as Unix epoch seconds."""
    try:
        r = subprocess.run(
            ["git", "-C", str(repo_root), "log", "-1", "--format=%ct", "--", "packages/queue"],
            capture_output=True, text=True, timeout=15, stdin=subprocess.DEVNULL,
            creationflags=_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0 or not r.stdout.strip():
        return None
    try:
        return int(r.stdout.strip())
    except ValueError:
        return None


def _queue_missing(started: float, git=None) -> str:
    """" - missing: <sha> <subject>; ... (+n more); reconnect <verdict>" naming the
    packages/queue commits a server started at `started` never loaded - the range
    from the newest queue commit before its start to HEAD, capped at five. The
    verdict is "matters now" when any missing commit touches the server code
    itself, "when convenient" otherwise. "" when git cannot say - an honest
    unknown, like the check's other unreadable answers."""
    from agentflow_loop.config import REPO_ROOT
    g = git or _git
    since = datetime.fromtimestamp(started).isoformat(timespec="seconds")
    code, base = g(REPO_ROOT, "rev-list", "-1", f"--before={since}", "HEAD",
                   "--", "packages/queue")
    if code != 0 or not base.strip():
        return ""
    base = base.splitlines()[0].strip()
    code, out = g(REPO_ROOT, "log", "--format=%h %s", f"{base}..HEAD",
                  "--", "packages/queue")
    if code != 0:
        return ""
    lines = [line.strip() for line in out.splitlines() if line.strip()]
    if not lines:
        return ""
    shown = "; ".join(lines[:5])
    if len(lines) > 5:
        shown += f" +{len(lines) - 5} more"
    code, names = g(REPO_ROOT, "diff", "--name-only", f"{base}..HEAD", "--",
                    "packages/queue/directive_queue_mcp/server.py",
                    "packages/queue/directive_queue_mcp/service.py",
                    "packages/queue/directive_queue_mcp/queue_block.py")
    verdict = ("reconnect matters now" if code == 0 and names.strip()
               else "reconnect when convenient")
    return f" - missing: {shown}; {verdict}"


def _overseer_acp_pid(settings) -> int | None:
    """The resident overseer driver's `devin acp` child pid, from its state
    file (overseer-driver.json's acp_pid). None when there is no driver, the
    file is unreadable, or no settings were given - owner unknown, same
    honesty as the check's other unreadable answers."""
    if settings is None:
        return None
    try:
        from agentflow_loop import overseer_driver
        pid = int((overseer_driver.load_state(settings) or {}).get("acp_pid") or 0)
        return pid or None
    except Exception:                                                    # noqa: BLE001
        return None


def _reconnect_hint(ppid, acp_pid) -> str:
    """The stale-server row's fix text. A server parented to the resident
    overseer driver's `devin acp` child has no `/mcp` a human can run - the
    driver owns that session, and it reloads the code when the driver next
    respawns it (reporting only: doctor never respawns anything). Every other
    parent keeps the manual reconnect hint."""
    try:
        if acp_pid is not None and int(ppid) == acp_pid:
            return ("its parent is the overseer driver's devin acp - it reloads "
                    "when the driver respawns its session")
    except (TypeError, ValueError):
        pass
    return ("reconnect the queue MCP (/mcp in Claude Code) "
            "(name it: `/mcp reconnect directive-queue`)")


def stale_queue_server_checks(settings=None, *, lister=None, proc_started=None,
                              queue_head_at=None, git=None) -> list[tuple[bool, str]]:
    """A live queue MCP server started before the newest `packages/queue` commit
    is still serving the old code - every client attached to it sees the old
    tools until it reconnects. Doctor only reports; it never kills or restarts.
    The row names the commits the server misses so a session can judge whether
    reconnecting matters now or can wait.
    """
    servers = _queue_servers(lister)
    if not servers:
        return []
    by_root = {_install_root(exe): (pid, ppid) for exe, _, pid, ppid in servers
               if pid is not None}
    if queue_head_at is None:
        from agentflow_loop.config import REPO_ROOT
        queue_head_at = _queue_head_timestamp(REPO_ROOT)
    if queue_head_at is None:
        return []
    if proc_started is None:
        from directive_queue_mcp import runner as queue_runner
        proc_started = queue_runner._proc_started
    acp_pid = _overseer_acp_pid(settings)
    out = []
    for root, (pid, ppid) in sorted(by_root.items()):
        started = proc_started(pid)
        if started is None or started >= queue_head_at:
            continue
        out.append((False, f"queue mcp: {root} server (pid {pid}) predates the newest "
                           f"packages/queue commit{_queue_missing(started, git)} - "
                           f"{_reconnect_hint(ppid, acp_pid)}"))
    return out


def queue_server_code_checks(whoami=None, code_differ=None) -> list[tuple[bool, str]]:
    """A running queue MCP serves the modules it was spawned with - Python never
    reloads into a live process, so a server started before a packages/queue
    merge keeps handing dispatches the old env (the 2026-09-26 cleanroom run
    died on a pre-#302 basetemp exactly this way). whoami's code_commit is the
    HEAD the server loaded; disk_head is the same checkout's HEAD now. Differing
    HEADs alone are not the signal - every queue status write is a commit on
    main, so they drift apart within minutes on every install. The warn fires
    only when the diff between them touches the code the server runs
    (packages/, pyproject.toml, uv.lock).

    The probe is in-process - the simplest existing seam: through the `doctor`
    MCP tool this reads the live server itself. A standalone `agentflow doctor`
    imports fresh code and can only see its own, so a separately running stale
    server is invisible to it (stale_queue_server_checks' start-time probe is
    the one that catches that case). Equal or unverifiable values say nothing;
    the warn text carries the limit."""
    try:
        report = (whoami or _server_whoami)()
        loaded, disk = report.get("code_commit"), report.get("disk_head")
    except Exception:                                                    # noqa: BLE001
        return []
    if not loaded or not disk or loaded == disk:
        return []
    if (code_differ or _server_code_differs)(loaded, disk) is not True:
        return []
    return [(False, f"queue MCP server is running stale code (loaded {str(loaded)[:10]}, "
                    f"disk at {str(disk)[:10]}); restart it - this probes the server "
                    "hosting the doctor call, so a shell-run `agentflow doctor` sees "
                    "only its own fresh code")]


def _mcp_self_refresh(settings) -> bool:
    """The [mcp] self_refresh switch from this install's config; absent means off."""
    source = getattr(settings, "source", None) if settings is not None else None
    if not source:
        return False
    try:
        from directive_queue_mcp.launcher_config import load_mcp_config
        return bool(load_mcp_config(source).get("self_refresh"))
    except Exception:                                                    # noqa: BLE001
        return False


def _registered_as_launcher(registration) -> bool | None:
    """True/False when the registration is known, None when there is none."""
    if not isinstance(registration, dict):
        return None
    args = [str(a) for a in registration.get("args") or []]
    return "directive_queue_mcp.launcher" in args


# Every module the running launcher process imported: a change to any of them
# leaves the launcher stale, which only a named reconnect fixes.
_LAUNCHER_MODULES = ("launcher", "launcher_config", "launcher_recovery",
                     "launcher_spawn", "launcher_state", "code_drift")


def launcher_checks(settings=None, *, registration=None, state_reader=None,
                    git=None, repo_dir=None) -> list[tuple[bool, str]]:
    """The stable-launcher rows: pinned code, wrong registration, stale launcher.

    The launcher is the process a client still owns when the server beneath it
    has been replaced, so only its state file can say what is really serving.
    Every seam is injectable: state_reader receives the state-file path, git is
    doctor's usual `git -C` seam, and registration is the stored Claude entry.
    """
    from directive_queue_mcp import launcher_state
    repo = Path(repo_dir) if repo_dir is not None else None
    if repo is None:
        try:
            from agentflow_loop.config import REPO_ROOT
            repo = REPO_ROOT
        except Exception:                                                # noqa: BLE001
            return []
    g = git or _git
    state_path = launcher_state.path(getattr(settings, "state_dir", "")) \
        if settings is not None else launcher_state.path("")
    try:
        state = (state_reader or launcher_state.read)(state_path)
    except Exception:                                                    # noqa: BLE001
        state = {}
    if not isinstance(state, dict):
        state = {}
    disk_code, disk_out = g(repo, "rev-parse", "HEAD")
    disk_sha = disk_out.strip() if disk_code == 0 else ""
    out: list[tuple[bool, str]] = []
    if state.get("pinned"):
        good = str(state.get("good_sha") or state.get("child_sha") or "?")[:7]
        bad = str(state.get("pinned_sha") or disk_sha or "?")[:7]
        count = int(state.get("fast_exits") or 0)
        out.append((False, f"queue MCP launcher is pinned to {good}: the new code at "
                           f"{bad} crashed {count} times on start; fix the code, then "
                           "reconnect directive-queue by name"))
    if _mcp_self_refresh(settings) and _registered_as_launcher(registration) is False:
        out.append((False, "self_refresh is on but directive-queue is registered as "
                           "the plain server; re-run setup to register the launcher"))
    loaded = str(state.get("launcher_sha") or "")
    if loaded and disk_sha and loaded != disk_sha:
        code, _ = g(repo, "diff", "--quiet", loaded, disk_sha, "--",
                    *(f":(top)packages/queue/directive_queue_mcp/{name}.py"
                      for name in _LAUNCHER_MODULES))
        if code == 1:
            out.append((False, "the launcher is stale; /mcp reconnect directive-queue "
                               "(name it, a bare reconnect skips connected servers)"))
    return out


def _code_paths_differ(repo_dir, loaded, disk) -> bool | None:
    """`git diff --quiet <loaded> <disk>` scoped to the code a queue MCP serves:
    packages/ plus the dependency manifests. True on a real difference, False on
    a docs/status-only one, None when git cannot answer (not a repo, an
    unreachable sha) - an honest unknown, matching the whoami contract. The
    definition itself is shared with the queue server's `hello` heartbeat
    through directive_queue_mcp.code_drift."""
    from directive_queue_mcp import code_drift
    return code_drift.paths_differ(repo_dir, loaded, disk)


def _server_code_differs(loaded, disk) -> bool | None:
    """_code_paths_differ inside the checkout the loaded directive_queue_mcp
    package resolves to - the same package _server_whoami reports on."""
    try:
        from directive_queue_mcp import server as queue_server
        return _code_paths_differ(Path(queue_server.__file__).resolve().parent,
                                  loaded, disk)
    except Exception:                                                    # noqa: BLE001
        return None


def _server_whoami() -> dict:
    """whoami() of the directive_queue_mcp.server loaded in THIS process - inside
    the `doctor` MCP tool that is the live queue server itself."""
    from directive_queue_mcp import server
    return server.whoami()


def _schtasks_csv() -> str | None:
    """Raw `schtasks /Query /FO CSV /V` stdout, or None when it cannot be run."""
    try:
        r = subprocess.run(["schtasks", "/Query", "/FO", "CSV", "/V"], capture_output=True,
                           text=True, timeout=30, stdin=subprocess.DEVNULL,
                           creationflags=_NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 else None


def _scheduled_task_rows(runner=None) -> list[tuple[str, str, str, bool]]:
    """(name, status, Task To Run, has the verbose action column) per scheduled task.

    [] on any failure (non-Windows, schtasks missing, bad output) - an unreadable
    answer, never a crash. Task names in the output carry a leading "\\" that is
    stripped before matching.
    """
    try:
        out = (runner or _schtasks_csv)()
        if not out:
            return []
        rows = []
        for row in csv.DictReader(io.StringIO(out)):
            name = str(row.get("TaskName") or "").lstrip("\\")
            if name:
                rows.append((name, str(row.get("Status") or "").strip(),
                             str(row.get("Task To Run") or "").strip(),
                             "Task To Run" in row))
        return rows
    except Exception:                                        # noqa: BLE001
        return []


def list_scheduled_tasks(runner=None) -> dict[str, str]:
    """Task name -> Status for every scheduled task, parsed from the verbose CSV.

    {} on any failure - callers treat it like queue_server_installs' None.
    """
    return {name: status for name, status, _action, _has_action in _scheduled_task_rows(runner)}


def _ps_task_priorities() -> str:
    r = subprocess.run(
        ["powershell", "-NoProfile", "-Command",
         "Get-ScheduledTask -TaskName 'AgentFlow*' -ErrorAction SilentlyContinue"
         " | ForEach-Object { '{0}|{1}' -f $_.TaskName, $_.Settings.Priority }"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=30, stdin=subprocess.DEVNULL,
        creationflags=_NO_WINDOW)
    return r.stdout or ""


def scheduled_task_priorities(runner=None) -> dict[str, int]:
    """Task name -> Settings.Priority for every AgentFlow* scheduled task.

    {} on any failure (non-Windows, PowerShell missing, bad output) - the
    priority check simply stays quiet when the read is not possible."""
    if runner is None and os.name != "nt":
        return {}
    try:
        out = (runner or _ps_task_priorities)()
        prios = {}
        for line in out.splitlines():
            name, _, prio = line.partition("|")
            if name.strip() and prio.strip().isdigit():
                prios[name.strip()] = int(prio.strip())
        return prios
    except Exception:                                        # noqa: BLE001
        return {}


_TASK_TARGET_SUFFIXES = frozenset({".py", ".pyw", ".cmd", ".ps1"})


def _split_task_action(action: str) -> list[str]:
    """Whitespace-split a `Task To Run` action, keeping Windows backslashes intact."""
    try:
        return shlex.split(action, posix=False)
    except ValueError:
        return action.split()


def _workspace_path(token: str, workspace) -> str | None:
    """`token` as a path under the install workspace, or None when it is not one."""
    value = token.strip().strip("'\"").rstrip(",;")
    if not re.match(r"^(?:[A-Za-z]:[\\/]|[\\/])", value):
        return None

    def key(text) -> str:
        return str(text).replace("/", "\\").rstrip("\\").casefold()

    root = key(workspace)
    candidate = key(value)
    if candidate == root or candidate.startswith(root + "\\"):
        return value
    return None


def _workspace_root_pattern(workspace) -> str:
    """A regex for the workspace root accepting either Windows slash direction."""
    return "".join("[\\\\/]" if c in "\\/" else re.escape(c)
                   for c in str(workspace).rstrip("\\/"))


def _script_target_paths(action: str, workspace) -> list[str]:
    """Script paths referenced anywhere in an action, including inside a nested
    `cmd /c "set ... && "<script>""` quotation."""
    root = _workspace_root_pattern(workspace)
    quoted = re.compile(r'["\'](?P<path>' + root + r'(?:[\\/][^"\']+)?)["\']',
                        re.IGNORECASE)
    bare = re.compile(r'(?<![\w\\/])(?P<path>' + root + r'(?:[\\/][^\s"\'<>|&;,]+)?)',
                      re.IGNORECASE)
    paths = []
    for pattern in (quoted, bare):
        for match in pattern.finditer(action):
            value = match.group("path")
            if Path(value).suffix.lower() in _TASK_TARGET_SUFFIXES and value not in paths:
                paths.append(value)
    return paths


def _task_target_paths(action: str, workspace) -> list[str]:
    """Workspace paths a task action depends on: its executable plus script arguments."""
    tokens = _split_task_action(action)
    paths = []
    if tokens:
        executable = _workspace_path(tokens[0], workspace)
        if executable:
            paths.append(executable)
    for value in _script_target_paths(action, workspace):
        if value not in paths:
            paths.append(value)
    return paths


def scheduled_task_target_checks(settings, rows) -> list[tuple[bool, str]]:
    """The `scheduled task targets` row set: every workspace file a task action
    references must exist. A missing target on a Disabled rollback task is a warn;
    anywhere else it is a fail. No verbose action column means the targets are
    unknown, so the check stays quiet rather than claiming a pass."""
    workspace = getattr(settings, "workspace", None)
    if not workspace or not any(has_action for _n, _s, _a, has_action in rows):
        return []
    missing = []
    for name, status, action, has_action in rows:
        if not has_action:
            continue
        for path in _task_target_paths(action, workspace):
            if Path(path).exists():
                continue
            suffix = " (disabled)" if status.lower() == "disabled" else ""
            missing.append((False, f'scheduled task targets: "{name}" missing {path}{suffix}'))
    if missing:
        return missing
    return [(True, "scheduled task targets: all referenced files exist")]


# Scheduled tasks doctor checks live state for: kind -> (task name, expected when).
# `AgentFlow Tick` is not here - a dead tick cannot report itself, and a missing
# one is visible in the pulse's wake history. `AgentFlow Collective` is expected
# on every install (setup registers it - it is what makes this install visible
# to its peers), reported below the loop: a missing one is a fail, not the
# informational "not registered" its siblings get.
EXPECTED_TASKS = (("pulse", "AgentFlow Pulse"), ("web", "AgentFlow Web"),
                  ("chat", "AgentFlow Chat"))
COLLECTIVE_TASK = "AgentFlow Collective"


def _task_checks(settings, task_lister=None, priority_lister=None) -> list[tuple[bool, str]]:
    """Live scheduled-task state: a config or a memory note saying "disabled" is a
    claim, not a fact - check schtasks. Missing -> informational; Disabled -> warn;
    Ready/Running -> ok. AgentFlow Chat is only expected when [chat] adapters is
    non-empty; Pulse and Web are always expected. AgentFlow Collective is always
    expected, and missing is a fail - the row keeps the fastpath-prefixed wording
    because install_task's gate exempts `fastpath` rows: it must never refuse the
    very `agentflow install-task collective` that fixes it."""
    rows = _scheduled_task_rows(task_lister)
    tasks = {name: status for name, status, _action, _has_action in rows}
    if not tasks:
        return [(True, "scheduled tasks: schtasks unreadable - skipped")]
    adapters = (getattr(settings, "chat", None) or {}).get("adapters") or []
    out = []
    for kind, name in EXPECTED_TASKS:
        if kind == "chat" and not adapters:
            continue
        status = tasks.get(name)
        if status is None:
            out.append((True, f'scheduled task "{name}": not registered - '
                              f"run `agentflow install-task {kind}`"))
        elif status.lower() == "disabled" and kind == "web":
            # Postponed on purpose (docs/notes/2026-09-24-web-postponed-for-tui.md).
            out.append((True, f'scheduled task "{name}": disabled (postponed - '
                              "`agentflow watch` is the command point)"))
        elif status.lower() == "disabled":
            out.append((False, f'scheduled task "{name}": disabled'))
        else:
            out.append((True, f'scheduled task "{name}": {status.lower()}'))
    status = tasks.get(COLLECTIVE_TASK)
    if status is None:
        out.append((False, f"fastpath: '{COLLECTIVE_TASK}' scheduled task not "
                           "registered - run `agentflow install-task collective`"))
    elif status.lower() == "disabled":
        out.append((False, f'scheduled task "{COLLECTIVE_TASK}": disabled'))
    else:
        out.append((True, f'scheduled task "{COLLECTIVE_TASK}": {status.lower()}'))
    # The resident machine sampler's own task (WP5): only expected when
    # [profile] enabled is set - it is not in EXPECTED_TASKS because it does
    # not exist on installs without profiling. Missing is informational like
    # the other "not registered" rows; the task is what keeps `machine-sample
    # --serve` off a hand-started `uv run` child (a live one locks .venv shims
    # against uv sync).
    profile = getattr(settings, "profile", None)
    if isinstance(profile, dict) and profile.get("enabled"):
        name = "AgentFlow Machine Sample"
        status = tasks.get(name)
        if status is None:
            out.append((True, f'scheduled task "{name}": not registered - '
                              "run `agentflow install-task machine-sample`"))
        elif status.lower() == "disabled":
            out.append((False, f'scheduled task "{name}": disabled'))
        else:
            out.append((True, f'scheduled task "{name}": {status.lower()}'))
    # Scheduled_Task_Priority: every AgentFlow* task must register at Normal
    # (Priority 4); install_task used to leave the default 7, starving the
    # pulse under any Normal load. {} on non-Windows/unreadable -> quiet, and
    # all-Normal is quiet too; only violators get a (warn) row.
    prios = scheduled_task_priorities(priority_lister)
    for name, p in sorted(prios.items()):
        if p > 4:
            out.append((False, f'task priority "{name}": {p} (below Normal) - '
                               "re-register with `agentflow install-task`"))
    out += scheduled_task_target_checks(settings, rows)
    return out


def _mailbox_proxy(settings) -> str:
    """The resolved [mailbox] proxy for doctor's tailnet-capable probes:
    AGENTFLOW_MAILBOX_PROXY wins, else [mailbox] proxy in this install's config
    (settings.source) - the same read mailbox_checks performs. "" means direct."""
    from directive_queue_mcp import mailbox_client
    source = getattr(settings, "source", None)
    block = mailbox_client.config_block({"AGENTFLOW_CONFIG": str(source)}) if source else None
    return mailbox_client.proxy_url(block=block)


def peer_status_checks(settings, *, now=None, pulse=False) -> list[tuple[bool, str]]:
    """One `fastpath: peer <name> ...` row per configured peer, emitted from the
    same fetch swarm_status serves (collective.peer_statuses): a structured
    error word - fastpath_timeout, no_status_published, status_stale - with its
    one-line detail, never a bare "not reachable". Empty when no peer is
    configured. A peer's outage is a warn, never a fail: the failure is on the
    other install, not this one.

    pulse=True turns on the peer_health backoff: a peer inside its window gets
    the standing "unreachable since ... (next probe ...)" row instead of a new
    probe - once per window (peer_health's emit ledger), not once per beat. The
    default - a hand-run doctor - always probes for real.

    The resolved [mailbox] proxy rides the fastpath leg of every non-loopback
    peer (a userspace-tailscale install reaches tailnet addresses only through
    it), and a row that probed through it says "via proxy <p>"."""
    conf = getattr(settings, "collective", None) or {}
    if not any(isinstance(s, dict) for s in conf.get("peers") or []):
        return []
    from agentflow_loop import collective, peer_health
    from directive_queue_mcp import mailbox_client
    now = now or datetime.now()
    health = peer_health.PeerHealth(settings) if pulse else None
    proxy = _mailbox_proxy(settings)
    rows = []
    for entry in collective.peer_statuses(settings, now, pulse=pulse, proxy=proxy):
        name = entry.get("install") or "?"
        url = str(entry.get("url") or "")
        probed = bool(proxy and url and "fastpath" in (entry.get("tried") or ())
                      and not mailbox_client._loopback(url))
        via = f" via proxy {proxy}" if probed else ""
        if entry.get("error") == "backoff":
            # peer <name> unreachable since <iso> (next probe <iso>) - the
            # window's standing row, no probe was paid for this beat
            if health is not None and not health.report_backoff(
                    str(entry.get("url") or ""), now, site="peer_status_checks"):
                continue                        # this window's row already went out
            rows.append((False, f"fastpath: peer {name} {entry.get('detail')}"))
        elif entry.get("error"):
            # `via` rides the tail: _classify's peer-row rule reads the error
            # word as the last word before " - ", so it can't sit before it.
            tail = f" ({via.strip()})" if via else ""
            rows.append((False, f"fastpath: peer {name} {entry['error']} - "
                                f"{entry.get('detail') or 'the status fetch failed'}{tail}"))
        else:
            rows.append((True, f"fastpath: peer {name} answers{via}"))
    return rows


PULSE_TASK = "AgentFlow Pulse"
PULSE_TASK_HISTORY = "pulse-task.json"     # state_dir: the refusal streak survives doctor runs
LEVELS_STALE_S = 600                       # a Running pulse this quiet is hung, not busy

#: `Last Result` codes that mean the scheduler refused a new pulse instance while
#: the previous one was still running (0x800710E0) or would not stop (0x8004131F).
ALREADY_RUNNING_CODES = frozenset({0x800710E0, 0x8004131F})


def _pulse_task_info(name: str) -> dict | None:
    """{"status", "last_result"} for one task via `schtasks /Query /TN /V /FO CSV`;
    None when schtasks cannot answer (non-Windows, task missing, bad output)."""
    try:
        r = subprocess.run(["schtasks", "/Query", "/TN", name, "/V", "/FO", "CSV"],
                           capture_output=True, text=True, timeout=30,
                           stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0 or not r.stdout.strip():
        return None
    try:
        rows = list(csv.DictReader(io.StringIO(r.stdout)))
    except Exception:                                                    # noqa: BLE001
        return None
    if not rows:
        return None
    row = rows[0]
    return {"status": str(row.get("Status") or "").strip(),
            "last_result": str(row.get("Last Result") or "").strip()}


def _result_code(text) -> int | None:
    """A Last Result field as an unsigned HRESULT: hex, decimal and negative-signed
    spellings of the same code all match."""
    text = str(text or "").strip()
    try:
        value = int(text, 16) if text.lower().startswith("0x") else int(text)
    except ValueError:
        return None
    return value & 0xFFFFFFFF


def _task_history(settings) -> dict:
    try:
        data = json.loads((Path(settings.state_dir) / PULSE_TASK_HISTORY)
                          .read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, AttributeError):
        return {}


def _save_task_history(settings, data: dict) -> None:
    try:
        Path(settings.state_dir).mkdir(parents=True, exist_ok=True)
        (Path(settings.state_dir) / PULSE_TASK_HISTORY).write_text(
            json.dumps(data, indent=1), encoding="utf-8")
    except OSError:
        pass                                # history is advisory; a failed write is fine


def pulse_task_checks(settings, *, task_info=None, now=None,
                      save=True) -> list[tuple[bool, str]]:
    """The pulse's own health, seen from the scheduler's side.

    Two fingerprints of the 2026-09-25 freeze: Last Result refusing a new instance
    ("already running") twice in a row - a hung pulse holds the task against its
    next run - and the task reporting Running while levels.json has gone quiet
    (the pulse is in there and writing nothing). The refusal streak persists in
    state_dir so a doctor run days later still sees last night's refusals.
    `save=False` is the independent watchdog's read path: it must not advance
    the streak - a manual `agentflow watchdog` is not a real refusal."""
    now = now or datetime.now()
    out: list[tuple[bool, str]] = []
    try:
        info = (task_info or _pulse_task_info)(PULSE_TASK)
    except Exception:                                                    # noqa: BLE001
        info = None
    if info is None:
        return [(True, 'pulse task: schtasks unreadable - skipped')]

    code = _result_code(info.get("last_result"))
    history = _task_history(settings)
    if code in ALREADY_RUNNING_CODES:
        streak = int(history.get("streak") or 0) + 1
        if streak >= 2:
            out.append((False, f'pulse task: refused "instance already running" '
                               f"{streak} times in a row - a hung pulse holds the task"))
        else:
            out.append((True, 'pulse task: refused once ("instance already running") - watching'))
    else:
        streak = 0
        out.append((True, f"pulse task: last result {info.get('last_result') or 'unknown'}"))
    if save:
        _save_task_history(settings, {"streak": streak,
                                      "last_result": info.get("last_result"),
                                      "at": now.isoformat(timespec="seconds")})

    if str(info.get("status") or "").strip().lower() == "running":
        try:
            age = now.timestamp() - (Path(settings.state_dir) / "levels.json").stat().st_mtime
        except (OSError, AttributeError):
            age = None
        if age is None:
            out.append((False, "pulse task: Running but levels.json is missing"))
        elif age > LEVELS_STALE_S:
            out.append((False, f"pulse task: Running but levels.json is "
                               f"{int(age // 60)} min old - a hung pulse"))
    return out


# --- overseer liveness rows (Overseer_Survives_Session_Death WP4) -----------------
#
# The overseer is a durable service, not a pane: a dead resident driver, a
# driver whose devin acp session stayed down past the stale line, a Claude
# overseer heartbeat that stopped beating, or an overseer pane task whose last
# run failed are all warnings - each with the relaunch hint, never a restart
# from doctor itself.
OVERSEER_PANE_TASK = "AgentFlow Devin Overseer"
OVERSEER_ACP_DOWN_MIN = 15
CLAUDE_HEARTBEAT_STALE_MIN = 15


def _driver_lock(settings):
    """(pid, started) the resident overseer driver's lock records, or
    (None, None) - overseer_driver.driver_pid's shape, plus the start time the
    pid+start liveness check needs."""
    from agentflow_loop import overseer_driver, state as state_mod
    try:
        return state_mod._read_lock(overseer_driver.lock_path(settings))
    except OSError:
        return None, None


def _claude_heartbeat_age_s(settings, *, now=None) -> float | None:
    """Seconds since the install's Claude overseer heartbeat
    (<state_dir>/<suffix>-claude.heartbeat) last beat. The claude-loop beat
    writes a timestamp INSIDE the file, so content wins over mtime - a bare
    touch would otherwise read fresh. None when there is no file at all."""
    from directive_queue_mcp import queue_block as qb
    name = str(getattr(settings, "name", "") or "")
    suffix = qb.INSTALL_SUFFIXES.get(name, name)
    path = Path(settings.state_dir) / f"{suffix}-claude.heartbeat"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    now_ts = (now or datetime.now().astimezone()).timestamp()
    stamp = None
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            stamp = datetime.fromisoformat(line)
        except ValueError:
            try:
                stamp = datetime.strptime(line, "%Y-%m-%dT%H:%M:%S%z")
            except ValueError:
                continue
    if stamp is not None:
        if stamp.tzinfo is None:
            stamp = stamp.astimezone()
        return max(0.0, now_ts - stamp.timestamp())
    try:
        return max(0.0, now_ts - path.stat().st_mtime)
    except OSError:
        return None


def overseer_health_checks(settings, *, task_info=None, pid_check=None,
                           now=None) -> list[tuple[bool, str]]:
    """WP4's dead-man's-switch rows, report-only:

    - resident driver / devin acp: acp_pid null while the driver is alive past
      OVERSEER_ACP_DOWN_MIN minutes is the persistent-outage shape (the driver
      records open_fail_since / acp_last_good in overseer-driver.json);
    - the Claude overseer heartbeat stale past CLAUDE_HEARTBEAT_STALE_MIN - the
      dead-man's switch, with the relaunch hint;
    - the `AgentFlow Devin Overseer` pane task's Last Result non-zero."""
    now = now or datetime.now().astimezone()
    out: list[tuple[bool, str]] = []
    try:
        from agentflow_loop import overseer_driver, state as state_mod
        state = overseer_driver.load_state(settings) or {}
    except Exception:                                                    # noqa: BLE001
        state = {}
    try:
        pid, started = _driver_lock(settings)
        driver_live = pid is not None and state_mod._pid_alive(pid, started, pid_check)
    except Exception:                                                    # noqa: BLE001
        pid, driver_live = None, False
    acp_pid = state.get("acp_pid")
    if acp_pid:
        out.append((True, f"overseer driver: devin acp session up (pid {acp_pid})"))
    elif not driver_live:
        out.append((True, "overseer driver: not running - the pulse's overseer "
                          "level respawns it each pass"))
    else:
        def _stamp(key):
            try:
                return datetime.fromisoformat(str(state.get(key) or ""))
            except ValueError:
                return None
        down = _stamp("open_fail_since") or _stamp("acp_last_good")
        mins = (None if down is None
                else int((now - down).total_seconds() // 60))
        if mins is not None and mins >= OVERSEER_ACP_DOWN_MIN:
            out.append((False, f"overseer driver: devin acp session down {mins}m "
                               f"(>{OVERSEER_ACP_DOWN_MIN}m, driver pid {pid} alive) - a "
                               "persistent backend outage; the child's stderr tail is "
                               "in overseer-driver.log"))
        else:
            out.append((True, "overseer driver: devin acp session down"
                              + (f" {mins}m" if mins is not None else "")
                              + " - retrying"))

    age = _claude_heartbeat_age_s(settings, now=now)
    if age is None:
        out.append((True, "claude heartbeat: none yet - no claude overseer beat "
                          "has run on this install"))
    elif age > CLAUDE_HEARTBEAT_STALE_MIN * 60:
        out.append((False, f"claude heartbeat: stale {int(age // 60)}m "
                           f"(>{CLAUDE_HEARTBEAT_STALE_MIN}m) - the claude overseer "
                           "pane is dead; relaunch it by restarting the "
                           "'AgentFlow Overseer Terminal' task or opening "
                           "scripts/overseer_terminal.ps1"))
    else:
        out.append((True, f"claude heartbeat: {int(age)}s ago"))

    try:
        info = (task_info or _pulse_task_info)(OVERSEER_PANE_TASK)
    except Exception:                                                    # noqa: BLE001
        info = None
    if info is None:
        out.append((True, f'overseer pane task: "{OVERSEER_PANE_TASK}" not '
                          "registered or schtasks unreadable - "
                          "`agentflow install-task devin-overseer` registers it"))
    else:
        code = _result_code(info.get("last_result"))
        status = str(info.get("status") or "").strip().lower() or "registered"
        if code not in (None, 0):
            out.append((False, f'overseer pane task: "{OVERSEER_PANE_TASK}" last '
                               f"result {info.get('last_result')} - the pane exited "
                               "non-zero; the wrapper relaunches it on the next "
                               "trigger, or re-register with `agentflow install-task "
                               "devin-overseer`"))
        else:
            out.append((True, f'overseer pane task: "{OVERSEER_PANE_TASK}" {status}'))
    return out


def _cli_path(settings, tool: str) -> str:
    """The configured binary for a tool, defaulting to its PATH name."""
    return str(getattr(settings, f"{tool}_cli", tool) or tool)


def _hub_probe(hub: str, proxy: str = "") -> tuple[bool, str, dict]:
    """GET <hub>/health -> (reachable, detail, payload), through [mailbox] proxy when
    set. The payload is what makes a stale hub visible: its code_commit names the
    commit the process is serving."""
    from directive_queue_mcp import mailbox_client
    return mailbox_client.hub_health(hub, 3, proxy)


#: The paths a hub actually serves: the mailbox modules it runs plus the queue
#: package's mail/entity/identity code it imports (mail auth, typed mail).
HUB_PATHS = ("packages/loop/agentflow_loop/mailbox*.py",
             "packages/queue/directive_queue_mcp/mailbox*.py",
             "packages/queue/directive_queue_mcp/entity_*.py",
             "packages/queue/directive_queue_mcp/identity*")


def _hub_staleness_row(health: dict, git=None) -> tuple[bool, str] | None:
    """The mailbox.hub staleness row for one /health payload, or None when there
    is no code_commit to compare (a hub older than this check, or no checkout).
    The count is scoped to commits between the hub's sha and disk HEAD touching
    HUB_PATHS - whole-HEAD drift alone is queue bookkeeping, not staleness."""
    serving = str(health.get("code_commit") or "")
    if not serving:
        return None
    from agentflow_loop.config import REPO_ROOT
    g = git or _git
    code, out = g(REPO_ROOT, "rev-parse", "HEAD")
    disk = out.splitlines()[0].strip() if code == 0 and out.splitlines() else ""
    if not disk:
        return None
    if serving == disk:
        return True, f"serving {serving[:10]} (current)"
    code, out = g(REPO_ROOT, "rev-list", "--count", f"{serving}..{disk}",
                  "--", *HUB_PATHS)
    try:
        behind = int(out.strip()) if code == 0 else 0
    except ValueError:
        behind = 0
    if behind:
        return (False, f"hub serving {serving[:10]}, disk {disk[:10]}: {behind} hub "
                       "commits behind, restart the Mailbox task")
    return True, f"serving {serving[:10]}, disk {disk[:10]} - no hub code drift"


def _mcp_endpoint(hub: str, block: dict) -> str:
    """The queue MCP's Streamable HTTP URL beside a hub: same host, [mailbox]
    mcp_port else the hub's port + 1 (mailbox_mcp.port's rule)."""
    import urllib.parse
    parts = urllib.parse.urlsplit(hub)
    port = block.get("mcp_port") or (parts.port or 8789) + 1
    return f"http://{parts.hostname}:{port}/mcp"


def _mcp_probe(url: str, proxy: str = "") -> tuple[bool, str]:
    """A bare GET at the MCP endpoint: any HTTP answer (401 bearer required, 405,
    406 no Accept header) means the listener is up; only a connection failure is
    a finding. Never sends a token. `proxy` routes the request through
    mailbox_client's hub opener - the queue MCP beside a hub is hub-side traffic
    on a userspace-tailscale install, which has no other road to it."""
    import urllib.error
    import urllib.request
    from directive_queue_mcp import mailbox_client
    via = f" via proxy {proxy}" if proxy else ""
    try:
        with mailbox_client._open(urllib.request.Request(url), 3, proxy) as resp:
            return True, f"answers{via} (http {resp.status})"
    except urllib.error.HTTPError as exc:
        return True, f"answers{via} (http {exc.code}, bearer token required)"
    except Exception as exc:                                             # noqa: BLE001
        return False, f"unreachable{via} ({getattr(exc, 'reason', exc)})"


def _mcp_client_probe(url: str, token_file: Path | None,
                      client_probe=None, proxy: str = "") -> tuple[bool, str]:
    """The `mcp probe` doctor row: a real client handshake (initialize + the list
    calls) behind the endpoint's bare-GET row - a listener that answers GETs can
    still fail a client. The token is <state_dir>/identity/probe.token, a probe
    token the operator enrolled by hand; doctor never enrolls one. No file: the
    row stays ok and says so. A probe report with errors warns on the first.
    `proxy` hands the default probe the hub's HTTP proxy (the endpoint is
    hub-side traffic); an injected client_probe keeps its (url, token)
    signature."""
    if token_file is None or not token_file.is_file():
        return True, f"mcp probe: {url} skipped - no probe token"
    try:
        token = token_file.read_text(encoding="utf-8").strip()
    except OSError:
        return True, f"mcp probe: {url} skipped - probe token unreadable"
    if not token:
        return True, f"mcp probe: {url} skipped - no probe token"
    if client_probe is None:
        from agentflow_loop import mcp_probe as probe_mod
        client_probe = lambda u, t: probe_mod.probe(u, token=t, proxy=proxy)
    try:
        report = client_probe(url, token)
    except Exception as exc:                                            # noqa: BLE001
        return False, f"mcp probe: {url}: {exc}"
    errors = list(getattr(report, "errors", None) or [])
    if errors:
        return False, f"mcp probe: {url}: {errors[0]}"
    n_tools = len(getattr(report, "tools", None) or [])
    n_resources = (len(getattr(report, "resources", None) or [])
                   + len(getattr(report, "resource_templates", None) or []))
    n_prompts = len(getattr(report, "prompts", None) or [])
    return True, (f"mcp probe: {url} tools={n_tools} resources={n_resources} "
                  f"prompts={n_prompts}")


def _hub_log(hubs_url: str, token: str) -> list[dict] | None:
    """One hub's whole message log (`GET /log`): the mid set replication compares with.
    None when it does not answer - its /health row already says that."""
    from directive_queue_mcp import mailbox_client
    try:
        answer, _ = mailbox_client.request((hubs_url,), token, "GET", "/log",
                                           skip_dead=False)
        return answer["messages"]
    except mailbox_client.MailboxError:
        return None


def _relay_checks(block: dict, hubs: tuple, token_file: str, *,
                  relay=None, hub_log=None, branch=None) -> list[tuple[bool, str]]:
    """The relay branch's health: reachable or not, each hub's lag behind it (in-window
    keys the hub does not hold, mailbox_lag.behind), and outbox lines STUCK_OUTBOX_S old
    that no inbox carries - the stuck-outbox tell. Injected in tests; no network, no git."""
    from agentflow_loop import mailbox_relay
    from agentflow_loop.mailbox_lag import behind
    if relay is None:
        branch = branch or mailbox_relay.open_relay(block)
        if branch is None:
            return []
        try:
            relay = mailbox_relay.relay_status(branch)
        except Exception as exc:                                         # noqa: BLE001
            return [(False, f"mailbox relay: could not be checked ({exc})")]
    if not relay.get("reachable"):
        return [(False, "mailbox relay: unreachable - mail waits in outboxes "
                        "until the branch answers again")]
    out: list[tuple[bool, str]] = []
    tok = ""
    if not hub_log and token_file:
        from directive_queue_mcp import mailbox_client
        try:
            tok = mailbox_client.token(token_file)
        except Exception:                                                # noqa: BLE001
            tok = ""
    for hub in hubs:
        log_msgs = hub_log(hub) if hub_log else (_hub_log(hub, tok) if tok else None)
        if log_msgs is None:
            continue                                  # its /health row carries the down note
        lag = behind(relay, log_msgs)
        out.append((lag == 0, f"mailbox hub {hub}: {lag} message(s) behind the relay"
                    if lag else f"mailbox hub {hub}: in step with the relay"))
    stuck = relay.get("stuck") or []
    if stuck:
        out.append((False, f"mailbox relay: {len(stuck)} outbox message(s) over "
                           f"{mailbox_relay.STUCK_OUTBOX_S // 60} min old carry no inbox "
                           "copy - a replicator is wedged or the address never resolved"))
    return out


def mailbox_checks(settings, probe=None, mcp_probe=None,
                   client_probe=None, git=None, relay=None,
                   hub_log=None) -> list[tuple[bool, str]]:
    """Each [mailbox] hub_urls entry's /health (no token needed) and, beside each hub, the
    queue MCP endpoint `agentflow mailbox serve` runs in the same process (D1), plus
    a real client probe of that endpoint when a probe token exists (MCP_Compat_2), the
    relay branch's reachability, per-hub replication lag, and a stuck outbox.
    Nothing on an install without a [mailbox] block. A hub or endpoint that does not
    answer is a warn, not a fail: the rest of the install works without it. A test
    that injects a fake hub probe and no MCP probe gets the same fake for the
    endpoint, and client_probe replaces the client probe, so no doctor test ever
    reaches the network. The hub row also compares /health's code_commit against
    this checkout's hub-code head (HUB_PATHS): a restart that never confirmed
    leaves the hub serving old code while looking healthy to every peer."""
    from directive_queue_mcp import mailbox_client
    source = getattr(settings, "source", None)
    if not source:
        return []
    block = mailbox_client.config_block({"AGENTFLOW_CONFIG": str(source)})
    hubs = mailbox_client._hubs(block.get("hub_urls") or block.get("hub_url"))
    proxy = mailbox_client.proxy_url(block=block)
    out = []
    if block.get("strict") is False:
        # strict is the default; only an explicit opt-out warns (absent -> strict)
        out.append((False, "mailbox: strict off - unsigned mail from signing "
                           "peers is delivered"))
    from agentflow_loop import mailbox_manager, mailbox_relay, relay_snapshot
    state_dir = getattr(settings, "state_dir", None)
    # One shared, bounded relay read (one fetch, one batch blob read) for the
    # manager view here and relay_status in _relay_checks below.
    relay_branch = relay_snapshot.wrap(mailbox_relay.open_relay(block)) if block else None
    view, view_ok = {}, True
    if relay_branch is not None:
        try:
            view = mailbox_manager.collect_view(relay_branch)
        except Exception as exc:                                         # noqa: BLE001
            view_ok = False                  # no verdict on a view we could not read
            out.append((False, f"mailbox relay: partial - view unreadable ({exc})"))
    for hub in hubs:
        res = (probe or (lambda h: _hub_probe(h, proxy)))(hub)
        ok, detail = res[0], res[1]
        out.append((ok, f"mailbox hub {hub}: {detail}"))
        if proxy:           # read-only; warns like the hub row it explains
            out.append((ok, f"mailbox proxy: {hub}/health through {proxy}: "
                            + ("reachable" if ok else f"not reachable - {detail}")))
        health = res[2] if len(res) > 2 and isinstance(res[2], dict) else {}
        if ok:
            row = _hub_staleness_row(health, git)
            if row is not None:
                out.append((row[0], f"mailbox hub {hub}: {row[1]}"))
            from agentflow_loop import mailbox_stats
            stats = mailbox_stats.stats_line(health)
            if stats:
                out.append((True, f"mailbox hub {hub}: {stats}"))
            if health and view_ok:         # the manager's verdict; no payload, no row
                out.append(mailbox_manager.verdict_row(health, view, state_dir, block))
    mcp = mcp_probe or probe or (lambda url: _mcp_probe(url, proxy))
    token_file = Path(state_dir) / "identity" / "probe.token" if state_dir else None
    for hub in hubs:
        url = _mcp_endpoint(hub, block)
        res = mcp(url)
        out.append((res[0], f"queue mcp endpoint {url}: {res[1]}"))
        out.append(_mcp_client_probe(url, token_file, client_probe, proxy=proxy))
    relay_name = mailbox_relay.relay_branch(block)
    if block:
        if relay_name and relay_branch is not None:
            relay_text = (f"mailbox relay: {relay_name} via {relay_branch.remote} - "
                          "mail rides it whenever no hub answers")
        elif relay_name:
            relay_text = (f"mailbox relay: {relay_name} - off, no canonical remote resolved "
                          "for the relay")
        else:
            relay_text = "mailbox relay: off ([mailbox] relay = false)"
        out.append((True, relay_text))
        token = block.get("token_file") or os.environ.get("AGENTFLOW_MAILBOX_TOKEN_FILE") or ""
        out += _relay_checks(block, hubs, token, relay=relay, hub_log=hub_log,
                             branch=relay_branch)
    # update.run's unconfirmed-restart record: levels.json holds the sha the hub
    # never reached; the row stands until a confirmed restart clears the flag.
    try:
        levels = json.loads((Path(state_dir) / "levels.json").read_text(encoding="utf-8")) \
            if state_dir else {}
        unconfirmed = str((levels.get("update") or {})
                          .get("hub_restart_unconfirmed") or "")
    except (OSError, ValueError, AttributeError):
        levels, unconfirmed = {}, ""
    if unconfirmed:
        out.append((False, "mailbox hub: restart unconfirmed - the Mailbox task "
                           f"never reported {unconfirmed[:10]} at /health; "
                           "restart the AgentFlow Mailbox task"))
    # update.run's refusal to follow a canonical main that no longer descends
    # from the last-known head (a history rewrite, or a wrong remote): without
    # this row the pause is a silent stall with one notification.
    try:
        diverged = str((levels.get("update") or {}).get("diverged_at") or "")
    except AttributeError:
        diverged = ""
    if diverged and state_dir:
        flag = Path(state_dir) / "update-reset-canonical"
        out.append((False, f"update: canonical main diverged - auto-update is paused "
                           f"because the canonical remote's main ({diverged[:10]}) does not "
                           "descend from the last-known canonical head; confirm that "
                           "remote is the right one, then re-seed with: "
                           f"New-Item -ItemType File '{flag}'"))
    if state_dir:
        from agentflow_loop import mail_beat, wake
        out += mail_beat.bridge_check(Path(state_dir))     # a wedged bridge is invisible otherwise
        out += wake.doctor_check(Path(state_dir), settings)  # dead watcher vs quiet one
        from agentflow_loop import mailbox_sync_health
        out += mailbox_sync_health.rows(Path(state_dir), block)  # per-transport carries/backlog
    return out


def _memory_probe(base: str, proxy: str = "") -> tuple[bool, str]:
    """GET <base>/api/health through mailbox_client's shared opener when `proxy`
    is set and the target is not loopback - [memory] sse may name another
    install's tailnet address, which a userspace-tailscale host only reaches
    through the proxy. Loopback keeps the bare open either way."""
    import urllib.request
    from directive_queue_mcp import mailbox_client
    url = base.rstrip("/") + "/api/health"
    use = "" if mailbox_client._loopback(url) else proxy
    via = f" via proxy {use}" if use else ""
    try:
        with mailbox_client._open(urllib.request.Request(url), 3, use) as resp:
            if resp.status != 200:
                return False, f"http {resp.status}{via}"
            data = json.loads(resp.read() or b"{}")
            n = data.get("count")
            return True, f"answers{via} ({n} memories)" if n is not None else f"answers{via}"
    except Exception as exc:                                             # noqa: BLE001
        return False, f"unreachable{via} ({getattr(exc, 'reason', exc)})"


def _memory_mcp_probe(url: str, proxy: str = "") -> tuple[bool, str]:
    """One MCP `initialize` POST at the memory service's Streamable HTTP endpoint:
    200 answers, and 400/406 (the spec's Accept/session requirements rejecting the
    bare probe) still prove the route is mounted. Never sends a session id.
    `proxy` rides the shared opener for non-loopback targets - [memory] mcp is
    documented as a tailnet address."""
    import urllib.error
    import urllib.request
    from directive_queue_mcp import mailbox_client
    body = json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                   "clientInfo": {"name": "agentflow-doctor", "version": "0"}},
    }).encode()
    req = urllib.request.Request(
        url, data=body,
        headers={"Content-Type": "application/json",
                 "Accept": "application/json, text/event-stream"})
    use = "" if mailbox_client._loopback(url) else proxy
    via = f" via proxy {use}" if use else ""
    try:
        with mailbox_client._open(req, 3, use) as resp:
            return True, f"answers{via} (http {resp.status})"
    except urllib.error.HTTPError as exc:
        if exc.code in (400, 406):
            return True, f"answers{via} (http {exc.code})"
        return False, f"http {exc.code}{via}"
    except Exception as exc:                                             # noqa: BLE001
        return False, f"unreachable{via} ({getattr(exc, 'reason', exc)})"


def memory_checks(settings, probe=None) -> list[tuple[bool, str]]:
    """The [memory] service's /api/health when a [memory] block exists, plus a row
    for its Streamable HTTP /mcp endpoint when `memory_mcp` is set (MCP_Compat_1),
    and a warn when [features] memory_triage is on but nothing answers. Nothing on
    an install with neither. The probe rides memory_sse so an install pointing at
    another machine's service checks the remote, not localhost - and when
    [mailbox] proxy is set it rides that for non-loopback targets too, the same
    hub-style proxied open the mailbox rows use. A configured-but-dead service
    fails, but never blocks `install-task` (the task being registered may be the
    fix). A test that injects `probe` gets the same fake for the /mcp row, so no
    doctor test ever reaches the network."""
    mem = getattr(settings, "memory", None) or {}
    triage = getattr(settings, "memory_triage", False)
    if not mem and not triage:
        return []
    proxy = _mailbox_proxy(settings)
    out: list[tuple[bool, str]] = []
    reachable = False
    if mem:
        sse = str(getattr(settings, "memory_sse", "") or "")
        base = (sse.removesuffix("/sse") if sse else
                f"http://{mem.get('bind', '127.0.0.1')}:{int(mem.get('port', 8007))}")
        reachable, detail = (probe or (lambda b: _memory_probe(b, proxy)))(base)
        out.append((reachable, f"memory service {base}: {detail}"))
        mcp_url = str(getattr(settings, "memory_mcp", "") or "")
        if mcp_url:
            mcp_ok, mcp_detail = (probe or (lambda u: _memory_mcp_probe(u, proxy)))(mcp_url)
            out.append((mcp_ok, f"memory mcp: {mcp_url} {mcp_detail}"))
    if triage and not reachable:
        out.append((False, "memory triage: on, but no memory service answers"
                    + ("" if mem else " (no [memory] block configured)")
                    + " - set [features] memory_triage = false or start the service"))
    return out


def statusline_checks(settings, settings_path=None, now=None) -> list[tuple[bool, str]]:
    """The Claude Code status line that writes plan-usage.jsonl, and whether it runs.

    Claude Code executes statusLine.command through bash, which strips Windows
    backslashes (2026-09-25: no official plan numbers for days, the budget
    silently ran on a 126% estimate against a real 54%). Doctor only reports;
    the fix is a settings.json edit.
    """
    path = (Path(settings_path) if settings_path
            else Path.home() / ".claude" / "settings.json")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        data = None
    except (OSError, ValueError) as exc:                     # JSONDecodeError is a ValueError
        return [(True, f"statusline: settings unreadable ({exc})")]
    status_line = data.get("statusLine") if isinstance(data, dict) else None
    command = (str(status_line.get("command") or "")
               if isinstance(status_line, dict) else "")
    if not command:
        return [(True, "statusline: not configured (official plan numbers "
                       "unavailable; budget uses estimates)")]
    if "\\" in command:
        out = [(False, "statusline: command has backslashes - Claude Code runs it "
                      "through bash, which strips them; use forward slashes: "
                      + command.replace("\\", "/"))]
    else:
        out = [(True, f"statusline: {command}")]
    normalized = command.replace("\\", "/")
    if "scripts/statusline.py" in normalized and getattr(settings, "name", None) != "personal-laptop":
        interpreter = (command.split() or ["python"])[0]
        out.append((False, "statusline: legacy scripts/statusline.py writes to "
                          "personal-laptop's state dir; use: "
                          f"{interpreter} -m agentflow_loop.cli statusline"))
    state_dir = getattr(settings, "state_dir", None)
    if state_dir is None:
        return out
    from agentflow_budget import snapshots
    entry, age = snapshots.latest(Path(state_dir) / "plan-usage.jsonl",
                                  now or datetime.now().astimezone())
    if entry is None:
        return out + [(False, "plan usage: no official snapshot ever recorded")]
    if age > timedelta(hours=24):
        hours = int(age.total_seconds() // 3600)
        return out + [(True, f"plan usage: last official snapshot {hours}h ago "
                             "(fine if no interactive Claude session ran)")]
    minutes = max(0, int(age.total_seconds() // 60))
    five = (entry.get("five_hour") or {}).get("pct")
    seven = (entry.get("seven_day") or {}).get("pct")
    return out + [(True, f"plan usage: last official snapshot {minutes} min ago - "
                         f"5h {five}%, 7d {seven}%")]


def beat_allowlist_checks(settings, settings_path=None,
                          rules=None) -> list[tuple[bool, str]]:
    """The overseer beat's read-only allowlist in <workspace>/.claude/settings.json.

    `agentflow setup` merges the template's permissions.allow entries into the
    project-scope file so a beat's reads never wait on the auto-mode classifier
    (2026-09-28: two no-verdicts in a row blinded a whole lean beat). Doctor only
    counts them; a missing rule is a warn whose fix is `agentflow setup
    --allowlist`. The user-scope settings file is never read or written.
    """
    if rules is None:
        from agentflow_loop import setup
        rules = setup.beat_allowlist_rules()
    path = (Path(settings_path) if settings_path is not None
            else Path(settings.workspace) / ".claude" / "settings.json")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        perms = data.get("permissions") if isinstance(data, dict) else None
        allow = perms.get("allow") if isinstance(perms, dict) else None
        have = set(allow) if isinstance(allow, list) else set()
    except FileNotFoundError:
        have = set()
    except (OSError, ValueError) as exc:
        return [(False, f"beat allowlist: {path} unreadable ({exc}) - fix the file, "
                        "then `agentflow setup --allowlist`")]
    present = sum(1 for rule in rules if rule in have)
    ok = present == len(rules)
    return [(ok, f"beat allowlist: {present}/{len(rules)} read rules present in {path}"
                 + ("" if ok else " - run `agentflow setup --allowlist`"))]


def trajectory_retention_checks(settings, settings_path=None, now=None) -> list[tuple[bool, str]]:
    """Claude Code transcript retention vs the nightly trajectory harvest (D0).

    Claude Code deletes session transcripts older than cleanupPeriodDays - an
    absent key means its own 30-day default, not "no limit". The D0 harvester
    stages transcripts under the state dir once a day, but it can only keep
    what still exists when it runs. Two independent findings so the fix is
    unambiguous: the configured horizon itself, and whether the oldest
    harvestable transcript is already inside the delete window (within 3 days
    of the cutoff).

    The settings_path seam covers both halves: when it is injected, its parent
    stands in for ~/.claude, so the transcript scan reads <parent>/projects -
    tests never touch the real ~/.claude/settings.json or the real transcripts.
    """
    path = (Path(settings_path) if settings_path
            else Path.home() / ".claude" / "settings.json")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        data = None
    except (OSError, ValueError) as exc:                     # JSONDecodeError is a ValueError
        return [(True, f"transcripts: settings unreadable ({exc})")]
    days = None
    if isinstance(data, dict):
        value = data.get("cleanupPeriodDays")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            days = int(value)
    effective = days if days is not None else 30             # Claude Code's own default
    out: list[tuple[bool, str]] = []
    if days is None:
        out.append((False, "transcripts: cleanupPeriodDays unset - Claude Code's "
                           "30-day default deletes session transcripts; the nightly "
                           "trajectory harvest only keeps what it has already read"))
    elif days < 365:
        out.append((False, f"transcripts: cleanupPeriodDays={days} deletes session "
                           f"transcripts after {days} days - 365+ keeps a full year "
                           "reachable for the trajectory harvest"))
    else:
        out.append((True, f"transcripts: cleanupPeriodDays={days}"))
    from agentflow_loop import trajectory
    roots = (trajectory.claude_roots(settings) if settings_path is None
             else [Path(settings_path).parent / "projects"])
    oldest = trajectory.oldest_transcript_mtime(settings, roots=roots)
    if oldest is None:
        out.append((True, "transcripts: no session transcripts found"))
        return out
    now = now or datetime.now()
    age_days = (now.timestamp() - oldest) / 86400
    if age_days > effective - 3:
        out.append((False, f"transcripts: oldest session transcript is "
                           f"{int(age_days)}d old - inside 3 days of the {effective}d "
                           "cleanup cutoff; whatever the harvest has not staged is "
                           "about to be deleted"))
    else:
        out.append((True, f"transcripts: oldest session transcript is {int(age_days)}d "
                          f"old (cleanup at {effective}d)"))
    return out


def budget_checks(settings, now=None) -> list[tuple[bool, str]]:
    """Devin's self-calibrated ceiling, when it is currently tighter than what Robert
    configured. spend.cfg() lets a genuine devin Limit shrink max_runs_per_day for up to
    OBSERVED_CAPACITY_TTL (a week) after it fires; that is correct for a real limit, but
    Robert had no visibility into it happening at all until he found the Tower reporting
    "22/22" for hours after raising the configured ceiling to 400 (2026-09-25) and had to
    edit state.json by hand. Doctor only reports; `agentflow budget clear-observed` is
    the fix.
    """
    state_file = getattr(settings, "state_file", None)
    budget = getattr(settings, "budget", None)
    if state_file is None or not budget:
        return []
    from agentflow_loop import spend
    now = now or datetime.now().astimezone()
    try:
        obs = spend.observed_capacity(settings, now)
    except Exception:                                                    # noqa: BLE001
        return []
    if not obs or obs.get("source") not in ("error", "runtime"):
        return []
    if not bool(budget.get("enabled", True)):
        return []
    configured = budget.get("max_runs_per_day", 50)
    try:
        effective = spend.cfg(settings)["devin_ceilings"].get("max_runs_per_day")
    except Exception:                                                    # noqa: BLE001
        return []
    if effective is None or configured is None or effective >= configured:
        return []
    try:
        at = datetime.fromisoformat(str(obs.get("at"))).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError):
        at = str(obs.get("at"))
    return [(False,
             f"budget: calibration is tightening devin max_runs_per_day "
             f"{configured:g} -> {effective:g} (observed {at}, "
             f"ttl {spend.OBSERVED_CAPACITY_TTL.days}d); clear observed_capacity in "
             "state.json if this came from a false limit")]


def uncommitted_queue_checks(settings) -> list[tuple[bool, str]]:
    """A queue status write's file content and its git history must never
    diverge - a write that landed on disk but not in git is invisible to
    every peer and to _stale_directive_error alike (2026-09-25: commit_
    status's main/master-only guard left three WhisperUI status writes
    uncommitted on the Tower, with nothing surfacing it). One `git status
    --porcelain -- docs/directives/` per repo in the workspace."""
    from directive_queue_mcp import scanner
    out: list[tuple[bool, str]] = []
    try:
        repos = scanner.discover_repos(settings.workspace)
    except Exception as exc:                                        # noqa: BLE001
        return [(True, f"queue commits: repo scan unreadable ({exc})")]
    for repo in sorted(repos, key=lambda p: p.name.lower()):
        try:
            result = subprocess.run(
                ["git", "-C", str(repo), "status", "--porcelain", "--", "docs/directives/"],
                capture_output=True, text=True, timeout=15, creationflags=_NO_WINDOW,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if result.returncode != 0:
            continue
        dirty = [line for line in result.stdout.splitlines() if line.strip()]
        if dirty:
            out.append((False, f"queue commits: {repo.name} has {len(dirty)} uncommitted "
                               "change(s) under docs/directives/ - a status write landed on "
                               "disk without a git commit; commit or discard by hand"))
    if not out:
        out.append((True, "queue commits: no uncommitted docs/directives/ changes"))
    return out


def gaming_checks(settings) -> list[tuple[bool, str]]:
    """The auto-gaming opt-in and the last probe result liveness recorded.

    The probe line reads levels.json's "game" key - the pulse's record - rather
    than running games.game_active() itself: `agentflow doctor` must not fire
    OS probes on every invocation."""
    on = bool((getattr(settings, "power", None) or {}).get("auto_gaming", False))
    if not on:
        return [(True, "auto_gaming: off")]             # the probe never runs while off
    out = [(True, "auto_gaming: on")]
    game = None
    try:
        raw = json.loads((Path(settings.state_dir) / "levels.json")
                         .read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("game"), dict):
            game = raw["game"]
    except (OSError, ValueError):
        game = None
    if game:
        from agentflow_loop import power
        at = power.clock(game.get("since"))
        out.append((True, f"game probe: last active={game.get('active')} "
                          f"reason={game.get('reason')!r}" + (f" at {at}" if at else "")))
    else:
        out.append((True, "game probe: no reading yet"))
    return out


def free_checks(settings) -> list[tuple[bool, str]]:
    """Configured [free.models] slugs against the refreshed inventory
    (Smart Inventory §3.2: a vanished slug warns here and the router falls
    back to the provider's pick - it must not silently call a dead model)."""
    lane = getattr(settings, "free", None) or {}
    providers = lane.get("providers") or []
    if isinstance(providers, str):
        providers = [providers]
    if not providers:
        return []
    try:
        from agentflow_free import inventory
        doc = inventory.load(getattr(settings, "state_dir", None))
    except Exception:                                   # noqa: BLE001
        doc = None
    if doc is None:
        return [(True, "free lane: no inventory yet "
                       "(`agentflow free inventory --refresh`)")]
    out = []
    try:
        gone = inventory.vanished(lane, getattr(settings, "state_dir", None))
    except Exception:                                   # noqa: BLE001
        gone = []
    if not gone:
        out.append((True, "free lane: configured models present in inventory"))
    for provider, slug, pick in gone:
        out.append((False, f"free lane: {provider} model '{slug}' is not in the "
                           "live inventory" + (f" - routing falls back to '{pick}'"
                                               if pick else "")
                           + " (`agentflow free inventory --refresh`; update "
                             "[free.models] or accept the pick)"))
    return out


def free_limits_checks(settings) -> list[tuple[bool, str]]:
    """One info line naming each lane provider running on its built-in
    [free.limits] default (the key absent - fail closed now caps it, so the
    cap should be a choice, not a surprise). A configured cap, an explicit
    0 (the uncap opt-out), a learned cap beating the default, and the
    credit-gated providers all stay silent."""
    lane = getattr(settings, "free", None) or {}
    providers = lane.get("providers") or []
    if isinstance(providers, str):
        providers = [providers]
    try:
        from agentflow_free import budget
    except Exception:                                   # noqa: BLE001
        return []
    defaulted = []
    for provider in providers:
        try:
            _cap, source = budget.effective_cap(settings, str(provider))
        except Exception:                               # noqa: BLE001
            continue
        if source == "default":
            defaulted.append(str(provider))
    if not defaulted:
        return []
    return [(True, "free lane limits: " + ", ".join(defaulted)
             + " running on the default daily cap ([free.limits] key absent; "
               "set it to cap yourself, or 0 to uncap)")]


def _antigravity_trust_line(settings, home: Path) -> tuple[bool, str]:
    """Read-only: does agy's global trustedWorkspaces list cover
    <workspace>/.worktrees, where every dispatch's worktree lands? A fresh,
    untrusted worktree hits agy's `escalate_admin` trust gate before any
    permissions.allow rule is consulted (Antigravity_CLI directive, Why this
    exists section 4). Always informational - the file is Robert's own, shared
    with his interactive use, and nothing here ever writes it. "Covered" is an
    ancestor-or-equal path match; whether agy itself trusts subdirectories of a
    trusted entry is unconfirmed (confirm at install)."""
    path = home / ".gemini" / "antigravity-cli" / "settings.json"
    target = Path(settings.workspace) / ".worktrees"
    try:
        trusted = json.loads(path.read_text(encoding="utf-8")).get("trustedWorkspaces") or []
    except FileNotFoundError:
        return (True, f"antigravity: no {path.name} under ~/.gemini/antigravity-cli - "
                      f"{target} is not a trusted workspace (read-only check)")
    except (OSError, ValueError, AttributeError) as exc:
        return (True, f"antigravity: trustedWorkspaces unreadable ({exc}) (read-only check)")

    def _key(p) -> str:
        return os.path.normcase(os.path.normpath(str(p))).rstrip("\\/")
    want = _key(target)
    for entry in trusted if isinstance(trusted, list) else []:
        have = _key(entry)
        if have and (want == have or want.startswith(have + os.sep)
                     or want.startswith(have + "/")):
            return (True, f"antigravity: trustedWorkspaces covers {target} (via {entry}; "
                          "subdirectory trust unconfirmed - read-only check)")
    return (True, f"antigravity: trustedWorkspaces does not cover {target} - agy will "
                  "deny shell tools in dispatched worktrees (read-only check; never "
                  "written by AgentFlow)")


def antigravity_checks(settings, which=None, home=None) -> list[tuple[bool, str]]:
    """The antigravity lane's pre-flight: the agy binary and the OAuth cache it
    authenticates through.

    CLI resolution is config.antigravity_cli_path's own precedence
    (ANTIGRAVITY_CLI_PATH > [cli] antigravity > PATH) - agy is not on PATH even
    when installed, so a bare `which("agy")` would report absent on a healthy
    install. Auth is the OS user's ~/.gemini OAuth cache; no provider key is ever
    injected. There is no quota probe: agy has no documented quota command, and
    inventing a number here would be worse than none - per-dispatch usage is in
    <state_dir>/antigravity/runs.jsonl instead.

    An absent CLI is informational, like any optional CLI this install does not
    run. The oauth-cache miss is only a real failure when the CLI itself is
    present - an absent CLI makes it moot. `home` is a seam: checks() threads its
    own through so a test never reads the real ~/.gemini.
    """
    which = which or shutil.which
    try:
        from directive_queue_mcp import config
        where = which(config.antigravity_cli_path(which=which) or "agy")
    except Exception:                                                    # noqa: BLE001
        where = None
    quota = (True, "antigravity: quota not observable via any CLI flag - watch "
                  "<state_dir>/antigravity/runs.jsonl for quota-classified Blocked rows "
                  "instead of trusting a number here")
    if where is None:
        return [(True, "antigravity: cli absent (optional)"), quota]
    home = Path(home) if home is not None else Path.home()
    creds = home / ".gemini" / "oauth_creds.json"
    try:
        oauth = creds.is_file() and creds.stat().st_size > 0
    except OSError:
        oauth = False
    from agentflow_loop import agy_setup
    return [
        (True, f"antigravity: cli present at {where}"),
        (oauth, "antigravity: oauth credentials cached (~/.gemini/oauth_creds.json) - "
                "shared with Gemini CLI/other Google tools under the same ~/.gemini root"
         if oauth else
         "antigravity: no cached oauth credentials; run `agy` once interactively to sign "
         "in before dispatching to it"),
        _antigravity_trust_line(settings, home),
        agy_setup.check_agy_mcp(home),
        quota,
    ]


def eval_free_checks(settings) -> list[tuple[bool, str]]:
    """The eval sweep's model list against the free lane (the 2026-09-29
    billing loop: the sweep respawned aider:gemini/gemini-pro-latest - a
    paid-only model - all evening). free_fill._eval_models is what
    `eval run --config aider:<m>` launches; every raw _eval_candidates entry
    it filtered out is a refused paid-lane model and is named here. No
    network: the inventory snapshot is a local file."""
    from agentflow_loop import free_fill
    try:
        candidates = free_fill._eval_candidates(settings)
    except Exception:                                   # noqa: BLE001
        candidates = []
    if not candidates:
        return []
    try:
        kept = set(free_fill._eval_models(settings))
    except Exception:                                   # noqa: BLE001
        kept = set()
    dropped = [m for m in candidates if m not in kept]
    if not dropped:
        return [(True, "free lane: eval models are on the free list")]
    return [(False, f"free lane: eval model '{m}' refused - not on the "
                    "free-lane list") for m in dropped]


def policy_checks(settings) -> list[tuple[bool, str]]:
    """Surfaces backlog.load_policy's result the same way config_warnings surfaces
    config.load()'s (checks(), line 648). A policy that failed validation still returns
    the safe empty Policy - this is only the loud half of that fail-closed design."""
    from agentflow_loop import backlog
    policy = backlog.load_policy(settings.backlog_policy)
    out: list[tuple[bool, str]] = []
    if policy.load_error:
        out.append((False, f"policy: {policy.load_error}"))
    else:
        out.append((True, "policy: valid"))
    out += [(True, f"policy: {w}") for w in policy.warnings]
    return out


def repo_registration_checks(settings) -> list[tuple[bool, str]]:
    """repo-unregistered: a workspace repo whose docs/directives/ holds any
    non-Done row but that has no quality.checks.<name>.suite in the policy -
    the quiet failure the registration command exists to close (a repo with no
    declared suite is never measured: no failing-test, skipped-test or
    coverage findings - docs/PRIORITIES.md). Warn-level; protected repos are
    excluded, and scratch dirs never reach here - discover_repos skips them."""
    from agentflow_loop import backlog
    from directive_queue_mcp import scanner
    policy = backlog.load_policy(getattr(settings, "backlog_policy", None))
    suites = {name for name, entry in ((policy.quality or {}).get("checks") or {}).items()
              if (entry or {}).get("suite")}
    protected = set(getattr(settings, "protected", ()) or ())
    live = {info.repo for info in scanner.scan_workspace(Path(settings.workspace))
            if info.is_actionable and info.repo not in protected and info.repo not in suites}
    if not live:
        return [(True, "repo-unregistered: every repo with live directives has a suite")]
    return [(False, f"repo-unregistered: {name} has live directives but no "
                    "quality.checks suite in backlog_policy.yaml")
            for name in sorted(live)]


def workspace_scratch_checks(settings) -> list[tuple[bool, str]]:
    """workspace-scratch-dirs: the dirs discover_repos now skips by name shape,
    listed with their total size so the janitor's quarantine can be pointed at
    them deliberately. The line itself lives in scanner.scratch_line."""
    from directive_queue_mcp import scanner
    line = scanner.scratch_line(Path(settings.workspace),
                                state_dir=getattr(settings, "state_dir", None))
    if line is None:
        return [(True, "workspace-scratch-dirs: none")]
    return [(False, line)]


def workspace_excluded_checks(settings) -> list[tuple[bool, str]]:
    """workspace-excluded-dirs: a count by kind of every workspace child
    discover_repos refuses (linked worktrees, verify clones, scratch,
    non-repo dirs) - the excluded-shape lane's doctor face. The per-dir
    kind/owner/age/dirty inventory is directive_queue_mcp.workspace's
    excluded_inventory; reclaim stays with the janitor's reapers.
    Informational, not a warn: these dirs are excluded on purpose."""
    from directive_queue_mcp import workspace as _ws
    line = _ws.excluded_line(Path(settings.workspace))
    out = [(True, "workspace-excluded-dirs: none")] if line is None else [(True, line)]
    # entries discovery skipped for cause (unreadable, unregistered clone,
    # unusable index) are a warn: an operator must see them, never a silent drop.
    from directive_queue_mcp import scanner
    raw = scanner.discover_repos_report(Path(settings.workspace))[1]
    index = [f for f in raw if f.startswith("Agents/REPOS.md")]
    rest = [f for f in raw if f not in index]
    if rest:
        out.append((False, f"workspace-scan-findings: {scanner.summarize_findings(rest)}"))
    if index:   # its own row: the unregistered-checkout rule is OFF until fixed
        out.append((True, f"workspace-repo-index: {scanner.summarize_findings(index)}; "
                          "unregistered-checkout rule off"))
    return out


def hidden_children_checks(settings=None, *, venv=None, status=None, venv_list=None) -> list[tuple[bool, str]]:
    """console children hidden: FAIL when the checkout's venv python.exe is the
    pythonw image (a windowless interpreter) and the hidden-children hook is not
    installed in it - every git/gh/uv child of a background job then opens a
    visible console window. The tick's workspace-wide ensure step repairs it;
    this row says so until it has. Any other venv (a console python, a repo or
    worktree venv) is informational: the hook is a no-op there until the venv is
    used windowless, so a missing hook only shows in the count."""
    from agentflow_loop import hidden_children_guard as guard
    from agentflow_loop.config import REPO_ROOT
    venv = Path(venv) if venv is not None else REPO_ROOT / ".venv"
    state = (status or guard.status)(venv)
    if state == "unhooked" and guard._is_pythonw_image(venv):
        return [(False, f"console children hidden: {venv} runs the pythonw image without "
                        "the hidden-children hook (git/gh/uv children will open console "
                        "windows); the tick installs it, or run "
                        "`python -c \"from agentflow_loop import hidden_children_guard as g; "
                        f"g.ensure(r'{venv}')\"`")]
    detail = {"hooked": "hook installed", "unhooked": "hook missing (console venv; the tick installs it)",
              }.get(state, "no venv python here")
    try:
        if venv_list is None and settings is not None and getattr(settings, "workspace", None):
            venv_list = guard.venvs(settings.workspace, REPO_ROOT)
        states = [guard.status(v) for v in (venv_list or ())]
        hooked, unhooked = states.count("hooked"), states.count("unhooked")
        if hooked + unhooked:
            detail += f"; workspace venvs hooked {hooked}/{hooked + unhooked}"
    except Exception:                                                    # noqa: BLE001
        pass
    return [(True, f"console children hidden: {detail}")]


_FREE_RAM_CACHE = {"at": 0.0, "gb": None}


def _free_ram_gb() -> float:
    """resources.free_ram_gb() cached for a few seconds: checks() and its
    findings() wrapper each build the verify-requests row, and a live number
    drifting between the two calls would make the row disagree with itself."""
    now = time.monotonic()
    if _FREE_RAM_CACHE["gb"] is None or now - _FREE_RAM_CACHE["at"] > 30:
        from agentflow_loop import resources
        _FREE_RAM_CACHE.update(at=now, gb=float(resources.free_ram_gb()))
    return _FREE_RAM_CACHE["gb"]


def _age_text(seconds: float) -> str:
    """The compact age the verify-requests row prints: `4m`, `2h13m`, `3d`."""
    seconds = max(0, int(seconds))
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days:
        return f"{days}d" + (f"{hours}h" if hours else "")
    if hours:
        return f"{hours}h" + (f"{minutes}m" if minutes else "")
    return f"{minutes}m"


def verify_request_checks(settings, *, ledger=None, free_ram=None,
                          now=None) -> list[tuple[bool, str]]:
    """The shared verify-request ledger, seen from this install (docs/VERIFY.md):
    open requests, the oldest one's age, whether this install serves them, and
    the free RAM and install floor the lane compares against max(need, floor). A status row, never a
    failure - an absent relay or an unreadable ledger says so in the text."""
    from agentflow_loop import verify_lane
    accepts = bool((getattr(settings, "verify", None) or {}).get("accept_requests"))
    try:
        free = float((free_ram or _free_ram_gb)())
        headroom = f"free={free:g} GB floor={verify_lane._ram_floor(settings):g} GB"
    except Exception:                                                    # noqa: BLE001
        headroom = "?"
    if ledger is None:
        ledger = verify_lane.default_ledger(settings)
    if ledger is None:
        return [(True, f"verify requests: no shared ledger (mailbox relay off); "
                       f"this install accepts={accepts} {headroom}")]
    try:
        records = ledger.read()
        open_reqs = verify_lane.open_requests(records)
    except Exception as exc:                                             # noqa: BLE001
        return [(True, f"verify requests: ledger unreadable ({exc}); this install "
                       f"accepts={accepts} {headroom}")]
    oldest = min((str(r.get("requested_at") or "") for r in open_reqs), default="")
    age = _age_text(verify_lane._age_s(oldest, now)) if oldest else "-"
    missing = verify_lane.suite_footprint_gb(
        records, "AgentFlow", "full", install=getattr(settings, "name", None)) is None
    note = [(True, "verify: no measured footprint on this install for AgentFlow/full "
                   f"- the tier floor ({verify_lane.tier_floor_gb('full'):g} GB) "
                   "sizes the lane")] if missing else []
    return [(True, f"verify requests: {len(open_reqs)} open, oldest {age}, this "
                   f"install accepts={accepts} {headroom}")] + note


def adaptive_limits_checks(settings, *, now=None, cpu_pct=None,
                           records=None, run_records=None,
                           state_dir=None) -> list[tuple[bool, str]]:
    """The `verify: adaptive limits` row (Verify_Adaptive_Time_Limits): is
    `[verify.adaptive]` on, how many `inconclusive` outcomes the last 24h of
    the park ledger hold grouped by reason, and the effective limit each
    tier would run under right now - the scaled measured limit where the
    ledgers feed one, the tier default otherwise. A status row, never a
    failure: unreadable pieces each degrade to their own "-"."""
    from agentflow_loop import verify_adaptive, verify_lane_skip, verify_tier
    from agentflow_loop import verify as verify_mod
    cfg = verify_adaptive.config_for(settings)
    enabled = verify_adaptive.enabled(cfg)
    counts: dict = {}
    try:
        sd = state_dir if state_dir is not None \
            else getattr(settings, "state_dir", None)
        window = float(cfg["inconclusive_backoff_s"])
        now_ts = float(now) if now is not None else time.time()
        for entry in verify_lane_skip._load(sd).values():
            if not isinstance(entry, dict):
                continue
            at = entry.get("at") if entry.get("kind") == "inconclusive" \
                else entry.get("timeout_at")
            if not isinstance(at, (int, float)) or isinstance(at, bool) \
                    or now_ts - float(at) > window:
                continue
            reason = str(entry.get("reason") or "timeout")
            counts[reason] = counts.get(reason, 0) + 1
    except Exception:                                                    # noqa: BLE001
        counts = {}
    counts_txt = ", ".join(f"{r} {n}x"
                           for r, n in sorted(counts.items())) or "-"
    limit_parts = []
    try:
        if records is None:
            from agentflow_loop import verify_lane_requests
            ledger = verify_lane_requests.default_ledger(settings)
            records = ledger.read() if ledger is not None else []
        if run_records is None:
            from agentflow_loop import resource_sampler_io
            sd = state_dir if state_dir is not None \
                else getattr(settings, "state_dir", None)
            run_records = resource_sampler_io.read_records(
                resource_sampler_io.runs_path(Path(sd))) if sd else []
        repos = sorted({str(r.get("repo")) for r in records
                        if isinstance(r, dict) and r.get("type") == "result"
                        and r.get("repo")})
        for repo in (repos or [""]):
            for tier in verify_tier.TIERS:
                default_s = verify_mod._tier_timeout_default(settings, tier)
                if not enabled:
                    limit_parts.append(f"{tier}={default_s}s")
                    continue
                limit = verify_adaptive.scaled_measured_limit(
                    records, repo, tier, default_s, cpu_pct=cpu_pct,
                    run_records=run_records, cfg=cfg)
                tag = f"{tier}={limit or default_s}s"
                if repo:
                    tag = f"{repo}/{tag}"
                limit_parts.append(tag)
    except Exception:                                                    # noqa: BLE001
        limit_parts = [f"{t}=?" for t in ("full", "targeted", "docs")]
    return [(True, f"verify: adaptive limits {'on' if enabled else 'off'}; "
                   f"inconclusive 24h: {counts_txt}; effective limits "
                   f"{', '.join(limit_parts)}")]


def install_config_checks(settings, *, peers_cached=None, now=None) -> list[tuple[bool, str]]:
    """The install-knob matrix compared against every fresh peer status document
    (Install_Config_Consistency_Directive - flag-only, never repair): one warn
    row per expect=same knob that diverges (naming both installs and both values,
    unless the knob is digest-published - a digest row names the installs only),
    an ok row per skipped stale or older-code peer, and one summary row. Drift
    is a warning, never a failure: expected=differs divergence is the design and
    produces no row; the local knobs resolve through the same config_matrix
    resolver the publisher ran.

    `peers_cached` is the test seam for peers.cached - a callable taking
    (settings, now) and returning its entries list."""
    from agentflow_loop import config_matrix, peers as peers_mod
    now = now or datetime.now()
    coll = getattr(settings, "collective", None) or {}
    if not isinstance(coll, dict) or \
            not [s for s in coll.get("peers") or [] if isinstance(s, dict)]:
        return [(True, "install config: no collective peers — nothing to compare")]
    local = config_matrix.build_block(settings)
    local_knobs = local.get("knobs") or {}
    matrix_rows = {str(r["key"]): r
                   for r in config_matrix.knobs_of(config_matrix.load_matrix())}
    try:
        stale_minutes = float(coll.get("stale_minutes") or peers_mod.DEFAULT_STALE_MINUTES)
    except (TypeError, ValueError):
        stale_minutes = peers_mod.DEFAULT_STALE_MINUTES
    try:
        entries = (peers_cached or peers_mod.cached)(settings, now)
    except Exception as exc:                                             # noqa: BLE001
        return [(True, f"install config: peer status unreadable ({exc})")]
    local_name = str(getattr(settings, "name", "") or "this install")
    rows: list[tuple[bool, str]] = []
    compared, unreadable = 0, 0
    diverged, missing = set(), set()
    for entry in entries or []:
        install = str((entry or {}).get("install") or "?")
        doc = (entry or {}).get("doc")
        if not isinstance(doc, dict):                    # fetch_failed: not evidence
            unreadable += 1
            continue
        age = peers_mod._age_s(doc.get("updated_at"), now)
        if age is None or age > stale_minutes * 60:      # a stale doc is not evidence either
            why = "no readable updated_at" if age is None \
                else f"{_age_text(age)} old (stale_minutes {stale_minutes:g})"
            rows.append((True, f"install config: {install} skipped — status doc {why}"))
            continue
        conf = doc.get("config")
        if not isinstance(conf, dict):
            rows.append((True, f"install config: {install} status doc has no config "
                               "block (older code)"))
            continue
        compared += 1
        peer_knobs = conf.get("knobs") if isinstance(conf.get("knobs"), dict) else {}
        peer_version = str(conf.get("matrix_version") or "")
        if peer_version != str(local.get("matrix_version") or ""):
            rows.append((True, f"install config: {install} publishes under matrix "
                               f"{peer_version[:12] or '?'} — comparisons limited to "
                               "shared keys"))
        for key, row in matrix_rows.items():
            if row.get("expect") != "same":
                continue                                 # per-install by design: no row
            if key not in peer_knobs:
                missing.add(key)                         # never published: not evidence
                continue
            if peer_knobs[key] == local_knobs.get(key):
                continue
            diverged.add(key)
            if row.get("publish") == "digest" \
                    or str(local_knobs.get(key)).startswith("sha256:") \
                    or str(peer_knobs[key]).startswith("sha256:"):
                rows.append((False, f"install config: {key} differs — {local_name} vs "
                                    f"{install} (digests, values not published)"))
            else:
                rows.append((False, f"install config: {key} differs — {local_name} "
                                    f"{local_knobs.get(key)}, {install} "
                                    f"{peer_knobs[key]} (expect_same)"))
    if unreadable:
        rows.append((True, f"install config: {unreadable} peer doc(s) unreadable — "
                           "skipped"))
    n_same = sum(1 for k, r in matrix_rows.items()
                 if r.get("expect") == "same" and k not in diverged and k not in missing)
    n_differs = sum(1 for r in matrix_rows.values() if r.get("expect") != "same")
    rows.append((True, f"install config: {n_same} same-knobs agree across "
                       f"{compared + 1} install(s); {n_differs} per-install knobs "
                       "published"))
    return rows


def priority_escalation_check(settings, *, now=None) -> tuple[bool, str]:
    """'N death-class escalations in 24h' off death_events.jsonl - the same
    file the tick's priority sweep reads. Always informational (True): the
    count is context for a human, never a gate."""
    from agentflow_loop import priority_maintenance
    logs = getattr(settings, "dispatch_logs", None)
    if logs is None:
        from agentflow_loop import headless
        logs = headless._death_dir()
    death_log = Path(logs) / "death_events.jsonl"
    n = priority_maintenance.count_escalations(
        priority_maintenance.read_events(death_log), now or datetime.now())
    return True, f"priority: {n} death-class escalations in 24h"


def resource_kill_check(settings, *, now=None) -> tuple[bool, str]:
    """'resource kills: N suspected in 24h (<kinds>)' off the sampler's
    resource-runs.jsonl - the tick files one per dead dispatch that had no
    exit code (Agent_Resource_Tracking item 5). ok at 0; >= 1 warns with the
    agent kinds named, because a resource-killed run is the machine telling
    the flat guesses were wrong."""
    from agentflow_loop import resource_sampler
    n, kinds = resource_sampler.suspected_24h(settings.state_dir,
                                              now or datetime.now())
    if n <= 0:
        return True, "resource kills: none suspected in 24h"
    return False, (f"resource kills: {n} suspected in 24h"
                   + (f" ({', '.join(kinds)})" if kinds else ""))


def verify_governor_check(settings, *, now=None) -> tuple[bool, str]:
    """'verify: governor ...' - the suite governor's one-line state
    (Verify_Suite_Governor): enabled or disabled, its caps, posture
    transitions and caps-engaged counts over the last 24h - read off the
    governor blocks inside the sampler's own resource-runs.jsonl records.
    Always informational: a governor that never ran reads as quiet."""
    from agentflow_loop import verify_gov
    return verify_gov.doctor_row(settings, now=now)


def _pool_probe() -> float | None:
    """The real kernel-pool read - inert under pytest, like reclaim_auto's
    own guard: a suite running the registered check must never reach the
    box's real counters (this laptop genuinely leaks ~7 GB, which would
    turn every all-green doctor test red)."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return None
    from agentflow_loop import reclaim_auto
    return reclaim_auto.kernel_pool_gb()


def kernel_pool_check(settings, *, probe=None) -> tuple[bool, str]:
    """'kernel pool: X GB' - paged+nonpaged kernel memory above [harness]
    kernel_pool_warn_gb (default 3.0) is a driver-level leak only a reboot
    reclaims, and the harness never reboots - the doctor reports instead of
    acting. A probe that cannot answer is 'unreadable', still ok."""
    from agentflow_loop import heavy_gate, reclaim_auto
    try:
        gb = (probe or _pool_probe)()
        gb = None if gb is None else float(gb)
    except Exception:                                                    # noqa: BLE001
        gb = None
    if gb is None:
        return True, "kernel pool: unreadable"
    warn = heavy_gate._float_key(settings, "kernel_pool_warn_gb",
                                 reclaim_auto.DEFAULT_KERNEL_POOL_WARN_GB)
    if gb > warn:
        return False, f"kernel pool: {gb:.1f} GB - only a reboot reclaims it"
    return True, f"kernel pool: {gb:.1f} GB"


INITIALIZING_LOCK_FRESH_SECONDS = 600


def _git_common_dir(repo: Path, run) -> Path | None:
    """The checkout's git common dir, absolute; None when git cannot say."""
    code, out = run(repo, "rev-parse", "--git-common-dir")
    if code != 0 or not out.strip():
        return None
    path = Path(out.splitlines()[0].strip())
    return path if path.is_absolute() else (repo / path).resolve()


def stale_initializing_locks(common_dir: Path, *, now_ts: float | None = None,
                             fresh_seconds: int = INITIALIZING_LOCK_FRESH_SECONDS) -> list[tuple[Path, float]]:
    """Every `<common>/worktrees/*/locked` still saying `initializing` whose
    mtime is outside the guard's freshness bound, as (path, age seconds)."""
    now_ts = time.time() if now_ts is None else now_ts
    try:
        locks = sorted((Path(common_dir) / "worktrees").glob("*/locked"))
    except OSError:
        return []
    stale = []
    for lock in locks:
        try:
            if "initializing" not in lock.read_text(encoding="utf-8", errors="replace"):
                continue
            age = now_ts - lock.stat().st_mtime
        except OSError:
            continue
        if age >= fresh_seconds:
            stale.append((lock, age))
    return stale


def live_checkout_checks(settings, repos=None, git=None) -> list[tuple[bool, str]]:
    """The checkouts the pulse/update manage must stay on main/master - an agent moving
    one onto a work branch pauses auto-update and the mirror, and the queue reads
    directives from the wrong tree (2026-09-25: three moves off main; one left
    four directives answering `No directive found` until the checkout came back).
    Doctor reports; the git guard (docs/templates/githooks/reference-transaction)
    is what refuses the move - the second row per repo says whether it is
    installed, and the third names stale `initializing` worktree locks (each a
    hole in the guard until the dead admin record is removed). `repos` defaults
    to the one checkout update.run manages: REPO_ROOT."""
    run = git or _git
    if repos is None:
        from agentflow_loop.config import REPO_ROOT
        repos = [REPO_ROOT]
    out: list[tuple[bool, str]] = []
    for repo in repos:
        repo = Path(repo)
        code, branch = run(repo, "rev-parse", "--abbrev-ref", "HEAD")
        if code != 0:
            out.append((False, f"live checkout {repo}: unreadable ({branch or f'git exit {code}'})"))
            continue
        branch = branch.strip()
        if branch in ("main", "master"):
            out.append((True, f"live checkout {repo}: on {branch}"))
        else:
            _, behind = run(repo, "rev-list", "--count", "HEAD..origin/main")
            _, status = run(repo, "status", "--porcelain")
            out.append((False, f"live checkout {repo}: on {branch}, not main/master "
                               f"({behind.strip() or '?'} behind origin/main, "
                               f"{'dirty' if status.strip() else 'clean'}) - "
                               "move the work to a worktree"))
        common = _git_common_dir(repo, run)
        if common is None:
            out.append((False, f"stale initializing worktree lock {repo}: unreadable - "
                               "git rev-parse --git-common-dir failed"))
        else:
            stale = stale_initializing_locks(common)
            if stale:
                listed = ", ".join(f"{lock} ({_age_text(age)} old)" for lock, age in stale)
                out.append((False, f"stale initializing worktree lock {repo}: {listed} - "
                                   "inspect or remove the dead worktree admin record"))
            else:
                out.append((True, f"stale initializing worktree lock {repo}: none"))
        _, hooks_path = run(repo, "config", "--get", "core.hooksPath")
        hooks_dir = Path(hooks_path.strip()) if hooks_path.strip() else None
        if hooks_dir is not None and not hooks_dir.is_absolute():
            hooks_dir = repo / hooks_dir
        if hooks_dir is not None and (hooks_dir / "reference-transaction").is_file():
            out.append((True, f"live checkout guard {repo}: installed"))
        else:
            out.append((False, f"live checkout guard {repo}: not installed - "
                               f"run agentflow hooks guard --repo {repo}"))
    return out


# --- commit-signing health (Commit_Signing_Health_Directive) ---------------------

# The generic git lines a failed probe commit prints - the helper's own first
# error line ("gpg: signing failed: too many open files") is what names the cause.
_PROBE_WRAPPER_LINES = (
    "error: gpg failed to sign the data",
    "fatal: failed to write commit object",
)


def _probe_error(out: str) -> str:
    """The signing helper's first error line from a failed probe commit's output."""
    lines = [line.strip() for line in str(out or "").splitlines() if line.strip()]
    for line in lines:
        if line not in _PROBE_WRAPPER_LINES:
            return line
    return lines[0] if lines else ""


def _git_config(repo, run, key: str) -> str:
    """`git config --get <key>` in `repo` (repo + user + global merged); "" unset."""
    code, out = run(repo, "config", "--get", key)
    return out.splitlines()[0].strip() if code == 0 and out.strip() else ""


def commit_signing_check(repo=None, *, run=None) -> tuple[bool, str]:
    """The `commit signing:` row - can this install still make a signed commit?

    A probe, not a config read: on 2026-10-01 the platform's code-sign helper
    leaked ~20k sockets and every `git commit` died on "too many open files"
    while the config looked perfectly healthy. When the install signs
    (commit.gpgsign truthy here) a signed `git commit --allow-empty` runs in a
    throwaway temp repo - never a real checkout - carrying this install's real
    user.signingkey / gpg.format / gpg.program through -c flags so the probe
    exercises the same helper path a real commit does. `run` is the subprocess
    seam (repo, *args) -> (code, combined output), so tests need no signing key.
    Answers ok / off / fail-with-cause; _RULES keeps the fail at warn level.
    """
    run = run or _git
    if repo is None:
        from agentflow_loop.config import REPO_ROOT
        repo = REPO_ROOT
    cfg = {k: _git_config(repo, run, k)
           for k in ("commit.gpgsign", "user.signingkey", "gpg.format", "gpg.program")}
    if cfg["commit.gpgsign"].lower() not in ("true", "yes", "on", "1"):
        return True, "commit signing: off (commit.gpgsign is not set for this install)"
    over = [arg for k in ("user.signingkey", "gpg.format", "gpg.program")
            if cfg[k] for arg in ("-c", f"{k}={cfg[k]}")]
    tmp = Path(tempfile.mkdtemp(prefix="agentflow-signprobe-"))
    try:
        code, out = run(tmp, "init", "-q")
        if code != 0:
            return False, ("commit signing: fail - could not init a probe repo "
                           f"({_probe_error(out) or f'git exit {code}'})")
        code, out = run(tmp, "-c", "user.name=agentflow-doctor",
                        "-c", "user.email=doctor@agentflow.invalid",
                        "-c", "commit.gpgsign=true", *over,
                        "commit", "--allow-empty", "-q",
                        "-m", "agentflow doctor signing probe")
        if code == 0:
            return True, "commit signing: ok"
        return False, f"commit signing: fail - {_probe_error(out) or f'git exit {code}'}"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def autopilot_checks(repo=None, *, now=None) -> list[tuple[bool, str]]:
    """The signed autopilot grant records under docs/autopilot/
    (docs/superpowers/specs/2026-09-24-autopilot-mode.md, A7): each active record
    named with its setter, remaining time and grants; a record that fails to
    verify names why (unsigned, bad signature, expired, unreadable); more than
    one ACTIVE setter is a warning. No records at all is `ok` - like every other
    opt-in, autopilot is off by default."""
    from agentflow_loop import autopilot, power
    from agentflow_loop.config import REPO_ROOT
    now = now or datetime.now().astimezone()
    rows = autopilot.records(repo or REPO_ROOT, now=now)
    if not rows:
        return [(True, "autopilot: off (no records)")]
    out: list[tuple[bool, str]] = []
    for setter, state, reason in rows:
        if state is not None:
            ref = now if state.until.tzinfo else now.replace(tzinfo=None)
            mins = max(0, int((state.until - ref).total_seconds() // 60))
            h, m = divmod(mins, 60)
            left = f"{h}h{m:02d}m" if h else f"{m}m"
            out.append((True, f"autopilot: {setter} on until "
                              f"{power.clock(state.until.isoformat())} "
                              f"({left} left) - grants {', '.join(state.grants)}"))
        elif reason == "expired":
            out.append((True, f"autopilot: {setter}.toml expired"))
        else:
            out.append((False, f"autopilot: {setter}.toml did not verify ({reason})"))
    live = [setter for setter, state, _r in rows if state is not None]
    if len(live) > 1:
        out.append((False, "autopilot: more than one setter holds an active record "
                           f"({', '.join(live)}) - a Robert call to reconcile (spec A1)"))
    return out


def silver_checks(settings) -> list[tuple[bool, str]]:
    """The last `agentflow eval rows` export's gate summary (<state_dir>/evals/gate-last.json,
    written by silver.main). Quarantined rows are a warn-level finding until Robert has
    reviewed them; no summary file means the export has never run here, which is not a
    finding."""
    path = Path(settings.state_dir) / "evals" / "gate-last.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, dict):
        return []
    n = int(data.get("quarantined") or 0)
    if n:
        reasons = ", ".join(f"{k} x{v}" for k, v in sorted((data.get("reasons") or {}).items()))
        return [(False, f"silver: {n} rows quarantined ({reasons}) at {data.get('at')} - "
                        f"review {data.get('quarantine_file')}")]
    return [(True, f"silver: last export clean ({data.get('exported')} rows, rules {data.get('rules')})")]


def dispatch_permission_checks(settings) -> list[tuple[bool, str]]:
    """The dispatch permission policy's visibility row (Dispatch_Permission_
    Policy WP4): each live run record's chosen --permission-mode and why,
    plus any gate_rejected stamp the retry gate left. Info rows only - a
    missing field is a pre-policy record, never a finding."""
    try:
        from directive_queue_mcp import runner
        records = runner.last_runs()
    except Exception:                                                    # noqa: BLE001
        return [(True, "dispatch permission: run records unreadable")]
    rows = []
    for (repo, file), rec in sorted(records.items()):
        try:
            if not runner.record_alive(rec):
                continue
        except Exception:                                                # noqa: BLE001
            continue
        mode = rec.get("permission_mode") or "pre-policy"
        why = rec.get("permission_why") or "launched before the policy landed"
        line = f"{repo}/{file}: permission-mode={mode} ({why})"
        if rec.get("permission_grants"):
            line += f"; grants={len(rec['permission_grants'])}"
        if rec.get("gate_rejected"):
            line += f"; gate_rejected={rec['gate_rejected']}"
        rows.append(line)
    if not rows:
        return [(True, "dispatch permission: no active runs")]
    return [(True, f"dispatch permission: {line}") for line in rows]


#: Terminal queue rows - a live run under any OTHER non-In-progress row
#: (Approved, Queued, Draft) is the rollback-stranded shape.
_LIVE_RUN_TERMINAL = frozenset({"Done", "Review", "Blocked", "Superseded"})
_LIVE_RUN_HINT = "re-mark In progress; do not kill (smart-kill tier C holds it)"


def _minutes_ago(stamp, now: datetime) -> str:
    """'<n>m' between a status-log stamp ('YYYY-MM-DD HH:MM') or an ISO
    timestamp and `now`; '?m' when neither parses."""
    for text, fmt in ((str(stamp)[:19], None), (str(stamp)[:16], "%Y-%m-%d %H:%M")):
        try:
            ts = datetime.fromisoformat(text) if fmt is None \
                else datetime.strptime(text, fmt)
            return f"{max(0, int((now - ts).total_seconds() // 60))}m"
        except (TypeError, ValueError):
            continue
    return "?m"


def _stranded_launch(log) -> tuple[int, str] | None:
    """(pid, stamp) when the status log's newest `dispatcher` entry is the
    dispatch's own `launched pid=` write AND the nearest transition before it
    is the stale-marker rollback to Approved, with no `-> In progress` write
    between - the 2026-10-26 rollback-stranded shape. A re-claim's
    `-> In progress` entry (the dispatch's own post-launch fence) makes the
    sequence healthy again and is not flagged."""
    entries = [str(e) for e in (log or ())]
    launch_i = next((i for i in range(len(entries) - 1, -1, -1)
                     if "· dispatcher ·" in entries[i]), None)
    if launch_i is None:
        return None
    m = re.search(r"launched pid=(\d+)", entries[launch_i])
    if m is None:
        return None
    for entry in reversed(entries[:launch_i]):
        if "→" not in entry:
            continue
        if "→ Approved" in entry and "dispatch rolled back" in entry:
            return int(m.group(1)), entries[launch_i][:16]
        return None                    # some other edge lies between: not this shape
    return None


def _launch_line_stamp(log, pid) -> str | None:
    """The stamp of the status log's `launched pid=<pid>` line."""
    try:
        needle = re.compile(rf"launched pid={int(pid)}\b")
    except (TypeError, ValueError):
        return None
    for e in reversed([str(x) for x in (log or ())]):
        if needle.search(e):
            return e[:16]
    return None


def _live_run_rows(directives, runs, *, alive, now: datetime) -> list[tuple[bool, str]]:
    """The rollback-stranded dispatch rows (Dispatch_Rollback_Live_Run), warn
    and report-only: (a) a runs.jsonl record whose pid is still live under a
    queue row that is not In progress and not terminal, and (b) a status log
    whose newest dispatcher `launched pid=` line sits immediately after a
    `dispatch rolled back` transition with no `-> In progress` between. Each
    names <repo>/<file>, the pid and the minutes since the launch line."""
    from directive_queue_mcp import scanner, store
    paths: dict[tuple[str, str], Path] = {}
    for d in directives or ():
        path = getattr(d, "path", None)
        if path is None:
            continue
        try:
            name = scanner.queue_name(Path(str(path)))
        except Exception:                                            # noqa: BLE001
            name = Path(str(path)).name
        paths[(str(getattr(d, "repo", "") or "").lower(),
               str(name).lower())] = Path(str(path))

    def _state(path):
        try:
            return store.read_state(path)
        except Exception:                                            # noqa: BLE001
            return None

    def _open(state) -> bool:
        status = str(getattr(state, "status", "") or "")
        return bool(status) and status != "In progress" \
            and status not in _LIVE_RUN_TERMINAL

    def _line(repo, file, pid, stamp, status) -> str:
        return (f"dispatch live-run: {repo}/{file} pid {pid} launched "
                f"{_minutes_ago(stamp, now)} ago under {status} row - "
                f"{_LIVE_RUN_HINT}")

    rows: list[str] = []
    flagged: set[tuple[str, str]] = set()
    for (repo, file), rec in sorted((runs or {}).items()):
        key = (str(repo).lower(), str(file).lower())
        path = paths.get(key)
        if path is None:
            continue
        try:
            live = bool(alive(rec))
        except Exception:                                            # noqa: BLE001
            live = False
        if not live:
            continue
        state = _state(path)
        if state is None or not _open(state):
            continue
        pid = rec.get("pid")
        stamp = _launch_line_stamp(getattr(state, "log", ()), pid) \
            or str(rec.get("started") or "")
        rows.append(_line(repo, file, pid, stamp,
                          str(getattr(state, "status", ""))))
        flagged.add(key)
    for (repo, file), path in sorted(paths.items()):
        if (repo, file) in flagged:
            continue
        state = _state(path)
        if state is None or not _open(state):
            continue
        strand = _stranded_launch(getattr(state, "log", ()))
        if strand is None:
            continue
        pid, stamp = strand
        rows.append(_line(repo, file, pid, stamp,
                          str(getattr(state, "status", ""))))
    if not rows:
        return [(True, "dispatch live-run: none")]
    return [(False, line) for line in rows]


def phantom_dispatch_checks(settings, scan=None, *, runs=None, alive=None,
                            now=None) -> list[tuple[bool, str]]:
    """An In progress queue row with neither a run record nor a pending
    dispatch marker is a phantom - a killed _dispatch left it holding a WIP
    slot with nothing running behind it (Dispatch_Atomic). The tick's sweep
    rolls back this install's own stale claims; what remains here needs eyes.
    The second row, `dispatch live-run:`, is the rollback-stranded detector:
    a live dispatcher-launched run parked on a non-In-progress row."""
    from directive_queue_mcp import dispatch_txn, runner, scanner
    directives = (scan or scanner.scan_workspace)(settings.workspace)
    runs = runner.last_runs() if runs is None else runs
    ghosts = dispatch_txn.phantoms(directives, runs, settings.state_dir)
    if not ghosts:
        out = [(True, "dispatch phantoms: none")]
    else:
        out = [(False, f"dispatch phantoms: {', '.join(ghosts)} - In progress "
                       f"with no run and no pending marker "
                       f"({dispatch_txn.PHANTOM_HINT})")]
    if alive is None:
        from agentflow_loop.run_alive import run_alive
        alive = run_alive
    out += _live_run_rows(directives, runs, alive=alive,
                          now=now or datetime.now())
    return out


def _hardware_profile_checks(settings) -> list[tuple[bool, str]]:
    """The device-profile rows (Hardware_Device_Profiles): the resolved class
    and where it came from, battery state on laptop-family hardware (a
    desktop gets no battery rows), and the charge limit - always "unknown",
    vendor UI only. Detection rides the latest hardware-health row's own
    probe evidence; nothing here takes a live read."""
    from agentflow_loop import hardware_health, hardware_profile
    row = hardware_health.latest(settings)
    prof = hardware_profile.resolve(settings,
                                    hardware_health._probes_from_row(row))
    detail = f"{prof.device_class} ({prof.source})"
    if prof.notes:
        detail += " - " + "; ".join(prof.notes)
    out = [(True, f"hardware: profile: {detail}")]
    if prof.device_class in hardware_profile.LAPTOP_FAMILY:
        batt = row.get("battery") if isinstance(row, dict) else None
        health = batt.get("battery_health_pct") if isinstance(batt, dict) else None
        health = f"{health:g}%" if isinstance(health, (int, float)) else "unknown"
        line = row.get("power_line") if isinstance(row, dict) else None
        out.append((True, f"hardware: battery: health {health} - power "
                          f"{line or 'unknown'}"))
    out.append((True, "hardware: charge_limit: unknown (vendor UI only)"))
    return out


def _flow_budget_rows(settings) -> list[tuple[bool, str]]:
    """flow_budget.doctor_rows over levels.json's flow_budget record; a missing
    or unreadable file reads as empty state."""
    from agentflow_loop import flow_budget
    try:
        state = json.loads((Path(settings.state_dir) / "levels.json")
                           .read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError, AttributeError):
        state = {}
    limits = getattr(getattr(settings, "pulse", None), "level_hard_stop_s", None)
    limit = limits.get("flow") if isinstance(limits, dict) else None
    rows = flow_budget.doctor_rows(state, limit)
    from agentflow_loop import flow_debt
    row = flow_debt.doctor_row(state, limit)
    return rows + ([row] if row is not None else [])


def checks(settings, mcp_registration=None, process_lister=None, which=None,
           fastpath_checks=None, peer_checks=None, task_lister=None, hub_probe=None,
           memory_probe=None, statusline_settings_path=None,
           task_info=None, home=None, defender=None, env=None,
           pulse=False, scan=None) -> list[tuple[bool, str]]:
    which = which or shutil.which
    out: list[tuple[bool, str]] = [(False, f"config: {w}")
                                   for w in getattr(settings, "config_warnings", ())]
    clis = {"claude": _cli_path(settings, "claude"), "devin": _cli_path(settings, "devin")}
    for c in accounts.check_all(settings):
        if not c.ok and not which(clis.get(c.tool, c.tool)):
            # A degraded install has no binary to ask: absent, not broken. The
            # moment the CLI lands the same check is required again.
            out.append((True, f"account {c.tool}: cli absent (optional)"))
        else:
            out.append((c.ok, f"account {c.tool}: {c.detail}"))
    from agentflow_loop import accounts_required
    not_run = [t for t in accounts_required.KNOWN if t not in accounts_required.required(settings)]
    if not_run:
        out.append((True, f"accounts: not checked on this install: {', '.join(not_run)} "
                          "(accounts.required)"))
    # The Tower B only - the same rule agentflow_memory's default scopes use. A
    # substring match also caught "towera", a home install that never holds them.
    install_name = settings.name.lower()
    on_tower = install_name == "tower-b" or install_name.endswith("-tower")
    for repo in sorted(settings.protected):
        present = (settings.workspace / repo).is_dir()
        if present:
            out.append((True, f"protected repo {repo}: present"))
        else:
            # On the Tower a missing protected repo means the config names the wrong folder.
            # Elsewhere the repo may simply not be cloned, and protection still holds.
            out.append((not on_tower, f"protected repo {repo}: absent" + ("" if on_tower else " (fine off the Tower)")))
    try:
        settings.state_dir.mkdir(parents=True, exist_ok=True)
        probe = settings.state_dir / ".doctor"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        out.append((True, f"state dir: {settings.state_dir} writable"))
    except OSError as exc:
        out.append((False, f"state dir: {exc}"))
    try:
        from agentflow_loop import config_backups
        out.append(config_backups.doctor_check(settings))
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"config backups: check unreadable ({exc})"))
    try:
        env = os.environ if env is None else env
        for name in secrets_cmd.shadowed_keys(settings, env, KEY_VARS):
            out.append((False, f"{name}: env var overrides a different value in "
                               "secrets_file (clients read env first); remove the env "
                               "var or run agentflow secrets set"))
    except Exception as exc:                                            # noqa: BLE001
        out.append((True, f"secrets shadow check unreadable ({exc})"))
    reg = None
    if which(clis["claude"]):
        reg = (mcp_registration or (lambda: read_mcp_registration(settings)))()
        registered = reg is not None
        out.append((registered, "mcp directive-queue: registered with Claude Code"))
        if registered:
            # A name-only check passed on 2026-09-21 while the server still ran DirectiveQueueMCP's
            # code and wrote run records where this tick never looks. Checked against the stored
            # config's command/env directly now (see read_mcp_registration) - `claude mcp get`'s text
            # output doesn't reliably include them across CLI versions.
            from agentflow_loop.config import REPO_ROOT
            command = _norm(reg.get("command", ""))
            env = reg.get("env", {}) or {}
            out.append((_norm(REPO_ROOT) in command,
                        f"mcp directive-queue: runs this install's code ({REPO_ROOT})"))
            out.append((_norm(env.get("DISPATCH_LOG_DIR", "")) == _norm(settings.dispatch_logs),
                        f"mcp directive-queue: DISPATCH_LOG_DIR is {settings.dispatch_logs}"))
            out.append(mark_done_check(env))
    else:
        out.append((True, "mcp directive-queue: claude CLI absent (optional)"))
    # Per-family step names (Pulse_Watch_Stall WP0): under a level hard stop the
    # journal names the check family that was running, not just "watch".
    installs = queue_server_installs(process_lister)
    if installs is None:
        out.append((True, "queue servers: process list unreadable — skipped"))
    elif len(installs) > 1:
        out.append((False, "queue servers: multiple installs serving "
                           f"({', '.join(installs)}); a dispatch lands in whichever instance's log dir"))
    else:
        out.append((True, f"queue servers: {len(installs)} install(s) serving"))
    try:
        out += stale_queue_server_checks(settings, lister=process_lister)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"queue mcp: checks unreadable ({exc})"))
    try:
        out += overseer_acu_dedup_checks(settings, lister=process_lister)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"overseer acu: checks unreadable ({exc})"))
    try:
        out += queue_server_code_checks()
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"queue mcp code: checks unreadable ({exc})"))
    try:
        out += launcher_checks(settings, registration=reg)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"queue mcp launcher: checks unreadable ({exc})"))
    # Live scheduled-task state: "disabled" in a config or a memory note is not a
    # fact - schtasks is. Disabled-while-expected warns; missing is informational.
    out += _task_checks(settings, task_lister)
    out += boot_overseer_task.doctor_checks(settings, task_lister)
    out += core_task.doctor_checks(settings, task_lister)
    # The pulse's own liveness from the scheduler's view: repeated "instance
    # already running" refusals and a Running task with a stale levels.json are
    # the 2026-09-25 freeze's fingerprints.
    tick_watchdog.note_step("doctor: pulse tasks")
    try:
        out += pulse_task_checks(settings, task_info=task_info)
        out += tick_watchdog.hang_checks(settings)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"pulse task: checks unreadable ({exc})"))
    try:
        out += accounts_stamp.doctor_checks(settings)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"accounts stamp: checks unreadable ({exc})"))
    try:
        # levels.json's hard_stops streaks: a level abandoned by its hard stop
        # twice in a row is a hang, not an ordinary failure.
        out += hard_stop.doctor_checks(settings)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"level hard-stop: checks unreadable ({exc})"))
    try:
        out += quality_cache_checks(settings)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"quality cache: checks unreadable ({exc})"))
    try:
        from agentflow_loop.spool.doctor_rows import spool_rows
        out += spool_rows(settings.state_dir / "spool")
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"spool: checks unreadable ({exc})"))
    try:
        # The flow level's recent wall times against its hard stop: the squeeze
        # shows here (not-ok at 85% of the limit) before a stop fires.
        out += _flow_budget_rows(settings)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"flow budget: checks unreadable ({exc})"))
    # The Repair Detection System (Pulse_Tiered_Scheduler): the starvation
    # signals the harness already records - inbox ages, the dispatch_skipped
    # streak, verify requests past TTL, queue-push debt, worktree creep - read
    # back as debounced doctor findings, not a new writer.
    tick_watchdog.note_step("doctor: stall checks")
    try:
        from agentflow_loop import stall_checks
        out += stall_checks.doctor_checks(settings)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"stall checks: unreadable ({exc})"))
    # Repo dirt watch (Repo_Dirt_Classifier): one row per dirty/blocked
    # checkout, replayed from the flow level's last scan record - doctor
    # never pays the scan itself, the flow already ran it inside its bound.
    tick_watchdog.note_step("doctor: dirt watch")
    try:
        from agentflow_loop import dirt_report
        out += dirt_report.doctor_checks(settings)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"dirt watch: unreadable ({exc})"))
    # Untracked files in the live checkout no longer stop the fast-forward
    # (levels._ff_only_self_heal), so they get one visible row instead.
    try:
        from agentflow_loop import dirt, live_checkout
        from agentflow_loop.config import REPO_ROOT
        out += live_checkout.doctor_rows(dirt._git, REPO_ROOT)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"live checkout: checks unreadable (untracked: {exc})"))
    # The shell supervisor (`agentflow up` / `pulse --serve`): stale heartbeat
    # or a dead pid is a finding; never-started is informational.
    try:
        from agentflow_loop import shell_liveness
        out += shell_liveness.doctor_checks(settings.state_dir)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"shell: checks unreadable ({exc})"))
    # The six core invariants (deterministic-core ADR P0) - the watchdog's own
    # checks, read-only here: same text the alert machine sends.
    try:
        from agentflow_loop import core_invariants_doctor
        out += core_invariants_doctor.doctor_checks(settings)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"core invariants: checks unreadable ({exc})"))
    # The overseer service's dead-man's switches (WP4): resident driver + its
    # acp session, the claude heartbeat, the Devin pane task's last result.
    try:
        out += overseer_health_checks(settings, task_info=task_info)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"overseer health: checks unreadable ({exc})"))
    # A "HOLD until X merges" in prose is a gate nobody enforces — the scanner flags
    # it, the doctor names it so it gets a real `Depends on` row.
    tick_watchdog.note_step("doctor: queue gates")
    try:
        from directive_queue_mcp import scanner
        prose_holds = [d for d in (scan or scanner.scan_workspace)(settings.workspace)
                       if d.holds_without_depends]
        for d in prose_holds:
            out.append((True, f"queue gates: {d.repo}/{getattr(d, 'queue_name', '') or d.path.name}"
                              " says HOLD until "
                              "in prose but has no Depends on row"))
        if not prose_holds:
            out.append((True, "queue gates: no prose-only holds"))
    except Exception as exc:
        out.append((True, f"queue gates: scan unreadable ({exc})"))

    # The delegate grant made visible: when [queue] delegate = true, the names
    # that may carry Robert's approve/Done stamp and how many delegated
    # approvals the grant carried this week. Info only - report, never a gate.
    try:
        from agentflow_loop import delegate_report
        info = delegate_report.info_line(settings)
        if info is not None:
            out.append(info)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"delegates: check unreadable ({exc})"))

    # Death-class escalations in 24h, off the same death_events.jsonl the
    # tick's sweep reads (priority_maintenance.ESCALATION_ACTION records).
    try:
        out.append(priority_escalation_check(settings))
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"priority: checks unreadable ({exc})"))
    try:
        out.append(resource_kill_check(settings))
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"resource kills: checks unreadable ({exc})"))
    try:
        out.append(verify_governor_check(settings))
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"verify: governor check unreadable ({exc})"))
    try:
        out.append(kernel_pool_check(settings))
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"kernel pool: check unreadable ({exc})"))
    try:
        from agentflow_loop import janitor_worktrees
        out.append(janitor_worktrees.doctor_line(settings))
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"janitor: check unreadable ({exc})"))
    try:
        from agentflow_loop import janitor_done_worktrees
        out.append(janitor_done_worktrees.doctor_line(settings))
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"done-worktrees: check unreadable ({exc})"))
    # The alert-triage lane's one-line summary (Alert_Triage_P1): counters from
    # alert_triage_state.json plus the runbook gap list; never alert text.
    try:
        from agentflow_loop import alert_triage
        out.append(alert_triage.doctor_line(settings))
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"alert triage: check unreadable ({exc})"))
    # [context] sanity (Context_Budget_Directive 3.2): a hard line at or under the
    # soft one means the nudge can never fire before it; a beat_max past 30k is a
    # beat that stopped being cheap - the whole reason it exists.
    ctx = getattr(settings, "context", None)
    if ctx is not None:
        try:
            soft = int(getattr(ctx, "session_soft", 0) or 0)
            hard = int(getattr(ctx, "session_hard", 0) or 0)
            beat_max = int(getattr(ctx, "beat_max", 0) or 0)
        except (TypeError, ValueError):
            soft = hard = beat_max = 0
        if hard <= soft:
            out.append((False, f"context: session_hard ({hard}) <= session_soft "
                               f"({soft}) - the nudge can never fire before the hard line"))
        else:
            out.append((True, f"context: soft {soft}, hard {hard}"))
        out.append((beat_max <= 30000,
                    f"context: beat_max {beat_max}"
                    + ("" if beat_max <= 30000 else " > 30000 - the beat is meant to be the cheap one")))
    tick_watchdog.note_step("doctor: identity")
    try:
        # Under the pulse (pulse=True) the identity self-heal's remote
        # re-fetch is a no-op: a hung ssh fetch inside the flow level is how
        # `watch` ate the whole hard-stop budget (WP1). The hand-run
        # `agentflow doctor` keeps the real refetch (pulse=False default).
        out += identity_checks(settings, refetch=(_NO_REFETCH if pulse else None))
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"identity findings: unreadable ({exc})"))
    # rfd62794 must not sit in [pulse] push_remotes once the publish tool exists:
    # that remote moves only through `agentflow publish` (rfd_publish). A leftover
    # entry is a config bug - a warning, not a code guard.
    from agentflow_loop import rfd_publish
    pulse_conf = getattr(settings, "pulse", None)     # `pulse` is checks()'s mode flag
    for remote in getattr(pulse_conf, "push_remotes", ()) or ():
        url = remote.get("url") if isinstance(remote, dict) else remote
        if rfd_publish.is_rfd_url(url, settings):
            out.append((False, f"push_remotes: {url} points at rfd62794 - remove it; "
                               "rfd62794 moves only through `agentflow publish`"))
    # The collective fast path's checks: tailnet IP, token file, peer probes. It
    # reports nothing at all on an install with no fastpath keys configured.
    # Its `fastpath: peer ...` and 'AgentFlow Collective' task rows are dropped:
    # peers are re-emitted just below from the same fetch swarm_status serves
    # (the structured error words), and the Collective task is _task_checks' own
    # row - so both say one thing in one place.
    try:
        from agentflow_loop import collective_serve
        # An injected seam keeps its plain (settings) contract; pulse mode
        # reaches the real checks, where it turns on the peer_health backoff.
        # The resolved [mailbox] proxy rides the real peer probes too: a
        # userspace-tailscale install has no direct road to a peer's tailnet URL.
        fp = fastpath_checks or (lambda s: collective_serve.fastpath_checks(
            s, pulse=pulse, proxy=_mailbox_proxy(s)))
        out += [(ok, m) for ok, m in fp(settings)
                if not m.startswith("fastpath: peer ")
                and not m.startswith(f"fastpath: '{COLLECTIVE_TASK}'")]
    except Exception as exc:
        out.append((True, f"fastpath: checks unreadable ({exc})"))
    tick_watchdog.note_step("doctor: peers")
    try:
        peers_fn = peer_checks or (lambda s: peer_status_checks(s, pulse=pulse))
        out += peers_fn(settings)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"fastpath: peer checks unreadable ({exc})"))
    try:
        out += mailbox_checks(settings, hub_probe)
    except Exception as exc:
        out.append((True, f"mailbox hub: checks unreadable ({exc})"))
    # The interactive-session ledger (sessions.jsonl): counts by state, plus a
    # warning per dead-unrecovered session past 24h - `session recover` clears it.
    try:
        from agentflow_loop import session_ledger
        out += session_ledger.doctor_checks(settings)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"sessions: checks unreadable ({exc})"))
    # The JSONL ledger registry (ledgers.status): one row per registered
    # ledger - size, line count, unversioned share, retention; red over 50 MB,
    # on lines past retention, or past 10% unversioned.
    tick_watchdog.note_step("doctor: ledgers")
    try:
        from agentflow_loop import ledgers
        out += ledgers.doctor_checks(
            settings, tail_bytes=ledgers.STATUS_TAIL_BYTES)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"ledgers: checks unreadable ({exc})"))
    # Report-only cross-checks of the usage ledger (ccusage, Claude Code telemetry,
    # LiteLLM context windows) - nothing unless [ledger_check] enabled; warn-only.
    try:
        from agentflow_loop import ledger_crosscheck
        out += ledger_crosscheck.doctor_checks(settings, pulse=pulse)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"ledger check: checks unreadable ({exc})"))
    tick_watchdog.note_step("doctor: disk")
    try:
        from agentflow_loop import disk_report_checks
        out += disk_report_checks.doctor_checks(settings)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"disk: checks unreadable ({exc})"))
    tick_watchdog.note_step("doctor: janitors")
    # The resurface janitor kind's saved report - read-only, never a live
    # workspace walk (the kind writes report.json on each logged pass).
    try:
        from agentflow_loop import janitor_resurface
        out += janitor_resurface.doctor_checks(settings)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"resurface: checks unreadable ({exc})"))
    # The queue_unclog janitor kind's saved report - read-only, never a live
    # queue walk (the kind writes report.json on each logged pass).
    try:
        from agentflow_loop import janitor_queue_unclog
        out += janitor_queue_unclog.doctor_checks(settings)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"unclog: checks unreadable ({exc})"))
    try:
        from agentflow_loop import janitor_main_red
        out.append(janitor_main_red.doctor_line(settings))
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"main-red: check unreadable ({exc})"))
    # The queue-pickup report's row (Queue_Pickup_Janitor WP6): the saved
    # report only, never a live queue walk.
    try:
        from agentflow_loop import janitor_queue_pickup
        out.append(janitor_queue_pickup.doctor_line(settings))
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"pickup: check unreadable ({exc})"))
    # The ghostbuster janitor's saved report: ghost/orphan run records and
    # queue followups. Reads the report file only - never a live process walk.
    try:
        from agentflow_loop import janitor_ghostbuster
        out += janitor_ghostbuster.doctor_checks(settings)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"ghosts: checks unreadable ({exc})"))
    tick_watchdog.note_step("doctor: hardware")
    # The hardware-health ledger's latest row: one row per finding; a missing
    # reading or sensor is ok ("unknown"), never a fail.
    try:
        from agentflow_loop import hardware_health
        out += hardware_health.doctor_checks(settings)
        out += _hardware_profile_checks(settings)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"hardware: check: unreadable ({exc})"))
    tick_watchdog.note_step("doctor: memory")
    try:
        out += memory_checks(settings, memory_probe)
    except Exception as exc:
        out.append((True, f"memory service: checks unreadable ({exc})"))
    tick_watchdog.note_step("doctor: statusline")
    try:
        out += statusline_checks(settings, statusline_settings_path)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"statusline: checks unreadable ({exc})"))
    try:
        out += beat_allowlist_checks(settings)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"beat allowlist: checks unreadable ({exc})"))
    tick_watchdog.note_step("doctor: transcripts")
    try:
        out += trajectory_retention_checks(settings, statusline_settings_path)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"transcripts: checks unreadable ({exc})"))
    tick_watchdog.note_step("doctor: budget")
    try:
        out += budget_checks(settings)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"budget: checks unreadable ({exc})"))
    try:
        out += policy_checks(settings)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"policy: checks unreadable ({exc})"))
    tick_watchdog.note_step("doctor: workspace")
    try:
        from agentflow_loop import reviewer_independence
        out += reviewer_independence.check(getattr(settings, "dispatch", None))
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"reviewer independence: check unreadable ({exc})"))
    try:
        out += repo_registration_checks(settings)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"repo-unregistered: checks unreadable ({exc})"))
    try:
        from agentflow_loop import repoman_runbook
        out += repoman_runbook.repoman_runbook_checks(settings)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"repoman-runbook: checks unreadable ({exc})"))
    try:
        out += workspace_scratch_checks(settings)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"workspace-scratch-dirs: checks unreadable ({exc})"))
    try:
        out += workspace_excluded_checks(settings)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"workspace-excluded-dirs: checks unreadable ({exc})"))
    tick_watchdog.note_step("doctor: windows")
    try:
        from agentflow_loop import console_hider
        out += console_hider.doctor_checks(settings)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"console hider: check unreadable ({exc})"))
    try:
        out += hidden_children_checks(settings)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"console children hidden: check unreadable ({exc})"))
    tick_watchdog.note_step("doctor: checkout")
    try:
        out += default_base.default_branch_checks(settings)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"default branch: checks unreadable ({exc})"))
    try:
        out += silver_checks(settings)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"silver: checks unreadable ({exc})"))
    try:
        out += uncommitted_queue_checks(settings)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"queue commits: checks unreadable ({exc})"))
    try:
        out += dispatch_permission_checks(settings)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"dispatch permission: checks unreadable ({exc})"))
    try:
        out += phantom_dispatch_checks(settings, scan=scan)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"dispatch phantoms: checks unreadable ({exc})"))
    try:
        out += visible_agent_windows(settings)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"visible agent windows: checks unreadable ({exc})"))
    # The live checkout must sit on main - a work branch there pauses
    # auto-update and the mirror, and the queue reads the wrong tree.
    try:
        out += live_checkout_checks(settings)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"live checkout: checks unreadable ({exc})"))
    # Commit-signing health: a real signed probe commit in a throwaway repo -
    # the 2026-10-01 "too many open files" breakage passed every config check.
    try:
        out.append(commit_signing_check())
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"commit signing: check unreadable ({exc})"))
    tick_watchdog.note_step("doctor: lanes")
    try:
        out += gaming_checks(settings)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"gaming: checks unreadable ({exc})"))
    try:
        out += free_checks(settings)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"free lane: checks unreadable ({exc})"))
    try:
        from agentflow_loop import free_pool_doctor
        out += free_pool_doctor.checks(settings, read_secret=read_secret)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"free pool: checks unreadable ({exc})"))
    try:
        from agentflow_loop import free_ramp_probation_doctor
        out += free_ramp_probation_doctor.checks(settings)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"free ramp probation: checks unreadable ({exc})"))
    try:
        from agentflow_loop import opencode_doctor
        out += opencode_doctor.checks(settings)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"opencode go usage: checks unreadable ({exc})"))
    try:
        from datetime import datetime as _dt
        from agentflow_loop import opencode_lane_ctl
        out += opencode_lane_ctl.checks(settings, _dt.now())
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"opencode lane: checks unreadable ({exc})"))
    try:
        out += free_limits_checks(settings)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"free lane: limits check unreadable ({exc})"))
    try:
        from agentflow_loop import free_limits_doctor
        out += free_limits_doctor.doctor_checks(settings)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"free model limits: check unreadable ({exc})"))
    try:
        out += eval_free_checks(settings)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"free lane: eval checks unreadable ({exc})"))
    try:
        from agentflow_loop import draft_claims
        out += draft_claims.doctor_checks(settings)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"draft claims: check unreadable ({exc})"))
    try:
        from agentflow_loop import ownership_rollout
        out += ownership_rollout.doctor_checks(settings)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"ownership rollout: checks unreadable ({exc})"))
    try:
        from agentflow_loop import row_rebalancer
        out += row_rebalancer.doctor_checks(settings)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"rebalance: checks unreadable ({exc})"))
    try:
        out += antigravity_checks(settings, which=which, home=home)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"antigravity: checks unreadable ({exc})"))
    try:
        out += autopilot_checks()
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"autopilot: checks unreadable ({exc})"))
    try:
        from agentflow_loop import failover
        out += failover.doctor_rows(settings)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"failover: checks unreadable ({exc})"))
    # A monopolising heavy-test slot holder (pid 16228's two-day grip,
    # 2026-11-15/16): the slot .info sidecars carry pid/at/verb - a holder
    # past hold_warn_s gets a warning row, never an error.
    try:
        from agentflow_loop import heavy_slot_watch
        out += heavy_slot_watch.doctor_checks(settings)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"heavy slot: check unreadable ({exc})"))
    # The live starvation signature (2026-11-19's ~15% @ 7200s timeouts under
    # 3-suite contention): contending suite clones on an under-loaded box, or
    # one suite past its own limit while peers run. Advisory, read-only.
    try:
        from agentflow_loop import verify_smell
        out += verify_smell.doctor_checks(settings)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"verify-smell: check unreadable ({exc})"))
    tick_watchdog.note_step("doctor: install")
    try:
        out += verify_request_checks(settings)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"verify requests: checks unreadable ({exc})"))
    try:
        out += adaptive_limits_checks(settings)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"verify: adaptive limits check unreadable ({exc})"))
    try:
        out += install_config_checks(settings)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"install config: checks unreadable ({exc})"))
    try:
        from agentflow_loop import defender_check
        out += (defender or defender_check.lines)(settings)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"defender: checks unreadable ({exc})"))
    tick_watchdog.note_step("doctor: lint")
    try:
        from agentflow_loop import directive_lint, directive_lint_baseline
        state_dir = Path(getattr(settings, "state_dir", "."))
        # Budgeted: a cold sweep is seconds per row and blew the flow level's 300s
        # cap; a partial pass saves its progress to the lint cache and the next
        # pass continues (directive_lint_sweep).
        from agentflow_loop import directive_lint_sweep
        lint_stats: dict = {}
        results = directive_lint.lint_all(settings.workspace,
                                          protected=getattr(settings, "protected", None),
                                          include_done=False,
                                          state_dir=state_dir,
                                          budget_s=directive_lint_sweep.DOCTOR_BUDGET_S,
                                          stats=lint_stats)
        # Lint_New_Warnings_Only: with a baseline the warn counts new findings
        # only; without one the old errors gate stands.
        parts = directive_lint_baseline.partition(results)
        bad = (len(parts.new) if parts.baseline_seen
               else sum(len(r.errors) for r in results))
        text = directive_lint.summary(results)
        if lint_stats.get("partial"):
            text = (f"lint: partial (budget {lint_stats['budget_s']:g}s, "
                    f"{lint_stats['deferred']} of {lint_stats['total']} row(s) not re-linted "
                    f"this pass); " + text.removeprefix("lint: "))
        out.append((not bad, "directive " + text))
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"directive lint: checks unreadable ({exc})"))
    try:
        from agentflow_loop import harness_freeze
        out += harness_freeze.doctor_rows(settings)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"harness-freeze: check unreadable ({exc})"))
    try:
        out += rejection_telemetry.doctor_rows()
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"rejection deaths: checks unreadable ({exc})"))
    try:
        from agentflow_loop.cloud_agents.doctor_rows import rows as _cloud_rows
        out += _cloud_rows(settings)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"cloud agents: checks unreadable ({exc})"))
    out += verify_deps.no_test_deps_checks(settings.workspace, verify_recipe.recipe_for)
    return out


# --- visible AgentFlow-owned windows (Headless Overseers directive) ---------------

# Process names worth a doctor finding when one of them shows a window. conhost/
# openconsole are the console host: a hidden AgentFlow subprocess that allocates
# a console pops one of these, which is exactly the leak the check exists to
# catch (an interactive `agentflow watch`'s conhost is not AgentFlow-owned -
# its parent chain is the user's shell, not a tracked pid).
_VISIBLE_PROCS = ("claude", "devin", "python", "pythonw", "cmd", "powershell",
                  "pwsh", "wt", "windowsterminal", "conhost", "openconsole")

# Command-line markers that make a process AgentFlow-owned even when its pid was
# never recorded in runs.jsonl or a lock: the scheduled-task scripts and the
# two hidden workers. The generic "agentflow_loop.cli" is deliberately absent -
# it would call `agentflow watch`'s console an offender, and watch is the one
# window the directive keeps.
_AGENTFLOW_MARKERS = ("overseer_terminal", "overseer_deck", "overseer-driver",
                      "controller-beat")


def _windows_host() -> bool:
    """Seam: tests fake the host so the check is exercisable off Windows."""
    return os.name == "nt"


def _enum_windows() -> list[tuple[int, str]]:
    """(pid, title) per visible top-level window, via EnumWindows; [] off Windows."""
    if not _windows_host():
        return []
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    rows = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _each(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        length = user32.GetWindowTextLengthW(hwnd)
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        rows.append((int(pid.value), buf.value))
        return True

    user32.EnumWindows(_each, 0)
    return rows


def _process_rows() -> list[dict]:
    """{pid, ppid, name, cmd} per process via CIM; [] when the list cannot be read."""
    cmd = ("Get-CimInstance Win32_Process | Select-Object ProcessId,ParentProcessId,"
           "Name,CommandLine | ConvertTo-Json")
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-Command", cmd],
                           capture_output=True, text=True, timeout=30,
                           stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return []
    if r.returncode != 0 or not r.stdout.strip():
        return []
    try:
        data = json.loads(r.stdout)
    except ValueError:
        return []
    rows = data if isinstance(data, list) else [data]
    out = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            pid = int(row.get("ProcessId") or 0)
            ppid = int(row.get("ParentProcessId") or 0)
        except (TypeError, ValueError):
            continue
        out.append({"pid": pid, "ppid": ppid, "name": str(row.get("Name") or ""),
                    "cmd": str(row.get("CommandLine") or "")})
    return out


def _agentflow_pids(settings, *, last_runs=None, proc_rows=None) -> set[int]:
    """Pids AgentFlow started - runs.jsonl records, the resident overseer driver
    and its acp child, controller lease holders, the overseer-terminal task's
    scripts - plus every descendant pid (a wt window is the deck cmd's child)."""
    from directive_queue_mcp import runner
    from agentflow_loop import controller_beat, overseer_driver

    owned: set[int] = set()
    runs = (last_runs or runner.last_runs)() or {}
    for rec in runs.values():
        try:
            pid = int((rec.get("pid") if isinstance(rec, dict)
                       else getattr(rec, "pid", 0)) or 0)
        except (TypeError, ValueError):
            continue
        if pid:
            owned.add(pid)
    pid = overseer_driver.driver_pid(settings)
    if pid:
        owned.add(pid)
    try:
        acp_pid = int(overseer_driver.load_state(settings).get("acp_pid") or 0)
        if acp_pid:
            owned.add(acp_pid)
    except (TypeError, ValueError):
        pass
    try:
        from agentflow_loop import leases
        raw = json.loads((settings.state_dir / leases.CLAIMS_FILE).read_text(encoding="utf-8"))
        for entry in raw.values():
            if not isinstance(entry, dict) or entry.get("kind") != controller_beat.CLAIM_KIND:
                continue
            try:
                pid = int(entry.get("pid") or 0)
            except (TypeError, ValueError):
                continue
            if pid:
                owned.add(pid)
    except (OSError, ValueError):
        pass
    rows = proc_rows if proc_rows is not None else _process_rows()
    for row in rows:
        if row["pid"] and any(m in row["cmd"].lower() for m in _AGENTFLOW_MARKERS):
            owned.add(row["pid"])
    parent = {row["pid"]: row["ppid"] for row in rows if row["pid"] and row["ppid"]}
    changed = True
    while changed:
        changed = False
        for pid, ppid in parent.items():
            if pid not in owned and ppid in owned:
                owned.add(pid)
                changed = True
    return owned


def visible_agent_windows(settings, *, enum_windows=None, proc_list=None,
                          last_runs=None) -> list[tuple[bool, str]]:
    """Warn when a window belongs to an AgentFlow-started process: headless is
    the directive's point, so a visible run/driver/overseer pane means something
    was launched wrong. User-opened windows (a watch terminal, Robert's own
    claude) are not AgentFlow pids and never appear here."""
    if not _windows_host():
        return []
    try:
        windows = (enum_windows or _enum_windows)()
    except Exception:                                             # noqa: BLE001
        return [(True, "visible agent windows: window list unreadable - skipped")]
    if not windows:
        return [(True, "visible agent windows: none")]
    try:
        rows = (proc_list or _process_rows)()
    except Exception:                                             # noqa: BLE001
        return [(True, "visible agent windows: process list unreadable - skipped")]
    by_pid = {row["pid"]: row for row in rows if row["pid"]}
    owned = _agentflow_pids(settings, last_runs=last_runs, proc_rows=rows)
    out = []
    for pid, title in windows:
        row = by_pid.get(pid)
        if row is None or pid not in owned:
            continue
        name = row["name"].lower().removesuffix(".exe")
        if name not in _VISIBLE_PROCS:
            continue
        out.append((False, f"visible agent windows: {name} (pid {pid}) shows "
                           f"\"{str(title)[:60]}\""))
    return out or [(True, "visible agent windows: none")]


# --- canonical-remote audit (Canonical_Remote_Directive item e) -----------------


def _git(repo, *args) -> tuple[int, str]:
    """One `git -C repo <args>`: (returncode, combined output); (-1, "") when the
    process cannot even start - the audit is a report, never a failure."""
    try:
        r = subprocess.run(["git", "-C", str(repo), *map(str, args)],
                           capture_output=True, text=True, timeout=30,
                           stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return -1, ""
    return r.returncode, (r.stdout + r.stderr).strip()


def _is_ancestor(repo, older: str, newer: str, git=None) -> bool:
    code, _ = (git or _git)(repo, "merge-base", "--is-ancestor", older, newer)
    return code == 0


def _remote_url(repo, name: str, git=None) -> str:
    code, out = (git or _git)(repo, "remote", "get-url", name)
    return out.splitlines()[0].strip() if code == 0 and out.splitlines() else ""


def _url_account(url: str) -> str:
    """The owner segment a remote URL names: `mirror-org` out of
    `git@github.com:mirror-org/x.git`, `https://github.com/mirror-org/x.git`,
    or a local `.../mirror-org/x.git` fixture path. Display-only."""
    text = re.sub(r"^(https?://)[^/@]*@", r"\1", str(url).strip().replace("\\", "/"))
    text = re.sub(r"^https?://[^/]+/", "", text)          # scheme://host/ off
    text = re.sub(r"^[^/:@\s]+@[^/:]+:", "", text)        # user@host: off scp-style
    parts = [p for p in text.rstrip("/").split("/") if p]
    if len(parts) >= 2:
        return parts[-2].removesuffix(".git")
    return ""


def _remote_directive_refs(repo, git=None) -> dict[str, dict[str, str]]:
    """{remote: {branch: sha}} for every remote-tracking `directive/*` ref.

    Remote names come from `git remote` (a remote name may contain `/`, so the
    refname tail is matched against known names rather than split blindly).
    """
    g = git or _git
    code, out = g(repo, "remote")
    remotes = out.split() if code == 0 else []
    refs: dict[str, dict[str, str]] = {r: {} for r in remotes}
    code, out = g(repo, "for-each-ref", "--format=%(refname) %(objectname)",
                  "refs/remotes")
    if code != 0:
        return refs
    for line in out.splitlines():
        ref, _, sha = line.partition(" ")
        if not ref.startswith("refs/remotes/") or not sha.strip():
            continue
        tail = ref[len("refs/remotes/"):]
        remote = next((r for r in remotes if tail.startswith(r + "/")), None)
        if remote is None:
            continue
        branch = tail[len(remote) + 1:]
        if branch.startswith("directive/"):
            refs[remote][branch] = sha.strip()
    return refs


def canonical_findings(repo, repo_name: str, git=None, *, shape: bool = True) -> list[str]:
    """The directive's three audit findings for one repo - none when nothing
    applies:

    1. `origin is <account>; canonical (<account>) is reachable via <name>` -
       informational only, and only when canonical is real but is not origin
       (the Tower's expected shape; item f's repos print nothing at all).
       `shape=False` drops it - the workspace report runs findings 2 and 3 only.
    2. A `directive/*` ref a mirror carries that canonical has no ref for -
       the 2026-09-25 Arch_Ratchet case: real work invisible to the copy of
       record.
    3. A branch on BOTH canonical and a mirror whose tips are not the same
       commit and neither is the other's ancestor - a real fork, not lag
       (a plain fast-forward gap is the mirror's job, not a divergence).
    Plus, when NO canonical name resolves and the checkout carries several
    remotes: one informational `verify: <repo> has remotes a, b and no
    canonical name` line - verify resolves canonical-first and this shape
    silently falls back to origin (Verify_Head_Matches_PR_Directive).
    """
    from directive_queue_mcp import config as dq_config
    repo = Path(repo)
    canon = dq_config.canonical_remote_name(repo, repo_name)
    if not canon:
        # Several remotes but none of them canonical: verify's canonical-first
        # resolution falls back to whatever --remote/origin point at - which is
        # how a stale mirror tip once got verified as the head. Informational
        # only, and doctor's own section only (shape=False stays verdicts).
        if not shape:
            return []
        code, out = (git or _git)(repo, "remote")
        names = sorted(out.split()) if code == 0 else []
        return ([f"verify: {repo_name} has remotes {', '.join(names)} and no "
                 "canonical name - verify resolves canonical-first; "
                 "set [repos] canonical"] if len(names) > 1 else [])
    findings = []
    if shape and canon != "origin":
        owner = _url_account(_remote_url(repo, "origin", git)) or "?"
        findings.append(f"origin is {owner}; canonical "
                        f"({dq_config.canonical_account(repo_name)}) is reachable via {canon}")
    refs = _remote_directive_refs(repo, git)
    canon_refs = refs.get(canon, {})
    others = {r: b for r, b in refs.items() if r != canon}
    for remote in sorted(others):
        for branch in sorted(others[remote]):
            if branch not in canon_refs:
                findings.append(f"{branch}: on {remote}, but {canon} has no ref for it")
    for branch in sorted(canon_refs):
        for remote in sorted(others):
            other_sha = others[remote].get(branch)
            if other_sha is None or other_sha == canon_refs[branch]:
                continue
            if _is_ancestor(repo, canon_refs[branch], other_sha, git) \
                    or _is_ancestor(repo, other_sha, canon_refs[branch], git):
                continue                    # a straight ff gap is lag, not a fork
            findings.append(f"{branch}: diverged - {canon} "
                            f"{canon_refs[branch][:10]} vs {remote} {other_sha[:10]}")
    return findings


def canonical_lines(repo, repo_name: str | None = None, git=None) -> list[str]:
    """The 'canonical remote' section `agentflow doctor` prints, beside
    rfd_publish.doctor_lines - empty when there is nothing to say."""
    repo = Path(repo)
    findings = canonical_findings(repo, repo_name or repo.name, git=git)
    return ["", "canonical remote:", *(f"  {f}" for f in findings)] if findings else []


def reconcile_report(settings, git=None) -> list[str]:
    """The workspace-wide reconcile report: findings 2 and 3 for every repo
    under the install's workspace, sorted by repo - read-only, fixes nothing,
    same posture as reconcile_main's 'both remotes untouched' conflict path."""
    from directive_queue_mcp import scanner
    try:
        repos = scanner.discover_repos(Path(settings.workspace))
    except Exception as exc:                                    # noqa: BLE001
        return ["reconcile report (canonical remote):",
                f"  repo scan unreadable ({exc})"]
    out = ["reconcile report (canonical remote):"]
    seen = 0
    for repo in sorted(repos, key=lambda p: p.name.lower()):
        findings = canonical_findings(repo, repo.name, git=git, shape=False)
        if not findings:
            continue
        seen += 1
        for finding in findings:
            out.append(f"  {repo.name}: {finding}")
    out.append(f"  {len(repos)} repo(s) checked; {seen} with findings")
    return out


def identity_check(settings) -> tuple[bool, str]:
    """The install's key pair (docs/notes/2026-09-24-agent-identity-keys.md). Doctor only
    reports it: a key is a credential, and --fix never creates one."""
    try:
        from directive_queue_mcp import identity
        p = identity.paths(settings.state_dir, settings.name)
        if not p.key.exists():
            # Informational, like a missing scheduled task: the install still works; secrets
            # addressed to it cannot be opened until it has a key.
            return True, (f"identity: no key yet for {settings.name} - run "
                          "`agentflow identity init` to create one")
        raw, _ = identity.load_public(p.pub)
        return True, f"identity: {settings.name} key present (fingerprint {identity.fingerprint(raw)})"
    except Exception as exc:                                             # noqa: BLE001
        return False, f"identity: unreadable ({exc})"


def _age_hours(value, now: datetime) -> float:
    """Hours since an ISO `at` stamp (a naive one reads as UTC); inf when unreadable."""
    try:
        then = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return float("inf")
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    return (now - then).total_seconds() / 3600


def _identity_rotate_days(settings) -> int:
    """[identity] rotate_days for the own-key row: the loaded block first, then the queue
    config's read of the same file (which also honours the DQ_ROTATE_DAYS override and the
    30-day default)."""
    block = getattr(settings, "identity", None) or {}
    try:
        value = int(block.get("rotate_days") or 0)
    except (TypeError, ValueError):
        value = 0
    if value > 0:
        return value
    from directive_queue_mcp import config as dq_config
    source = getattr(settings, "source", None)
    return dq_config.identity_rotate_days(
        {"AGENTFLOW_CONFIG": str(source)} if source else {})


def _jsonl(path: Path) -> list[dict]:
    """Every dict line of a JSONL file; [] when absent or unreadable."""
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def _recent_mail(settings):
    """The messages doctor's signature findings scan, or None when this install has no
    mailbox at all (no config / no [mailbox] block). The hub's own store file first -
    [mailbox] store is a local JSONL on the hub's install and holds every message,
    outgoing included; when it gives nothing, each watched inbox read straight off the
    hub at since=0 (an explicit `since` never moves a cursor)."""
    from directive_queue_mcp import mailbox_client
    source = getattr(settings, "source", None)
    if not source:
        return None
    block = mailbox_client.config_block({"AGENTFLOW_CONFIG": str(source)})
    if not block:
        return None
    out, seen_ids = [], set()

    def take(msgs) -> None:
        for m in msgs:
            ident = m.get("id")
            if ident and ident in seen_ids:
                continue
            seen_ids.add(ident)
            out.append(m)

    store = block.get("store")
    if store:
        take(_jsonl(Path(os.path.expandvars(os.path.expanduser(str(store))))))
    if not out:
        from agentflow_loop import mail_beat
        env = dict(os.environ)
        env["AGENTFLOW_CONFIG"] = str(source)
        for who in mail_beat.names(block, env):
            env["AGENTFLOW_AGENT"] = who
            s = mailbox_client.settings(env, block=block)
            if not s.hubs or not s.token_file:
                continue
            try:
                take(mailbox_client.read(s.hubs, mailbox_client.token(s.token_file),
                                         who, 0, install=s.install))
            except Exception:                                            # noqa: BLE001
                continue
    return out


def identity_checks(settings, *, repo=None, now=None, mail=None,
                    refetch=None) -> list[tuple[bool, str]]:
    """This install's identity findings (Smart ID-Key phase C,
    Smart_ID_Key_Revoke_Doctor_Directive §3.2), each a checks() row:

    - `identity:` the key-presence row (identity_check, unchanged);
    - `identity peer <install>:` a peer's signing fingerprint differs from the one
      peer-seen.json recorded the last time its mail verified True - read BEFORE the
      mail scan below, which refreshes the cache;
    - `identity signing key:` this install's signing key - revoked in the committed
      directory (`identity signing key revoked`), or older than [identity] rotate_days;
    - `identity actor <name>:` mail signed by this install's key went out under an
      actor its docs/identity/<install>.actors does not declare - the 2026-09-26
      devin-tower-overseer bug;
    - `identity mail:` the last 24h's failed verifications, grouped by verify_reason.

    `repo`, `now`, `mail` (a seam returning raw stored messages; the default is
    _recent_mail) and `refetch` (mark()'s stale-key re-read of the remote directory)
    exist for tests."""
    out = [identity_check(settings)]
    try:
        from directive_queue_mcp import identity, mailbox_client, peer_seen, revocation
        from agentflow_loop.config import REPO_ROOT
        repo = Path(repo) if repo else REPO_ROOT
        now = now or datetime.now(timezone.utc)
        name = str(getattr(settings, "name", "") or "")
        state_dir = Path(getattr(settings, "state_dir", "."))

        seen = peer_seen.load_seen(state_dir)
        signing = identity.signers(repo)
        for install in sorted(seen):
            seen_fp = str(seen[install].get("fp") or "")
            if not seen_fp:
                continue
            live = signing.get(install)
            current = identity.fingerprint(live[0]) if live else ""
            if current != seen_fp:
                out.append((False,
                            f"identity peer {install}: signing key changed "
                            f"(last verified {seen_fp}, directory now "
                            f"{current or 'none'}) - re-fetch docs/identity, then check "
                            f"its rotation.json and {install}.revoked"))

        p = identity.paths(state_dir, name) if name else None
        if p and p.sign_key is not None and p.sign_key.exists() \
                and p.sign_pub is not None and p.sign_pub.exists():
            own_raw, _ = identity.load_sign_public(p.sign_pub)
            rec = revocation.revoked(repo, name).get(identity.fingerprint(own_raw))
            if rec is not None:
                try:
                    day = datetime.fromisoformat(str(rec["revoked_at"])).date().isoformat()
                except (KeyError, ValueError):
                    day = str(rec.get("revoked_at", ""))
                out.append((False, f"identity signing key revoked {day}: "
                                   f"{rec.get('reason', '')} - the key in {p.sign_key} is "
                                   "revoked in docs/identity"))
            else:
                days = _identity_rotate_days(settings)
                # max(0): an NTFS mtime can sit microseconds ahead of the wall
                # clock - floor-dividing that hairline yields a spurious -1d.
                age = max(0, int((now.timestamp() - p.sign_key.stat().st_mtime) // 86400))
                out.append((age <= days,
                            f"identity signing key: {age}d old (rotate_days {days})"
                            + ("" if age <= days
                               else " - run `agentflow identity rotate`")))

        msgs = (mail or _recent_mail)(settings)
        if msgs is not None:
            marked = mailbox_client.mark([dict(m) for m in msgs], repo=repo,
                                         state_dir=state_dir, refetch=refetch)
            recent = [m for m in marked if _age_hours(m.get("at"), now) <= 24]
            bad = [m for m in recent if m.get("verified") is False]
            if bad:
                counts: dict[str, int] = {}
                for m in bad:
                    reason = str(m.get("verify_reason") or "?")
                    counts[reason] = counts.get(reason, 0) + 1
                detail = ", ".join(f"{r} x{n}" for r, n in sorted(counts.items()))
                out.append((False, f"identity mail: {len(bad)} message(s) failed "
                                   f"verification in the last 24h - {detail}"))
            else:
                out.append((True, f"identity mail: {len(recent)} message(s) in the last 24h, none failed"))
            declared = identity.actors(repo, name) if name else set()
            for actor in sorted({str(m.get("from") or "") for m in marked
                                 if str(m.get("sigkey") or "") == name}
                                - declared - {""}):
                out.append((False, f"identity actor {actor}: {name} has mailed as it but docs/identity/"
                                   f"{name}.actors does not declare it - add the name to that file and commit"))
            from directive_queue_mcp import mailbox_identity as mi; out += mi.doctor_rows(settings, name, bad)
    except Exception as exc:                                             # noqa: BLE001
        out.append((True, f"identity findings: unreadable ({exc})"))
    return out


def secret_values(path: Path, names) -> dict[str, str]:
    """NAME -> VALUE for the dotenv-style entries `names` covers - the values, this
    time. Callers hand the dict to a child process's environment and nothing else:
    it is never logged, printed or persisted (free_run.py is the one consumer)."""
    found: dict[str, str] = {}
    try:
        for line in Path(path).read_text(encoding="utf-8").splitlines():
            name, _, value = line.partition("=")
            if name.strip() in names and value.strip():
                found.setdefault(name.strip(), value.strip())
    except OSError:
        pass
    return found


def read_secret(path: Path, names) -> str | None:
    """The value of the first KEY=value line whose key is in `names`, or None.
    Presence-only callers use it in boolean context; agentflow_free.client sends
    the value in an Authorization header."""
    try:
        for line in Path(path).read_text(encoding="utf-8").splitlines():
            name, _, value = line.partition("=")
            if name.strip() in names and value.strip():
                return value.strip().strip('"').strip("'")
    except OSError:
        pass
    return None


def _free_key(settings, env) -> str | None:
    """A free-tier model key in the environment or the install's secrets file."""
    for key in KEY_VARS:
        if env.get(key):
            return f"{key} in env"
    path = getattr(settings, "secrets_file", None)
    if path and read_secret(Path(path), KEY_VARS):
        return f"key in {path}"
    return None


def _adapter_token(cfg: dict, env) -> bool:
    """The adapter's token resolution (token_env, else token_file+token_key)
    evaluated against `env` - same contract as the adapters' own token()."""
    env_name = str(cfg.get("token_env", ""))
    if env_name and env.get(env_name):
        return True
    if cfg.get("token_file"):
        return bool(read_secret(Path(str(cfg["token_file"])), {cfg.get("token_key") or env_name}))
    return False


def capabilities(settings, which=None, env=None,
                 project: Path | None = None, home: Path | None = None
                 ) -> list[tuple[str, str, bool, str]]:
    """(group, name, present, reason) for the degraded-install report.

    Absent optional capabilities are information, never failures - the point of
    the report is that a bare install still works.
    """
    which = which or shutil.which
    env = os.environ if env is None else env
    out: list[tuple[str, str, bool, str]] = []

    claude_cli = _cli_path(settings, "claude")
    try:
        from directive_queue_mcp import config as _qconfig
        agy_cli = _qconfig.antigravity_cli_path(env=env) or "agy"
    except Exception:                                                    # noqa: BLE001
        agy_cli = "agy"
    clis = {"claude": claude_cli, "devin": _cli_path(settings, "devin"),
            "openclaw": "openclaw", "gh": "gh", "antigravity": agy_cli}
    for name in AGENT_CLIS:
        present = bool(which(clis[name]))
        out.append(("agents", name, present, "" if present else AGENT_HINTS[name]))

    out.append(("lanes", "deterministic", True, "pure python"))
    free = _free_key(settings, env)
    out.append(("lanes", "free", bool(free),
                free or "no free-tier key (env or secrets_file)"))
    lane_specs = getattr(settings, "agents", None) or {}
    claude_present = bool(which(claude_cli))
    for lane in ("cheap", "strong"):
        spec = lane_specs.get(lane)
        if not spec:
            out.append(("lanes", lane, False, f"no [agents] {lane} in agentflow.toml"))
        elif not claude_present:
            out.append(("lanes", lane, False, f"{spec} - needs the claude CLI"))
        else:
            out.append(("lanes", lane, True, spec))

    chat = getattr(settings, "chat", None) or {}
    enabled = list(chat.get("adapters") or [])
    out.append(("adapters", "web", True, "built in (`agentflow web`)"))
    for name in ("telegram", "slack"):
        cfg = chat.get(name) or {}
        if _adapter_token(cfg, env):
            out.append(("adapters", name, True, ""))
        elif not cfg and name not in enabled:
            out.append(("adapters", name, False, "not configured"))
        elif name not in enabled:
            out.append(("adapters", name, False, "not in [chat] adapters"))
        else:
            out.append(("adapters", name, False, "no token"))

    try:
        from agentflow_agents import catalog as _capcat
        from agentflow_loop.config import REPO_ROOT
        cat = _capcat.scan(_capcat.default_roots(home, project or REPO_ROOT, None))
        profiles = [e for e in cat.entries if e.is_profile]
        stale = sum(1 for e, _ in cat.drift() if e.is_profile)
        out.append(("agents", "profiles", not stale,
                    f"{len(profiles)} rendered, {stale} stale"
                    + ("" if profiles else " - `agentflow capabilities profile` renders one")))
    except Exception:                                                # noqa: BLE001
        out.append(("agents", "profiles", True, "catalog unreadable"))
    return out


def _fmt(name: str, present: bool, reason: str) -> str:
    if present:
        return f"{name} present" + (f" ({reason})" if reason else "")
    return f"{name} absent (optional" + (f" - {reason})" if reason else ")")


def verdict(caps) -> str:
    """The one-line bottom line of the capability report."""
    have = {name: present for _, name, present, _ in caps}
    if not have.get("claude") and not have.get("devin"):
        return "functional - dispatches unavailable until an agent CLI lands"
    ready = ["queue", "board", "web UI", "pulse"]
    if have.get("free"):
        ready.append("free-model specialists")
    not_yet = []
    if not have.get("claude"):
        not_yet.append("Claude lane (install Claude Code, then re-run `agentflow setup`)")
    if not have.get("devin"):
        not_yet.append("Devin dispatch (run `devin setup`)")
    text = "ready: " + ", ".join(ready)
    if not_yet:
        text += "; not yet: " + "; ".join(not_yet)
    return text


def opt_in_features(settings) -> list[tuple[str, bool, str]]:
    """(name, on, the config line that turns it on) for every truly opt-in feature.

    Budget and pulse are not in this table: they are on by design - an absent
    section must still gate unattended runs and run the flow level.
    """
    chat = getattr(settings, "chat", None) or {}
    adapters = chat.get("adapters") or []
    collective = getattr(settings, "collective", None) or {}
    review = getattr(settings, "review", None) or {}
    dispatch = getattr(settings, "dispatch", None) or {}
    specialists = getattr(settings, "specialists", None) or {}
    audit = getattr(settings, "audit", None)
    kill = getattr(settings, "kill", None)
    return [
        ("collective", bool(collective.get("enabled")), "[collective] enabled = true"),
        ("chat.telegram", "telegram" in adapters, '[chat] adapters = ["telegram"]'),
        ("chat.slack", "slack" in adapters, '[chat] adapters = ["slack"]'),
        ("audit", bool(getattr(audit, "enabled", False)), "[audit] enabled = true"),
        ("kill", bool(getattr(kill, "enabled", False)), "[kill] enabled = true"),
        ("review", bool(review.get("enabled")), "[review] enabled = true"),
        ("cheap lane", bool(dispatch.get("cheap_model")), '[dispatch] cheap_model = "swe-1"'),
        ("specialists", bool(specialists.get("enabled")), "[specialists] enabled = true"),
    ]


def opt_in_text(settings) -> str:
    """The opt-in guarantees, plus the two designed exceptions (budget, pulse)."""
    lines = ["opt-in features:"]
    for name, on, line in opt_in_features(settings):
        lines.append(f"  {name + ':':<14}{'on' if on else 'off'}"
                     + ("" if on else f" (`{line}` to turn on)"))
    specialist = getattr(settings, "specialist", "")
    backend = specialist or ("native [free] lane" if getattr(settings, "free", None) else "none")
    lines.append(f"  specialist backend: {backend}")
    b = getattr(settings, "budget", None) or {}
    if b.get("enabled", True):
        try:
            from agentflow_loop import spend
            ceilings = spend.cfg(settings)["devin_ceilings"]
            runs, mins = ceilings.get("max_runs_per_day"), ceilings.get("max_minutes_per_day")
            detail = (f"ceilings {runs} runs/day, {mins} min/day"
                      if runs is not None or mins is not None else "no ceilings")
        except Exception:                                    # noqa: BLE001
            detail = "ceilings unreadable"
        lines.append(f"  budget: on ({detail}; `[budget] enabled = false` to turn off)")
    else:
        lines.append("  budget: off (`[budget] enabled = true` to turn on)")
    pulse = getattr(settings, "pulse", None)
    levels = getattr(pulse, "levels", ("flow",)) or ("flow",)
    window = getattr(pulse, "flow_minutes", (5, 5))
    lo, hi = window if isinstance(window, (tuple, list)) and len(window) == 2 else (5, 5)
    cadence = f"every {lo:g} minutes" if lo == hi else f"every {lo:g}-{hi:g} minutes"
    lines.append(f"  pulse: on ({' + '.join(levels)} level, {cadence}; not optional)")
    return "\n".join(lines)


def capabilities_text(caps, settings=None) -> str:
    lines = ["capabilities:"]
    for group in ("agents", "lanes", "adapters"):
        items = [_fmt(n, p, r) for g, n, p, r in caps if g == group]
        lines.append(f"  {group + ':':<10}{', '.join(items)}")
    lines.append(f"  verdict:  {verdict(caps)}")
    if settings is not None:
        lines.append(opt_in_text(settings))
        try:
            from agentflow_loop import employees, front_door
            rows = employees.status_rows(settings.state_dir, front_door.default_pid_alive)
            lines.extend("  " + line for line in employees.render_rows(rows))
        except Exception:                                                # noqa: BLE001
            pass                              # employee rows are a display, never a doctor failure
    return "\n".join(lines)


@dataclass(frozen=True)
class Finding:
    check_id: str          # stable, dotted: "account.claude", "state_dir.writable", ...
    severity: str          # "ok" | "warn" | "fail"
    message: str           # the existing human-readable text, unchanged
    fix_hint: str          # the literal next command or config line; "" when nothing to do
    repairable: bool = False   # True only when --fix may apply it automatically
    data: dict = field(default_factory=dict)   # machine-readable extras (defender state)


# (message prefix, check_id, severity when not ok, fix hint) - first match wins.
_RULES = (
    ("update: canonical main diverged", "update.canonical_diverged", "fail",
     "after confirming the canonical remote is right, create "
     "<state_dir>/update-reset-canonical (the next pass re-seeds and resumes)"),
    ("console hider:", "console_hider", "fail",
     "the tick starts the helper each pass; or run `agentflow console-hider` / "
     "`agentflow install-task console-hider --apply`"),
    ("console children hidden:", "console_children_hidden", "fail",
     "the tick installs the hook into pythonw-swapped venvs each pass; or call "
     "agentflow_loop.hidden_children_guard.ensure(<venv>)"),
    ("mcp directive-queue: registered", "mcp.registered", "fail",
     "run `agentflow setup` again to register the directive-queue MCP server"),
    ("mcp directive-queue: claude CLI absent", "mcp.registered", "fail", ""),
    ("mcp directive-queue: runs this install's code", "mcp.correct_code", "fail",
     "run `agentflow setup` again to re-register; a stale entry points at a different checkout"),
    ("mcp directive-queue: DISPATCH_LOG_DIR", "mcp.dispatch_log_dir", "fail",
     "run `agentflow setup` again to re-register with the current state_dir"),
    ("mcp directive-queue: mark Done", "mcp.mark_done", "warn",
     "re-run `agentflow setup` and pick a registration shape, or add the session's "
     "actor to [queue] delegates with delegate = true in agentflow.toml"),
    ("state dir:", "state_dir.writable", "fail",
     "check filesystem permissions on [install] state_dir in agentflow.toml, or point it elsewhere"),
    ("queue servers:", "queue_servers.single_instance", "warn",
     "stop the extra `directive_queue_mcp.server` process - the finding message names each install root"),
    ("overseer acu:", "overseer.acu_dedup", "warn",
     "the message names the extra devin acp pid(s): only the resident overseer "
     "driver owns one - close the rest or the install burns two beats"),
    ("overseer driver:", "overseer.driver", "warn",
     "the pulse's overseer level respawns a dead driver; a session-down streak "
     "is a devin acp backend outage - the child's stderr tail is in "
     "overseer-driver.log"),
    ("claude heartbeat:", "overseer.claude_heartbeat", "warn",
     "relaunch the claude overseer pane: restart the 'AgentFlow Overseer "
     "Terminal' task or open scripts/overseer_terminal.ps1"),
    ("overseer pane task:", "overseer.pane_task", "warn",
     "the pane task's last run exited non-zero - `agentflow install-task "
     "devin-overseer` re-registers its restart-loop wrapper"),
    ("queue gates:", "queue_gates.prose_holds", "fail",
     "add a `Depends on` row to the named directive"),
    ("priority:", "priority.escalations", "warn",
     "informational - the count of death-class priority stamps in 24h"),
    ("resource kills:", "resources.kills", "warn",
     "a dead dispatch with no exit code is a suspected resource kill - check "
     "<state_dir>/resource-runs.jsonl and retune [limits] agent_ram_gb/agent_cpu_pct"),
    ("janitor", "janitor.last_pass", "warn",
     "run `agentflow janitor --report` to inspect the last pass"),
    ("done-worktrees:", "janitor.done_worktrees", "warn",
     "run `agentflow janitor --kind done_worktrees` for the candidate table, "
     "then enable done_worktrees under [janitor.kinds] and --apply to reap"),
    ("defender fix:", "defender.exclusions.fix", "warn", ""),
    ("defender:", "defender.exclusions", "warn",
     "run `agentflow defender fix` (dry run) - --apply asks for UAC elevation; "
     "only if you accept the security trade-off"),
    ("context: session_hard", "context.session_lines", "warn",
     "set [context] session_hard above session_soft in agentflow.toml - the nudge "
     "fires between the two lines"),
    ("context: soft", "context.session_lines", "warn", ""),
    ("context: beat_max", "context.beat_max", "warn",
     "lower [context] beat_max to 30000 or under in agentflow.toml - the beat is "
     "meant to be the cheap one"),
    ("scheduled tasks:", "scheduled_tasks.readable", "warn", ""),
    # boot_overseer_task.doctor_checks' unreadable row; without this prefix the
    # unrecognised fallback would label it fastpath.N and misnumber real rows.
    ("boot overseer task:", "task.boot_overseer.readable", "warn", ""),
    # core_task.doctor_checks' unreadable row, same reasoning as boot overseer's.
    ("core task:", "task.core.readable", "warn", ""),
    ("identity:", "identity.key", "fail",
     "the identity files are unreadable - check <state_dir>/identity/ (never regenerated automatically)"),
    ("identity peer ", "identity.peer_changed", "warn",
     "re-fetch docs/identity (pull main), then check that peer's rotation.json and "
     "<install>.revoked - a changed fingerprint is a rotated or revoked key"),
    ("identity signing key revoked", "identity.key_revoked", "fail",
     "run `agentflow identity rotate` for a fresh key and commit the new .pub.sign; "
     "if it refuses ('not the chain tip'), restore <key>.sign.key.prev and rotate again"),
    ("identity signing key:", "identity.key_age", "warn",
     "run `agentflow identity rotate`"),
    ("identity actor ", "identity.actor_drift", "warn",
     "add the name to docs/identity/<install>.actors and commit - this is the "
     "2026-09-26 devin-tower-overseer bug: signed mail fails while the sending "
     "name is undeclared"),
    ("identity mail:", "identity.bad_signatures", "warn",
     "pull main so docs/identity is fresh, then re-run doctor - a stale directory "
     "explains most counts; a 'key revoked' or 'not declared' that survives is real"),
    ("identity findings:", "identity.findings", "warn", ""),
    ("fastpath: checks unreadable", "fastpath.checks", "fail", ""),
    ("fastpath: peer checks unreadable", "fastpath.checks", "fail", ""),
    ("fastpath: 'AgentFlow Collective' scheduled task not registered",
     "task.collective.registered", "fail",
     "run `agentflow install-task collective`"),
    # The rotated-token grace row; without its own id it would classify as
    # fastpath.N and shift the real fastpath findings' ids.
    ("fastpath: rotated token", "fastpath_grace.prev_window", "warn",
     "point every peer's peers[] entry at the new token file, then remove "
     "<file>.prev - it turns inert when the window ends"),
    ("mailbox bridge", "mailbox.bridge", "warn",
     "check the bridge's install: `agentflow mailbox bridge --every 60` (or `agentflow "
     "install-task mailbox-bridge`); its console names the failing round"),
    ("wake:", "wake.watcher", "warn",
     "start it with `agentflow wake watch` beside the overseer"),
    ("config backups:", "config-backups-outside-ring", "warn",
     "re-run `agentflow setup` - the config write quarantines the extras to "
     "<state_dir>/config-backups/ - or move the .bak files aside yourself"),
    ("config:", "config.unknown", "warn",
     "update this install's code (`agentflow update`) or remove the name from agentflow.toml"),
    ("mailbox relay:", "mailbox.relay", "warn",
     "mail still delivers through whichever hub answers - check `agentflow mailbox "
     "replicate` on each install's hub for why the branch is behind or an outbox stuck"),
    ("mail-sync:", "mailbox.sync", "warn",
     "no transport carried mail in stale_min while the local store has backlog - "
     "check the per-transport rows below it, then `agentflow mailbox replicate --once`"),
    ("mail-sync ", "mailbox.sync", "warn",
     "a transport has not carried mail recently - its row names the last carry"),
    ("mailbox proxy:", "mailbox.proxy", "warn",
     "check the proxy answers (`curl -x <proxy> <hub>/health`); for userspace tailscale "
     "start tailscaled with --outbound-http-proxy-listen=localhost:<port>"),
    ("mailbox hub", "mailbox.hub", "warn",
     "on the hub's install: `agentflow install-task mailbox` (brings it back within 5 min "
     "whenever it stops), or start it now with `agentflow mailbox serve`"),
    ("mailbox manager: wedged", "mailbox.manager", "fail",
     "the row names the reason; with [mailbox.manager] recycle = true the liveness tick "
     "recycles an idle or unreachable wedged hub, else restart the AgentFlow Mailbox task by hand"),
    ("mailbox manager:", "mailbox.manager", "warn", "the row names the reason"),
    ("mailbox: strict off", "mailbox.strict", "warn",
     "remove `strict = false` from [mailbox] - strict is the default; keep it "
     "only while an unsigned sender on a signing install must still deliver"),
    ("mailbox identity:", "mailbox.identity", "warn", ""), ("overseer mail:", "mailbox.overseer_mail", "warn", ""),
    ("queue mcp endpoint", "mailbox.mcp_endpoint", "warn",
     "the hub is up but its queue MCP listener is not: on the hub's install check the "
     "`agentflow mailbox serve` stderr for 'queue MCP ... stopped' and restart the task; "
     "[mailbox] mcp_port picks the port (default hub port + 1)"),
    ("mcp probe:", "mailbox.mcp_probe", "warn",
     "the endpoint answers a bare GET but a real client session failed - run "
     "`agentflow mcp-probe <url>` with the token from <state_dir>/identity/probe.token "
     "to see which step breaks"),
    ("memory service", "memory.service", "fail",
     "on the serving install: `agentflow install-task memory` (restores it within 5 min), "
     "or `uv run agentflow memory serve` now; else check [memory] bind/port/sse"),
    ("memory triage", "memory.triage", "warn",
     "start the memory service, or set [features] memory_triage = false in agentflow.toml"),
    ("memory mcp", "memory.mcp_endpoint", "warn",
     "the /sse REST check answered but /mcp did not - the running memory service "
     "predates Streamable HTTP; restart it (`agentflow install-task memory` on the "
     "serving install), or clear [memory] mcp"),
    ("statusline: legacy scripts/statusline.py", "statusline.legacy_script", "fail",
     "point statusLine.command at `<python> -m agentflow_loop.cli statusline` "
     "instead of scripts/statusline.py"),
    ("statusline:", "statusline.command", "fail",
     "edit ~/.claude/settings.json - statusLine.command needs forward slashes; "
     "Claude Code runs it through bash, which strips backslashes"),
    ("plan usage:", "plan_usage.snapshot", "warn",
     "open an interactive Claude session so the status line writes a snapshot; "
     "if none appears, check statusLine in ~/.claude/settings.json"),
    ("beat allowlist:", "beat_allowlist.rules", "warn",
     "run `agentflow setup --allowlist` to merge the missing read rules into "
     "<workspace>/.claude/settings.json"),
    ("transcripts: cleanupPeriodDays", "transcripts.retention_days", "warn",
     "edit ~/.claude/settings.json - set cleanupPeriodDays to 365 or more so "
     "the nightly trajectory harvest can reach a full year of sessions"),
    ("transcripts: oldest", "transcripts.near_cleanup", "warn",
     "run `agentflow eval harvest-runs` now - the oldest session transcript is "
     "inside Claude Code's cleanupPeriodDays delete window"),
    ("transcripts:", "transcripts.check", "warn", ""),
    ("budget: calibration is tightening", "budget.calibration_tightening", "warn",
     "run `agentflow budget clear-observed` if this came from a false limit, "
     "otherwise it clears itself in 7 days"),
    ("policy: checks unreadable", "policy.checks", "warn", ""),
    ("policy:", "policy.load", "warn",
     "fix or remove the file named - a backlog_policy.yaml that fails to load or "
     "validate fails closed (auto-dispatch authorises nothing) until it is fixed"),
    ("repo-unregistered:", "repo.unregistered", "warn",
     "run `agentflow repo add <name> --suite \"<repo's test command>\"` - a repo "
     "with no declared suite never produces failing-test, skipped-test or "
     "coverage findings"),
    ("repoman-runbook:", "repoman.runbook", "warn",
     "run `agentflow repoman-brief <repo>`, then add the missing files on a branch"),
    ("workspace-scratch-dirs:", "workspace.scratch_dirs", "warn",
     "scratch clones and backups sitting beside the real repos - point the "
     "janitor's quarantine at the named dirs deliberately"),
    ("workspace-excluded-dirs:", "workspace.excluded_dirs", "warn",
     "excluded-shape lane inventory (worktrees, verify clones, scratch) - "
     "informational; reclaim stays with the janitor's reapers only"),
    ("workspace-scan-findings:", "workspace.scan_findings", "warn",
     "a workspace folder discovery skipped for cause (unreadable, or an unregistered "
     "scratch clone of a sibling repo) - fix its permissions, or list a real repo in "
     "Agents/REPOS.md; delete a leftover clone"),
    ("workspace-repo-index:", "workspace.repo_index", "warn",
     "Agents/REPOS.md is missing, unreadable or has no repo rows, so the "
     "unregistered-checkout rule is off - restore the index"),
    ("silver:", "silver.quarantine", "warn",
     "review <state_dir>/evals/quarantine/, add client terms to <state_dir>/evals/denylist.txt "
     "or extend silver_gate.SECRET_PATTERNS, then re-run `agentflow eval rows`"),
    ("push_remotes:", "rfd_publish.push_remotes", "warn",
     "remove the rfd62794 entry from [pulse] push_remotes in agentflow.toml - "
     "`agentflow publish` owns that remote now"),
    ("queue commits:", "queue_commits.docs_directives_clean", "fail",
     "commit or discard the uncommitted docs/directives/ change by hand, or "
     "check this install's [queue] commit_status setting and its checked-out branch"),
    ("stale initializing worktree lock", "live_checkout.stale_initializing_lock", "warn",
     "inspect the named .git/worktrees/<name> admin record; when the on-disk "
     "worktree is gone, remove that orphaned admin record (the lock keeps "
     "`git worktree prune` from clearing it)"),
    ("live checkout guard", "live_checkout.guard", "warn",
     "run `agentflow hooks guard --repo <checkout>` on the named repo"),
    ("live checkout: checks unreadable", "live_checkout.checks", "warn", ""),
    ("live checkout ", "live_checkout.branch", "fail",
     "move the work to a worktree (`git worktree add C:/Github/.worktrees/<Repo>--<branch> "
     "-b <branch> origin/main`) and return the live checkout to main"),
    ("queue mcp:", "queue_mcp.stale_server", "warn",
     "reconnect the queue MCP (/mcp in Claude Code)"),
    ("queue MCP launcher is pinned", "queue_mcp.launcher_pinned", "fail",
     "fix the crashing code on main, then reconnect directive-queue by name"),
    ("self_refresh is on but directive-queue", "queue_mcp.plain_registration", "warn",
     "run `agentflow setup` again to register directive_queue_mcp.launcher"),
    ("the launcher is stale;", "queue_mcp.stale_launcher", "warn",
     "/mcp reconnect directive-queue (name it; a bare reconnect skips connected servers)"),
    ("queue mcp launcher:", "queue_mcp.launcher_probe", "warn", ""),
    ("queue MCP server is running stale code", "queue_mcp.stale_code", "warn",
     "restart the directive-queue MCP server (close/reopen the MCP client or "
     "/mcp in Claude Code) - it serves the code it was spawned with"),
    ("queue mcp code:", "queue_mcp.code_probe", "warn", ""),
    ("free ramp probation:", "free.ramp_probation", "warn", "see agentflow free ramp"),
    ("free pool:", "free.pool", "warn", "see docs; set a $0 spend limit on the OpenRouter key"),
    ("free lane limits:", "free_limits.defaults", "warn",
     "set the provider's [free.limits] key to cap it yourself, or 0 to uncap"),
    ("free model limits:", "free.model_limits", "warn",
     "see agentflow free limits; pin [free.limits.models.<id>] max_tokens to override"),
    ("free lane:", "free.inventory", "warn",
     "run `agentflow free inventory --refresh`; the router uses the provider's "
     "pick until [free.models] names a live slug"),
    ("opencode go usage:", "opencode.usage", "warn",
     "check OPENCODE_API_KEY in the install's secrets file and that "
     "https://opencode.ai is reachable"),
    # opencode_lane_ctl.checks' row (and its "checks unreadable" twin); without this
    # prefix the unrecognised fallback labels it fastpath.N and shifts real fastpath ids.
    ("opencode lane:", "opencode_lane.status", "warn",
     "`agentflow opencode lane status`; resume with `agentflow opencode lane resume` "
     "(the lane is default OFF and never red just for being off)"),
    ("auto_gaming:", "gaming.auto_gaming", "warn", ""),
    ("game probe:", "gaming.probe", "warn", ""),
    ("gaming:", "gaming.checks", "warn", ""),
    ("antigravity: no cached oauth", "antigravity.oauth", "warn",
     "run `agy` once interactively on this install so its Google sign-in writes ~/.gemini"),
    ("antigravity:", "antigravity.checks", "warn", ""),
    ("coordinator lease:", "failover.lease", "warn",
     "an install's overseer presence lease has lapsed with nobody covering - see "
     "docs/superpowers/specs/2026-09-27-pipeline-v2.md section 4.E; if that install "
     "is down for good, its queue waits for Robert"),
    ("failover:", "failover.checks", "warn", ""),
    ("pulse task:", "pulse_task.health", "warn",
     "a hung pulse blocks every level - check `agentflow pulse` in Task Scheduler "
     "and the state_dir log; liveness should reap it within [pulse] max_tick_age_s"),
    ("level ", "pulse.level_hard_stops", "warn",
     "the level hung past [pulse] level_hard_stop_s two beats in a row - the "
     "state_dir log's `hard-stopped` line names the step; look at that step's "
     "probe, git or subprocess path first"),
    ("directive lint:", "directive_lint.findings", "warn",
     "run `agentflow lint --all` for the findings; a malformed directive "
     "refuses its own approval until fixed or overridden"),
    ("verify requests:", "verify_requests.state", "warn", ""),
    # verify_smell.doctor_checks' live-contention rows; without this prefix
    # the unrecognised fallback would label them fastpath.N.
    ("verify-smell:", "verify.smell", "warn",
     "the named suite clones are contending for the box - let them finish "
     "serially, or raise [verify.starvation] busy_floor_pct if the read is "
     "a false positive on this machine"),
    ("verify: adaptive limits", "verify.adaptive_limits", "warn", ""),
    ("verify:", "verify.footprint", "warn",
     "run one full verify on this install so the lane is sized by its own RAM"),
    ("commit signing:", "commit_signing.probe", "warn",
     "the signing helper failed a probe commit in a temp repo - check gpg.program "
     "(e.g. the platform code-sign helper), or commit unsigned with an "
     "Unsigned-Reason: trailer (docs/COLLABORATION.md section 3)"),
    ("install config:", "install_config.drift", "warn",
     "align the named install's agentflow.toml with its peers, or re-tag the "
     "knob in docs/schemas/install-knob-matrix.json"),
    ("autopilot: checks unreadable", "autopilot.checks", "warn", ""),
    ("autopilot:", "autopilot.record", "warn",
     "the record grants nothing while it does not verify - the message names the "
     "reason; re-set it with `agentflow autopilot on` as a human actor, or delete "
     "the file under docs/autopilot/"),
    ("visible agent windows:", "visible_agent_windows", "warn",
     "AgentFlow's work should be headless - close the window (or the task that "
     "opened it); the hidden overseer driver and controller beat cover the pane"),
    # rejection_telemetry rows are info-only (always ok); without this prefix the
    # unrecognised-message fallback would label them fastpath.N.
    ("rejection deaths", "rejection_deaths.top", "warn", ""),
    # shell liveness rows; without this prefix the unrecognised fallback would
    # label them fastpath.N and misnumber the real peer rows.
    ("shell:", "shell.liveness", "warn",
     "start the supervisor with `agentflow up --detach`, or register it with "
     "`agentflow install-task shell` so a logon/restart brings it back"),
    # draft_claims' rows need the same: "draft claim <file>" is a stale-claim
    # warn, "draft claims:" is the count row - neither is a fastpath.N finding.
    ("draft claim ", "draft_claims.stale", "warn",
     "push a branch carrying the file, or release the claim with "
     "`agentflow claim-draft --release <name>`"),
    ("draft claims:", "draft_claims.live", "warn", ""),
    # session_ledger.doctor_checks' rows; without this prefix the unrecognised
    # fallback would label them fastpath.N and misnumber the real peer rows.
    ("sessions:", "sessions.states", "warn",
     "run `agentflow session recover --apply` - a confirmed-dead predecessor "
     "left mail, claims or unpushed work behind"),
    # ledgers.doctor_checks' rows; without this prefix the unrecognised
    # fallback would label them fastpath.N and misnumber the real peer rows.
    ("ledgers:", "ledgers.health", "warn", ""),
    # ledger_crosscheck.doctor_checks' rows: report-only, never a failure.
    ("ledger check:", "ledger_check.crosscheck", "warn",
     "report-only: see docs/USAGE_LEDGER.md \"Cross-checks\"; [ledger_check] in agentflow.toml"),
    ("disk:", "disk.report", "warn", "run `agentflow janitor --kind disk_pressure --dry-run`"),
    # janitor_resurface.doctor_checks' rows; without this prefix the
    # unrecognised fallback would label them fastpath.N.
    ("resurface:", "resurface.census", "warn",
     "see docs/resurface-janitor.md - the saved report names each item's class"),
    # janitor_queue_unclog.doctor_checks' rows; without this prefix the
    # unrecognised fallback would label them fastpath.N.
    ("unclog:", "unclog.queue", "warn",
     "see docs/queue-unclog-janitor.md - the saved report names each row's class"),
    # the main_red kind's saved-report row (janitor_main_red.doctor_line);
    # without this prefix the unrecognised fallback would label it fastpath.N.
    ("main-red:", "main_red.report", "warn",
     "see <state_dir>/janitor/main_red/report.md, or run "
     "`agentflow janitor --kind main_red --dry-run`"),
    # janitor_queue_pickup.doctor_line's row; without this prefix the
    # unrecognised fallback would label it fastpath.N.
    ("pickup:", "queue_pickup.report", "warn",
     "see <state_dir>/janitor/queue_pickup/report.md, or run `agentflow queue-pickup`"),
    # janitor_ghostbuster.doctor_checks' rows; without this prefix the
    # unrecognised fallback would label them fastpath.N.
    ("ghosts:", "janitor.ghostbuster", "warn",
     "run `agentflow janitor --kind ghostbuster` for the report, then enable "
     "ghostbuster under [janitor.kinds] (apply = true to reap)"),
    # default-branch row; without this prefix the unrecognised fallback would
    # label it fastpath.N and renumber the peer/fastpath rows.
    ("default branch:", "default_branch.repos", "warn", ""),
    ("cloud agents:", "cloud_agents.lane", "warn", "see `agentflow cloud status`"),
    # ownership_rollout.doctor_checks' rows; without these prefixes the
    # unrecognised fallback would label them fastpath.N.
    ("ownership-sweep:", "ownership_sweep.dry_run", "warn", ""),
    ("ownership rollout:", "ownership_rollout.checks", "warn", ""),
    ("rebalance:", "rebalance.pending", "warn", "[rebalance] in agentflow.toml gates it"),
    ("lease-renewed-forever:", "leases.renewed_forever", "warn",
     "the lease still expires on its own TTL - its holder releases it now "
     "through the lease's own verb (DELETE /claim, `agentflow claim-draft "
     "--release`, `agentflow overseer leave`); report-only, doctor never "
     "releases"),
    # accounts_stamp.doctor_checks' row; without this prefix the unrecognised
    # fallback would label it fastpath.N and misnumber the real peer rows.
    ("accounts stamp:", "accounts.stamp", "warn",
     "run `uv run agentflow tick` (its account gate rewrites the stamp); the flow "
     "level also refreshes it itself every pass once the accounts verify"),
    # quality_cache_checks' row; without this prefix the unrecognised fallback
    # would label it fastpath.N and misnumber the real peer rows.
    ("quality cache:", "quality.cache", "warn",
     "the detached `agentflow backlog measure` worker is not refreshing suites - "
     "a dirty checkout is skipped (and backed off 6 h); see agentflow.log"),
    ("spool:", "spool.transfers", "warn",
     "run `agentflow spool status --root <spool>`; a stuck transfer's lease expired without a receipt"),
    # phantom_dispatch_checks' row; without this prefix the unrecognised
    # fallback would label it fastpath.N and misnumber the real peer rows.
    ("dispatch phantoms:", "dispatch.phantoms", "warn",
     "roll the named row back with `set_directive_status Blocked` then `Queued` - "
     "the tick's sweep already takes this install's own stale markers"),
    # phantom_dispatch_checks' rollback-stranded row; without this prefix the
    # unrecognised fallback would label it fastpath.N like the phantom row.
    ("dispatch live-run:", "dispatch.live_run", "warn",
     "re-mark the row In progress; do not kill it - smart-kill tier C holds "
     "it and a force kill would strand its WIP as a local commit"),
    # dispatch_permission_checks' rows; without this prefix the unrecognised
    # fallback would label them fastpath.N and misnumber the real peer rows.
    ("dispatch permission:", "dispatch.permission", "warn", ""),
    # alert_triage.doctor_line's row; without this prefix the unrecognised
    # fallback would label it fastpath.N and misnumber the real peer rows.
    ("alert triage:", "alert_triage.lane", "warn",
     "set [alert_triage] url (and the ALERT_FEED_TOKEN key in secrets_file) "
     "or `enabled = false`; runbook gaps want files under docs/runbooks/alerts/"),
    # stall_checks' rows (Pulse_Tiered_Scheduler's Repair Detection System);
    # without these prefixes the unrecognised fallback would label them
    # fastpath.N and misnumber the real peer rows. One check id per detector.
    ("stall: inbox:", "stall.inbox", "warn",
     "queue-kind triggers are piling up unclaimed - check the pulse log for "
     "inbox intake errors and the tick.lock holder"),
    ("stall: dispatch:", "stall.dispatch", "warn",
     "flow's queue lane is being kept out every pass - the named gate's "
     "reason is in levels.json's dispatch_skipped record"),
    ("stall: verify:", "stall.verify", "warn",
     "open verify requests outlived their TTL - the verify lane is not "
     "serving; check for a reacquisition pileup or a dead worker"),
    ("stall: queue-push:", "stall.queue_push", "warn",
     "queue status commits are not reaching the remote - the pre-push suite "
     "outlives the push timeout; see the 2026-11-15 note on push budgets"),
    ("stall: worktrees:", "stall.worktrees", "warn",
     "stale worktrees are accumulating faster than the janitor retires "
     "them - check the stale_worktrees sweep"),
    ("stall checks:", "stall.checks", "warn", ""),
    # kernel_pool_check's row; without this prefix the unrecognised fallback
    # would label it fastpath.N and misnumber the real peer rows.
    ("kernel pool:", "kernel_pool.check", "warn",
     "only a reboot reclaims a driver-level kernel-pool leak - the harness "
     "never reboots, so schedule one yourself when the number stays high"),
)


def _snake(text: str) -> str:
    return "".join(c if c.isalnum() else "_" for c in text.strip().lower()).strip("_")


def _classify(message: str, fastpath_n: int) -> tuple[str, str, str]:
    """(check_id, severity-when-not-ok, fix_hint) for one checks() message."""
    if message.startswith("account "):
        tool = message[len("account "):].split(":", 1)[0]
        return (f"account.{_snake(tool)}", "fail",
                f"run `{tool} auth login`, then re-run `agentflow doctor`")
    if message.startswith("protected repo "):
        repo = message[len("protected repo "):].split(":", 1)[0]
        return (f"protected_repo.{_snake(repo)}", "fail",
                f"clone {repo} under this install's [install] workspace")
    if message.startswith("scheduled task targets:"):
        name = message.split('"')[1] if '"' in message else "unknown"
        severity = "warn" if message.endswith("(disabled)") else "fail"
        return (f"task.targets.{_snake(name)}", severity,
                "restore the named target, then re-register the task with `agentflow install-task`")
    if message.startswith('scheduled task "'):
        name = message.split('"')[1]
        kind = _snake(name.split()[-1])
        if message.endswith(": disabled"):
            return (f"task.{kind}.disabled", "warn",
                    f'schtasks /Change /TN "{name}" /ENABLE')
        return f"task.{kind}.registered", "warn", ""
    if ": env var overrides a different value in secrets_file" in message:
        name = message.split(":", 1)[0]
        return (f"secrets.{_snake(name)}", "warn",
                "remove the env var, or run `agentflow secrets set` to fix the file")
    if message.startswith("hardware:"):
        # hardware_health.doctor_checks' rows: "hardware: <finding id>: <text>"
        # - the finding id becomes the check id so each gets its own bucket.
        fid = _snake(message[len("hardware:"):].split(":", 1)[0].strip())
        return (f"hardware.{fid or 'check'}", "warn",
                "run `agentflow hardware` for the live readings and thresholds")
    if message.startswith("dirt watch:"):
        # Scan-level rows (partial, +N more, unreadable) - not a repo.
        return ("dirt_watch", "warn",
                "run `agentflow dirt` for the live scan; report-only by design")
    if message.startswith("live checkout: ") and " untracked (" in message:
        # live_checkout.doctor_rows: untracked files in the live checkout. They
        # no longer block the fast-forward, so this is a cleanup nudge, not a stall.
        return ("live_checkout.untracked", "warn",
                "move or delete the untracked files (`git -C <live checkout> status`); "
                "they do not block the auto-update unless one collides with incoming work")
    if message.startswith("dirt: "):
        # dirt_report.doctor_checks' per-repo rows ("dirt: <repo> <type> <verdict> ..."):
        # one check id per repo so two dirty checkouts never collapse into a
        # .2-suffixed pair and the debounce tracks each one's own line.
        name = _snake(message[len("dirt: "):].split(" ", 1)[0])
        return (f"dirt.{name or 'repo'}", "warn",
                "run `agentflow dirt` for the live scan; resolve by hand - "
                "report-only by design")
    if message.startswith("core "):
        # core_invariants_doctor.doctor_checks' rows: "core <name>: <text>" - the
        # invariant name becomes the check id so each condition gets its own bucket.
        name = _snake(message[len("core "):].split(":", 1)[0].strip())
        return (f"core.{name or 'invariant'}", "warn",
                "the finding names the fix; the watchdog alerts per condition and "
                "restarts only stale-heartbeat lanes or the supervisor")
    if message.startswith("fastpath: peer "):
        # A peer outage is a warn on this install (the failure lives on the
        # other side). The structured error word selects its fix line.
        word = message.split(" - ", 1)[0].rsplit(" ", 1)[-1]
        try:
            from agentflow_loop import collective
            hint = collective.PEER_ERROR_HINTS.get(word, "")
        except Exception:                                            # noqa: BLE001
            hint = ""
        return f"fastpath.{fastpath_n}", "warn", hint
    for prefix, check_id, severity, hint in _RULES:
        if message.startswith(prefix):
            return check_id, severity, hint
    # fastpath's own findings, forwarded raw, and anything unrecognised
    return f"fastpath.{fastpath_n}", "fail", ""


def severity(ok: bool, message: str) -> str:
    """The severity findings() gives one checks() row; `install-task` gates on it."""
    return "ok" if ok else _classify(message, 1)[1]


def findings(settings, mcp_registration=None, process_lister=None, which=None,
             fastpath_checks=None, peer_checks=None, task_lister=None, hub_probe=None,
             memory_probe=None, statusline_settings_path=None,
             task_info=None, home=None, defender=None, env=None,
             pulse=False) -> list[Finding]:
    """checks() with a stable check_id, a severity and the literal next step per finding.

    checks() is unchanged and still decides every pass/fail; this only wraps it. Severity
    is "ok" whenever checks() said ok; otherwise "fail", except queue_servers.single_instance,
    task.<kind>.disabled and mailbox.hub, which are "warn" (real problems, but not ones that
    should fail a healthy install).
    Repeated ids (one per prose hold, say) get a ".2", ".3" suffix so every id is unique.

    --fix must never approve anything, grant access, or rotate/create a token or credential.
    """
    out: list[Finding] = []
    seen: dict[str, int] = {}
    fastpath_n = 0
    for ok, message in checks(settings, mcp_registration=mcp_registration,
                              process_lister=process_lister, which=which,
                              fastpath_checks=fastpath_checks, peer_checks=peer_checks,
                              task_lister=task_lister,
                              hub_probe=hub_probe, memory_probe=memory_probe,
                              statusline_settings_path=statusline_settings_path,
                              task_info=task_info, home=home,
                              defender=defender, env=env, pulse=pulse):
        check_id, bad, hint = _classify(message, fastpath_n + 1)
        if check_id.startswith("fastpath.") and check_id != "fastpath.checks":
            fastpath_n += 1
        seen[check_id] = seen.get(check_id, 0) + 1
        if seen[check_id] > 1:
            check_id = f"{check_id}.{seen[check_id]}"
        data = {}
        if check_id == "defender.exclusions" and defender is None:
            from agentflow_loop import defender_check
            data = defender_check.last_result()
        out.append(Finding(check_id, "ok" if ok else bad, message, "" if ok else hint,
                           repairable=False, data=data))
    # Queue depth/oldest-age warnings (Queue_Health_Depth_And_Age_Directive):
    # report-only findings at warning severity, appended after the checks()
    # rows so their queue-age.*/queue-depth.* ids never renumber a peer row.
    try:
        from agentflow_loop import queue_health
        out += [Finding(f.check_id, "warn" if f.severity != "ok" else "ok",
                        f.message, f.fix_hint,
                        data=dict(getattr(f, "data", None) or {}))
                for f in queue_health.doctor_findings(settings)]
    except Exception as exc:                                            # noqa: BLE001
        out.append(Finding("queue_health.checks", "ok",
                           f"queue health: checks unreadable ({exc})", ""))
    return out


# check_id -> a zero-argument repair. Empty today: no existing check has a repair that is
# both automatic and on the safe side of the trust boundary below.
REPAIRS: dict = {}


def apply_fixes(found: list[Finding], repairs=None) -> list[Finding]:
    """Apply the repair of every repairable finding that is not ok; return those applied.

    --fix must never approve anything, grant access, or rotate/create a token or credential.
    A repair is only ever looked up for a finding marked repairable=True.
    """
    repairs = REPAIRS if repairs is None else repairs
    applied = []
    for f in found:
        if f.repairable and f.severity != "ok" and f.check_id in repairs:
            repairs[f.check_id]()
            applied.append(f)
    return applied


def exit_code(found: list[Finding]) -> int:
    if any(f.severity == "fail" for f in found):
        return 2
    if any(f.severity == "warn" for f in found):
        return 1
    return 0


def main(settings, capabilities_only: bool = False, json_output: bool = False,
         fix: bool = False, reconcile: bool = False, av_bench: bool = False) -> int:
    if av_bench:
        # Opt-in read-only benchmark (Defender_Exclusions_Doctor): never part
        # of a plain doctor run.
        from agentflow_loop import defender_check
        return defender_check.bench_main(settings)
    if reconcile:
        # The one-time workspace audit (Canonical_Remote_Directive e.4):
        # read-only, consolidates findings 2-3 across every repo on this
        # install - it reports divergence, it never fixes it.
        print("\n".join(reconcile_report(settings)))
        return 0
    if capabilities_only:
        print(capabilities_text(capabilities(settings), settings))
        return 0
    if fix:
        applied = apply_fixes(findings(settings))
        print("\n".join(f"fixed  {f.check_id}: {f.message}" for f in applied)
              if applied else "nothing to fix")
    if json_output:
        found = findings(settings)
        print(json.dumps([dataclasses.asdict(f) for f in found], indent=2))
        return exit_code(found)
    results = checks(settings)
    for ok, msg in results:
        print(f"{'PASS' if ok else 'FAIL'}  {msg}")
    print(capabilities_text(capabilities(settings), settings))
    try:
        from agentflow_loop import rfd_publish
        print("\n".join(rfd_publish.doctor_lines(settings)))
    except Exception:                                                # noqa: BLE001
        pass                               # the audit section is a display, never a failure
    try:
        from agentflow_loop.config import REPO_ROOT
        lines = canonical_lines(REPO_ROOT, git=None)
        if lines:
            print("\n".join(lines))
    except Exception:                                                # noqa: BLE001
        pass                               # the audit section is a display, never a failure
    return 0 if all(ok for ok, _ in results) else 1
