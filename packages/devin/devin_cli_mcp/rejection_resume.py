"""A sandbox rejection resumes on its own counter, not the shared resume cap.

A refusal is a prompt problem the run can be nudged past, not a crash; until now
each one spent one of recover's two resumes, so two rejections ended a run whose
work was already done (2026-10-03: Stale_Run_Ghost_Reaper, Lint_Cited_Path_Root).
MAX_REJECTION_RESUMES is still a hard cap: an uncapped self-heal against a
command the run will never be permitted to run is exactly the failure
recover.py's docstring warns about. Pure functions only - no I/O.
"""

MAX_REJECTION_RESUMES = 3

_READERS = ("ls", "dir", "get-childitem", "cat", "get-content", "type")
_SEARCHERS = ("select-string", "findstr", "grep")
_PROBES = ("get-process", "tasklist", "ps", "kill")


def is_sandbox_rejection(state: str, refused_command: str | None) -> bool:
    """True when this leg's verdict is a sandbox rejection carrying its command."""
    return state == "refused" and bool(refused_command)


def allowed_alternative(command: str) -> str:
    """One sentence naming the allowed shape for the refused command's class."""
    stripped = command.strip()
    lowered = stripped.lower()
    first = lowered.split(maxsplit=1)[0] if lowered else ""
    if any(tok in lowered for tok in (";", "&&", "||", "|")):
        return "run each part as its own separate tool call"
    if ">" in lowered:
        return "drop the redirect and read the command's output directly"
    if first in _READERS:
        return "use the Glob tool to list and the Read tool to read"
    if first in _SEARCHERS:
        return "use the Grep tool"
    if first in _PROBES:
        return "do not probe processes; skip this check"
    if any(tok in lowered for tok in ("python -c", "node -e", "pip install")):
        return "use `uv run pytest` for tests and do not install or run one-liners"
    return (
        "use the built-in Read, Glob or Grep tool, or one plain command, and if "
        "the step cannot be done that way stop and set the directive to Blocked "
        "with the reason"
    )


def rejection_text(command: str) -> str:
    """The two sentences appended to a refusal's resume nudge."""
    return (
        f"The sandbox refused this call: {command}\n"
        f"Allowed alternative: {allowed_alternative(command)}"
    )
