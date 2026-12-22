"""Paths, caps and timeouts. Every value is overridable by environment variable
so a test never depends on this machine's layout."""

from __future__ import annotations

import os
from pathlib import Path

APPDATA = Path(os.getenv("APPDATA", ""))
LOCALAPPDATA = Path(os.getenv("LOCALAPPDATA", ""))

DEVIN_CLI_PATH = Path(
    os.getenv("DEVIN_CLI_PATH", str(LOCALAPPDATA / "devin" / "cli" / "bin" / "devin.exe"))
)
SESSIONS_DB = Path(os.getenv("DH_SESSIONS_DB", str(APPDATA / "devin" / "cli" / "sessions.db")))
DEVIN_BASE_CONFIG = Path(
    os.getenv("DH_DEVIN_BASE_CONFIG", str(APPDATA / "devin" / "config.json"))
)

STATE_DIR = Path(os.getenv("DH_STATE_DIR", str(LOCALAPPDATA / "DevinHarness")))
RUNS_DIR = Path(os.getenv("DH_RUNS_DIR", str(STATE_DIR / "runs")))
EXPORTS_DIR = Path(os.getenv("DH_EXPORTS_DIR", str(STATE_DIR / "exports")))
PROMPTS_DIR = Path(os.getenv("DH_PROMPTS_DIR", str(STATE_DIR / "prompts")))
LOGS_DIR = Path(os.getenv("DH_LOGS_DIR", str(STATE_DIR / "logs")))

POLL_SECONDS = int(os.getenv("DH_POLL_SECONDS", "30"))
STALL_MINUTES = int(os.getenv("DH_STALL_MINUTES", "10"))
# A run whose process tree holds a git command (a push whose pre-push hook runs a full test
# suite, a commit hook) writes no session activity while it waits. It is not stalled until
# this ceiling: 2026-09-24, M2_1_House_Of_Kings died mid-push under a 10-minute stall rule.
HOOK_MINUTES = int(os.getenv("DH_HOOK_MINUTES", "30"))
# Under sustained CPU load, a starved run is not stalled: scale the stall window by this
# factor when CPU is busy (at or above LOAD_BUSY_PCT). A run idle for STALL_MINUTES but
# under high load is still "running"; it becomes "stalled" only after STALL_MINUTES *
# LOAD_STALL_FACTOR minutes.
LOAD_STALL_FACTOR = float(os.getenv("DH_LOAD_STALL_FACTOR", "3"))
LOAD_BUSY_PCT = float(os.getenv("DH_LOAD_BUSY_PCT", "85"))
# Path to the state file containing the sustained CPU sample, written by the loop's resource gate.
# Unset when not running under the loop's supervision (e.g., in tests or standalone watch).
CPU_STATE_FILE = os.getenv("DH_CPU_STATE_FILE")
MAX_RESUMES = int(os.getenv("DH_MAX_RESUMES", "2"))
# A run that reported (Review/Blocked/Done/Superseded) is finished from the queue's
# point of view, but its process may still be alive and unwatched (Small_Fixes_5 hung
# 20+ minutes after reporting). Grace window before watch.py reaps it after idle.
REPORT_GRACE_SECONDS = int(os.getenv("DH_REPORT_GRACE_SECONDS", "30"))
# Maximum total time to wait for a reported run to become idle before reaping.
# After this cap is hit, the run is salvaged and killed immediately.
REPORT_MAX_SECONDS = int(os.getenv("DH_REPORT_MAX_SECONDS", "1800"))
PREFLIGHT_TIMEOUT_SECONDS = int(os.getenv("DH_PREFLIGHT_TIMEOUT", "300"))
ASK_TIMEOUT_SECONDS = int(os.getenv("DH_ASK_TIMEOUT", "600"))

PERMISSION_MODE = os.getenv("DH_PERMISSION_MODE", "accept-edits")
DEFAULT_MODEL = os.getenv("DH_DEFAULT_MODEL", "")  # empty = let Devin pick its saved default
