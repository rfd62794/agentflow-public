"""Exit-record facts for the death classifier's silent-exit signatures.

Death_Silent_Exit_And_Sandbox_Needs_Lint_Directive (2026-10-10): of roughly
nine Devin runs on the laptop that day, five needed a human to recover, and
four of those deaths had no cause in the classifier. Two of them were silent
exits - a run that stops mid-sentence with exit code 0 or no `.exit.json` at
all - which only the exit watcher (directive_queue_mcp.exitwatch) can see: the
dispatch log alone cannot distinguish "died quietly" from "finished quietly".

The facts here are what classify() needs beyond the worktree facts
headless._worktree_facts derives: what the `.exit.json` said (when the watcher
wrote one) and how the log tail ended. Pure, on the same seam pattern as
death_classifier itself - the caller reads the record and the tail, this
module only names what they prove. `from_exit` never raises on a partial
record: a missing key is a falsy fact, never an exception.
"""

from __future__ import annotations

#: Last-line endings that read as a finished log rather than a cut one: a
#: sentence end, a closing paren or backtick, a table row, a heading colon.
_TERMINAL = (".", ")", "`", "|", ":")

#: Words a reporting run's last line carries - any of them means the log ended
#: after the report/status write, not mid-thought.
_REPORT_WORDS = ("Status row", "## Report", "passed", "failed", "Blocked", "Review")


def _ended_midline(log_tail: str) -> bool:
    """The tail's last non-blank line reads cut off: it ends on no terminal
    punctuation and carries none of the words a completed run's tail ends on."""
    lines = [line.strip() for line in (log_tail or "").splitlines() if line.strip()]
    if not lines:
        return False
    last = lines[-1]
    if last.endswith(_TERMINAL):
        return False
    return not any(word in last for word in _REPORT_WORDS)


def _log_small(record: dict, log_tail: str) -> bool:
    """The run died before it could say much: `log_bytes_at_death` under 2048,
    or (when the record is missing the field) the tail itself under 2048
    chars. An unreadable size is not evidence either way on its own."""
    size = record.get("log_bytes_at_death")
    return ((isinstance(size, (int, float)) and size < 2048)
            or len(log_tail or "") < 2048)


def from_exit(exit_record: dict | None, log_tail: str) -> dict:
    """The four exit/tail facts classify() reads for the silent-exit
    signatures. Every key is always present; anything the record does not say
    is False. `exit_record` is None when no `.exit.json` exists (or it is
    unreadable) - itself a fact (exit_record_missing)."""
    record = exit_record or {}
    return {
        "exit_code_zero": record.get("exit_code") == 0,
        "exit_code_sigterm": record.get("exit_code") in (143, -15),
        "exit_record_missing": exit_record is None,
        "log_ended_midline": _ended_midline(log_tail),
        "log_small": _log_small(record, log_tail),
    }
