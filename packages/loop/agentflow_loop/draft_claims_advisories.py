"""draft_claims' read-only advisory layer: warnings, never gates.

Split from draft_claims.py (the claim/release layer). Two callers ask the same
question - "is this filename already claimed for drafting?" - from surfaces
that must never fail on the answer:

- directive_lint_checks.lint_warnings: a warn on a directive file that is new
  vs origin/main and carries no live claim.
- service.create_advisory: the same warning after `queue_create` writes the
  file, so the author sees it in the tool result.

Both degrade to silence (not errors, not false warnings) whenever the settings,
the actor, or the mailbox cannot be resolved. draft_claims itself is imported
lazily inside the functions: it imports this module for its public surface, so
a top-level import back would be circular.
"""

from __future__ import annotations

import time
from pathlib import Path

from agentflow_loop import leases
from agentflow_loop.draft_claims_mail import (_actor, _iso_utc, _mail_read,
                                              live_mail_claims)


def _advisory(filename: str, *, state_dir, actor: str | None,
              mail_read, now: float) -> list[str]:
    """The warning list for a filename confirmed new vs origin/main: nothing
    on a live own claim (lease or CLAIMS mail), the claimed-by warning on a
    competing claim, else the 'run claim-draft' advisory. Mail that can't be
    read emits nothing - silence over a false warning."""
    if state_dir is not None:
        held = leases.load(Path(state_dir), now=now)
        entry = held.get(f"{leases.DRAFT_KIND}:{filename}")
        if entry is not None and (actor is None
                                  or str(entry.get("holder")) == actor):
            return []
    if mail_read is None:
        return []
    try:
        messages = mail_read()
    except Exception:                                   # noqa: BLE001
        return []
    if messages is None:
        return []
    claims = live_mail_claims(messages, filename, now)
    if actor is not None and actor.lower() in claims:
        return []
    if claims:
        other = next(iter(claims.values()))
        return [f"{filename} is claimed by {other['actor']} until "
                f"{_iso_utc(other['until'])}"]
    return [f"no draft claim for {filename}: run agentflow claim-draft"]


def _live_ctx(seams):
    """(state_dir, actor, mail_read-0-arg) from a lazily loaded settings - any
    piece that can't resolve is None so the advisory degrades to silence."""
    try:
        from agentflow_loop import config
        settings = config.load()
    except Exception:                                   # noqa: BLE001
        settings = None
    state_dir = getattr(seams, "state_dir", None) or getattr(
        settings, "state_dir", None)
    actor = getattr(seams, "actor", None)
    if actor is None and settings is not None:
        try:
            actor = _actor(settings)
        except Exception:                               # noqa: BLE001
            actor = None
    mail_read = getattr(seams, "mail_read", None)
    if mail_read is not None:
        read = mail_read
        mail_read = lambda: read(settings)   # settings may be None; seams decide
    elif settings is not None:
        mail_read = lambda: _mail_read(settings)
    else:
        mail_read = None
    return state_dir, actor, mail_read


def lint_warnings(filename: str, ctx) -> list[str]:
    """directive_lint_checks' draft-claim check: only for a directive file new
    relative to origin/main; warnings only, never a gate."""
    from agentflow_loop import draft_claims

    seams = ctx.seams
    repo_root = Path(ctx.workspace_root) / ctx.repo
    try:
        code, out = seams.git(repo_root, "ls-tree", "--name-only",
                              "origin/main", "--",
                              draft_claims._rel_path(filename))
    except Exception:                                   # noqa: BLE001
        return []
    if code != 0 or out.strip():
        return []                     # exists on main, or git couldn't tell
    raw_now = getattr(seams, "now", None)
    now = float(raw_now() if callable(raw_now) else raw_now or time.time())
    state_dir, actor, mail_read = _live_ctx(seams)
    return _advisory(filename, state_dir=state_dir, actor=actor,
                     mail_read=mail_read, now=now)


def create_advisory(repo_root: Path, filename: str, *, seams=None) -> list[str]:
    """service.create's post-write advisory: the same warnings lint_warnings
    gives, resolved with live defaults. The caller wraps this in try/except so
    a failure here never fails the write it advises on."""
    from agentflow_loop import draft_claims

    seams = seams or draft_claims.default_seams()
    try:
        code, out = seams.git(repo_root, "ls-tree", "--name-only",
                              "origin/main", "--",
                              draft_claims._rel_path(filename))
        if code != 0 or out.strip():
            return []
    except Exception:                                   # noqa: BLE001
        return []
    raw_now = getattr(seams, "now", None)
    now = float(raw_now() if callable(raw_now) else raw_now or time.time())
    state_dir, actor, mail_read = _live_ctx(seams)
    return _advisory(filename, state_dir=state_dir, actor=actor,
                     mail_read=mail_read, now=now)
