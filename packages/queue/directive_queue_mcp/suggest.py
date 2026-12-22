"""One vetted draft grant per refused call.

Part 2 of the refusal loop: the ledger (part 1) names what was refused; this
module drafts the `## Sandbox needs` bullet a human could paste to un-block it.
Every draft goes back through `sandbox.validate` — the same gate a fresh
dispatch's declared needs face — so a draft is only ever a rule the validator
would accept. Bare interpreters, `python -c`, `git push` and the never-grantable
families come back as NOT_GRANTABLE: the step must be rewritten or reassigned,
and the draft says so rather than inviting a loosening.
"""

from __future__ import annotations

import os
from pathlib import Path

from directive_queue_mcp import sandbox

NOT_GRANTABLE = "not grantable - rewrite the step or reassign"


def _fields(call):
    """(command, target) from a refused-call ledger row dict or a
    registry ToolFailure."""
    if isinstance(call, dict):
        return call.get("command"), call.get("target")
    return getattr(call, "command", None), getattr(call, "target", None)


def _draft(call, worktree: str | None) -> str | None:
    """The unvetted rule shape for this call, or None when nothing sensible
    drafts: an exec command becomes `Exec(<command>)` whitespace-collapsed; a
    non-exec call whose target is an absolute path outside the worktree (any
    absolute path when worktree is None) becomes `Read(<path>)`. A relative or
    inside-worktree target drafts nothing — inside the worktree the run already
    has Read/Write, and outside it should have been .devin-scratch/ anyway."""
    command, target = _fields(call)
    if command and str(command).strip():
        return f"Exec({' '.join(str(command).split())})"
    if not target:
        return None
    text = str(target).strip().strip('"')
    if not text or not Path(text).is_absolute():
        return None
    if worktree is not None:
        norm_target = os.path.normpath(text).lower()
        norm_wt = os.path.normpath(str(worktree)).lower()
        if norm_target == norm_wt or norm_target.startswith(norm_wt + os.sep):
            return None
    return f"Read({text})"


def suggest_grant(call, *, worktree: str | None = None, allow=None, deny=None,
                  copy_roots=None, download_hosts=None) -> str:
    """One vetted draft rule for a refused call, or NOT_GRANTABLE. `call` is a
    ledger row dict or a registry ToolFailure (read `command` and `target` from
    either). The draft is returned only when `sandbox.validate` accepts it;
    a non-empty result, no draft shape, or any validator exception means
    NOT_GRANTABLE. Pure text: writes no file, edits no directive, touches no
    config."""
    draft = _draft(call, worktree)
    if draft is None:
        return NOT_GRANTABLE
    try:
        problems = sandbox.validate([draft], allow=allow, deny=deny,
                                    copy_roots=copy_roots,
                                    download_hosts=download_hosts)
    except Exception:
        return NOT_GRANTABLE
    return draft if not problems else NOT_GRANTABLE
