"""Console-hider policy: the pure keep/hide decision, its constants, the config switch,
and the capped decision log. Split out of console_hider (see its docstring for the whole story)."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path


CONSOLE_CLASS = "ConsoleWindowClass"
HOST_IMAGE = "conhost.exe"
#: Window owners that are never a console's client: the session/console plumbing
#: itself. A console they own is kept (we cannot tell whose it is).
NOT_A_CLIENT = frozenset({"csrss.exe", "system", "winlogon.exe", "dwm.exe", "services.exe",
                          "wininit.exe", "smss.exe", "lsass.exe", "registry"})
TERMINAL_HOSTS = frozenset({"windowsterminal.exe", "wt.exe", "openconsole.exe",
                            "windowsterminalpreview.exe"})
SHELLS = frozenset({"cmd.exe", "powershell.exe", "pwsh.exe", "bash.exe", "wsl.exe",
                    "sh.exe", "zsh.exe", "nu.exe", "fish.exe", "wslhost.exe"})
EXPLORER = "explorer.exe"
#: Programs a person uses to start things by hand: a console whose client (or
#: interactive shell) they launched directly is theirs. Task Manager's "Run new
#: task" is one.
LAUNCHERS = frozenset({EXPLORER, "taskmgr.exe"})
#: Where an unbroken ancestry may legitimately end. Hiding needs the chain to
#: reach one of these; a chain that stops anywhere else (a dead parent, a
#: reused pid, the depth cap) is unknown and the window is kept.
NORMAL_ROOTS = frozenset({"explorer.exe", "services.exe", "wininit.exe", "svchost.exe",
                          "userinit.exe"})
PROTECTED_TITLES = ("AgentFlow Devin Overseer",)
MAX_DEPTH = 40

PID_FILE = "console-hider.pid"
HEARTBEAT_FILE = "console-hider-heartbeat.json"
LOG_DIRNAME = "watchdog"
LOG_FILENAME = "console-hider.log"
CAP_BYTES = 64 * 1024
#: How long a console with a provisional title waits before it is decided.
TITLE_GRACE_S = 1.5
HEARTBEAT_EVERY_S = 30.0
CONFIG_CHECK_EVERY_S = 60.0
#: A heartbeat older than this means the helper is hung, not busy.
STALE_AFTER_S = 3 * HEARTBEAT_EVERY_S + 30


@dataclass(frozen=True)
class Decision:
    hide: bool
    reason: str
    client_pid: int | None = None
    client: str = ""
    parent: str = ""


def enabled(settings) -> bool:
    """`[windows] hide_background_consoles` - default true, Windows only. A
    non-boolean value is ignored (the default stands) rather than guessed at."""
    if os.name != "nt":
        return False
    cfg = getattr(settings, "windows", None)
    value = cfg.get("hide_background_consoles", True) if isinstance(cfg, dict) else True
    return value if isinstance(value, bool) else True


# --- the decision -------------------------------------------------------------------

def _name(procs: dict, pid) -> str:
    entry = procs.get(pid)
    return str(entry[1]).lower() if entry else ""


def protected_title(title: str) -> bool:
    low = (title or "").lower()
    return any(marker.lower() in low for marker in PROTECTED_TITLES)


def decide(owner_pid, procs: dict, *, title: str = "",
           window_class: str = CONSOLE_CLASS, created=None) -> Decision:
    """Should this newly shown window be hidden? `procs` is a snapshot,
    {pid: (ppid, image name)}; `created(pid)` (optional) is the process creation
    time, used to reject a reused parent pid (a parent created AFTER its child is
    not its parent). True only with positive evidence that it is a background
    console: an unbroken ancestry ending at a normal root with no interactive
    terminal on it. Every unreadable, broken or interactive case keeps it."""
    if window_class != CONSOLE_CLASS:
        return Decision(False, "not a classic console window")
    if protected_title(title):
        return Decision(False, "protected title")
    owner = procs.get(owner_pid)
    if not owner:
        return Decision(False, "window owner not in process snapshot")
    owner_name = str(owner[1]).lower()
    if owner_name in TERMINAL_HOSTS:
        return Decision(False, f"owned by terminal host {owner_name}")
    if owner_name in NOT_A_CLIENT:
        return Decision(False, f"owner {owner_name} is not a console client")
    # On current Windows GetWindowThreadProcessId names the console's first
    # client (python.exe, cmd.exe, plink.exe ...) as the window's owner; older
    # builds name the conhost.exe, whose parent is that client.
    client = owner[0] if owner_name == HOST_IMAGE else owner_pid
    if client not in procs:
        return Decision(False, "console client not in process snapshot", client)
    info = dict(client_pid=client, client=_name(procs, client),
                parent=_name(procs, procs[client][0]))
    if info["parent"] in LAUNCHERS:
        return Decision(False, "client launched from explorer.exe", **info)
    seen: set[int] = set()
    pid = client
    top = ""                                # the last image the walk resolved
    for _ in range(MAX_DEPTH):
        seen.add(pid)
        ppid, image = procs[pid]
        name = str(image).lower()
        top = name
        if name in TERMINAL_HOSTS:
            return Decision(False, f"terminal ancestor {name} (pid {pid})", **info)
        if name in SHELLS and _name(procs, ppid) in LAUNCHERS:
            return Decision(False, f"interactive shell {name} (pid {pid}) from "
                                   f"{_name(procs, ppid)}", **info)
        if ppid not in procs or ppid in seen:
            break                                         # dead parent, or a cycle
        if created is not None:
            child_t, parent_t = created(pid), created(ppid)
            if child_t is not None and parent_t is not None and parent_t > child_t:
                break                                     # pid reuse: not really the parent
        pid = ppid
    else:
        return Decision(False, "ancestry deeper than the depth cap", **info)
    if top not in NORMAL_ROOTS:
        return Decision(False, f"ancestry ends at {top or '?'} (dead or reused parent), "
                               "not a normal root", **info)
    return Decision(True, "no interactive terminal in ancestry", **info)


# --- the capped log -----------------------------------------------------------------

def log_path(state_dir) -> Path:
    return Path(state_dir) / LOG_DIRNAME / LOG_FILENAME


def append_log(state_dir, line: str, *, cap: int = CAP_BYTES) -> bool:
    """One line on the capped log; past `cap` bytes the file is cut to its
    newest half on a line boundary. Never raises: lost evidence is not a failure."""
    try:
        path = log_path(state_dir)
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            if path.stat().st_size > cap:
                data = path.read_bytes()[-(cap // 2):]
                nl = data.find(b"\n")
                path.write_bytes(data[nl + 1:] if nl >= 0 else b"")
        except OSError:
            pass
        with open(path, "ab") as fh:
            fh.write((line.rstrip("\n") + "\n").encode("utf-8", "replace"))
        return True
    except Exception:                                                    # noqa: BLE001
        return False


def format_line(action: str, decision: Decision, *, owner_pid, hwnd, title: str = "",
                now: datetime | None = None) -> str:
    stamp = (now or datetime.now()).isoformat(timespec="seconds")
    return (f"{stamp} {action} pid={decision.client_pid} image={decision.client or '?'} "
            f"parent={decision.parent or '?'} conhost={owner_pid} hwnd={hwnd} "
            f"title={json.dumps((title or '')[:120])} reason={decision.reason}")



def provisional_title(title: str) -> bool:
    """A console's title at show time is the client's image path (or empty) until
    the program calls SetConsoleTitle; a protected title such as the overseer
    tab's lands afterwards, so such a window is re-checked after a grace."""
    t = (title or "").strip().strip('"').lower()
    return not t or t.endswith(".exe")


