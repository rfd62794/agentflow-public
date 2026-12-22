"""Plumbing shared by the per-verb modules: `load_settings()` is the single
`config.load()` + queue-env export the old monolithic `main()` ran once for
every verb dispatched after its settings-free early returns, and
`_dispatched_scoped_as` is the `--as` scoping `spawn` and `nudge` both apply."""

import os
import sys

from agentflow_loop import config


def _export_for_queue(settings) -> None:
    """The queue reads its workspace and protected list from the environment at import time,
    so both must be set before anything imports directive_queue_mcp."""
    os.environ.setdefault("WORKSPACE_ROOT", str(settings.workspace))
    os.environ.setdefault("AGENTFLOW_CONFIG", str(settings.source))
    # Dispatch logs and runs.jsonl are runtime state: keep them in the state dir, not the repo.
    os.environ.setdefault("DISPATCH_LOG_DIR", str(settings.dispatch_logs))


def _dispatched_scoped_as(actor: str) -> str | None:
    """`--as <actor>`, scoped exactly the way cli_actor()/current_actor() already
    scope the actor THEY derive when --as is omitted, instead of trusting an
    explicit --as at face value.

    Without this, a dispatched process (AGENTFLOW_DISPATCHED=1 - the runner
    marks every dispatch with it) could pass `--as robert-claude` or
    `--as devin-overseer` to `spawn`/`nudge` and have it used untouched: the
    exact downgrade cli_actor() applies to its OWN actor lookup never runs on
    one named explicitly. A human actor (robert-claude, robert-claude-<install>,
    tobor-chat, robert-slack) is refused outright — service.create()'s Draft-only
    gate and set_status()'s protected-repo gate both trust `who in HUMAN_ACTORS`,
    and _scoped_actor only qualifies "robert-claude" with an install suffix, it
    does not strip it. A delegate name (devin-overseer) downgrades to plain
    "devin", same as current_actor()'s own dispatched-delegate case. Interactive
    use (no AGENTFLOW_DISPATCHED) is unaffected: --as is taken as given, as it
    always was.

    Returns the actor to use, or None when it must be refused.
    """
    from directive_queue_mcp import queue_block as qb
    from directive_queue_mcp.service import DISPATCHED_ENV, _scoped_actor
    if not os.environ.get(DISPATCHED_ENV):
        return actor
    scoped = _scoped_actor(actor, True)
    if scoped in qb.HUMAN_ACTORS or scoped in qb.DELEGATE_ACTORS:
        return None
    return scoped


def load_settings():
    """`config.load()` plus `_export_for_queue` - the shared settings load every
    verb after the settings-free block used to get from main(). A ConfigError
    prints 'config: <exc>' and returns None; the caller's dispatch returns 2,
    exactly as the single shared block did."""
    try:
        settings = config.load()
    except config.ConfigError as exc:
        print(f"config: {exc}", file=sys.stderr)
        return None
    _export_for_queue(settings)
    return settings
