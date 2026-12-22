"""Refuse to launch an agent under any account but the one this install names.

The CLI prefers an API key over its login, so a stray ANTHROPIC_API_KEY silently moves
every run to another bill (on 2026-09-20 it killed 11 of 12 headless runs). The check
reads `auth status` with the same environment the agent will get, and fails closed.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
DEVIN_STATUS_ATTEMPTS = 3
_DROP = ("VIRTUAL_ENV", "PYTHONHOME", "PYTHONSTARTUP", "PYTHONPATH", "ANTHROPIC_API_KEY")


@dataclass(frozen=True)
class AccountCheck:
    """Outcome of one account check: whether it passed, which tool it covers, and a detail line."""
    ok: bool
    tool: str
    detail: str


def child_env(settings, base: dict | None = None) -> dict:
    """Build the environment for an agent child process from `base` (default: os.environ).

    Drops the variables in _DROP, re-adds the configured API key when the auth method is api_key,
    and applies the browser no-op env from directive_queue_mcp when that module is importable.
    """
    source = dict(os.environ if base is None else base)
    env = {k: v for k, v in source.items() if k not in _DROP}
    if settings.claude.auth_method == "api_key" and source.get(settings.claude.api_key_env):
        env["ANTHROPIC_API_KEY"] = source[settings.claude.api_key_env]
    try:
        # The same browser no-op a dispatch gets - this env also backs the
        # tick's headless claude/devin runs, whose children must not reach a
        # real browser (Chrome_Watchdog 2026-10-11).
        from directive_queue_mcp import runner
        env.update(runner.NO_BROWSER_ENV)
    except Exception:                                                    # noqa: BLE001
        pass
    return env


def run_cli(cmd: list[str], env: dict) -> str | None:
    """Run a CLI command with `env` and a 60 s timeout; return stdout plus stderr, or None if it fails to start or times out."""
    exe = shutil.which(cmd[0]) or cmd[0]
    try:
        r = subprocess.run([exe, *cmd[1:]], capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=60, env=env, stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return (r.stdout or "") + (r.stderr or "")


def parse_claude_status(text: str | None) -> dict | None:
    """Parse the JSON from `claude auth status`; return it only if it is a dict with a loggedIn key, else None."""
    try:
        data = json.loads(text or "")
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) and "loggedIn" in data else None


def parse_devin_status(text: str | None) -> dict:
    """Extract the "Team ID", "Email" and "Tier" lines from `devin auth status` text; absent keys are left out."""
    out = {}
    for key in ("Team ID", "Email", "Tier"):
        m = re.search(rf"^\s*{key}:\s*(\S.*?)\s*$", text or "", re.MULTILINE)
        if m:
            out[key] = m.group(1)
    return out


def _head(raw: str | None) -> str:
    """What the CLI actually said, so an unreadable status can be diagnosed from the digest."""
    if raw is None:
        return "no output (the CLI did not start or timed out)"
    text = " ".join(raw.split())
    return (text[:200] + "...") if len(text) > 200 else (text or "empty output")


def check_claude(settings, run=run_cli) -> AccountCheck:
    """Check that claude is logged in with the configured auth method and org; fails closed if the status is unreadable."""
    raw = run([settings.claude_cli, "auth", "status"], child_env(settings))
    data = parse_claude_status(raw)
    if data is None:
        return AccountCheck(False, "claude", f"could not read `claude auth status`: {_head(raw)}")
    if not data.get("loggedIn"):
        return AccountCheck(False, "claude", "claude is not logged in")
    want = (settings.claude.auth_method, settings.claude.org_id)
    got = (data.get("authMethod"), data.get("orgId"))
    if got != want:
        return AccountCheck(False, "claude", f"account mismatch: expected {want}, got {got}")
    return AccountCheck(True, "claude", f"{got[0]} {got[1]}")


def check_devin(settings, run=run_cli) -> AccountCheck:
    """Check that devin's Team ID matches the configured team; fails closed if no attempt yields a Team ID."""
    # `devin auth status` fetches team settings from its server with a 10 s timeout, and about
    # 1 call in 5 times out and omits the Account section (measured 2026-09-21). Retry a
    # transient miss; still fail closed if every attempt is unreadable.
    for _ in range(DEVIN_STATUS_ATTEMPTS):
        raw = run([settings.devin_cli, "auth", "status"], child_env(settings))
        info = parse_devin_status(raw)
        got = info.get("Team ID")
        if got:
            break
    if not got:
        return AccountCheck(False, "devin", f"could not read `devin auth status`: {_head(raw)}")
    if got != settings.devin.team_id:
        return AccountCheck(False, "devin", f"account mismatch: expected {settings.devin.team_id}, got {got}")
    return AccountCheck(True, "devin", f"{info.get('Tier', '?')} {got}")


def check_all(settings, run=run_cli) -> list[AccountCheck]:
    """Run the account checks that this install's settings require (claude and/or devin) and return their results."""
    from agentflow_loop import accounts_required
    checks = {"claude": lambda: check_claude(settings, run),
              "devin": lambda: check_devin(settings, run)}
    return [checks[name]() for name in accounts_required.required(settings) if name in checks]
