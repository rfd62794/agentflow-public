"""caps_inventory.py - the cap enumeration for caps_report (split for the
600-line ratchet; `caps_report.inventory` is the public address).

inventory(settings) lists every cap in force: the holds in service.py's
strings, the config ceilings, power modes and priority bands. Value as it
stands today; `source` says where the value came from - the report's whole
point is that the value is reviewable.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

from agentflow_loop.caps_report import Cap


def _toml(settings) -> dict:
    """The raw agentflow.toml, for dataclass-section keys whose presence in the
    file is the only `toml` provenance signal. Unreadable -> {} -> `default`."""
    try:
        return tomllib.loads(Path(settings.source).read_text(encoding="utf-8"))
    except Exception:                                                       # noqa: BLE001
        return {}


def _sect(settings, name: str) -> dict:
    """A passthrough settings section ([wip]/[budget]/...); absent -> {}."""
    raw = getattr(settings, name, None)
    return raw if isinstance(raw, dict) else {}


def _toml_key(raw: dict, section: str, key: str) -> bool:
    sect = raw.get(section)
    return isinstance(sect, dict) and key in sect


def _overlay_now(settings) -> bool:
    """True when a non-normal power mode's overlay is tightening caps right now."""
    try:
        from agentflow_loop import power
        return power.current(settings) != "normal"
    except Exception:                                                       # noqa: BLE001
        return False


def _overlay_fields(settings) -> dict:
    """The active overlay's fields, so a cap tightened by the mode is marked
    power-overlay rather than toml/default. Empty dict = no overlay in force."""
    try:
        from agentflow_loop import power
        ov = power.overlay(settings)
        if power.current(settings) == "normal":
            return {}
        return {f: getattr(ov, f) for f in ov.__dataclass_fields__
                if getattr(ov, f) is not None}
    except Exception:                                                       # noqa: BLE001
        return {}


def _source(*, toml: bool = False, overlay: bool = False, learned: bool = False) -> str:
    if overlay:
        return "power-overlay"
    if toml:
        return "toml"
    if learned:
        return "learned/adjuster"
    return "default"


