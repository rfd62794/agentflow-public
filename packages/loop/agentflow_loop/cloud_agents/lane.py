"""The cloud-agents admission lane: pure gates over injected seams (spec 3.2).

evaluate() answers "may a cloud-<provider> session start right now" the same
way admission.hold answers it for local agents - a hold is not a failure and
running sessions are never touched. Two deliberate differences from the local
gates: every reason is collected (a status screen shows every blocker, not the
first hit), and an unreadable meter HOLDS (fails closed) because a cloud
session spends plan quota or dollars where the local budget gates only spend
machine time.

Nothing here launches, sends or spends anything; the run ledger is read only
through seams.rows(). lane.py imports no queue module.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from types import SimpleNamespace

from agentflow_loop.cloud_agents import meters, pilot as pilot_mod
from agentflow_loop.cloud_agents.settings import kill_path


@dataclass(frozen=True)
class Verdict:
    allow: bool
    dry_run: bool
    reasons: tuple = ()


def _cloud_rows(rows, provider: str) -> list:
    return [r for r in rows if r.get("where") == f"cloud-{provider}"]


def _sessions(rows, provider: str) -> list[list]:
    """Cloud rows grouped into sessions: provider_session_id when a row
    carries one, else the row is its own group. runs.jsonl is append-only, so
    a finished or dead session closes with a SECOND row - same
    provider_session_id, a final_status set - and the group is one session."""
    groups: dict[str, list] = {}
    order: list[str] = []
    for i, row in enumerate(_cloud_rows(rows, provider)):
        key = str(row.get("provider_session_id") or f"_row_{i}")
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(row)
    return [groups[k] for k in order]


def _live(rows, provider: str) -> int:
    """Sessions still open: a session closes when ANY of its rows carries a
    final_status (the closing row shares its provider_session_id)."""
    return sum(1 for s in _sessions(rows, provider)
               if not any(r.get("final_status") for r in s))


def _today(rows, provider: str, now: datetime) -> int:
    """Sessions started today, counted once - an open row and its closing row
    share one provider_session_id, not two sessions."""
    day = now.date()
    n = 0
    for session in _sessions(rows, provider):
        started = []
        for r in session:
            try:
                started.append(
                    datetime.fromisoformat(str(r.get("started"))).date())
            except (TypeError, ValueError):
                continue
        if started and min(started) == day:
            n += 1
    return n


def _devin_gates(caps, values: dict, reserve_pct: int) -> list:
    out = []
    if caps.max_quota_pct <= 0:
        out.append("devin max_quota_pct is 0")
    if not values:
        return out
    daily, weekly = values.get("daily_pct"), values.get("weekly_pct")
    present = [p for p in (daily, weekly) if p is not None]
    if caps.max_quota_pct > 0 and any(p >= caps.max_quota_pct for p in present):
        out.append(f"devin quota {_pct(daily)}/{_pct(weekly)} >= ceiling")
    overage = values.get("overage_usd")
    if not caps.allow_overage and isinstance(overage, (int, float)) and overage > 0:
        out.append("devin overage in use")
    # The same interactive reserve as the Claude gate: headroom Robert's own
    # sessions never give up. reserve_pct lives on [cloud_agents.claude] - the
    # spec's one shared reserve knob.
    if present and 100 - max(present) < reserve_pct:
        out.append("interactive reserve")
    return out


def _claude_gates(caps, values: dict) -> list:
    out = []
    if caps.mode == "":
        out.append("claude cloud mode off")
    if caps.max_window_pct <= 0:
        out.append("claude max_window_pct is 0")
    if not values:
        return out
    windows = [p for p in (values.get("five_hour_pct"), values.get("seven_day_pct"))
               if p is not None]
    if not windows:
        return out
    top = max(windows)
    if caps.max_window_pct > 0 and top >= caps.max_window_pct:
        out.append(f"claude window {top:.0f}% >= ceiling")
    if 100 - top < caps.reserve_pct:
        out.append("interactive reserve")
    return out


def _pilot_gates(caps, rows, now: datetime, session_cap: float) -> list:
    """The Tower pilot's spend reasons (WP3): the ACU day and month caps -
    today's/month's sum plus one more session at its cap would exceed them -
    and max_prs_per_day, one reason each so the status shows every blocker.
    A cap left 0 refuses everything (the example's all-off default)."""
    out = []
    sp = pilot_mod.spend(rows, now, session_cap=session_cap)
    if sp.day_acus + session_cap > caps.max_acu_per_day:
        out.append(f"pilot acu day {sp.day_acus:g}+{session_cap:g} > "
                   f"{caps.max_acu_per_day:g}")
    if sp.month_acus + session_cap > caps.max_acu_per_month:
        out.append(f"pilot acu month {sp.month_acus:g}+{session_cap:g} > "
                   f"{caps.max_acu_per_month:g}")
    if caps.max_prs_per_day <= 0 or sp.sessions_today >= caps.max_prs_per_day:
        out.append(f"pilot prs today {sp.sessions_today}/{caps.max_prs_per_day}")
    return out


def _pct(value) -> str:
    return f"{value:.0f}%" if isinstance(value, (int, float)) else "?"


def evaluate(provider: str, cfg, seams) -> Verdict:
    """All the provider's gate reasons; allow only when none are collected."""
    if provider not in ("devin", "claude"):
        return Verdict(False, bool(cfg.dry_run), (f"unknown provider {provider}",))
    reasons = []
    if seams.kill_file_exists():
        reasons.append("kill file present")
    if not cfg.enabled:
        reasons.append("cloud agents off")
    caps = getattr(cfg, provider)
    rows = list(seams.rows() or [])
    live = _live(rows, provider)
    today = _today(rows, provider, seams.now())
    if caps.max_concurrent <= 0:
        reasons.append(f"{provider} max_concurrent is 0")
    elif live >= caps.max_concurrent:
        reasons.append(f"{provider} live {live}/{caps.max_concurrent}")
    if caps.max_per_day <= 0 or today >= caps.max_per_day:
        reasons.append(f"{provider} daily cap {today}/{caps.max_per_day}")
    try:
        reading = (seams.devin_reading() if provider == "devin"
                   else seams.claude_reading())
    except Exception as exc:                                    # noqa: BLE001
        reading = meters.Reading(False, {}, f"meter raised ({exc})")
    values = reading.values if getattr(reading, "available", False) else {}
    if not getattr(reading, "available", False):
        reasons.append(f"{provider} meter unreadable: "
                       f"{getattr(reading, 'why', 'no reading')}")
    reasons += (_devin_gates(caps, values, cfg.claude.reserve_pct)
                if provider == "devin" else _claude_gates(caps, values))
    if provider == "devin" and getattr(getattr(cfg, "pilot", None),
                                     "configured", False):
        reasons += _pilot_gates(cfg.pilot, rows, seams.now(), cfg.acu_limit())
    return Verdict(allow=not reasons, dry_run=bool(cfg.dry_run),
                   reasons=tuple(reasons))


def fallback_due(held_since, now: datetime, cfg) -> bool:
    """A held cloud row may run local once it has waited fallback_after_min
    (0 = never fall back)."""
    if cfg.fallback_after_min <= 0 or held_since is None:
        return False
    if isinstance(held_since, str):
        try:
            held_since = datetime.fromisoformat(held_since)
        except ValueError:
            return False
    return now - held_since >= timedelta(minutes=cfg.fallback_after_min)


def _read_runs(settings) -> list:
    """Every well-formed runs.jsonl row (D1 adds `where`/`final_status` to
    cloud rows; local rows simply lack them). Missing file -> []."""
    out = []
    try:
        for line in (settings.dispatch_logs / "runs.jsonl") \
                .read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                out.append(row)
    except OSError:
        pass
    return out


def default_seams(settings) -> SimpleNamespace:
    """The real probes: clock, kill file, the run ledger, both meters."""
    def now():
        return datetime.now().astimezone()

    return SimpleNamespace(
        now=now,
        kill_file_exists=lambda: kill_path(settings).is_file(),
        rows=lambda: _read_runs(settings),
        devin_reading=lambda: meters.devin_reading(settings, now()),
        claude_reading=lambda: meters.claude_reading(settings, now()),
    )
