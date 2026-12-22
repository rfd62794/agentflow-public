"""The edge between a dead run and the lane-block store (LIM-2).

docs/directives/Lane_Limit_Detection_And_Backoff_Directive.md. Both death paths
land here: the spawn-window death in service._dispatch (`observe`) and the
death classifier's sweeps (`facts`). It reads the run's log, .exit.json and
runs.jsonl row, asks agentflow_budget.lane_limit whether the death is a
provider limit, and records the lane's block. It never raises, never writes a
queue row and, with `[limits] lane_block_dry_run` on (the default), only
records and logs `would block ...`.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime
from pathlib import Path

from directive_queue_mcp import config, exitwatch, runner

# agentflow_budget and agentflow_loop are imported inside the functions: the
# queue also runs standalone, and every entry point here never raises.

log = logging.getLogger(__name__)

#: Bytes read from the end of a dead run's log; the classifier looks at less.
TAIL_BYTES = 32_000


def load_settings():
    """The install's settings, or None for a queue with no install."""
    try:
        from agentflow_loop import config as loop_config
        return loop_config.load()
    except Exception:                                                    # noqa: BLE001
        return None


def limit_config(settings) -> tuple[bool, float, float]:
    """(dry_run, default_backoff_min, backoff_cap_min). Only a literal
    `lane_block_dry_run = false` leaves dry run."""
    limits = getattr(settings, "limits", None)
    return (getattr(limits, "lane_block_dry_run", True) is not False,
            getattr(limits, "lane_default_backoff_min", 30),
            getattr(limits, "lane_backoff_cap_min", 360))


def state_dir_for(settings) -> Path:
    return Path(getattr(settings, "state_dir", None) or Path(config.DISPATCH_LOG_DIR).parent)


def lane_for(agent: str, model: str | None, settings) -> str | None:
    """The lane an agent running `model` spends; None for an agent with no lane
    here (the native free lane, antigravity, tobor, robert...)."""
    from agentflow_budget import lane_blocks
    if agent in runner.CLAUDE_AGENTS:
        return lane_blocks.lane_name("claude", False)
    if agent not in runner.DEVIN_AGENTS or model is None:
        return None
    from agentflow_loop import devin_meter
    return lane_blocks.lane_name("devin", devin_meter.is_free_model(settings, model))


def _tail(log_path) -> str:
    with open(log_path, "rb") as handle:
        handle.seek(0, os.SEEK_END)
        handle.seek(max(0, handle.tell() - TAIL_BYTES))
        return handle.read().decode("utf-8", "replace").replace("\r\n", "\n")


def _runs() -> list[dict]:
    try:
        text = (Path(config.DISPATCH_LOG_DIR) / "runs.jsonl").read_text(
            encoding="utf-8", errors="replace")
    except OSError:
        return []
    out = []
    for line in text.splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            out.append(record)
    return out


def _row(record: dict) -> tuple[str, str]:
    return str(record.get("repo")).lower(), str(record.get("file")).lower()


def _model_of(record: dict, runs: list[dict]) -> str | None:
    """The run's launch model. A nudge record names none: the same row's last
    dispatch does. None = unknown, so no lane is guessed."""
    if "model" in record:
        return str(record["model"] or "")
    for other in reversed(runs):
        if _row(other) == _row(record) and "model" in other:
            return str(other["model"] or "")
    return None


def _local(stamp) -> datetime | None:
    try:
        return datetime.fromisoformat(str(stamp)).astimezone()
    except (TypeError, ValueError, OverflowError):
        return None


def _death_time(log_path) -> datetime:
    """When the run died: .exit.json's exited_at, else the log's last write."""
    exited = _local((exitwatch.load_exit(log_path) or {}).get("exited_at"))
    return exited or datetime.fromtimestamp(os.path.getmtime(log_path)).astimezone()


def say(settings, line: str) -> None:
    log.warning(line)
    if settings is None:
        return
    try:
        from agentflow_loop.pulse_steps import _log
        _log(settings, line)
    except Exception:                                                    # noqa: BLE001
        pass


def _observe(log_path, agent, model, repo, file, settings) -> dict | None:
    from agentflow_budget import lane_blocks, lane_limit
    died = _death_time(log_path)
    event = lane_limit.classify_spawn_death(_tail(log_path), died,
                                            lane_blocks.MAX_BLOCK_MIN)
    if event is None:
        return None
    settings = settings or load_settings()
    dry_run, default_min, cap_min = limit_config(settings)
    runs = _runs()
    run = next((r for r in reversed(runs) if str(r.get("log")) == str(log_path)), {})
    agent = agent or run.get("agent")
    if model is None and run:
        model = _model_of(run, runs)
    lane = lane_for(agent, model, settings)
    # a devin run quoting Claude's line (or the reverse) is not that provider's limit
    if lane is None or lane.split(":")[0] != event.provider:
        return None
    started = _local(run.get("started"))
    ttl = (died - started).total_seconds() if started and died >= started else None
    today = sum(1 for r in runs
                if str(r.get("started", ""))[:10] == f"{died:%Y-%m-%d}"
                and lane_for(r.get("agent"), r.get("model"), settings) == lane)
    result = lane_blocks.record(
        state_dir_for(settings), lane, event, died, ttl, run=Path(log_path).name,
        runs_today=today, default_min=default_min, cap_min=cap_min)
    where = f"{repo or run.get('repo', '?')}/{file or run.get('file', '?')}"
    if result is None:
        say(settings, f"lane-limit: {lane} limit seen on {where} but the block store "
                      "could not be written; nothing is blocked")
        return {"lane": lane, "recorded": False, "dry_run": dry_run}
    if result["new"] and result["until"] is not None:
        what = lane_blocks.describe(lane, result["until"], result["reset_source"],
                                    datetime.now().astimezone())
        verb = "would block" if dry_run else "blocking"
        tag = " - dry run, nothing is held" if dry_run else ""
        say(settings, f"lane-limit: {verb} {what.replace(' blocked until ', ' until ', 1)}"
                      f"; {where} died on the limit{tag}")
    return {"lane": lane, "recorded": True, "dry_run": dry_run, **result}


def observe(log_path, *, agent: str | None = None, model: str | None = None,
            repo: str = "", file: str = "", settings=None) -> dict | None:
    """Record the dead run's lane block, if its death was a provider limit.
    None when it was not (or could not be told). Never raises."""
    if not log_path or not os.path.isfile(log_path):
        return None
    try:
        return _observe(log_path, agent, model, repo, file, settings)
    except Exception:                                                    # noqa: BLE001
        log.warning("lane-limit: could not read the death in %s", log_path, exc_info=True)
        return None


def facts(log_path, repo: str = "", file: str = "") -> dict:
    """The death classifier's fact. `lane_limit_requeue` is set only for a
    recorded limit death outside dry run - requeueing in dry run, or with the
    block unwritten, would relaunch the row into the wall."""
    seen = observe(log_path, repo=repo, file=file)
    if seen and seen.get("recorded") and not seen.get("dry_run"):
        return {"lane_limit_requeue": True}
    return {}
