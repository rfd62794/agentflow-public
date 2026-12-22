"""`agentflow statusline`: Claude Code's statusLine command (spec L1).

Reads the status-line JSON payload on stdin, appends a plan-usage snapshot to
<state_dir>/plan-usage.jsonl when a window changed (via snapshots.append), and
prints one short bar line. The output and the JSONL shape are identical to the
interim scripts/statusline.py recorder so the two can be swapped without
touching the log.

Deliberately light: stdlib + agentflow_budget.snapshots only - Claude Code runs
this after every API response, so it must print in well under 50 ms, never
raise, and always exit 0.
"""

from __future__ import annotations

import json
import os
import sys
import tomllib
from datetime import datetime
from pathlib import Path

from . import snapshots

REPO_ROOT = Path(__file__).resolve().parents[3]
LOG_NAME = "plan-usage.jsonl"


def _read_branch(cwd):
    """Best-effort git branch lookup by walking up from cwd looking for .git."""
    if not cwd:
        return None
    try:
        d = cwd
        git_path = None
        while True:
            candidate = os.path.join(d, ".git")
            if os.path.exists(candidate):
                git_path = candidate
                break
            parent = os.path.dirname(d)
            if parent == d:
                return None
            d = parent

        gitdir = git_path
        if os.path.isfile(git_path):
            # Worktree: .git is a file containing "gitdir: <path>"
            with open(git_path, "r", encoding="utf-8", errors="replace") as f:
                content = f.read().strip()
            if content.startswith("gitdir:"):
                gitdir = content.split(":", 1)[1].strip()
                if not os.path.isabs(gitdir):
                    gitdir = os.path.normpath(os.path.join(os.path.dirname(git_path), gitdir))
            else:
                return None

        head_path = os.path.join(gitdir, "HEAD")
        with open(head_path, "r", encoding="utf-8", errors="replace") as f:
            head = f.read().strip()
        if head.startswith("ref:"):
            ref = head.split(":", 1)[1].strip()
            branch = ref.rsplit("/", 1)[-1]
            return branch or None
        # Detached HEAD: short sha
        return head[:7] if head else None
    except Exception:
        return None


def _fmt_reset(resets_at):
    try:
        dt = datetime.fromtimestamp(resets_at)
        return dt.strftime("%a %H:%M")
    except Exception:
        return None


def _config() -> dict:
    """The install's agentflow.toml as a dict: AGENTFLOW_CONFIG when set, the
    repo's own copy only when it is unset or empty (config.load's rule - a set
    but unreadable path means "no config", not "try the checkout"); {} when it
    does not read - the bar never fails on it."""
    cfg = os.environ.get("AGENTFLOW_CONFIG")
    path = Path(os.path.expandvars(cfg)).expanduser() if cfg else REPO_ROOT / "agentflow.toml"
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return {}


def _state_dir() -> Path | None:
    """AGENTFLOW_STATE_DIR wins; else install.state_dir from the install's
    agentflow.toml (via _config: AGENTFLOW_CONFIG, the repo's own copy only when
    that is unset). None when neither
    resolves - the bar still prints, only the snapshot is skipped."""
    env = os.environ.get("AGENTFLOW_STATE_DIR")
    if env:
        return Path(os.path.expandvars(env)).expanduser()
    data = _config()
    state_dir = (data.get("install") or {}).get("state_dir")
    if state_dir:
        return Path(os.path.expandvars(str(state_dir))).expanduser()
    return None


