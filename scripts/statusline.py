#!/usr/bin/env python3
"""Claude Code statusLine script for AgentFlow.

Reads the statusLine JSON payload from stdin, prints a single summary line,
and (until a native `agentflow statusline` command exists) appends plan
rate-limit usage to a local JSONL log for later analysis.

Stdlib only. Must never raise and must always exit 0.
"""

import json
import os
import sys
from datetime import datetime, timezone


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


def _install_name():
    try:
        import tomllib
    except ImportError:                     # Python < 3.11 fallback, if this repo supports it
        return "personal-laptop"
    try:
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        toml_path = os.path.join(repo_root, "agentflow.toml")
        with open(toml_path, "rb") as f:
            data = tomllib.load(f)
        name = data.get("install", {}).get("name")
        return name if isinstance(name, str) and name else "personal-laptop"
    except Exception:
        return "personal-laptop"


def _plan_usage_path():
    local_appdata = os.environ["LOCALAPPDATA"]
    d = os.path.join(local_appdata, "AgentFlow", _install_name())
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, "plan-usage.jsonl")


def _read_last_line(path):
    try:
        if not os.path.exists(path):
            return None
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            if size == 0:
                return None
            chunk = 4096
            data = b""
            pos = size
            while pos > 0:
                step = min(chunk, pos)
                pos -= step
                f.seek(pos)
                data = f.read(step) + data
                if data.count(b"\n") >= 2 or pos == 0:
                    break
            lines = data.splitlines()
            if not lines:
                return None
            last = lines[-1].decode("utf-8", errors="replace").strip()
            return last or None
    except Exception:
        return None


def _maybe_append_plan_usage(session_id, model_id, five_hour, seven_day):
    try:
        path = _plan_usage_path()
        last_line = _read_last_line(path)
        last_obj = None
        if last_line:
            try:
                last_obj = json.loads(last_line)
            except Exception:
                last_obj = None

        def window_changed(key, current):
            if current is None:
                return False
            prev = (last_obj or {}).get(key)
            if prev is None:
                return True
            return (
                prev.get("pct") != current.get("pct")
                or prev.get("resets_at") != current.get("resets_at")
            )

        changed = window_changed("five_hour", five_hour) or window_changed("seven_day", seven_day)
        if last_obj is None:
            changed = True

        if not changed:
            return

        now = datetime.now().astimezone()
        entry = {
            "ts": now.isoformat(),
            "session_id": session_id,
            "model": model_id,
            "five_hour": five_hour,
            "seven_day": seven_day,
        }
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except Exception:
        pass


def main():
    try:
        # Claude Code's console may not be UTF-8; the separator is a middle dot.
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    try:
        raw = sys.stdin.read()
        data = json.loads(raw)
    except Exception:
        print("")
        return

    parts = []

    try:
        model_name = data.get("model", {}).get("display_name")
        if model_name:
            parts.append(model_name)
    except Exception:
        pass

    try:
        cwd = data.get("workspace", {}).get("current_dir") or data.get("cwd")
        if cwd:
            base = os.path.basename(os.path.normpath(cwd))
            if base:
                parts.append(base)
    except Exception:
        cwd = None

    branch = None
    try:
        branch = _read_branch(cwd)
        if branch:
            parts.append(branch)
    except Exception:
        pass

    try:
        used_pct = data.get("context_window", {}).get("used_percentage")
        if used_pct is not None:
            parts.append("ctx %d%%" % round(used_pct))
    except Exception:
        pass

    five_hour = None
    seven_day = None
    try:
        rate_limits = data.get("rate_limits")
        if rate_limits:
            fh = rate_limits.get("five_hour")
            if fh:
                five_hour = {"pct": fh.get("used_percentage"), "resets_at": fh.get("resets_at")}
                piece = "5h %d%%" % round(fh.get("used_percentage"))
                reset_str = _fmt_reset(fh.get("resets_at")) if fh.get("resets_at") is not None else None
                if reset_str:
                    piece += " → %s" % reset_str
                parts.append(piece)
            sd = rate_limits.get("seven_day")
            if sd:
                seven_day = {"pct": sd.get("used_percentage"), "resets_at": sd.get("resets_at")}
                piece = "7d %d%%" % round(sd.get("used_percentage"))
                reset_str = _fmt_reset(sd.get("resets_at")) if sd.get("resets_at") is not None else None
                if reset_str:
                    piece += " → %s" % reset_str
                parts.append(piece)
    except Exception:
        pass

    try:
        print(" · ".join(parts))
    except Exception:
        try:
            print("")
        except Exception:
            pass

    try:
        if five_hour is not None or seven_day is not None:
            session_id = data.get("session_id")
            model_id = data.get("model", {}).get("id")
            _maybe_append_plan_usage(session_id, model_id, five_hour, seven_day)
    except Exception:
        pass


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
    sys.exit(0)
