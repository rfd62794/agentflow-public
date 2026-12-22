"""The lane gate (LIM-3): hold a dispatch whose provider lane is blocked.

docs/directives/Lane_Limit_Detection_And_Backoff_Directive.md. One call in
admission.hold, so it runs before any claim, worktree or provisioning: the row
stays Approved and held with a reason. Only the dispatching agent's own lane
(devin:free, devin:paid or claude) is ever consulted.

- A block lifts by itself once now >= blocked_until; nothing has to clear it.
- Dry run (`[limits] lane_block_dry_run`, the default) logs `would block ...`
  and admits.
- A store that is unreadable or corrupt admits, and says so in the log.
- By hand: `agentflow dispatch <repo> <file> --force "<reason>"` launches that
  one row past the block (this gate only; the reason is logged). For the whole
  install: `[limits] lane_block_dry_run = true`.
"""

from __future__ import annotations

import logging
from datetime import datetime

from directive_queue_mcp import lane_deaths

log = logging.getLogger(__name__)


class LaneHold(str):
    """A hold reason from this gate. The row waits for the block to expire: it
    is not local saturation, so no cloud route and no peer handoff."""


def is_lane_hold(reason) -> bool:
    return isinstance(reason, LaneHold)


def _hold(agent: str, settings, model: str, force, now) -> LaneHold | None:
    state_dir = getattr(settings, "state_dir", None)
    if not state_dir:
        return None
    lane = lane_deaths.lane_for(agent, model, settings)
    if lane is None:
        return None
    from agentflow_budget import lane_blocks
    now = now or datetime.now().astimezone()
    block, problem = lane_blocks.active(state_dir, lane, now)
    if problem:
        lane_deaths.say(settings, f"lane-limit: block store {problem}; admitting {lane}")
        return None
    if block is None:
        return None
    what = lane_blocks.describe(lane, block["until"], block["reset_source"], now)
    if lane_deaths.limit_config(settings)[0]:
        lane_deaths.say(settings, "lane-limit: would block "
                        f"{what.replace(' blocked until ', ' until ', 1)} - dry run, "
                        "dispatch admitted")
        return None
    if force and str(force).strip():
        lane_deaths.say(settings, f"lane-limit: override, dispatching although {what}; "
                                  f"forced: {' '.join(str(force).split())}")
        return None
    return LaneHold(what)


def hold(agent: str, settings, model: str = "", *, force: str | None = None,
         now: datetime | None = None) -> str | None:
    """None = the launch may proceed. Never raises: an unreadable source must
    never stop the queue."""
    try:
        return _hold(agent, settings, model, force, now)
    except Exception:                                                    # noqa: BLE001
        log.warning("lane-limit: gate failed; admitting %s", agent, exc_info=True)
        return None
