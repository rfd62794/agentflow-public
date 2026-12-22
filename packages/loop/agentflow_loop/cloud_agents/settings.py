"""[cloud_agents] settings: the on-demand cloud-agent lane's ceilings.

Off by default, every ceiling 0 - "no sessions allowed" until Robert reads his
Devin plan and turns keys on. A wrong type (a string where a number belongs, a
negative number) loads the safe default and appends a warning; load() never
raises. This module never imports agentflow_loop.config, so config.py may
import it (the _KNOWN_KEYS registration) without a cycle.
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

# The strict-validation key sets config._KNOWN_KEYS splices in. The provider
# sub-tables count as keys of [cloud_agents] itself, exactly like
# "accounts": {"claude", "devin"}.
KNOWN_KEYS = {
    "cloud_agents": {"enabled", "dry_run", "kill_file", "fallback_after_min",
                     "poll_s", "timeout_min", "roles", "max_acu_limit",
                     "devin", "claude", "pilot", "setup"},
    "cloud_agents.devin": {"max_concurrent", "max_per_day", "max_acu_per_session",
                           "max_quota_pct", "allow_overage", "api_key_file"},
    "cloud_agents.claude": {"max_concurrent", "max_per_day", "max_window_pct",
                            "reserve_pct", "mode", "routine_token_files",
                            "max_usd_per_day"},
    "cloud_agents.pilot": {"allowed_repos", "allowed_pr_classes",
                           "max_acu_per_day", "max_acu_per_month",
                           "max_prs_per_day"},
}


@dataclass(frozen=True)
class DevinCaps:
    max_concurrent: int = 0
    max_per_day: int = 0
    max_acu_per_session: int = 0
    max_quota_pct: int = 0
    allow_overage: bool = False
    api_key_file: str = ""          # a PATH to a 0600 key file; the key itself never is


@dataclass(frozen=True)
class ClaudeCaps:
    max_concurrent: int = 0
    max_per_day: int = 0
    max_window_pct: int = 0
    reserve_pct: int = 25           # interactive headroom held for Robert's own sessions
    mode: str = ""                  # "routine" | "managed" | "" (off until D3)
    routine_token_files: dict = field(default_factory=dict)   # name -> PATH; never a token
    max_usd_per_day: float = 0      # managed mode only (D3's gate); 0 = refuse


@dataclass(frozen=True)
class PilotCaps:
    """[cloud_agents.pilot] - the Tower pilot's review-only gate. Present as
    a table = the pilot is configured: every cloud-devin launch must be a
    read-only PR review passing pilot.pilot_gate. Absent = builder flow
    unchanged (the laptop). All defaults refuse."""
    allowed_repos: tuple = ()             # acct/name or bare name; empty = refuse all
    allowed_pr_classes: tuple = ("docs", "tests")
    max_acu_per_day: float = 0            # 0 = refuse
    max_acu_per_month: float = 0          # 0 = refuse
    max_prs_per_day: int = 0              # 0 = refuse
    configured: bool = False              # the [cloud_agents.pilot] table was present


@dataclass(frozen=True)
class CloudSettings:
    enabled: bool = False
    dry_run: bool = True
    kill_file: str = "cloud-agents.off"
    fallback_after_min: int = 30    # a held cloud row may fall back to local; 0 = never
    poll_s: int = 60                # session poll cadence (D1+)
    timeout_min: int = 90           # session timeout (D1+)
    roles: tuple = ("reviewer", "research")
    # the lane-wide per-session ACU ceiling, sent as max_acu_limit;
    # [cloud_agents.devin] max_acu_per_session overrides it when > 0
    max_acu_limit: int = 5
    devin: DevinCaps = field(default_factory=DevinCaps)
    claude: ClaudeCaps = field(default_factory=ClaudeCaps)
    pilot: PilotCaps = field(default_factory=PilotCaps)
    # repo -> setup commands the cloud session may run before testing
    # ([cloud_agents.setup] <Repo> = [...]); a repo not named here gets none.
    setup: dict = field(default_factory=dict)
    warnings: tuple = ()

    def setup_for(self, repo: str) -> tuple:
        return tuple(self.setup.get(repo, ()))

    def acu_limit(self) -> int:
        """The per-session ceiling a create request carries (spec 1.4 step 4):
        devin's explicit per-session cap wins when set, else the lane default."""
        return self.devin.max_acu_per_session or self.max_acu_limit