def inventory(settings) -> list[Cap]:
    """Every cap the queue can hold or refuse a start on, plus the power modes
    and priority bands - with value, source, scope, kind and config path."""
    raw = _toml(settings)
    lim = getattr(settings, "limits", None)
    pul = getattr(settings, "pulse", None)
    aud = getattr(settings, "audit", None)
    wip = _sect(settings, "wip")
    budget = _sect(settings, "budget")
    queue = _sect(settings, "queue")
    delegate = _sect(settings, "delegate")
    allowance = _sect(settings, "allowance")
    harness = _sect(settings, "harness")
    eval_cfg = _sect(settings, "eval")
    review = _sect(settings, "review")
    dispatch = _sect(settings, "dispatch")
    specialists = _sect(settings, "specialists")
    propel = _sect(settings, "propel")
    ovl = _overlay_fields(settings)
    ovl_limits = _overlay_now(settings)
    caps: list[Cap] = []

    def lk(key, default=None):
        return getattr(lim, key, default) if lim is not None else default

    def pk(key, default=None):
        return getattr(pul, key, default) if pul is not None else default

    # --- concurrency: how many may be open at once
    caps.append(Cap(
        "review_pile",
        wip.get("review_cap") if wip.get("review_cap") is not None else
        f"smart {int(wip.get('min_review_cap', 1))}-{int(wip.get('max_review_cap', 6))}",
        _source(toml="review_cap" in wip, learned="review_cap" not in wip),
        "repo", "concurrency", "[wip] review_cap (or the smart adjuster's wip.json)",
        (r"Review pile",), "review_throughput"))
    caps.append(Cap(
        "in_progress",
        wip.get("in_progress_cap") if wip.get("in_progress_cap") is not None else
        "admission effective_limit",
        _source(toml="in_progress_cap" in wip, learned="in_progress_cap" not in wip),
        "repo", "concurrency", "[wip] in_progress_cap (or admission.effective_limit)",
        (r"already runs \d+ directive",), "machine_slots"))
    caps.append(Cap(
        "max_concurrent_agents", lk("max_concurrent_agents"),
        _source(toml=_toml_key(raw, "limits", "max_concurrent_agents"),
                overlay=ovl_limits and "gaming_max_concurrent_agents" in ovl),
        "install", "concurrency", "[limits] max_concurrent_agents",
        (r"agent\(s\) already running \(max_concurrent_agents",
         r"no free slots \(max_concurrent_agents",
         r"cannot verify how many agents"), "machine_slots"))
    caps.append(Cap(
        "ram_slot_price", lk("agent_ram_gb"),
        _source(toml=_toml_key(raw, "limits", "agent_ram_gb"), learned=True),
        "install", "concurrency", "[limits] agent_ram_gb (or the sampler's p90)",
        (r"RAM headroom \d+ slot",), "ram"))
    caps.append(Cap(
        "cpu_slot_price", f"{lk('agent_cpu_pct')}%/agent under {lk('max_cpu_pct')}%",
        _source(toml=_toml_key(raw, "limits", "agent_cpu_pct"),
                overlay=ovl_limits and "gaming_agent_cpu_pct" in ovl, learned=True),
        "install", "concurrency", "[limits] agent_cpu_pct + max_cpu_pct",
        (r"CPU headroom \d+ slot",), "cpu"))
    caps.append(Cap(
        "min_free_ram_gb", lk("min_free_ram_gb"),
        _source(toml=_toml_key(raw, "limits", "min_free_ram_gb"),
                overlay=ovl_limits and "gaming_min_free_ram_gb" in ovl),
        "install", "concurrency", "[limits] min_free_ram_gb",
        (r"free RAM \(floor",), "ram"))
    caps.append(Cap(
        "sustained_cpu_ceiling", lk("max_cpu_pct"),
        _source(toml=_toml_key(raw, "limits", "max_cpu_pct"),
                overlay=ovl_limits and "gaming_max_cpu_pct" in ovl),
        "install", "concurrency", "[limits] max_cpu_pct",
        (r"sustained CPU",), "cpu"))
    caps.append(Cap(
        "solo_hours", lk("solo_hours") or "off",
        _source(toml=_toml_key(raw, "limits", "solo_hours")),
        "install", "concurrency", "[limits] solo_hours",
        (r"solo_hours",), "machine_slots"))
    caps.append(Cap(
        "skip_on_battery", bool(lk("skip_on_battery", False)),
        _source(toml=_toml_key(raw, "limits", "skip_on_battery")),
        "install", "concurrency", "[limits] skip_on_battery",
        (r"on battery",), "power"))
    caps.append(Cap(
        "sonnet_max", allowance.get("sonnet_max", 3),
        _source(toml="sonnet_max" in allowance),
        "agent", "concurrency", "[allowance] sonnet_max",
        (r"sonnet full",), "claude_usage"))
    caps.append(Cap(
        "haiku_max", allowance.get("haiku_max", 4),
        _source(toml="haiku_max" in allowance),
        "agent", "concurrency", "[allowance] haiku_max",
        (r"haiku full",), "claude_usage"))
    caps.append(Cap(
        "claude_max_total",
        f"{allowance.get('max_total', 6)} total / depth {allowance.get('max_depth', 2)}",
        _source(toml="max_total" in allowance or "max_depth" in allowance),
        "agent", "concurrency", "[allowance] max_total + max_depth",
        (r"(sonnet|haiku) full",), "claude_usage"))
    ov = dispatch.get("overlap") if isinstance(dispatch.get("overlap"), dict) else {}
    caps.append(Cap(
        "file_overlap", f"{ov.get('mode', 'hot')} (max {ov.get('max_hold_hours', 12)}h)",
        _source(toml="overlap" in dispatch),
        "repo", "concurrency", "[dispatch.overlap] mode/hot_files/max_hold_hours",
        (r"overlaps \S+ on",), "ordering"))
    caps.append(Cap(
        "review_workers", review.get("max_workers", 1),
        _source(toml="max_workers" in review),
        "install", "concurrency", "[review] max_workers", (), "review_throughput"))

    # --- rate: how often something may start / how much it may spend
    enabled = budget.get("enabled", True)

    def devin_ceil(key, default=None):
        v = budget.get(key, default)
        if not enabled:
            return "off ([budget] enabled=false)"
        if key == "max_runs_per_day" and "max_runs_per_day" in ovl:
            return ovl["max_runs_per_day"]
        return v if v is not None else "uncapped"
    caps.append(Cap(
        "devin_max_runs_per_day", devin_ceil("max_runs_per_day", 50),
        _source(toml="max_runs_per_day" in budget,
                overlay="max_runs_per_day" in ovl,
                learned=bool(_observed(settings))),
        "install", "rate", "[budget] max_runs_per_day (+ observed capacity, power overlay)",
        (r"devin budget paused",), "devin_usage"))
    for key, default in (("max_minutes_per_day", 1500), ("max_runs_per_week", None),
                         ("max_minutes_per_week", None), ("max_credits_per_day", None),
                         ("max_credits_per_week", None)):
        caps.append(Cap(
            f"devin_{key}", devin_ceil(key, default),
            _source(toml=key in budget, learned=bool(_observed(settings))),
            "install", "rate", f"[budget] {key} (+ observed capacity)",
            (r"devin budget paused",), "devin_usage"))
    caps.append(Cap(
        "claude_reserve",
        ovl.get("claude_reserve", budget.get("claude_reserve", 0.7)),
        _source(toml="claude_reserve" in budget, overlay="claude_reserve" in ovl),
        "agent", "rate", "[budget] claude_reserve (+ power overlay)",
        (r"claude budget paused",), "claude_usage"))
    caps.append(Cap(
        "weekly_reserve", budget.get("weekly_reserve", 0.8),
        _source(toml="weekly_reserve" in budget),
        "agent", "rate", "[budget] weekly_reserve",
        (r"claude budget paused",), "claude_usage"))
    caps.append(Cap(
        "opus_ceiling", budget.get("opus_ceiling", 0.6),
        _source(toml="opus_ceiling" in budget),
        "agent", "rate", "[budget] opus_ceiling", (), "claude_usage"))
    caps.append(Cap(
        "devin_quota_reserve",
        budget.get("devin_quota_reserve", 0.8) if enabled else "off",
        _source(toml="devin_quota_reserve" in budget),
        "install", "rate", "[budget] devin_quota_reserve", (), "devin_usage"))
    caps.append(Cap(
        "work_cap_usd", budget.get("work_cap_usd") or "uncapped",
        _source(toml="work_cap_usd" in budget),
        "install", "rate", "[budget] work_cap_usd",
        (r"work_cap_usd",), "usd"))
    caps.append(Cap(
        "actor_budget", _actor_caps(budget),
        _source(toml=bool(_actor_caps(budget) != "uncapped")),
        "agent", "rate", "[budget] devin_budget_usd / [budget.actor.*]",
        (r"actor budget",), "usd"))
    caps.append(Cap(
        "max_child_est_usd", queue.get("max_child_est_usd") or "uncapped",
        _source(toml="max_child_est_usd" in queue),
        "install", "rate", "[queue] max_child_est_usd",
        (r"max_child_est_usd",), "usd"))
    caps.append(Cap(
        "est_usd_cap", "per-directive <!-- est-usd-cap: N --> markers",
        "default", "directive", "rate", "directive body est-usd-cap marker",
        (r"est-usd-cap",), "usd"))
    caps.append(Cap(
        "budget_reserve_minutes", lk("budget_reserve_minutes", 60),
        _source(toml=_toml_key(raw, "limits", "budget_reserve_minutes")),
        "install", "rate", "[limits] budget_reserve_minutes",
        (r"budget reserve",), "devin_usage"))
    caps.append(Cap(
        "self_work_share_max", harness.get("self_work_share_max", 0.2),
        _source(toml="self_work_share_max" in harness),
        "install", "rate", "[harness] self_work_share_max",
        (r"self-work cap",), "self_work"))
    caps.append(Cap(
        "approvals_per_hour", delegate.get("approvals_per_hour") or "unbounded",
        _source(toml="approvals_per_hour" in delegate),
        "install", "rate", "[delegate] approvals_per_hour",
        (r"delegate\.rate_limit", r"approvals in the last hour"), "delegate_rate"))
    caps.append(Cap(
        "overseer_beats", f"{pk('overseer_max_beats_per_day', 40)}/day "
                          f"{pk('overseer_max_beats_per_hour', 6)}/hour",
        _source(toml=_toml_key(raw, "pulse", "overseer_max_beats_per_day")),
        "install", "rate", "[pulse] overseer_max_beats_per_{day,hour}",
        (), "attention"))
    caps.append(Cap(
        "attention_gap_minutes", pk("attention_gap_minutes", 60),
        _source(toml=_toml_key(raw, "pulse", "attention_gap_minutes")),
        "install", "rate", "[pulse] attention_gap_minutes", (), "attention"))
    for key in ("max_wakes_per_day", "max_wake_minutes_per_day",
                "wake_reserve_minutes", "wake_burst_minutes", "wake_cost_minutes"):
        caps.append(Cap(
            key, lk(key),
            _source(toml=_toml_key(raw, "limits", key)),
            "install", "rate", f"[limits] {key}", (), "devin_usage"))
    caps.append(Cap(
        "eval_share", eval_cfg.get("share", 0.10),
        _source(toml="share" in eval_cfg),
        "install", "rate", "[eval] share",
        (r"eval",), "devin_usage"))
    caps.append(Cap(
        "audit_repos_per_day", getattr(aud, "repos_per_day", 2),
        _source(toml=_toml_key(raw, "audit", "repos_per_day")),
        "install", "rate", "[audit] repos_per_day", (), "attention"))
    caps.append(Cap(
        "specialists_max_per_day", specialists.get("max_per_day") or "unbounded",
        _source(toml="max_per_day" in specialists),
        "install", "rate", "[specialists] max_per_day", (), "attention"))
    caps.append(Cap(
        "propel_max_new_per_day", propel.get("max_new_per_day") or "unbounded",
        _source(toml="max_new_per_day" in propel),
        "install", "rate", "[propel] max_new_per_day", (), "attention"))
    caps.append(Cap(
        "auto_approve_per_tick", _auto_approve_cap(),
        "default", "install", "rate", "auto_approve.MAX_PER_TICK",
        (r"refused \d+",), "attention"))
    caps.append(Cap(
        "auto_approve_per_day", queue.get("auto_approve_per_day", 4),
        _source(toml="auto_approve_per_day" in queue),
        "install", "rate", "[queue] auto_approve_per_day",
        (r"auto-approve: rule",), "attention"))
    caps += _policy_caps(settings)

    # --- gates: ordering/eligibility holds, not numbers Robert tunes
    caps.append(Cap(
        "depends_on", "Depends on rows must be Done/merged",
        "default", "directive", "gate", "queue block `Depends on`",
        (r"unmet dependencies", r"dep cycle", r"is Blocked\b", r"not yet merged",
         r"not found", r"was superseded", r"cannot verify merge"), "ordering"))
    caps.append(Cap(
        "focus", _focus_value(settings),
        "default", "install", "gate", "[board] focus (hard/hyper)",
        (r"outside focus",), "focus"))
    caps.append(Cap(
        "agent_type", "catalog preflight of Agent type/Persona rows",
        "default", "directive", "gate", "queue block `Agent type`/`Persona`",
        (r"cannot run here",), "capability"))
    caps.append(Cap(
        "pool_headroom", "a better-placed install takes the row",
        "default", "install", "gate", "collective pool balancing",
        (r"better headroom for this pool",), "pool"))
    caps.append(Cap(
        "sandbox_needs", "the `## Sandbox needs` grant list",
        "default", "directive", "gate", "directive `## Sandbox needs`",
        (r"sandbox needs refused", r"would be refused"), "sandbox"))
    caps.append(Cap(
        "inbox_staging", "Copy/Download staging must succeed",
        "default", "directive", "gate", "directive `## Sandbox needs` staging",
        (r"inbox staging refused",), "staging"))

    # --- power modes and priority bands are entries too
    caps += _mode_caps(settings)
    caps += _band_caps(settings)
    return caps


