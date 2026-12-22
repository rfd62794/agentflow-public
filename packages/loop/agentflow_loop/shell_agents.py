"""Registry-driven agent clients for `agentflow up --claude/--devin/--agent`.

One table, family -> AgentClient records, built from the real names in
directive_queue_mcp.runner (CLAUDE_AGENTS, DEVIN_AGENTS, FREE_AGENTS,
ANTIGRAVITY_AGENTS) - no duplicated agent list here. `tobor` is excluded
(Telegram is off) and `antigravity` reports unavailable until its lane is
dispatchable. Each client launches as a CLIENT of this install's supervisor:
same AGENTFLOW_CONFIG and workspace, identity env AGENTFLOW_AGENT + DQ_ACTOR,
never a standalone process. Nothing on this path makes an in-process model
call - a client is the agent's own CLI in its own console.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass

_NEW_CONSOLE = subprocess.CREATE_NEW_CONSOLE if os.name == "nt" else 0


@dataclass(frozen=True)
class AgentClient:
    """One registered agent name and the family that decides how it is checked
    and launched."""
    name: str
    family: str          # "claude" | "devin" | "free" | "antigravity"


def _family_names() -> dict[str, tuple[str, ...]]:
    """The queue registry's agent families - the single source for which names
    exist. Imported lazily: the queue package reads its config from the
    environment at import time, and cli's load_settings sets it first."""
    from directive_queue_mcp import runner
    return {"claude": runner.CLAUDE_AGENTS, "devin": runner.DEVIN_AGENTS,
            "free": runner.FREE_AGENTS, "antigravity": runner.ANTIGRAVITY_AGENTS}


def _table() -> dict[str, AgentClient]:
    return {name: AgentClient(name, family)
            for family, names in _family_names().items() for name in names}


def registered_names() -> tuple[str, ...]:
    """Every --agent name `up` accepts, from the runner families."""
    return tuple(dict.fromkeys(
        name for names in _family_names().values() for name in names))


def resolve(names) -> tuple[list[AgentClient], list[str]]:
    """Split CLI names into (clients, unknown)."""
    table = _table()
    clients, unknown = [], []
    for raw in names:
        key = str(raw).strip().lower()
        if key in table:
            clients.append(table[key])
        elif key not in unknown:
            unknown.append(key)
    return clients, unknown


def client_env(settings, name: str) -> dict:
    """The instance's env for a client process: same config and workspace as
    the supervisor, identity per the queue's actor convention (DQ_ACTOR, as
    controller_beat/overseer set it; AGENTFLOW_AGENT is the mailbox name).
    The browser no-op rides along too (Chrome_Watchdog 2026-10-11): a free-lane
    client IS aider, and its webbrowser.open API-error path stacks tabs whether
    the session is attended or not."""
    env = dict(os.environ)
    env["AGENTFLOW_CONFIG"] = str(settings.source)
    env["AGENTFLOW_AGENT"] = name
    env["DQ_ACTOR"] = name
    env["WORKSPACE_ROOT"] = str(settings.workspace)
    try:
        from directive_queue_mcp import runner
        env.update(runner.NO_BROWSER_ENV)
    except Exception:                                                    # noqa: BLE001
        pass
    return env


# --- availability ---------------------------------------------------------------


def _cli_available(settings, client: AgentClient) -> tuple[bool, str]:
    """Is the family's CLI resolvable on this install?"""
    from directive_queue_mcp import config as dq_config
    if client.family == "claude":
        found = shutil.which(dq_config.claude_cli())
        return (True, "") if found else (False, "claude CLI not on PATH")
    if client.family == "devin":
        path = dq_config.devin_cli_path()
        return (True, "") if path else \
            (False, "devin CLI not found (DEVIN_CLI_PATH, [cli] devin, or PATH)")
    if client.family == "free":
        binary = str((getattr(settings, "free", None) or {}).get("aider_bin") or "aider")
        return (True, "") if shutil.which(binary) else \
            (False, f"aider binary not found ({binary!r})")
    # antigravity: `agy` is registered but the lane's rollout is human-gated -
    # runner.resolve_cli already refuses its pool name for the same reason.
    return False, "antigravity (agy) is not dispatchable yet"


