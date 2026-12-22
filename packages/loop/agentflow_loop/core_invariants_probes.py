"""Subprocess, executable-lock and mailbox probes for the core invariants.

`core_invariants` owns the pure decisions; these are the small impure seams its
`default_seams` injects. They live in their own module so the decision module
stays under the repo's 600-line architecture ratchet.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def _pid_alive(pid, started=None) -> bool:
    from agentflow_loop import state
    from directive_queue_mcp.runner import pid_alive as check
    return state._pid_alive(int(pid), started, check)


def _kill_tree(pid: int) -> bool:
    """Terminate the verified-stale process; its scheduled task relaunches it.
    The tree flag keeps a lane's spawned children from outliving it."""
    try:
        if os.name == "nt":
            return subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], timeout=30,
                                  capture_output=True, creationflags=_NO_WINDOW).returncode == 0
        import signal
        os.kill(int(pid), signal.SIGTERM)
        return True
    except Exception:                                            # noqa: BLE001
        return False


def _import_probe(argv) -> tuple[int, str]:
    try:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=30,
                                creationflags=_NO_WINDOW)
        return result.returncode, ((result.stdout or "") + (result.stderr or "")).strip()
    except Exception as exc:                                     # noqa: BLE001
        return 1, str(exc)


def _exe_locked(path) -> bool | None:
    """True/False when the Windows Restart Manager can enumerate the exe's
    holders without opening the file; None when that probe itself fails. Never
    open the exe for write here - a watchdog run through this same agentflow.exe
    holds it open, and the write probe itself was the false alarm."""
    from agentflow_loop.exe_in_use import restart_manager_holders
    holders = restart_manager_holders(path)
    if holders is None:
        return None
    return bool(holders)


def _mail_marked(settings):
    """Marked recent mail for the signature-failure count, or None when this
    install has no mailbox: the hub's own [mailbox] store file (every message,
    outgoing included) read local - the same source doctor's identity mail row
    uses, minus the hub-read fallback (hub reachability is this check's other
    half, not the count's source)."""
    try:
        from directive_queue_mcp import mailbox_client
        from agentflow_loop.config import REPO_ROOT
        source = getattr(settings, "source", None)
        if not source:
            return None
        block = mailbox_client.config_block({"AGENTFLOW_CONFIG": str(source)})
        if not block:
            return None
        store = block.get("store")
        if not store:
            return None
        path = Path(os.path.expandvars(os.path.expanduser(str(store))))
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return []
        msgs = []
        for line in lines:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict):
                msgs.append(rec)
        return mailbox_client.mark(msgs, repo=REPO_ROOT,
                                   state_dir=Path(settings.state_dir))
    except Exception:                                            # noqa: BLE001
        return None


def _hub_health(settings):
    """(answered, detail, payload) for the first configured hub, or None when
    this install has none."""
    try:
        from directive_queue_mcp import mailbox_client
        env = dict(os.environ)
        if getattr(settings, "source", None):
            env["AGENTFLOW_CONFIG"] = str(settings.source)
        s = mailbox_client.settings(env)
        if not s.hubs:
            return None
        return mailbox_client.hub_health(s.hubs[0])
    except Exception:                                            # noqa: BLE001
        return None
