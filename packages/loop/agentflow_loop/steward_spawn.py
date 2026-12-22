"""The tick's steward spawn: start `agentflow steward run --apply` detached on
its own interval. A leaf on purpose - stdlib-only at module level, every
harness import inside spawn_due() - because the test helper guard
(directive_queue_mcp.testing_guard) names this module, and a guard target's
module-level imports would pull unrelated modules into every conftest's
reach in the push-time test selector (affected_tests).
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

#: The steward's own interval stamp under state_dir.
STEWARD_STAMP = "steward-spawn.json"


def spawn_due(settings, now: datetime, *, spawn_fn=None, probe=None,
              free_ram=None) -> bool:
    """Start `agentflow steward run --apply` detached when its interval is up.

    On by default - Robert, 2026-12-13, "Don't leave lanes switched off": the
    steward is the no-AI merge-when-green lane (docs/STEP_TIERS.md). Off with
    `[steward] enabled = false` or `tick_spawn = false`; the interval is
    `spawn_every_minutes` (15). A settings object with no [steward] read at
    all (a bare test namespace) never spawns. One pass at a time: a live pass
    holds steward_seams.LOCK_NAME (its verify can outlive the interval), and the
    RAM floor gates the spawn like the verify lane's. The pass itself holds
    every merge gate (review, verified head, one merge per pass). `now` may be
    naive (the tick's local clock); a backwards step just spawns early."""
    from agentflow_loop import heavy_gate, steward_seams, tick_watchdog
    from agentflow_loop.pulse_steps import _log
    block = getattr(settings, "steward", None)
    if block is None or not isinstance(block, dict):
        return False
    if not bool(block.get("enabled", True)) or not bool(block.get("tick_spawn", True)):
        return False
    every = block.get("spawn_every_minutes", 15)
    ok = isinstance(every, (int, float)) and not isinstance(every, bool) and every > 0
    every = float(every) if ok else 15.0
    stamp = Path(settings.state_dir) / STEWARD_STAMP
    at = now.timestamp()
    try:
        last = float(json.loads(stamp.read_text(encoding="utf-8")).get("at", 0))
    except (OSError, ValueError, AttributeError, TypeError):
        last = 0.0
    if 0 <= at - last < every * 60:
        return False
    if probe is None:
        def probe() -> bool:
            lock = steward_seams.pass_lock(settings)
            if not lock.try_acquire():
                return False
            lock.release()
            return True
    if not probe():
        return False                        # a pass is still running
    if not heavy_gate.ram_ok(settings, log=lambda line: _log(settings, line),
                             free_ram=free_ram):
        return False                        # under the RAM floor: next tick
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.write_text(json.dumps({"at": at}), encoding="utf-8")
    if spawn_fn is None:
        from agentflow_loop import levels
        spawn_fn = levels._spawn_tick
    tick_watchdog.note_step("steward spawn")
    spawn_fn(("steward", "run", "--apply"))
    return True