def _actor_caps(budget: dict) -> str:
    parts = []
    if budget.get("devin_budget_usd") is not None:
        parts.append(f"devin ${float(budget['devin_budget_usd']):,.2f}")
    actors = budget.get("actor")
    if isinstance(actors, dict):
        parts += [f"{name} ${float(spec['usd']):,.2f}"
                  for name, spec in actors.items()
                  if isinstance(spec, dict) and spec.get("usd") is not None]
    return ", ".join(parts) or "uncapped"


def _observed(settings) -> bool:
    try:
        from agentflow_loop import spend
        return bool(spend.observed_capacity(settings))
    except Exception:                                                       # noqa: BLE001
        return False


def _auto_approve_cap() -> int:
    try:
        from agentflow_loop import auto_approve
        return int(auto_approve.MAX_PER_TICK)
    except Exception:                                                       # noqa: BLE001
        return 2


def _policy_caps(settings) -> list[Cap]:
    """The backlog policy file's budget: max_auto_dispatch_per_day,
    min_minutes_between_dispatch, max_open_auto_runs. The policy file IS the
    approval for machine-authored dispatches."""
    caps = []
    try:
        from agentflow_loop import backlog
        path = getattr(settings, "backlog_policy", None) or \
            getattr(settings, "backlog_policy_file", None)
        pol = backlog.load_policy(Path(path)) if path else backlog.Policy()
        source = "default" if (pol.load_error or not path) else "toml"
        caps.append(Cap("max_auto_dispatch_per_day", pol.max_per_day,
                        source, "install", "rate",
                        "backlog_policy budget.max_auto_dispatch_per_day",
                        (), "auto_dispatch"))
        caps.append(Cap("min_minutes_between_dispatch", pol.min_gap_min,
                        source, "install", "rate",
                        "backlog_policy budget.min_minutes_between_dispatch",
                        (), "auto_dispatch"))
        caps.append(Cap("max_open_auto_runs", pol.max_open,
                        source, "install", "concurrency",
                        "backlog_policy budget.max_open_auto_runs",
                        (), "auto_dispatch"))
    except Exception:                                                       # noqa: BLE001
        caps.append(Cap("backlog_policy_budget", "unreadable", "default",
                        "install", "rate", "backlog_policy.yaml budget.*",
                        (), "auto_dispatch"))
    return caps


