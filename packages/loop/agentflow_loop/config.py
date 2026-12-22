"""Per-install settings, read from agentflow.toml. Identities and knobs only - never secrets."""

from __future__ import annotations

import difflib
import os
import shutil
import tomllib
from datetime import datetime
from pathlib import Path

# The schema (ConfigError through Settings, plus PULSE_LEVELS/PANE_KINDS) lives in
# agentflow_core.domain.config since Core_Extract; re-exported so every
# `from agentflow_loop.config import Settings` (and the loader below) is unchanged.
from agentflow_core.domain.config import (  # noqa: F401
    PANE_KINDS, PULSE_LEVELS, WAKE_POOLS, Audit, ClaudeAccount, ConfigError, Context, DevinAccount, Kill,
    Limits, Pane, Pulse, Settings, Web,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
# Robert, 2026-10-12: no repo is protected by default - [repos] protected in
# agentflow.toml is an opt-in guard, and the built-in floor is gone.
BUILTIN_PROTECTED = frozenset()
from agentflow_loop.cloud_agents.settings import KNOWN_KEYS as _CLOUD_KNOWN_KEYS


def _path(value: str) -> Path:
    return Path(os.path.expandvars(value)).expanduser()


def _need(table: dict, key: str, where: str):
    value = table.get(key)
    if value in (None, "", []):
        raise ConfigError(f"{where}.{key} is required")
    return value


def _as_names(value) -> tuple:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,) if value else ()
    return tuple(str(v) for v in value if v)


def _default_devin_cli() -> str:
    found = shutil.which("devin")
    if found:
        return found
    return str(Path(os.getenv("LOCALAPPDATA", "")) / "devin" / "cli" / "bin" / "devin.exe")


def _pace_flag(pul: dict) -> bool:
    value = pul.get("pace", False)
    if not isinstance(value, bool):
        raise ConfigError("pulse.pace must be true or false")
    return value


def _watch_port(value) -> int | str:
    """A liveness watch: a port on 127.0.0.1, or "host:port" for a server bound elsewhere
    (the mailbox hub on the tailnet IP)."""
    if isinstance(value, str) and ":" in value:
        host, _, port = value.rpartition(":")
        if not host or not port.isdigit():
            raise ValueError(f"pulse.ports: {value!r} is not host:port")
        return f"{host}:{int(port)}"
    return int(value)


def _minutes(table: dict, key: str, default: tuple[float, float]) -> tuple[float, float]:
    """A `*_minutes` value: `n` -> (n, n) or `[lo, hi]` -> (lo, hi); anything else is an error."""
    if key not in table:
        return default
    value = table[key]
    if isinstance(value, bool):
        value = None
    if isinstance(value, (int, float)):
        pair = (float(value), float(value))
    elif isinstance(value, (list, tuple)) and len(value) == 2 and all(
            isinstance(v, (int, float)) and not isinstance(v, bool) for v in value):
        pair = (float(value[0]), float(value[1]))
    else:
        raise ConfigError(f"pulse.{key} must be a number or a [low, high] pair")
    if pair[0] <= 0 or pair[0] > pair[1]:
        raise ConfigError(f"pulse.{key} must be positive with low <= high")
    return pair


