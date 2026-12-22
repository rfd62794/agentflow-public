"""The real seams for silver.py's joins: git, sessions.db (read-only, the way
devin_cli_mcp.registry and agentflow_models.usage already open it) and Devin's
run-record store - the agent_id -> RunRecord -> session_id half of the exact
join. Split out under the 600-line architecture ratchet; silver.py re-exports
default_seams, so callers keep reaching it there.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
from pathlib import Path
from types import SimpleNamespace

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def _git(repo_path: Path, *args: str) -> tuple[int, str]:
    try:
        r = subprocess.run(["git", "-C", str(repo_path), *args], capture_output=True,
                           text=True, encoding="utf-8", errors="replace",
                           stdin=subprocess.DEVNULL, timeout=120, creationflags=_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return -1, ""
    return r.returncode, r.stdout or ""


def _sessions_db() -> sqlite3.Connection | None:
    try:
        from devin_cli_mcp import config as dconfig
    except ImportError:
        return None
    try:
        path = Path(dconfig.SESSIONS_DB)
    except TypeError:
        return None
    if not path.is_file():
        return None
    try:
        return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return None


def _sessions_for(workdir: str) -> list[dict]:
    """{id, created_at, metadata} for sessions whose working_directory matches,
    normalised the way registry.sessions_for normalises."""
    con = _sessions_db()
    if con is None:
        return []
    try:
        rows = con.execute(
            "SELECT id, working_directory, created_at, metadata FROM sessions").fetchall()
    except sqlite3.Error:
        return []
    finally:
        con.close()
    wanted = str(workdir).replace("/", "\\").lower()
    out = []
    for sid, wd, created, meta in rows:
        if (wd or "").replace("/", "\\").lower() != wanted:
            continue
        try:
            metadata = json.loads(meta) if meta else None
        except (json.JSONDecodeError, TypeError):
            metadata = None
        out.append({"id": sid, "created_at": created, "metadata": metadata})
    return out


def _nodes(session_id: str) -> list[dict]:
    try:
        from devin_cli_mcp import registry
        return registry._nodes(session_id)
    except Exception:                                                        # noqa: BLE001
        return []


def _refusals(session_id: str) -> list:
    try:
        from devin_cli_mcp import registry
        return registry.refusals(session_id)
    except Exception:                                                        # noqa: BLE001
        return []


def _run_records() -> list:
    """Devin's run records (devin_cli_mcp's one-json-per-run store)."""
    try:
        from devin_cli_mcp import runs as devin_runs
        return devin_runs.all_records()
    except Exception:                                                        # noqa: BLE001
        return []


def default_seams() -> SimpleNamespace:
    return SimpleNamespace(git=_git, sessions_for=_sessions_for,
                           nodes=_nodes, refusals=_refusals,
                           run_records=_run_records)