def _ctx_block(cwd, session_id=None) -> str | None:
    """`ctx 187k` for the session whose transcript is newest under cwd's project
    slug (the Context_Budget_Directive's statusline block), from the small
    context-latest.json sidecar the budget refresh writes - never the ledger
    itself. Yellow past [context] session_soft, red past session_hard. None when
    the ledger has nothing for this project, and the caller falls back to the
    payload's ctx percentage."""
    if not cwd:
        return None
    state_dir = _state_dir()
    if state_dir is None:
        return None
    try:
        latest = json.loads((state_dir / "context-latest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(latest, dict):
        return None
    from .claude import project_slug
    # This session's own record when the payload names it, else the project's newest
    # non-subagent session.
    rec = (latest.get(f"session:{session_id}") if session_id else None)         or latest.get(project_slug(cwd))
    if not isinstance(rec, dict):
        return None
    try:
        tokens = int(rec.get("context") or 0)
    except (TypeError, ValueError):
        return None
    if tokens <= 0:
        return None
    from .context import fmt_tokens, level
    ctx_cfg = _config().get("context") or {}
    lvl, pct, _window, _source = level(ctx_cfg, rec)
    text = f"ctx {fmt_tokens(tokens)}" + (f" {pct:.0f}%" if pct is not None else "")
    if lvl == "hard":
        return f"\x1b[31m{text}\x1b[0m"          # red
    if lvl == "soft":
        return f"\x1b[33m{text}\x1b[0m"          # yellow
    return text


def _power_mode(state_dir: Path | None) -> str | None:
    """The install's power mode for the bar ("MAX", "GAMING", "PAUSED", ...), or
    None under normal/absent/expired state. Reads <state_dir>/power.json
    directly - this module stays import-light, so it mirrors power.py's
    read-time expiry rule rather than importing it."""
    if state_dir is None:
        return None
    try:
        raw = json.loads((state_dir / "power.json").read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return None
        mode = raw.get("mode")
        if not isinstance(mode, str) or not mode or mode == "normal":
            return None
        until = raw.get("until")
        if until:
            end = datetime.fromisoformat(str(until))
            now = datetime.now().astimezone() if end.tzinfo else datetime.now()
            if now >= end:
                return None
        return mode.upper()
    except Exception:
        return None


def _log_snapshot(data: dict) -> None:
    try:
        rate_limits = data.get("rate_limits")
        if not rate_limits:
            return

        def _window(w):
            if not isinstance(w, dict):
                return None
            return {"pct": w.get("used_percentage"), "resets_at": w.get("resets_at")}

        five_hour = _window(rate_limits.get("five_hour"))
        seven_day = _window(rate_limits.get("seven_day"))
        if five_hour is None and seven_day is None:
            return

        state_dir = _state_dir()
        if state_dir is None:
            return
        snapshots.append(
            state_dir / LOG_NAME,
            data.get("session_id"),
            (data.get("model") or {}).get("id"),
            five_hour, seven_day)
    except Exception:
        pass


def _bar(data: dict) -> str:
    parts = []
    try:
        model_name = (data.get("model") or {}).get("display_name")
        if model_name:
            parts.append(model_name)
    except Exception:
        pass

    cwd = None
    try:
        cwd = (data.get("workspace") or {}).get("current_dir") or data.get("cwd")
        if cwd:
            base = os.path.basename(os.path.normpath(cwd))
            if base:
                parts.append(base)
    except Exception:
        cwd = None

    try:
        branch = _read_branch(cwd)
        if branch:
            parts.append(branch)
    except Exception:
        pass

    try:
        ctx = _ctx_block(cwd, data.get("session_id"))
        if ctx is not None:
            parts.append(ctx)
        else:
            used_pct = (data.get("context_window") or {}).get("used_percentage")
            if used_pct is not None:
                parts.append("ctx %d%%" % round(used_pct))
    except Exception:
        pass

    try:
        rate_limits = data.get("rate_limits")
        if rate_limits:
            for key, label in (("five_hour", "5h"), ("seven_day", "7d")):
                w = rate_limits.get(key)
                if not w:
                    continue
                piece = "%s %d%%" % (label, round(w.get("used_percentage")))
                reset_str = _fmt_reset(w.get("resets_at")) if w.get("resets_at") is not None else None
                if reset_str:
                    piece += " → %s" % reset_str
                parts.append(piece)
    except Exception:
        pass

    try:
        mode = _power_mode(_state_dir())
        if mode:
            parts.append(mode)          # MAX during a boost, GAMING while a game is on
    except Exception:
        pass

    return " · ".join(parts)


def main() -> None:
    try:
        # Claude Code's console may not be UTF-8; the separator is a middle dot.
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    try:
        data = json.loads(sys.stdin.read())
    except Exception:
        print("")
        return
    try:
        print(_bar(data if isinstance(data, dict) else {}))
    except Exception:
        try:
            print("")
        except Exception:
            pass
    if isinstance(data, dict):
        _log_snapshot(data)
        _persist_window(data)


def _persist_window(data: dict) -> None:
    """Stash the payload's real context window beside the session's sidecar
    record so the prompt-hook nudge and this bar's ctx block can talk
    percentages (Context_Hook_Real_Window (1)). The size comes from
    context_window.context_window_size, else tokens/(pct/100) when the
    payload carries both. Fail-silent like every statusline side effect."""
    try:
        cw = data.get("context_window")
        sid = data.get("session_id")
        if not isinstance(cw, dict) or not sid:
            return
        window = cw.get("context_window_size")
        used_pct = cw.get("used_percentage")
        if not window and used_pct and used_pct >= 1:
            tokens = (cw.get("current_usage_tokens") or cw.get("used_tokens")
                      or cw.get("total_tokens"))
            if not tokens:
                state_dir = _state_dir()
                if state_dir is not None:
                    try:
                        latest = json.loads(
                            (state_dir / "context-latest.json")
                            .read_text(encoding="utf-8"))
                        tokens = ((latest.get(f"session:{sid}") or {})
                                  .get("context"))
                    except (OSError, ValueError):
                        tokens = None
            if tokens:
                window = int(tokens / (used_pct / 100))
        if window is None and used_pct is None:
            return
        state_dir = _state_dir()
        if state_dir is None:
            return
        from .context import persist_window
        persist_window(state_dir / "context-latest.json", str(sid),
                       window=window, used_pct=used_pct)
    except Exception:
        pass


def cli() -> int:
    try:
        main()
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(cli())