def _positive(table: dict, key: str, default, kind=float):
    """A positive `kind` value, or the default when the key is absent."""
    if key not in table:
        return default
    value = table[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0 \
            or (kind is int and value != int(value)):
        raise ConfigError(f"pulse.{key} must be a positive {'integer' if kind is int else 'number'}")
    return kind(value)


def _non_negative_int(table: dict, key: str, default: int) -> int:
    """A whole number >= 0 (0 = off), or the default when the key is absent - for
    the settings whose documented off switch is 0 (max_tick_age_s)."""
    if key not in table:
        return default
    value = table[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0 \
            or value != int(value):
        raise ConfigError(f"pulse.{key} must be a whole number >= 0 (0 = off)")
    return int(value)


def _level_budgets(data, default: dict, key_name: str = "level_budget_s") -> dict:
    """[pulse] per-level seconds overrides (level_budget_s, level_hard_stop_s),
    merged over the defaults. Keys must be real levels; a non-positive value
    switches that level's time box off."""
    out = dict(default)
    if data is None:
        return out
    if not isinstance(data, dict):
        raise ConfigError(f"[pulse] {key_name} must be a table like {{ flow = 90 }}")
    for key, value in data.items():
        if key not in PULSE_LEVELS:
            raise ConfigError(f"[pulse] {key_name} key {key!r} is not a level "
                              f"({', '.join(PULSE_LEVELS)})")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ConfigError(f"[pulse] {key_name} entry {value!r} is not a number of seconds")
        out[key] = float(value)
    return out


def _solo_hours(value) -> str:
    """limits.solo_hours: "HH:MM-HH:MM" local (wrapping windows like "22:00-07:00"
    allowed); "" = never solo. Anything else is a ConfigError - a typo must not
    silently drop the pin."""
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        start_s, end_s = text.split("-", 1)
        start = datetime.strptime(start_s.strip(), "%H:%M")
        end = datetime.strptime(end_s.strip(), "%H:%M")
    except ValueError:
        raise ConfigError(f'limits.solo_hours must be "HH:MM-HH:MM" local, got {text!r}')
    if start == end:
        raise ConfigError(f"limits.solo_hours {text!r} never matches; "
                          "use max_concurrent_agents = 1 for a permanent pin")
    return f"{start:%H:%M}-{end:%H:%M}"


def _wake_pool(value) -> str:
    """limits.wake_pool: devin | claude | either. A typo must not silently fall
    back to devin - a misspelled pool would gate on the wrong resource."""
    text = str(value or "devin").strip().lower()
    if text not in WAKE_POOLS:
        raise ConfigError(f"limits.wake_pool must be one of {list(WAKE_POOLS)}, "
                          f"got {value!r}")
    return text


def _flow_prologue(value) -> bool:
    """A real boolean; the strings "true"/"false" are read as such, never as
    the truthy non-empty string they would otherwise be."""
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("true", "false"):
        return text == "true"
    raise ConfigError("pulse.flow_prologue must be true or false")


def _flow_slices(value) -> str:
    text = str(value).strip().lower()
    if text not in ("off", "shadow", "prologue", "live"):
        raise ConfigError('pulse.flow_slices must be "off", "shadow", "prologue" or "live"')
    return text


def _pulse(pul: dict) -> Pulse:
    default = Pulse()
    levels = pul.get("levels", default.levels)
    if (not isinstance(levels, (list, tuple)) or not all(isinstance(x, str) for x in levels)
            or not set(levels) <= set(PULSE_LEVELS)):
        raise ConfigError(f"pulse.levels must be a subset of {list(PULSE_LEVELS)}")
    tasks = pul.get("tasks", default.tasks)
    if not isinstance(tasks, (list, tuple)) or not all(isinstance(t, str) for t in tasks):
        raise ConfigError("pulse.tasks must be a list of scheduled task names")
    ports = pul.get("ports", {})
    if not isinstance(ports, dict):
        raise ConfigError("pulse.ports must be a table of label = port")
    remotes = pul.get("push_remotes", default.push_remotes)
    if not isinstance(remotes, (list, tuple)):
        raise ConfigError("pulse.push_remotes must be a list of remote URLs or {url, gh_user} tables")
    normalised = []
    for r in remotes:
        if isinstance(r, str):
            normalised.append({"url": r, "gh_user": None})
        elif isinstance(r, dict) and isinstance(r.get("url"), str) \
                and (r.get("gh_user") is None or isinstance(r.get("gh_user"), str)):
            normalised.append({"url": r["url"], "gh_user": r.get("gh_user")})
        else:
            raise ConfigError("pulse.push_remotes entries must be URLs or {url, gh_user} tables")
    try:
        port_pairs = tuple((str(label), _watch_port(port)) for label, port in ports.items())
        gap = int(pul.get("attention_gap_minutes", default.attention_gap_minutes))
        report_hour = int(pul.get("report_hour_local", default.report_hour_local))
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"pulse: {exc}") from exc
    if not 0 <= report_hour <= 23:
        raise ConfigError("pulse.report_hour_local must be an hour of the day (0-23)")
    raw_auto_update = pul.get("auto_update", default.auto_update)
    if raw_auto_update not in (True, False, "main"):
        raise ConfigError('pulse.auto_update must be true, false, or "main"')
    return Pulse(levels=tuple(levels),
                 liveness_minutes=_minutes(pul, "liveness_minutes", default.liveness_minutes),
                 flow_minutes=_minutes(pul, "flow_minutes", default.flow_minutes),
                 attention_minutes=_minutes(pul, "attention_minutes", default.attention_minutes),
                 full_minutes=_minutes(pul, "full_minutes", default.full_minutes),
                 pace=_pace_flag(pul),
                 min_minutes=_positive(pul, "min_minutes", default.min_minutes),
                 max_minutes=_positive(pul, "max_minutes", default.max_minutes),
                 cloud_minutes=_minutes(pul, "cloud_minutes", default.cloud_minutes),
                 pipelines_minutes=_minutes(pul, "pipelines_minutes", default.pipelines_minutes),
                 report_minutes=_minutes(pul, "report_minutes", default.report_minutes),
                 report_hour_local=report_hour,
                 attention_gap_minutes=gap, tasks=tuple(tasks), ports=port_pairs,
                 auto_update=raw_auto_update,
                 overseer_minutes=_minutes(pul, "overseer_minutes", default.overseer_minutes),
                 controller_minutes=_minutes(pul, "controller_minutes", default.controller_minutes),
                 overseer_escalate_minutes=_positive(pul, "overseer_escalate_minutes",
                                                     default.overseer_escalate_minutes),
                 overseer_quiet_minutes=_positive(pul, "overseer_quiet_minutes",
                                                  default.overseer_quiet_minutes),
                 overseer_quiet_threshold=_positive(pul, "overseer_quiet_threshold",
                                                    default.overseer_quiet_threshold, int),
                 overseer_max_beats_per_day=_positive(pul, "overseer_max_beats_per_day",
                                                      default.overseer_max_beats_per_day, int),
                 overseer_max_beats_per_hour=_positive(pul, "overseer_max_beats_per_hour",
                                                       default.overseer_max_beats_per_hour, int),
                 overseer_prompt=str(pul.get("overseer_prompt", default.overseer_prompt)),
                 min_signal_interval_s=_positive(pul, "min_signal_interval_s",
                                                  default.min_signal_interval_s, int),
                 level_budget_s=_level_budgets(pul.get("level_budget_s"),
                                               default.level_budget_s),
                 level_hard_stop_s=_level_budgets(pul.get("level_hard_stop_s"),
                                                  default.level_hard_stop_s,
                                                  key_name="level_hard_stop_s"),
                 step_kill_grace_s=_non_negative_int(pul, "step_kill_grace_s",
                                                      default.step_kill_grace_s),
                 watch_budget_s=_non_negative_int(pul, "watch_budget_s",
                                                  default.watch_budget_s),
                 flow_slices=_flow_slices(pul.get("flow_slices", default.flow_slices)),
                 flow_prologue=_flow_prologue(pul.get("flow_prologue", default.flow_prologue)),
                 flow_max_orphans=_positive(pul, "flow_max_orphans",
                                            default.flow_max_orphans, int),
                 stale_lock_s=_positive(pul, "stale_lock_s", default.stale_lock_s, int),
                 tick_hard_budget_s=_non_negative_int(pul, "tick_hard_budget_s",
                                                      default.tick_hard_budget_s),
                 tick_queue_budget_s=_positive(pul, "tick_queue_budget_s",
                                               default.tick_queue_budget_s, int),
                 max_tick_age_s=_non_negative_int(pul, "max_tick_age_s", default.max_tick_age_s),
                 max_tick_total_s=_non_negative_int(pul, "max_tick_total_s",
                                                    default.max_tick_total_s),
                 push_remotes=tuple(normalised))


def _memory_sse(raw: dict) -> str:
    """The SSE URL headless MCP configs register as `rfd-memory`: [memory] sse when
    given, else http://<bind>:<port>/sse whenever the section exists."""
    if "memory" not in raw:
        return ""
    mem = raw["memory"] if isinstance(raw.get("memory"), dict) else {}
    return str(mem.get("sse")
               or f"http://{mem.get('bind', '127.0.0.1')}:{int(mem.get('port', 8007))}/sse")


def _memory_mcp(raw: dict) -> str:
    """The Streamable HTTP URL headless MCP configs register as `rfd-memory`:
    [memory] mcp when given, else http://<bind>:<port>/mcp whenever the section
    exists (MCP_Compat_1 - the SSE URL above stays the `rfd-memory-sse` entry)."""
    if "memory" not in raw:
        return ""
    mem = raw["memory"] if isinstance(raw.get("memory"), dict) else {}
    return str(mem.get("mcp")
               or f"http://{mem.get('bind', '127.0.0.1')}:{int(mem.get('port', 8007))}/mcp")


def _context(ctx: dict) -> Context:
    """[context]: the Context_Budget_Directive policy - a token ceiling is a positive
    int, nudge/smart_size are bools. A bad type is a ConfigError, like pulse.*."""
    default = Context()
    def pos(key):
        value = ctx.get(key, getattr(default, key))
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ConfigError(f"context.{key} must be a positive integer")
        return value
    def flag(key):
        value = ctx.get(key, getattr(default, key))
        if not isinstance(value, bool):
            raise ConfigError(f"context.{key} must be true or false")
        return value
    def pct(key):
        value = ctx.get(key, getattr(default, key))
        if isinstance(value, bool) or not isinstance(value, int) \
                or not 0 < value <= 100:
            raise ConfigError(f"context.{key} must be an integer in 1..100")
        return value
    windows = ctx.get("windows", default.windows)
    if not isinstance(windows, dict):
        raise ConfigError("context.windows must be a table of model prefix -> tokens")
    for k, v in windows.items():
        if isinstance(v, bool) or not isinstance(v, int) or v <= 0:
            raise ConfigError(f"context.windows.{k} must be a positive integer")
    return Context(session_soft=pos("session_soft"), session_hard=pos("session_hard"),
                   subagent_max=pos("subagent_max"), beat_max=pos("beat_max"),
                   nudge=flag("nudge"), smart_size=flag("smart_size"),
                   warn_pct=pct("warn_pct"), soft_pct=pct("soft_pct"),
                   windows=dict(windows))


def _web(web: dict) -> Web:
    """[web] section: [[web.pane]] tables, one swarm pane each. A pane's url is either
    portal-internal ("/chat") or http(s) - anything else is a config error."""
    panes = web.get("pane", [])
    if not isinstance(panes, (list, tuple)):
        raise ConfigError("web.pane must be a list of tables")
    out = []
    for i, p in enumerate(panes):
        where = f"web.pane[{i}]"
        if not isinstance(p, dict):
            raise ConfigError(f"{where} must be a table")
        for key in ("name", "agent", "kind", "url"):
            if not isinstance(p.get(key), str) or not p[key]:
                raise ConfigError(f"{where}.{key} is required and must be a non-empty string")
        if p["kind"] not in PANE_KINDS:
            raise ConfigError(f"{where}.kind must be one of {list(PANE_KINDS)}")
        if not p["url"].startswith(("http://", "https://", "/")) or p["url"].startswith("//"):
            raise ConfigError(f'{where}.url must start with "http://", "https://" or "/"')
        out.append(Pane(name=p["name"], agent=p["agent"], kind=p["kind"], url=p["url"]))
    return Web(panes=tuple(out))


# Strict validation: an unknown top-level section, or an unknown key inside a
# dataclass-backed section, is a ConfigError naming the nearest match - a typo
# like [limits] mx_wakes_per_day used to drop silently onto the default.
# [install] allow_unknown = true is the escape hatch. The raw-dict sections
# (chat, budget, review, queue, delegate, identity, specialists, agents, free, antigravity,
# opencode, allowance, collective, propel, dispatch, power, wip, verify, janitor, harness,
# economics, eval, evals, usage, ledger_check) stay permissive: their keys are the install's own schema.
_KNOWN_SECTIONS = frozenset({
    "install", "approvers", "accounts", "repos", "plugins", "schedule", "limits",
    "cli", "features", "board", "audit", "kill", "chat", "budget", "review",
    "queue", "delegate", "identity", "pulse", "publish", "specialists", "agents", "free",
    "antigravity", "opencode", "allowance", "repoman_grant",
    "collective", "propel", "dispatch", "power", "profile", "hardware", "web", "mailbox", "tailnet", "wip",
    "verify", "verify_lane", "report", "orders", "memory", "janitor", "harness", "economics",
    "context", "beat_ledger", "wake", "eval", "evals", "reconcile", "beat", "sessions",
    "judgment", "cloud_agents", "windows", "rebalance", "alert_triage", "core",
    "steward", "work_desk", "mcp", "watchdog", "notify", "usage", "reboot",
    "watchdog_beat", "ledger_check",
    # read by directive_queue_mcp.entity_tokens._overseer_config (multi-instance
    # overseer): auth.<functional_role> defaults and actor.<role>.<auth> map -
    # its keys are the install's own role names, so no _KNOWN_KEYS entry
    "overseer",
})

# Exactly the keys load(), _pulse() and _web() read per section (accounts' own
# keys are its sub-tables). Two install keys are accepted though load() never
# reads them: github_owner, which setup.render_toml writes, and allow_unknown,
# the escape hatch itself.
_KNOWN_KEYS = {
    "install": {"name", "workspace", "state_dir", "github_owner", "secrets_file",
                "backlog_policy", "brief_file", "allow_unknown", "discovery_ignore",
                "exclude_repos"},

    # [accounts] is a passthrough (Settings.accounts): sub-table names are the
    # install's own, so only the two required ones get key-level checking.
    "accounts.claude": {"auth_method", "org_id", "api_key_env", "github", "gh_user"},
    "accounts.devin": {"team_id", "github", "gh_user"},

    "approvers": {"humans"},
    "repos": {"protected"},
    "plugins": {"notifier", "ledger", "paths", "specialist"},
    "schedule": {"tick_minutes", "quiet_hours"},
    "limits": {"max_concurrent_agents", "max_wakes_per_day", "min_free_ram_gb",
               "max_wake_minutes_per_day", "wake_reserve_minutes",
               "wake_burst_minutes", "wake_cost_minutes", "wake_pool", "max_cpu_pct",
               "cpu_sample_seconds", "skip_on_battery", "agent_ram_gb",
               "agent_cpu_pct", "solo_hours", "budget_reserve_minutes",
               "typical_cost_runs", "typical_cost_min_samples", "sample_interval_s",
               "lane_block_dry_run", "lane_default_backoff_min", "lane_backoff_cap_min"},
    "cli": {"claude", "devin", "antigravity"},
    "features": {"memory_triage"},
    "board": {"file", "out_dir", "daily_at", "title", "publish_repo",
              "remote_summaries", "focus_local"},
    "audit": {"enabled", "daily_at", "repos_per_day", "model"},
    "kill": {"enabled", "stalled_minutes", "grace_seconds", "kill_order",
             "cleanup_worktrees"},
    "pulse": {"levels", "liveness_minutes", "flow_minutes", "attention_minutes",
              "full_minutes", "cloud_minutes", "pipelines_minutes", "report_minutes",
              "report_hour_local", "attention_gap_minutes", "overseer_minutes",
              "overseer_prompt", "tasks", "ports", "auto_update", "push_remotes",
              # parsed by Pulse.from_toml all along, missing here until 2026-09-24: an
              # install that uncommented one hit "unknown key" under strict validation
              "overseer_escalate_minutes", "overseer_quiet_minutes", "overseer_quiet_threshold",
              "overseer_max_beats_per_day", "overseer_max_beats_per_hour",
              "controller_minutes",
              "level_budget_s", "level_hard_stop_s", "step_kill_grace_s",
              "watch_budget_s", "stale_lock_s",
              "flow_slices", "flow_prologue", "flow_max_orphans",
              "max_tick_age_s", "max_tick_total_s", "tick_hard_budget_s",
              "tick_queue_budget_s",
              "pace", "min_minutes", "max_minutes", "min_signal_interval_s"},
    "review": {"enabled", "checks", "timeout_s", "max_workers"},
    # read directly by directive_queue_mcp.launcher (the queue package stays
    # independent of this loader): the stdio self-refresh switch and timings.
    "mcp": {"self_refresh", "check_interval_s", "drain_timeout_s",
            "handshake_timeout_s"},
    "context": {"session_soft", "session_hard", "subagent_max", "beat_max",
                "nudge", "smart_size"},
    # [verify.heavy_slot] rides the permissive [verify] passthrough; its keys are
    # registered here so a busy_slots typo is named (heavy_test_slot.config_of).
    "verify.heavy_slot": {"enabled", "slots", "timeout_s", "busy_slots",
                          "max_hold_s"},
    "verify_lane": {"enabled", "review", "review_model", "review_harness", "pr_scan",
                    "pr_scan_repos", "repos", "urgent_labels", "urgent_prs"},
    "web": {"pane"},
    # read by agentflow_loop.hardware_health + hardware_profile: the sampler's
    # own keys first (Hardware_Health_Sensors), then the device-profile bundle
    # (Hardware_Device_Profiles) - once a section is listed every key in it is
    # checked, so both phases' spellings are registered.
    "hardware": {"enabled", "interval_minutes", "zone_temp_warn_c",
                 "zone_temp_fail_c", "free_gb_warn", "free_gb_fail",
                 "unexpected_shutdowns_warn_7d",
                 "device_class", "thermal_warn_c", "thermal_hot_c",
                 "thermal_hot_sustain_minutes", "auto_rest", "rest_power_mode",
                 "rest_cooldown_minutes", "battery_health_warn_pct",
                 "require_ac_for_full", "quiet_hours", "max_concurrent_agents",
                 "route_heavy_verify_to_desktops", "disk_free_warn_gb",
                 "disk_free_crit_gb", "gpu_checks", "long_runs_allowed",
                 "rest"},
    # [hardware.rest] - the Alerts_And_Rest opt-in: a held fail asks for the
    # profile's rest_power_mode through the power authority, a held warn
    # halves the agent ceiling, quiet_hours pins it to one. The mode and its
    # cooldown stay on the device profile ([hardware] rest_power_mode /
    # rest_cooldown_minutes) - no second threshold table.
    "hardware.rest": {"enabled", "rest_hours", "quiet_hours",
                      "cooldown_minutes"},
    # read by directive_queue_mcp.mailbox_client (MCP tools, CLI) and `agentflow mailbox serve`
    "mailbox": {"hub_url", "hub_urls", "token_file", "serve_bind", "store", "hello",
                "relay", "relay_repo", "relay_remote", "relay_agents", "strict", "watch", "proxy",
                "keep", "janitor", "manager", "replication", "headless_identity", "headless_actor"},
    # read by agentflow_loop.mailbox_peer_transports / mailbox_sync_health /
    # mailbox_replicate_task (the per-install mesh; Mailbox_Peer_Replication)
    "mailbox.replication": {"enabled", "interval_s", "stale_min", "spool_dir"},
    # read by agentflow_loop.mailbox_janitor (`agentflow mailbox janitor`): the
    # hub-store cleanup's age/cap knobs (Mailbox_Janitor_Directive)
    "mailbox.janitor": {"retention_days", "archive_after_days", "dead_address_days",
                        "actionable_keep_days", "dry_run", "max_prune_per_run"},
    # read by agentflow_loop.mailbox_manager (the wedge verdict + unread
    # backpressure): Mailbox_Manager_Health_Directive
    "mailbox.manager": {"unread_soft", "unread_hard", "outbox_stall_s",
                        "cooldown_s", "recycle"},
    # read by agentflow_loop.tailnet (`agentflow tailnet mint|join`, cloud-watch's minting)
    "tailnet": {"oauth_client", "tag", "expiry_minutes", "socket", "hostname", "up_args",
                "mint_for"},
    # Reserved by the orders spec (docs/orders/); nothing reads it yet - the entry
    # only keeps a copied `[orders]` block out of the unknown-section warnings.
    "orders": {"open_hours_default"},
    # read by agentflow_memory.config_loader.service_config (`agentflow memory serve|import`,
    # the `rfd-memory` headless MCP entry); layers is itself a table of name = description
    "memory": {"db", "port", "bind", "layers", "sse", "mcp", "log_file"},
    # read by agentflow_loop.mail_fold (the beat's routine-mail fold) and
    # agentflow_loop.beat_known (the beat's known-answer judgments)
    "beat": {"mail_fold", "mail_fold_dry_run", "known_senders",
             "known_apply_refusals", "known_apply_refusals_dry_run",
             "known_review_verify", "known_review_verify_dry_run",
             "known_review_send_back", "known_review_send_back_dry_run"},
    # read by agentflow_loop.session_ledger (interactive-session ledger, the
    # confirmed-dead rule's staleness bound)
    "sessions": {"dead_after_min"},
    # read by agentflow_loop.row_rebalancer (the deferred-row re-pool sweep):
    # enabled (default off), dry_run (default on), after_minutes (30), pin
    "rebalance": {"enabled", "dry_run", "after_minutes", "pin"},
    # read by agentflow_loop.pulse_steps.judgment (the ask-claude sweep)
    "judgment": {"per_hour", "timeout_s", "max_turns"},
    # read by agentflow_loop.console_hider.enabled (the background-console hider)
    "windows": {"hide_background_consoles"},
    # read by agentflow_loop.alert_triage (Alert_Triage_P1): the read-only
    # alert-feed triage lane. autofix is phase 2's switch - registered now so an
    # install that sets it early warns instead of erroring on older code.
    "alert_triage": {"enabled", "url", "token_key", "persist_reads",
                     "cooldown_minutes", "per_beat", "low_per_beat", "timeout_s",
                     "fetch_timeout_s", "concurrency", "ssh_zone", "ssh_project",
                     "runbooks_dir", "autofix", "autofix_dry_run",
                     "autofix_per_hour", "autofix_per_day",
                     "autofix_suspend_hours", "fix_timeout_s"},
    # read by agentflow_loop.core_up (`agentflow core up|status|stop`, P3 of the
    # deterministic core): the lane/runner gates the P0-P2 directives name and
    # the deck layout `core up` opens when one is chosen. Registered ahead of
    # the lane code so an install that sets a flag early validates instead of
    # erroring on older code.
    # The section is SHARED with the P0 core-invariants watchdog
    # (agentflow_loop.core_invariants.DEFAULTS), so its knobs are registered
    # here too - otherwise doctor would flag them as unknown keys.
    "core": {"janitor_lane", "verify_lane", "runner", "watchdog", "prewarm",
             "verify_request_max_age_s", "layout",
             "accounts_stale_s", "checkout_stranded_min", "heartbeat_stale_s",
             "session_open_fail_streak", "sig_fail_per_hour", "clock_skew_s",
             "alert_grace_passes", "escalate_every_passes", "watchdog_interval_s",
             "watchdog_kill", "watchdog_kill_dry_run", "watchdog_kill_backoff_s",
             "merge_closes_row"},
    # read by agentflow_loop.independent_watchdog (the Independent_Watchdog
    # directive): the standalone pulse-watcher's staleness thresholds, alert
    # cadence and the one restart gate - permissive, absent = module defaults.
    "watchdog": {"levels_stale_s", "pulse_stale_s", "overseer_stale_s",
                 "dead_row_min", "alert_grace_passes", "escalate_every_passes",
                 "restart_wedge_passes"},
    # read by agentflow_loop.watchdog_beat: the opt-in external heartbeat
    # one POST per pulse run. Its own table so it never collides with the
    # independent watchdog's [watchdog] keys above.
    "watchdog_beat": {"enabled", "service", "url", "token_key", "timeout_s"},
    # read by agentflow_loop.notify_ntfy: the opt-in ntfy phone push teed after
    # [plugins] notifier. [notify] itself holds only transport tables.
    "notify": {"ntfy"},
    # read by agentflow_loop.reboot_readiness / recover (Safe_Reboot_And_Recovery
    # directive): thresholds plus the phase switches, every switch default off.
    "reboot": {"device_profile", "quiet_hours", "warn_seconds", "max_uptime_days",
               "pool_warn_gb", "min_gate_remaining", "retries", "max_reboots_per_day",
               "max_reboots_per_week", "min_uptime_minutes", "reboot_requeues_max",
               "report", "apply_lanes", "apply_reboot", "adapters"},
    "notify.ntfy": {"enabled", "topic_url", "token_secret", "send", "quiet_hours",
                    "max_per_hour", "timeout_s"},
    **_CLOUD_KNOWN_KEYS,      # [cloud_agents] tables: agentflow_loop.cloud_agents
}


_NO_MATCH = "no similar name exists"


def _did_you_mean(key: str, known, section: bool) -> str:
    best = difflib.get_close_matches(key, sorted(known), n=1)
    if not best:
        return _NO_MATCH
    return f"did you mean [{best[0]}]?" if section else f"did you mean '{best[0]}'?"


def _validate_strict(raw: dict) -> list[str]:
    """Raise on a near miss (a typo: `mx_wakes_per_day`); return a warning for a name with
    no near match. That is most often a key a newer main introduced, read by a process still
    running older code: on 2026-09-24 adding `[mailbox] watch` (#159) made a long-running
    queue MCP server refuse the whole config and every tool in that session died (laptop
    relay #61). A newer key must never brick an older process; `agentflow doctor` shows it."""
    warnings: list[str] = []
    for key in raw:
        if key not in _KNOWN_SECTIONS:
            hint = _did_you_mean(key, _KNOWN_SECTIONS, True)
            if hint == _NO_MATCH:
                warnings.append(f"unknown section [{key}] ignored - newer than this code, "
                                "or remove it")
                continue
            raise ConfigError(f"unknown section [{key}] in agentflow.toml; {hint}")
    for section, known in _KNOWN_KEYS.items():
        table = raw
        for part in section.split("."):
            table = table.get(part, {}) if isinstance(table, dict) else {}
        for key in table:
            if key not in known:
                hint = _did_you_mean(key, known, False)
                if hint == _NO_MATCH:
                    warnings.append(f"unknown key '{key}' in [{section}] ignored - newer "
                                    "than this code, or remove it")
                    continue
                raise ConfigError(f"unknown key '{key}' in [{section}]; {hint}")
    return warnings


def _power_profile_warnings(raw: dict) -> list[str]:
    """One warning per [power.profiles.<name>] whose name collides with a built-in
    power mode - the built-in always wins the merged lookup (power.known_modes),
    so the config entry is dead. Not a strict-validation question (a collision is
    ignored on every version, never "a newer key"), so it is not gated by
    [install] allow_unknown. The mode list lives in power.py; the import is lazy
    because power.py imports this module's PULSE_LEVELS at top level."""
    from agentflow_loop import power
    power_raw = raw.get("power")
    profiles = power_raw.get("profiles") if isinstance(power_raw, dict) else None
    if not isinstance(profiles, dict):
        return []
    return [f"[power.profiles.{name}] ignored - {name!r} is a built-in power "
            "mode; rename or remove it"
            for name in sorted(profiles) if name in power.MODES]


def _eval_warnings(raw: dict) -> list[str]:
    """One warning when [eval] share is a value eval_run.parse_share cannot
    read (anything but a number in (0, 1] or "none"): [eval] is permissive
    like [budget], so load() never refuses - the allowance falls back to
    EVAL_SHARE and doctor shows this line (not silent). The parse itself
    lives in eval_run, next to the allowance it feeds; the import is lazy for
    the same reason power.py's is."""
    section = raw.get("eval")
    if not isinstance(section, dict) or "share" not in section:
        return []
    try:
        from agentflow_loop import eval_run
        eval_run.parse_share(section["share"])
    except Exception as exc:                                    # noqa: BLE001
        return [f"{exc} - the eval allowance falls back to 0.10"]
    return []


def _auto_approve_rule_warnings(raw: dict) -> list[str]:
    """One warning when [queue] auto_approve_rules names a rule the catalog
    does not define (Auto_Approve_Rules_Directive): [queue] is permissive, so
    an unknown name is dropped by the sweep rather than refused - doctor's
    `config:` line says so instead of letting a typo silently disable the
    whole list. The catalog lives in approval_rules; the import is lazy for
    the same reason eval_run's is."""
    section = raw.get("queue")
    if not isinstance(section, dict) or "auto_approve_rules" not in section:
        return []
    value = section["auto_approve_rules"]
    if isinstance(value, str):
        value = value.split(",")
    if not isinstance(value, (list, tuple)):
        return []
    from agentflow_loop import approval_rules
    bad = approval_rules.unknown(value)
    if not bad:
        return []
    return [f"[queue] auto_approve_rules names unknown rule(s) "
            f"{', '.join(bad)} - ignored"]


BACKUP_SLOTS = 5    # the live file counts as slot 0; the ring is .bak .. .bak.4


def _bak(path: Path, slot: int) -> Path:
    return path.with_name(path.name + (".bak" if slot == 0 else f".bak.{slot}"))


def backup(path: Path) -> None:
    """Rotate `path` into the bounded backup ring beside it: <name>.bak is the
    newest backup, <name>.bak.4 the oldest survivor; each call shifts the ring
    and the oldest slot's content falls off. Byte copies only - a text
    round-trip is what put a BOM in agentflow.toml on 2026-09-22. No-op when
    `path` does not exist (nothing to back up)."""
    path = Path(path)
    if not path.is_file():
        return
    for slot in range(BACKUP_SLOTS - 1, 0, -1):
        older = _bak(path, slot - 1)
        if older.is_file():
            _bak(path, slot).write_bytes(older.read_bytes())
    _bak(path, 0).write_bytes(path.read_bytes())


def backups(path: Path) -> list[Path]:
    """The backup slots that exist beside `path` (.bak .. .bak.4), newest first."""
    found = [p for p in (_bak(Path(path), s) for s in range(BACKUP_SLOTS)) if p.is_file()]
    return sorted(found, key=lambda p: p.stat().st_mtime, reverse=True)


# --- load()'s per-section readers -------------------------------------------------
# One _read_<section>(raw) per agentflow.toml table Settings consumes: each takes the
# whole parsed doc and returns exactly what load() used to build inline, so a new
# section (or a new key inside one) inserts a line without touching a neighbour's.


def _passthrough(raw: dict, name: str) -> dict:
    """The permissive sections (chat, budget, review, queue, ...): scalars pass
    through untouched, nested tables become plain dicts - their keys are the
    install's own schema, not this file's."""
    return {k: (dict(v) if isinstance(v, dict) else v)
            for k, v in raw.get(name, {}).items()}


def _read_install(raw: dict) -> dict:
    """[install]: the required name/workspace/state_dir - state_dir must sit outside
    both the workspace and this checkout - plus the optional file pointers
    (backlog_policy, brief_file, secrets_file) and the Strict Pools denylist
    (exclude_repos: a list of repo names, absent = nothing excluded)."""
    inst = raw.get("install", {})
    workspace = _path(_need(inst, "workspace", "install"))
    state_dir = _path(_need(inst, "state_dir", "install"))
    for outer in (workspace, REPO_ROOT):
        if state_dir == outer or outer in state_dir.parents:
            raise ConfigError(
                f"install.state_dir must be outside {outer} (runtime state must survive "
                f"a re-clone); got {state_dir} — if this came from a test fixture, check "
                f"for a pytest --basetemp/tmp_path landing inside the checkout")
    excluded = inst.get("exclude_repos", [])
    if not isinstance(excluded, (list, tuple)) \
            or any(not isinstance(v, str) for v in excluded):
        raise ConfigError("install.exclude_repos must be a list of repo names")
    return {
        "name": _need(inst, "name", "install"),
        "workspace": workspace,
        "state_dir": state_dir,
        "backlog_policy_file": _path(inst["backlog_policy"]) if inst.get("backlog_policy") else None,
        "brief_file_override": _path(inst["brief_file"]) if inst.get("brief_file") else None,
        "secrets_file": _path(inst["secrets_file"]) if inst.get("secrets_file") else None,
        "exclude_repos": tuple(v.strip() for v in excluded),
    }


def _read_accounts(raw: dict) -> tuple[ClaudeAccount, DevinAccount]:
    """[accounts.claude] + [accounts.devin]: auth_method = "api_key" additionally
    needs api_key_env naming the variable the key lives in."""
    ca = raw.get("accounts", {}).get("claude", {})
    claude = ClaudeAccount(auth_method=_need(ca, "auth_method", "accounts.claude"),
                           org_id=_need(ca, "org_id", "accounts.claude"),
                           api_key_env=ca.get("api_key_env", ""))
    if claude.auth_method == "api_key" and not claude.api_key_env:
        raise ConfigError("accounts.claude.api_key_env is required when auth_method = \"api_key\"")
    devin = DevinAccount(team_id=_need(raw.get("accounts", {}).get("devin", {}),
                                     "team_id", "accounts.devin"))
    return claude, devin


def _read_approvers(raw: dict) -> tuple:
    return tuple(_need(raw.get("approvers", {}), "humans", "approvers"))


def _read_repos(raw: dict) -> frozenset:
    """[repos] protected - an opt-in list; the key stays recognized, the floor is gone."""
    return BUILTIN_PROTECTED | frozenset(raw.get("repos", {}).get("protected", []))


def _read_plugins(raw: dict) -> dict:
    """[plugins]: notifier/ledger entry points, extra plugin paths, specialist."""
    plugins = raw.get("plugins", {})
    return {
        "notifier": plugins.get("notifier", "agentflow_loop.notify:FileNotifier"),
        "ledger": plugins.get("ledger", "agentflow_loop.ledger:LocalLedger"),
        "paths": tuple(_path(x) for x in plugins.get("paths", [])),
        "specialist": plugins.get("specialist", ""),
    }


def _read_schedule(raw: dict) -> dict:
    sched = raw.get("schedule", {})
    return {"tick_minutes": int(sched.get("tick_minutes", 30)),
            "quiet_hours": sched.get("quiet_hours", "22:00-07:00")}


def _read_limits(raw: dict) -> Limits:
    lim = raw.get("limits", {})
    return Limits(int(lim.get("max_concurrent_agents", 1)),
                  int(lim.get("max_wakes_per_day", 12)),
                  float(lim.get("min_free_ram_gb", 4)),
                  max_wake_minutes_per_day=int(lim.get("max_wake_minutes_per_day", 480)),
                  wake_reserve_minutes=int(lim.get("wake_reserve_minutes", 60)),
                  wake_burst_minutes=(None if lim.get("wake_burst_minutes") is None
                                      else int(lim["wake_burst_minutes"])),
                  wake_cost_minutes=int(lim.get("wake_cost_minutes", 20)),
                  wake_pool=_wake_pool(lim.get("wake_pool", "devin")),
                  max_cpu_pct=float(lim.get("max_cpu_pct", 0)),
                  cpu_sample_seconds=int(lim.get("cpu_sample_seconds", 60)),
                  skip_on_battery=bool(lim.get("skip_on_battery", False)),
                  agent_ram_gb=float(lim.get("agent_ram_gb", 1.5)),
                  agent_cpu_pct=float(lim.get("agent_cpu_pct", 25)),
                  solo_hours=_solo_hours(lim.get("solo_hours", "")),
                  budget_reserve_minutes=int(lim.get("budget_reserve_minutes", 60)),
                  typical_cost_runs=int(lim.get("typical_cost_runs", 20)),
                  typical_cost_min_samples=int(lim.get("typical_cost_min_samples", 5)),
                  sample_interval_s=float(lim.get("sample_interval_s", 15)),
                  # only a literal false leaves dry run: a quoted "false" or 0 does not
                  lane_block_dry_run=lim.get("lane_block_dry_run", True) is not False,
                  lane_default_backoff_min=float(lim.get("lane_default_backoff_min", 30)),
                  lane_backoff_cap_min=float(lim.get("lane_backoff_cap_min", 360)))


def _read_cli(raw: dict) -> dict:
    cli = raw.get("cli", {})
    return {"claude": cli.get("claude", "claude"),
            "devin": cli.get("devin") or _default_devin_cli()}


def _read_features(raw: dict) -> bool:
    return bool(raw.get("features", {}).get("memory_triage", False))


def _read_board(raw: dict) -> dict:
    brd = raw.get("board", {})
    return {
        "file": _path(brd["file"]) if brd.get("file") else None,
        "out": _path(brd["out_dir"]) if brd.get("out_dir") else None,
        "daily_at": str(brd.get("daily_at", "07:30")),
        "title": str(brd.get("title", "Portfolio status")),
        "publish_repo": _path(brd["publish_repo"]) if brd.get("publish_repo") else None,
        "remotes": tuple(dict(r) for r in brd.get("remote_summaries", [])),
        "focus_local": _as_names(brd.get("focus_local")),
    }


def _read_audit(raw: dict) -> Audit:
    aud = raw.get("audit", {})
    return Audit(bool(aud.get("enabled", False)), str(aud.get("daily_at", "08:00")),
                 int(aud.get("repos_per_day", 2)), str(aud.get("model", "sonnet")))


def _read_kill(raw: dict) -> Kill:
    kil = raw.get("kill", {})
    return Kill(bool(kil.get("enabled", False)), int(kil.get("stalled_minutes", 20)),
                int(kil.get("grace_seconds", 30)),
                _as_names(kil.get("kill_order")) or Kill().kill_order,
                bool(kil.get("cleanup_worktrees", False)))


def _read_pulse(raw: dict) -> Pulse:
    return _pulse(raw.get("pulse", {}))


def _read_context(raw: dict) -> Context:
    return _context(raw.get("context", {}))


def _read_web(raw: dict) -> Web:
    return _web(raw.get("web", {}))


def _read_agents(raw: dict) -> dict:
    """[agents] is lane -> spec string, plus the free_pools list that marks
    which specs count as free-pool for the "free" lane (runner.free_specs),
    and the [agents.ladder] table - specialist -> [lanes], cheapest first
    (agentflow_agents.ladder) - kept as a table."""
    def value(v):
        if isinstance(v, dict):
            return {str(k): value(x) for k, x in v.items()}
        if isinstance(v, (list, tuple)):
            return [str(x) for x in v]
        return str(v)
    return {k: value(v) for k, v in raw.get("agents", {}).items()}


# The permissive passthrough sections: one one-line reader each, all delegating to
# _passthrough. [allowance] is a flat curve table (max_total, sonnet_max, ...) - the
# same permissive shape as [budget]/[queue]/[power]: scalars pass through, nested
# tables become dicts.
def _read_chat(raw: dict) -> dict: return _passthrough(raw, "chat")
def _read_budget(raw: dict) -> dict: return _passthrough(raw, "budget")
def _read_harness(raw: dict) -> dict: return _passthrough(raw, "harness")
def _read_economics(raw: dict) -> dict: return _passthrough(raw, "economics")
def _read_eval(raw: dict) -> dict: return _passthrough(raw, "eval")
def _read_evals(raw: dict) -> dict: return _passthrough(raw, "evals")
def _read_review(raw: dict) -> dict: return _passthrough(raw, "review")
def _read_verify_lane(raw: dict) -> dict: return _passthrough(raw, "verify_lane")
def _read_queue(raw: dict) -> dict: return _passthrough(raw, "queue")
def _read_delegate(raw: dict) -> dict: return _passthrough(raw, "delegate")
def _read_identity(raw: dict) -> dict: return _passthrough(raw, "identity")
def _read_power(raw: dict) -> dict: return _passthrough(raw, "power")
def _read_publish(raw: dict) -> dict: return _passthrough(raw, "publish")
def _read_specialists(raw: dict) -> dict: return _passthrough(raw, "specialists")
def _read_free(raw: dict) -> dict: return _passthrough(raw, "free")
def _read_antigravity(raw: dict) -> dict: return _passthrough(raw, "antigravity")
def _read_opencode(raw: dict) -> dict: return _passthrough(raw, "opencode")
def _read_allowance(raw: dict) -> dict: return _passthrough(raw, "allowance")
def _read_collective(raw: dict) -> dict: return _passthrough(raw, "collective")


def _read_collective_publish_budget_s(raw: dict) -> int:
    """[collective] publish_budget_s, flattened onto Settings: a positive int,
    defaulting to the 120s publish hard-stop budget when the key is absent."""
    coll = raw.get("collective", {})
    if not isinstance(coll, dict) or "publish_budget_s" not in coll:
        return 120
    value = coll["publish_budget_s"]
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or value <= 0 or value != int(value):
        raise ConfigError("collective.publish_budget_s must be a positive integer")
    return int(value)


def _read_propel(raw: dict) -> dict: return _passthrough(raw, "propel")
def _read_dispatch(raw: dict) -> dict: return _passthrough(raw, "dispatch")
def _read_wip(raw: dict) -> dict: return _passthrough(raw, "wip")
def _read_usage(raw: dict) -> dict: return _passthrough(raw, "usage")
def _read_ledger_check(raw: dict) -> dict: return _passthrough(raw, "ledger_check")
def _read_work_desk(raw: dict) -> dict: return _passthrough(raw, "work_desk")
def _read_verify(raw: dict) -> dict: return _passthrough(raw, "verify")
def _read_janitor(raw: dict) -> dict: return _passthrough(raw, "janitor")
def _read_report(raw: dict) -> dict: return _passthrough(raw, "report")
def _read_profile(raw: dict) -> dict: return _passthrough(raw, "profile")
def _read_hardware(raw: dict) -> dict: return _passthrough(raw, "hardware")
def _read_beat_ledger(raw: dict) -> dict: return _passthrough(raw, "beat_ledger")
def _read_watchdog_beat(raw: dict) -> dict: return _passthrough(raw, "watchdog_beat")
def _read_memory(raw: dict) -> dict: return _passthrough(raw, "memory")
def _read_wake(raw: dict) -> dict: return _passthrough(raw, "wake")
def _read_reconcile(raw: dict) -> dict: return _passthrough(raw, "reconcile")
def _read_beat(raw: dict) -> dict: return _passthrough(raw, "beat")
def _read_sessions(raw: dict) -> dict: return _passthrough(raw, "sessions")
def _read_judgment(raw: dict) -> dict: return _passthrough(raw, "judgment")
def _read_windows(raw: dict) -> dict: return _passthrough(raw, "windows")
def _read_rebalance(raw: dict) -> dict: return _passthrough(raw, "rebalance")
def _read_alert_triage(raw: dict) -> dict: return _passthrough(raw, "alert_triage")
def _read_core(raw: dict) -> dict: return _passthrough(raw, "core")
def _read_steward(raw: dict) -> dict: return _passthrough(raw, "steward")
def _read_watchdog(raw: dict) -> dict: return _passthrough(raw, "watchdog")
def _read_notify(raw: dict) -> dict: return _passthrough(raw, "notify")
def _read_reboot(raw: dict) -> dict: return _passthrough(raw, "reboot")


def load(path: Path | None = None) -> Settings:
    path = Path(path or os.getenv("AGENTFLOW_CONFIG") or REPO_ROOT / "agentflow.toml")
    if not path.is_file():
        raise ConfigError(f"no config at {path}; copy agentflow.example.toml to agentflow.toml and fill it in")
    # Publish the resolved path: the queue package's per-call readers
    # (directive_queue_mcp.config) and every spawned child (runner.clean_env
    # copies os.environ, and a dispatch worktree carries no agentflow.toml of
    # its own) then resolve the same install this load did. setdefault so an
    # explicit env override still wins.
    os.environ.setdefault("AGENTFLOW_CONFIG", str(path))
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: {exc}") from exc

    # The boundary schema's pre-check (docs/superpowers/specs/2026-09-27-boundary-schemas.md):
    # the eight core sections validate through the Pydantic model before _need() runs, so a
    # type error raises a ConfigError that names the field instead of a bare ValueError.
    # The validated instance is NOT fed into Settings construction below - that code is
    # unchanged; a config valid today produces byte-identical Settings.
    from pydantic import ValidationError
    from agentflow_loop.config_schema import CoreConfigDocument
    try:
        CoreConfigDocument.model_validate(raw)
    except ValidationError as exc:
        first = exc.errors()[0]
        field = ".".join(str(p) for p in first["loc"])
        raise ConfigError(f"{path}: {field}: {first['msg']}") from exc

    inst_raw = raw.get("install", {})
    allow_unknown = bool(inst_raw.get("allow_unknown", False)) if isinstance(inst_raw, dict) else False
    warnings = [] if allow_unknown else _validate_strict(raw)
    warnings += _power_profile_warnings(raw)
    warnings += _eval_warnings(raw)
    warnings += _auto_approve_rule_warnings(raw)

    install = _read_install(raw)
    claude, devin = _read_accounts(raw)
    from agentflow_loop import accounts_required
    required_names = accounts_required.parse_required(raw)
    plugins = _read_plugins(raw)
    schedule = _read_schedule(raw)
    cli = _read_cli(raw)
    board = _read_board(raw)

    return Settings(
        name=install["name"], workspace=install["workspace"], state_dir=install["state_dir"],
        approvers=_read_approvers(raw), protected=_read_repos(raw),
        claude=claude, devin=devin, accounts_required=required_names,
        notifier=plugins["notifier"], ledger=plugins["ledger"],
        tick_minutes=schedule["tick_minutes"], quiet_hours=schedule["quiet_hours"],
        limits=_read_limits(raw),
        claude_cli=cli["claude"], devin_cli=cli["devin"],
        memory_triage=_read_features(raw),
        source=path, config_warnings=tuple(warnings),
        plugin_paths=plugins["paths"],
        backlog_policy_file=install["backlog_policy_file"],
        brief_file_override=install["brief_file_override"],
        secrets_file=install["secrets_file"],
        exclude_repos=install["exclude_repos"],
        board_file=board["file"], board_out=board["out"],
        board_daily_at=board["daily_at"], board_title=board["title"],
        board_publish_repo=board["publish_repo"], board_remotes=board["remotes"],
        board_focus_local=board["focus_local"],
        chat=_read_chat(raw), budget=_read_budget(raw), usage=_read_usage(raw),
        ledger_check=_read_ledger_check(raw),
        economics=_read_economics(raw),
        harness=_read_harness(raw), eval=_read_eval(raw), evals=_read_evals(raw),
        review=_read_review(raw),
        verify_lane=_read_verify_lane(raw),
        queue=_read_queue(raw), delegate=_read_delegate(raw), identity=_read_identity(raw),
        power=_read_power(raw), publish=_read_publish(raw),
        pulse=_read_pulse(raw),
        context=_read_context(raw),
        audit=_read_audit(raw), kill=_read_kill(raw),
        specialist=plugins["specialist"],
        specialists=_read_specialists(raw),
        agents=_read_agents(raw),
        free=_read_free(raw), antigravity=_read_antigravity(raw),
        opencode=_read_opencode(raw),
        allowance=_read_allowance(raw),
        collective=_read_collective(raw),
        collective_publish_budget_s=_read_collective_publish_budget_s(raw),
        propel=_read_propel(raw),
        dispatch=_read_dispatch(raw), wip=_read_wip(raw), work_desk=_read_work_desk(raw), verify=_read_verify(raw),
        janitor=_read_janitor(raw), report=_read_report(raw),
        profile=_read_profile(raw),
        hardware=_read_hardware(raw),
        beat_ledger=_read_beat_ledger(raw),
        watchdog_beat=_read_watchdog_beat(raw),
        web=_read_web(raw), memory=_read_memory(raw),
        reconcile=_read_reconcile(raw),
        memory_sse=_memory_sse(raw), memory_mcp=_memory_mcp(raw),
        wake=_read_wake(raw), beat=_read_beat(raw),
        sessions=_read_sessions(raw), judgment=_read_judgment(raw),
        windows=_read_windows(raw), rebalance=_read_rebalance(raw),
        alert_triage=_read_alert_triage(raw),
        core=_read_core(raw),
        steward=_read_steward(raw),
        watchdog=_read_watchdog(raw),
        notify=_read_notify(raw),
        reboot=_read_reboot(raw),
        accounts=_passthrough(raw, "accounts"),
    )
