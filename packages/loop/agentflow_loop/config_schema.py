"""Pydantic models for the core, install-time sections of agentflow.toml. See
docs/superpowers/specs/2026-09-27-boundary-schemas.md. Only the sections config.load()
validates directly via _need() are modeled here - every other section (pulse, board, kill,
chat, budget, review, queue, identity, publish, mailbox, tailnet, orders, memory, web,
plugins, audit, features beyond memory_triage) is a later boundary directive and MUST be
tolerated, not rejected, by CoreConfigDocument's extra="ignore".
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict


class InstallSection(BaseModel):
    """[install]: install name, workspace and state_dir, plus optional backlog_policy,
    brief_file and secrets_file. Other keys are tolerated."""
    model_config = ConfigDict(extra="ignore")   # github_owner, allow_unknown etc. - later directives
    name: str
    workspace: str
    state_dir: str
    backlog_policy: str | None = None
    brief_file: str | None = None
    secrets_file: str | None = None


class ApproversSection(BaseModel):
    """[approvers]: the human approver names under humans."""
    model_config = ConfigDict(extra="ignore")
    humans: tuple[str, ...]


class ClaudeAccountSection(BaseModel):
    """[accounts.claude]: auth_method and org_id, plus api_key_env (default empty)."""
    model_config = ConfigDict(extra="ignore")
    auth_method: str
    org_id: str
    api_key_env: str = ""


class DevinAccountSection(BaseModel):
    """[accounts.devin]: the Devin team_id."""
    model_config = ConfigDict(extra="ignore")
    team_id: str


class AccountsSection(BaseModel):
    """[accounts]: the claude and devin account sections."""
    model_config = ConfigDict(extra="ignore")
    claude: ClaudeAccountSection
    devin: DevinAccountSection


class ReposSection(BaseModel):
    """[repos]: the protected repo names (default empty)."""
    model_config = ConfigDict(extra="ignore")
    protected: tuple[str, ...] = ()


class LimitsSection(BaseModel):
    """[limits]: agent concurrency, daily wake and minute budgets, RAM and CPU thresholds,
    and cost-estimate sampling settings, each with a default."""
    model_config = ConfigDict(extra="ignore")
    max_concurrent_agents: int = 1
    max_wakes_per_day: int = 12
    min_free_ram_gb: float = 4.0
    max_wake_minutes_per_day: int = 480
    wake_reserve_minutes: int = 60
    wake_burst_minutes: int | None = None
    wake_cost_minutes: int = 20
    wake_pool: str = "devin"
    max_cpu_pct: float = 0
    cpu_sample_seconds: int = 60
    skip_on_battery: bool = False
    agent_ram_gb: float = 1.5
    agent_cpu_pct: float = 25
    solo_hours: str = ""
    budget_reserve_minutes: int = 60
    typical_cost_runs: int = 20
    typical_cost_min_samples: int = 5
    sample_interval_s: float = 15


class ScheduleSection(BaseModel):
    """[schedule]: tick_minutes interval and the quiet_hours window."""
    model_config = ConfigDict(extra="ignore")
    tick_minutes: int = 30
    quiet_hours: str = "22:00-07:00"


class CliSection(BaseModel):
    """[cli]: the claude and devin CLI command names."""
    model_config = ConfigDict(extra="ignore")
    claude: str = "claude"
    devin: str | None = None


class FeaturesSection(BaseModel):
    """[features]: feature flags; only memory_triage is modeled here."""
    model_config = ConfigDict(extra="ignore")
    memory_triage: bool = False


class ContextSection(BaseModel):
    """[context]: the Context_Budget_Directive policy (config.Context). Registered
    here so a wrong type is a ConfigError naming the field; extra keys stay
    tolerated - _validate_strict owns the typo-naming layer."""
    model_config = ConfigDict(extra="ignore")
    session_soft: int = 120000
    session_hard: int = 180000
    subagent_max: int = 60000
    beat_max: int = 12000
    nudge: bool = True
    smart_size: bool = False


class VerifySection(BaseModel):
    """[verify]: the suite-shape knobs verify.worker_count and the dispatch
    PYTEST_ADDOPTS seam read (Agent_Resource_Tracking items 6-8). Registered so
    a wrong type is a ConfigError naming the field; the section's other keys
    (recipes, timeouts) stay tolerated under extra="ignore"."""
    model_config = ConfigDict(extra="ignore")
    workers: int | str = "auto"
    min_free_ram_mb: int = 2048
    test_timeout_s: int = 300


class CoreConfigDocument(BaseModel):
    """extra="ignore" at the top level: a real agentflow.toml (see the fixture in
    test_config_schema.py, taken from the live personal-laptop file's shape) has [plugins],
    [board], [chat] and more that this directive does not model. Rejecting them would make
    every real config fail this directive's validation."""
    model_config = ConfigDict(extra="ignore")

    schema_version: int = 1
    install: InstallSection
    approvers: ApproversSection
    accounts: AccountsSection
    repos: ReposSection = ReposSection()
    limits: LimitsSection = LimitsSection()
    schedule: ScheduleSection = ScheduleSection()
    cli: CliSection = CliSection()
    features: FeaturesSection = FeaturesSection()
    context: ContextSection = ContextSection()
    verify: VerifySection = VerifySection()