def _signal_available(settings, client: AgentClient) -> tuple[bool, str]:
    """The power overlay's ceiling and the spend picture's verdict, fail-soft:
    an unreadable signal is unavailable, never an exception."""
    try:
        from agentflow_loop import power
        mode = power.mode_label(settings)          # adaptive reads adaptive(<band>)
        overlay = power.overlay(settings)
        if client.family == "claude" and overlay.claude_reserve == 0:
            return False, f"power mode {mode!r}: no claude share"
        if client.family in ("devin", "free") and overlay.max_runs_per_day == 0:
            return False, f"power mode {mode!r}: run ceiling 0"
    except Exception as exc:                                            # noqa: BLE001
        return False, f"power signal unreadable ({exc})"
    try:
        from agentflow_loop import spend
        verdict = spend.verdict(spend.current(settings), client.family)
        if not verdict.get("ok"):
            back = verdict.get("back_at")
            return False, f"budget: {verdict.get('reason', 'paused')}" \
                          + (f" (back at {back})" if back else "")
    except Exception as exc:                                            # noqa: BLE001
        return False, f"spend signal unreadable ({exc})"
    return True, ""


def available(settings, client: AgentClient) -> tuple[bool, str]:
    ok, reason = _cli_available(settings, client)
    if not ok:
        return ok, reason
    return _signal_available(settings, client)


# --- launch ---------------------------------------------------------------------


def _argv(settings, client: AgentClient) -> list[str]:
    """The client's command line: the family's existing CLI entry, never an
    in-process model call."""
    from agentflow_loop.config import REPO_ROOT
    from directive_queue_mcp import config as dq_config
    if client.family == "claude":
        # The same overseer terminal install_task registers (the pane claims
        # the controller lease, so the hidden beat yields to it).
        script = REPO_ROOT / "scripts" / "overseer_terminal.ps1"
        return ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                "-File", str(script)]
    if client.family == "devin":
        return [str(dq_config.devin_cli_path()), "--permission-mode", "smart", "-c"]
    if client.family == "free":
        binary = str((getattr(settings, "free", None) or {}).get("aider_bin") or "aider")
        return [binary]
    raise ValueError(f"{client.name}: antigravity is not dispatchable yet")


def default_spawn(argv: list[str], cwd, env: dict) -> int:
    """A client gets its own console - it is a terminal Robert interacts with,
    unlike the windowless supervisor."""
    from agentflow_loop.config import REPO_ROOT
    proc = subprocess.Popen(
        list(argv), cwd=str(cwd or REPO_ROOT), env=env,
        stdin=subprocess.DEVNULL, stdout=None, stderr=None,
        creationflags=_NEW_CONSOLE, close_fds=True)
    return proc.pid


def launch(settings, client: AgentClient, *, spawn=None) -> int:
    """Launch the client with the instance env; returns the pid. The caller has
    already checked available()."""
    spawn = spawn or default_spawn
    return spawn(_argv(settings, client), None, client_env(settings, client.name))


def launch_clients(settings, names, *, spawn=None, out=None) -> int:
    """Resolve, check and launch each requested client. Unknown names are a
    hard error (exit 2, listing the registry's names); unavailable ones are
    reported and skipped - never fatal."""
    out = out or print
    clients, unknown = resolve(names)
    if unknown:
        out(f"unknown agent(s): {', '.join(unknown)} - "
            f"registered: {', '.join(registered_names())}")
        return 2
    for client in clients:
        ok, reason = available(settings, client)
        if not ok:
            out(f"{client.name}: unavailable ({reason})")
            continue
        try:
            pid = launch(settings, client, spawn=spawn)
            out(f"{client.name}: launched (pid {pid})")
        except Exception as exc:                                        # noqa: BLE001
            out(f"{client.name}: unavailable (launch failed: {exc})")
    return 0