def _flag(table: dict, key: str, default: bool, warnings: list, where: str) -> bool:
    value = table.get(key, default)
    if isinstance(value, bool):
        return value
    warnings.append(f"{where}.{key} must be true or false; using {str(default).lower()}")
    return default


def _nonneg_int(table: dict, key: str, default: int, warnings: list, where: str) -> int:
    value = table.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or value != int(value) or value < 0:
        warnings.append(f"{where}.{key} must be a whole number >= 0; using {default}")
        return default
    return int(value)


def _nonneg_num(table: dict, key: str, default: float, warnings: list,
                where: str) -> float:
    value = table.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        warnings.append(f"{where}.{key} must be a number >= 0; using {default}")
        return default
    return float(value)


def _string(table: dict, key: str, default: str, warnings: list, where: str) -> str:
    value = table.get(key, default)
    if not isinstance(value, str):
        warnings.append(f"{where}.{key} must be a string; using {default!r}")
        return default
    return value


def _roles(table: dict, default: tuple, warnings: list) -> tuple:
    value = table.get("roles", default)
    if not isinstance(value, (list, tuple)) \
            or not all(isinstance(x, str) and x for x in value):
        warnings.append("[cloud_agents].roles must be a list of role names; "
                        f"using {list(default)}")
        return default
    return tuple(value)


def _string_list(table: dict, key: str, default: tuple, warnings: list,
                 where: str) -> tuple:
    value = table.get(key, default)
    if not isinstance(value, (list, tuple)) \
            or not all(isinstance(x, str) and x for x in value):
        warnings.append(f"{where}.{key} must be a list of strings; "
                        f"using {list(default)}")
        return default
    return tuple(value)


# A drive path (backslash or slash), a drive-relative one (C:x) or a UNC share
# (two leading backslashes): none may reach a cloud prompt.
_WIN_PATH = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:|\\\\[^\s\\]")


def _setup(table: dict, warnings: list) -> dict:
    """[cloud_agents.setup]: repo name -> list of command strings. A bad entry
    is dropped with a warning (it would otherwise widen "install nothing")."""
    value = table.get("setup", {})
    if not isinstance(value, dict):
        warnings.append("[cloud_agents.setup] is not a table; using {}")
        return {}
    out: dict = {}
    for repo, cmds in value.items():
        if not (isinstance(cmds, (list, tuple)) and cmds and all(
                isinstance(c, str) and c.strip() and not _WIN_PATH.search(c)
                for c in cmds)):
            warnings.append(f"[cloud_agents.setup].{repo} must be a non-empty "
                            "list of command strings with no Windows path; ignored")
            continue
        out[str(repo)] = tuple(c.strip() for c in cmds)
    return out


def _token_files(table: dict, warnings: list) -> dict:
    value = table.get("routine_token_files", {})
    if not isinstance(value, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in value.items()):
        warnings.append("cloud_agents.claude.routine_token_files must be a "
                        "name = path table; using {}")
        return {}
    return dict(value)


