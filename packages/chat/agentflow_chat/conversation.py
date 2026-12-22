"""One resumed Claude Code session per chat key, so the thread is a conversation.

Deliberately separate from agentflow_loop.headless, which runs reviews. A review must
read its diff cold every time - one that remembered the chat could be argued into a
verdict - so `--resume` lives only here. This path also carries no JSON contract: its
output is prose for a human, not a record for act.apply to route.

Proven 2026-09-20: `claude -p --resume <id>` returns the same session_id across separate
processes and recalls the earlier turn.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from pathlib import Path

from agentflow_loop.ledger import usage_from

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def build_command(cli: str, prompt: str, model: str, session_id: str | None,
                  fork_from: str | None = None, *, allowed_tools=None,
                  system: str | None = None) -> list[str]:
    """`--output-format json` is what returns the session_id; without it there is no thread.

    `fork_from` starts the thread as a fork of another session - Robert's live Claude Code
    conversation - so the chat begins knowing today's work and then diverges. Proven
    2026-09-20: a fork recalled a string that existed only in the parent's transcript. It
    overrides `session_id` because /sync means "start again from that conversation".

    `allowed_tools` swaps the full-authority permission mode for a headless-style
    allow-list (the Companion profile, Companion_Watch_Directive §2.2); `system` is an
    `--append-system-prompt` line for the turn's standing instruction.
    """
    cmd = [cli, "-p", prompt, "--model", model, "--output-format", "json"]
    if allowed_tools is None:
        # Robert's decision 2026-09-20: this thread gets the same authority as his own
        # CLI session. Without it every command needing approval was refused, so the
        # chat could reason about the work but never run a test. CLAUDE.md still
        # reserves push, merge and Done for Robert; this flag does not touch that.
        # No trust flag: `claude -p` skips the trust dialog itself, and Claude CLI
        # 2.1.278 rejects `--respect-workspace-trust` outright (that flag is Devin's).
        cmd += ["--permission-mode", "auto"]
    else:
        cmd += ["--allowedTools", *allowed_tools]
    if system:
        cmd += ["--append-system-prompt", system]
    if fork_from:
        cmd += ["--resume", fork_from, "--fork-session"]
    elif session_id:
        cmd += ["--resume", session_id]
    return cmd


def live_session(project_dir: Path, exclude: str | None = None) -> str | None:
    """The currently-running Claude Code session id, by transcript recency.

    Claude Code writes one <session-id>.jsonl per session under its project directory and
    appends to the live one continuously, so the newest mtime identifies it. `exclude` drops
    the chat's own thread, without which /sync would fork the chat into itself.
    """
    try:
        candidates = [p for p in Path(project_dir).glob("*.jsonl") if p.stem != exclude]
    except OSError:
        return None
    if not candidates:
        return None
    return max(candidates, key=lambda p: p.stat().st_mtime).stem


def _envelope(text: str) -> dict | None:
    """The --output-format json envelope, or None if the CLI printed plain text instead.

    Scans forward rather than taking the first brace: the CLI sometimes prints warnings
    ("Ignoring N permissions.allow entries...") ahead of the envelope.
    """
    text = text or ""
    start = text.find("{")
    while start != -1:
        try:
            data, _ = json.JSONDecoder().raw_decode(text, start)
        except (json.JSONDecodeError, ValueError):
            start = text.find("{", start + 1)
            continue
        if isinstance(data, dict) and "result" in data:
            return data
        start = text.find("{", start + 1)
    return None


def parse(text: str) -> tuple[str, str | None] | None:
    """(answer, session_id) from the CLI's JSON envelope, or None if there isn't one."""
    envelope = _envelope(text)
    if envelope is None:
        return None
    return str(envelope.get("result") or ""), envelope.get("session_id")


def _default_env() -> dict:
    """The child's environment: os.environ minus the API key (the Max login is used) and
    the interpreter variables that would point the CLI's own runtime at this venv."""
    return {k: v for k, v in os.environ.items()
            if k not in ("ANTHROPIC_API_KEY", "VIRTUAL_ENV", "PYTHONPATH",
                         "PYTHONHOME", "PYTHONSTARTUP")}


