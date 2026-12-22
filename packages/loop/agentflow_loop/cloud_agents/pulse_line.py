"""The one-line `cloud:` status (spec 3.4): the overview row and the first
line of `agentflow cloud status`. `?` stands in for any unreadable meter;
` [dry-run]` shows while nothing can be sent, ` [KILLED]` while the kill
file exists.
"""

from __future__ import annotations

from agentflow_loop.cloud_agents import lane
from agentflow_loop.cloud_agents.settings import load


def _pct(value) -> str:
    return f"{value:.0f}%" if isinstance(value, (int, float)) else "?"


def _quota(reading) -> str:
    if not getattr(reading, "available", False):
        return "?/?"
    return f"{_pct(reading.values.get('daily_pct'))}/" \
           f"{_pct(reading.values.get('weekly_pct'))}"


def _window(reading) -> str:
    if not getattr(reading, "available", False):
        return "?"
    wins = [p for p in (reading.values.get("five_hour_pct"),
                        reading.values.get("seven_day_pct")) if p is not None]
    return f"{max(wins):.0f}%" if wins else "?"


def line(settings, seams=None) -> str:
    cfg = load(settings)
    if not cfg.enabled:
        return "cloud: OFF"
    seams = seams or lane.default_seams(settings)
    rows = list(seams.rows() or [])
    now = seams.now()
    devin = (f"devin {lane._live(rows, 'devin')}/{cfg.devin.max_concurrent} live, "
             f"{lane._today(rows, 'devin', now)} today, "
             f"quota {_quota(seams.devin_reading())}")
    claude = (f"claude {lane._live(rows, 'claude')}/{cfg.claude.max_concurrent}, "
              f"window {_window(seams.claude_reading())}")
    out = f"cloud: {devin} | {claude}"
    if cfg.dry_run:
        out += " [dry-run]"
    if seams.kill_file_exists():
        out += " [KILLED]"
    return out


def acu_line(settings, seams=None) -> str | None:
    """`cloud: devin L/C live, N today, acu D/Dc day M/Mc month` - the pilot
    spend line the beat report carries (WP5). None while the lane is off or
    no pilot is configured: the caller renders nothing then."""
    cfg = load(settings)
    if not cfg.enabled or not getattr(getattr(cfg, "pilot", None),
                                      "configured", False):
        return None
    from agentflow_loop.cloud_agents import pilot
    seams = seams or lane.default_seams(settings)
    rows = list(seams.rows() or [])
    now = seams.now()
    cap = cfg.acu_limit()
    sp = pilot.spend(rows, now, session_cap=cap)
    out = (f"cloud: devin {lane._live(rows, 'devin')}/"
           f"{cfg.devin.max_concurrent} live, "
           f"{lane._today(rows, 'devin', now)} today, "
           f"acu {sp.day_acus:g}/{cfg.pilot.max_acu_per_day:g} day "
           f"{sp.month_acus:g}/{cfg.pilot.max_acu_per_month:g} month")
    if cfg.dry_run:
        out += " [dry-run]"
    if seams.kill_file_exists():
        out += " [KILLED]"
    return out