def load(settings) -> CloudSettings:
    """The [cloud_agents] tables from settings.source's toml, safe defaults and a
    warning per bad value. A missing/unreadable file (or a settings with no
    source) yields the all-off defaults; never raises."""
    warnings: list[str] = []
    raw: dict = {}
    source = getattr(settings, "source", None)
    if source is not None:
        try:
            raw = tomllib.loads(Path(source).read_text(encoding="utf-8"))
        except Exception as exc:                                    # noqa: BLE001
            warnings.append(f"[cloud_agents] config unreadable ({exc}); "
                            "using all-off defaults")
    table = raw.get("cloud_agents", {})
    if not isinstance(table, dict):
        warnings.append("[cloud_agents] is not a table; using all-off defaults")
        table = {}
    devin = table.get("devin", {})
    if not isinstance(devin, dict):
        warnings.append("[cloud_agents.devin] is not a table; using defaults")
        devin = {}
    claude = table.get("claude", {})
    if not isinstance(claude, dict):
        warnings.append("[cloud_agents.claude] is not a table; using defaults")
        claude = {}
    pilot_configured = "pilot" in table
    pilot = table.get("pilot", {})
    if not isinstance(pilot, dict):
        warnings.append("[cloud_agents.pilot] is not a table; using defaults")
        pilot = {}
    return CloudSettings(
        enabled=_flag(table, "enabled", False, warnings, "[cloud_agents]"),
        dry_run=_flag(table, "dry_run", True, warnings, "[cloud_agents]"),
        kill_file=_string(table, "kill_file", "cloud-agents.off",
                          warnings, "[cloud_agents]"),
        fallback_after_min=_nonneg_int(table, "fallback_after_min", 30,
                                       warnings, "[cloud_agents]"),
        poll_s=_nonneg_int(table, "poll_s", 60, warnings, "[cloud_agents]"),
        timeout_min=_nonneg_int(table, "timeout_min", 90, warnings, "[cloud_agents]"),
        max_acu_limit=_nonneg_int(table, "max_acu_limit", 5,
                                  warnings, "[cloud_agents]"),
        roles=_roles(table, CloudSettings().roles, warnings),
        devin=DevinCaps(
            max_concurrent=_nonneg_int(devin, "max_concurrent", 0,
                                       warnings, "[cloud_agents.devin]"),
            max_per_day=_nonneg_int(devin, "max_per_day", 0,
                                    warnings, "[cloud_agents.devin]"),
            max_acu_per_session=_nonneg_int(devin, "max_acu_per_session", 0,
                                            warnings, "[cloud_agents.devin]"),
            max_quota_pct=_nonneg_int(devin, "max_quota_pct", 0,
                                      warnings, "[cloud_agents.devin]"),
            allow_overage=_flag(devin, "allow_overage", False,
                                warnings, "[cloud_agents.devin]"),
            api_key_file=_string(devin, "api_key_file", "",
                                 warnings, "[cloud_agents.devin]"),
        ),
        claude=ClaudeCaps(
            max_concurrent=_nonneg_int(claude, "max_concurrent", 0,
                                       warnings, "[cloud_agents.claude]"),
            max_per_day=_nonneg_int(claude, "max_per_day", 0,
                                    warnings, "[cloud_agents.claude]"),
            max_window_pct=_nonneg_int(claude, "max_window_pct", 0,
                                       warnings, "[cloud_agents.claude]"),
            reserve_pct=_nonneg_int(claude, "reserve_pct", 25,
                                    warnings, "[cloud_agents.claude]"),
            mode=_string(claude, "mode", "", warnings, "[cloud_agents.claude]"),
            routine_token_files=_token_files(claude, warnings),
            max_usd_per_day=_nonneg_num(claude, "max_usd_per_day", 0,
                                        warnings, "[cloud_agents.claude]"),
        ),
        pilot=PilotCaps(
            allowed_repos=_string_list(pilot, "allowed_repos", (),
                                       warnings, "[cloud_agents.pilot]"),
            allowed_pr_classes=_string_list(
                pilot, "allowed_pr_classes", ("docs", "tests"),
                warnings, "[cloud_agents.pilot]"),
            max_acu_per_day=_nonneg_num(pilot, "max_acu_per_day", 0,
                                        warnings, "[cloud_agents.pilot]"),
            max_acu_per_month=_nonneg_num(pilot, "max_acu_per_month", 0,
                                          warnings, "[cloud_agents.pilot]"),
            max_prs_per_day=_nonneg_int(pilot, "max_prs_per_day", 0,
                                        warnings, "[cloud_agents.pilot]"),
            configured=pilot_configured,
        ),
        setup=_setup(table, warnings),
        warnings=tuple(warnings))


def kill_path(settings, cfg: CloudSettings | None = None) -> Path:
    """The kill switch's file: <state_dir>/<kill_file> (an absolute kill_file is
    used as is). `agentflow cloud off` writes it, `cloud on` removes it."""
    cfg = cfg or load(settings)
    path = Path(cfg.kill_file)
    return path if path.is_absolute() else Path(settings.state_dir) / path