def ask(cli: str, prompt: str, model: str, cwd: Path, timeout: int,
        session_id: str | None, fork_from: str | None = None,
        task: str = "converse", brief: str = "", *,
        allowed_tools=None, system: str | None = None,
        ledger=None, env=None) -> tuple[str, str | None]:
    """One conversational turn. Always returns something sendable; never raises.

    On any failure the previous session_id is returned unchanged: losing the thread because
    one turn timed out would be worse than the timeout.

    `brief` is the shared session brief rendered as a prompt prefix - what Robert has been
    doing in the PowerShell CLI. It is prepended per turn rather than resumed, because the
    session this thread resumes is its own: a fork would go stale the moment Robert did
    anything else, and the brief would not. An empty brief adds nothing at all.
    """
    prompt = f"{brief}{prompt}" if brief else prompt
    try:
        result = subprocess.run(
            build_command(cli, prompt, model, session_id, fork_from,
                          allowed_tools=allowed_tools, system=system),
            cwd=str(cwd), capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=timeout,
            creationflags=_NO_WINDOW, stdin=subprocess.DEVNULL,
            env=env if env is not None else _default_env(),
        )
    except subprocess.TimeoutExpired:
        return f"That did not finish within {max(1, timeout // 60)} minutes.", session_id
    except OSError as exc:
        return f"Could not start {cli}: {exc}", session_id

    envelope = _envelope(result.stdout)
    # Reported before parsing: the call happened and cost something even if its reply
    # is unreadable, and a ledger that only counts successes understates the spend.
    if envelope is not None and ledger is not None:
        ledger.record(usage_from(envelope, task=task))
    parsed = parse(result.stdout)
    if parsed is None:
        detail = ((result.stdout or "") + (result.stderr or "")).strip()[-300:]
        return f"That run produced nothing I could read. Tail: {detail}", session_id
    answer, new_session = parsed
    return (answer or "(empty answer)"), (new_session or session_id)


class Sessions:
    """The Claude Code session each conversation resumes, and its answer-in-flight lock.

    `key` is a Message.key ("channel:chat:thread"). The session ids live in one JSON
    file ({key: session_id}); the locks are one file per key under the state file's
    folder (<stem>-locks/<safe key>.lock, the key's non-alphanumerics replaced by "_").
    """

    def __init__(self, state_file: Path):
        self.state_file = Path(state_file)
        self.lock_dir = self.state_file.parent / f"{self.state_file.stem}-locks"

    def _read(self) -> dict:
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError, json.JSONDecodeError):
            return {}

    def get(self, key: str) -> str | None:
        """The session this conversation is resuming, or None to start a fresh one."""
        return self._read().get(key) or None

    def set(self, key: str, session_id: str | None) -> None:
        """Merge, never replace: other keys' sessions share this file, and a save that
        dropped them would silently reset their threads mid-conversation."""
        path = self.state_file
        path.parent.mkdir(parents=True, exist_ok=True)
        data = self._read()
        data[key] = session_id or None
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
        tmp.replace(path)

    def _lock_file(self, key: str) -> Path:
        return self.lock_dir / f"{re.sub(r'[^A-Za-z0-9]', '_', key)}.lock"

    def hold(self, key: str) -> None:
        """Mark an answer in flight. Answers run in a spawned process so the chat stays
        responsive, which means two quick questions would resume the SAME session at once."""
        path = self._lock_file(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(str(os.getpid()), encoding="utf-8")

    def release(self, key: str) -> None:
        try:
            self._lock_file(key).unlink()
        except OSError:
            pass

    def busy(self, key: str, stale_after_s: int) -> bool:
        """Is an answer still running? A lock older than stale_after_s is treated as
        abandoned, so a crashed answer cannot wedge the chat permanently."""
        try:
            age = time.time() - self._lock_file(key).stat().st_mtime
        except OSError:
            return False
        return age < stale_after_s