def _focus_value(settings) -> str:
    try:
        from agentflow_loop import focus_state
        board = focus_state.load_board(settings)
        if board is not None and getattr(board, "focus", None):
            return f"{board.focus} (hard/hyper gates dispatch)"
    except Exception:                                                       # noqa: BLE001
        pass
    return "none set"


def _mode_caps(settings) -> list[Cap]:
    """One entry per known power mode: the overlay's ceilings are the value."""
    try:
        from agentflow_loop import power
        out = []
        for mode in power.known_modes(settings):
            ov = power._OVERLAYS.get(mode)
            source = "default"
            if ov is None:
                spec = power._profiles(settings).get(mode)
                ov = power._profile_overlay(spec) if spec is not None else None
                source = "toml"
            ceilings = _overlay_text(ov) if ov is not None else ""
            out.append(Cap(f"power:{mode}", ceilings or "no overlay",
                           source, "install", "mode", f"power mode {mode}", (),
                           "attention"))
        return out
    except Exception:                                                       # noqa: BLE001
        return []


def _overlay_text(ov) -> str:
    if ov is None:
        return ""
    parts = []
    if ov.levels is not None:
        parts.append("levels=" + ("+".join(ov.levels) if ov.levels else "none"))
    if ov.max_runs_per_day is not None:
        parts.append(f"runs/day={ov.max_runs_per_day}")
    if ov.claude_reserve is not None:
        parts.append(f"claude_reserve={ov.claude_reserve:g}")
    if ov.gaming_max_concurrent_agents is not None:
        parts.append(f"agents<={ov.gaming_max_concurrent_agents}")
    if ov.gaming_min_free_ram_gb is not None:
        parts.append(f"free_ram>={ov.gaming_min_free_ram_gb:g}GB")
    if ov.gaming_max_cpu_pct is not None:
        parts.append(f"cpu<{ov.gaming_max_cpu_pct:g}%")
    if ov.gaming_agent_cpu_pct is not None:
        parts.append(f"agent_cpu>={ov.gaming_agent_cpu_pct:g}%")
    return " ".join(parts)


def _band_caps(settings) -> list[Cap]:
    """One entry per priority band; the derivation rules are the value."""
    try:
        from directive_queue_mcp import priority
        return [Cap(f"band:{b}", "dispatch order within band: most-unblocking, "
                                "then age", "default", "repo", "band",
                    "agentflow_core PRIORITY_BANDS", (), "ordering")
                for b in priority.BANDS]
    except Exception:                                                       # noqa: BLE001
        return []
