"""Per-install settings schema: the dataclasses agentflow.toml is read into.

Moved verbatim from agentflow_loop.config (Core_Extract, layered migration step
1): ConfigError through Settings, plus PULSE_LEVELS and PANE_KINDS, which sit
between them. Schema only - reading and validating the TOML stays in
agentflow_loop.config, which re-exports every name here.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class ClaudeAccount:
    auth_method: str          # the exact `authMethod` value `claude auth status` prints
    org_id: str
    api_key_env: str = ""


@dataclass(frozen=True)
class DevinAccount:
    team_id: str


@dataclass(frozen=True)
class Limits:
    max_concurrent_agents: int = 1
    max_wakes_per_day: int = 12
    min_free_ram_gb: float = 4.0
    # The smart wake limit: max_wakes_per_day stays the pathological-loop backstop while
    # max_wake_minutes_per_day caps the real resource, headless minutes measured by the
    # [budget] devin usage reader plus the tick's own claude wake ledger
    # (state_dir/wake-minutes.jsonl). wake_reserve_minutes holds back the tail of
    # the pool for non-auto wakes so sanctioned work cannot starve behind Auto_* finds.
    max_wake_minutes_per_day: int = 480
    wake_reserve_minutes: int = 60
    # Smart queue pacing: wakes are admitted from a token bucket that refills at
    # max_wake_minutes_per_day/1440 per minute (scaled by the AIMD rate_factor in
    # state.json) up to wake_burst_minutes capacity; each admitted wake charges a
    # fixed wake_cost_minutes. wake_burst_minutes unset -> a bucket as big as the
    # day, which degenerates to the flat daily cliff. The bucket smooths the shape
    # of the day; the minutes_today counter still owns the hard daily total.
    wake_burst_minutes: int | None = None
    wake_cost_minutes: int = 20
    # wake_pool picks which measured pool the minutes_today hard cap and the
    # reserve compare against: "devin" sums the devin reader's minutes with the
    # claude wake ledger - the pre-selector behaviour, unchanged; "claude" is the
    # wake ledger alone (<state_dir>/wake-minutes.jsonl); "either" lets the
    # tighter of the two pools gate.
    wake_pool: str = "devin"
    # The resource gate's optional extras; unset (0/false) reproduces the RAM-only check.
    max_cpu_pct: float = 0            # >0: skip the tick while sustained CPU load exceeds this
    cpu_sample_seconds: int = 60      # CPU must stay over the ceiling this long to gate
    skip_on_battery: bool = False     # laptop opt-in; the Tower stays on AC
    # The admission gate's smart concurrency (directive_queue_mcp.admission.effective_limit):
    # max_concurrent_agents stays the hard ceiling; these decide how many slots the
    # measured headroom actually supports underneath it.
    agent_ram_gb: float = 1.5            # assumed RSS per running agent; free RAM // this = slots
    agent_cpu_pct: float = 25            # headroom each extra slot must leave under max_cpu_pct
    solo_hours: str = ""                 # "HH:MM-HH:MM" local: 1 slot inside the window
    budget_reserve_minutes: int = 60     # stop NEW admissions when a lane has less left
    # Measured admission costs (Agent_Resource_Tracking): the resource sampler's
    # resource-runs.jsonl ledger replaces the flat guesses above with the p90 of
    # an agent kind's last typical_cost_runs runs once at least
    # typical_cost_min_samples records exist - until then the flat guesses rule,
    # byte-for-byte. sample_interval_s paces the sampler itself.
    typical_cost_runs: int = 20          # rolling window the per-kind p90 covers
    typical_cost_min_samples: int = 5    # samples before measured cost replaces the guess
    sample_interval_s: float = 15        # seconds between resource-sampler readings
    # Provider-limit lane blocks (agentflow_budget.lane_blocks). Dry run records
    # and logs `would block ...`; only Robert turns it off.
    lane_block_dry_run: bool = True
    lane_default_backoff_min: float = 30  # block for a limit whose reset did not parse
    lane_backoff_cap_min: float = 360     # no provider reset blocks longer than this


PULSE_LEVELS = ("liveness", "flow", "attention", "full", "overseer", "controller",
                "cloud", "pipelines", "report")

WAKE_POOLS = ("devin", "claude", "either")


@dataclass(frozen=True)
class Pulse:
    levels: tuple[str, ...] = ("flow",)       # without a [pulse] section: today's 5-minute pulse, plus dispatch

    liveness_minutes: tuple[float, float] = (2, 2)
    flow_minutes: tuple[float, float] = (5, 5)   # the laptop sets [3, 5]
    attention_minutes: tuple[float, float] = (10, 10)
    full_minutes: tuple[float, float] = (30, 30)
    pace: bool = False                        # smart timers (agentflow_loop.pacing): off = fixed intervals
    min_minutes: float = 2                    # paced: never sooner than this
    max_minutes: float = 30                   # paced: back-off ceiling when nothing is in flight


    cloud_minutes: tuple[float, float] = (10, 10)   # `agentflow cloud-watch` beat; opt-in via levels
    pipelines_minutes: tuple[float, float] = (5, 5)  # `agentflow pipeline run` beat; opt-in via levels
    report_minutes: tuple[float, float] = (60, 60)  # daily harness report check; opt-in via levels
    report_hour_local: int = 7                      # the level no-ops before this local hour
    attention_gap_minutes: int = 60          # at most one attention message this often
    overseer_minutes: tuple[float, float] = (15, 30)   # driver watchdog cadence; opt-in via levels
    controller_minutes: tuple[float, float] = (1, 1)   # cheap trigger check; the 10m beat ceiling lives in controller_beat
    overseer_escalate_minutes: float = 5     # the check right after a beat that spawned
    overseer_quiet_minutes: float = 60       # after overseer_quiet_threshold quiet checks in a row
    overseer_quiet_threshold: int = 3
    overseer_max_beats_per_day: int = 40     # hard ceiling, reset at local midnight
    overseer_max_beats_per_hour: int = 6     # keeps escalation from racing to the daily cap
    overseer_prompt: str = "docs/overseer_prompt.md"   # standing triage prompt (repo-relative)
    min_signal_interval_s: int = 60          # multi-instance overseer: one entity signal
                                             # (`agentflow overseer signal`) per entity this
                                             # often; over-limit is a message, never an error
    level_budget_s: dict = field(default_factory=lambda:
        {"liveness": 30, "flow": 90, "attention": 60, "full": 120})
                                           # per-level wall clock: at the budget a level
                                           # stops at the next step boundary; the rest
                                           # resumes on the next pulse (0 = uncapped)
    level_hard_stop_s: dict = field(default_factory=lambda:
        {"liveness": 120, "flow": 300, "attention": 120, "full": 300, "cloud": 120})
                                           # the wall-clock cap on a level that never
                                           # returns: the pulse abandons the worker thread
                                           # and runs the next due level (hard_stop). A
                                           # level not listed (or 0) is never abandoned.
    step_kill_grace_s: int = 30            # after a level/step hard stop, seconds the
                                           # abandoned worker gets to finish before its
                                           # registered child process trees are killed
                                           # (0 = kill immediately; the worker thread
                                           # itself is never killed)
    watch_budget_s: int = 90               # the flow level's watch step: cooperative
                                           # wall-clock budget for one pulse pass. At it,
                                           # watch defers the phases it hasn't reached
                                           # (they resume first next pass, last-known
                                           # state standing in) instead of eating the
                                           # level's hard stop. The step's run bound
                                           # keeps the old 240s as its floor - the
                                           # mandatory phases don't yield (0 = uncapped,
                                           # the pre-budget behavior)
    flow_slices: str = "shadow"            # Flow_Tail_Guarantee: "off" (byte-identical to the
                                           # pre-slice flow) | "shadow" (compute and log what the
                                           # plan WOULD do, change nothing; the default) |
                                           # "prologue" (the cheap tail first, then today's walk)
                                           # | "live" (prologue + per-row slicing; experimental)
    flow_max_orphans: int = 2              # live: abandoned row workers still alive at which no
                                           # further row is admitted this pass
    flow_prologue: bool = True             # live only: false keeps the queue ring's bookkeeping
                                           # sweep unit and skips the prologue
    stale_lock_s: int = 900                # a tick.lock held this long, or by a dead or
                                           # recycled pid, is taken over by the next pulse
    tick_hard_budget_s: int = 2400         # a tick whose step heartbeat has gone silent this
                                           # long is aborted by its own watchdog (0 = off);
                                           # above the 20-min headless budget so a healthy
                                           # run never trips it
    tick_queue_budget_s: int = 600         # the full tick's queue-maintenance wall-clock share;
                                           # rows inside it get measured per-unit deadlines and
                                           # the persistent cursor resumes the rest next pass
    max_tick_age_s: int = 1800             # liveness ends AgentFlow's own tick/pulse
                                           # processes SILENT (no step heartbeat) this long;
                                           # 0 = never reap
    max_tick_total_s: int = 0              # absolute cap on a tick's total age, enforced
                                           # whatever it beats: 0 = 3 x tick_hard_budget_s
                                           # (2 h), off when that is 0 too
    tasks: tuple[str, ...] = ()              # scheduled tasks liveness keeps running
    ports: tuple[tuple[str, int | str], ...] = ()  # (label, port on 127.0.0.1 | "host:port")
    auto_update: bool | str = False          # liveness fast-forwards to the newest release tag
                                           # (true) or to origin/main ("main"), then restarts `tasks`
    push_remotes: tuple[dict, ...] = ()      # extra remotes update pushes queue commits to:
                                           # {"url": ..., "gh_user": ...|None} - a gh_user pushes
                                           # with that account's gh token (spec C3). rfd62794 must
                                           # NOT be listed here: it moves only through
                                           # `agentflow publish` (agentflow_loop.rfd_publish) -
                                           # a leftover entry is a doctor warning


@dataclass(frozen=True)
class Audit:
    enabled: bool = False        # off by default: real headless model calls - an install opts in
    daily_at: str = "08:00"
    repos_per_day: int = 2       # hard cap; bounds cost and queue noise
    model: str = "sonnet"


PANE_KINDS = ("terminal", "chat", "link")


@dataclass(frozen=True)
class Pane:
    name: str          # display name on the /sessions card
    agent: str         # lane key, lowercase
    kind: str          # terminal | chat | link
    url: str           # ttyd sidecar, portal-internal path, or external link


@dataclass(frozen=True)
class Web:
    panes: tuple[Pane, ...] = ()


@dataclass(frozen=True)
class Kill:
    enabled: bool = False        # off by default like [audit]: this ends real processes - opt in
    stalled_minutes: int = 20    # a live run quiet on every evidence leg this long is stalled
    grace_seconds: int = 30      # graceful terminate first, then force-kill after this wait
    kill_order: tuple[str, ...] = ("auto", "web", "generic", "framework")
                                 # pressure triage order: first kind dies first,
                                 # framework/devin-harness work dies last
    cleanup_worktrees: bool = False
                                 # reap a killed run's worktree, sweep orphan
                                 # shells under .worktrees/, prune stale git
                                 # worktree registrations and delete merged
                                 # directive/* branches - opt-in like enabled


@dataclass(frozen=True)
class Context:
    """[context]: the Context_Budget_Directive policy. The numbers are starting
    defaults - smart_size lets the ledger's measured ceilings override them per
    (model, step kind)."""
    session_soft: int = 120000    # the prompt hook's one-line nudge appears past this
    session_hard: int = 180000    # `agentflow decisions` lists a session past this
    subagent_max: int = 60000     # a headless run's context budget -> --max-turns
    beat_max: int = 12000         # a beat's brief must fit under this many tokens
    nudge: bool = True            # the hook's context line; false silences it
    smart_size: bool = False      # ledger-derived ceilings replace the configured ones
    warn_pct: int = 80            # the hook warns past this % of the real window
    soft_pct: int = 60            # the softer band starts at this % of the window
    windows: dict = field(default_factory=dict)
                                 # [context.windows] model prefix -> window tokens,
                                 # the fallback when the sidecar has no real window


@dataclass(frozen=True)
class Settings:
    name: str
    workspace: Path
    state_dir: Path
    approvers: tuple[str, ...]
    protected: frozenset[str]
    claude: ClaudeAccount
    devin: DevinAccount
    notifier: str
    ledger: str
    tick_minutes: int
    quiet_hours: str
    limits: Limits
    claude_cli: str
    devin_cli: str
    memory_triage: bool
    source: Path
    plugin_paths: tuple[Path, ...] = ()
    accounts_required: tuple[str, ...] = ("claude", "devin")
                                                # [accounts] required: the account CLIs the
                                                # accounts-ok gate verifies on this install
                                                # (Accounts_Required_Per_Install)
    backlog_policy_file: Path | None = None
    brief_file_override: Path | None = None
    secrets_file: Path | None = None            # [install] secrets_file: dotenv-style KEY=value file
                                                # holding free-tier model keys - referenced by path,
                                                # never copied into this file or the repo
    exclude_repos: tuple[str, ...] = ()         # [install] exclude_repos: the repos this install may
                                                # never claim/dispatch/approve/requeue/review (Strict
                                                # Pools part 1); absent = nothing excluded
    board_file: Path | None = None           # [board] file: this install's projects.yaml
    board_out: Path | None = None            # [board] out_dir: where STATUS.md / dashboard.html go
    board_daily_at: str = "07:30"            # [board] daily_at: first tick after this runs the daily pass
    board_title: str = "Portfolio status"
    board_publish_repo: Path | None = None   # [board] publish_repo: commit board-summary.json there
    board_remotes: tuple = ()                # [board] remote_summaries: summaries other installs publish
    board_focus_local: tuple = ()            # [board] focus_local: project name(s) this install serves first, on top of the shared focus
    chat: dict = field(default_factory=dict) # [chat]: adapters and one section per adapter (agentflow_chat)
    budget: dict = field(default_factory=dict)  # [budget]: ceilings and sources (agentflow_loop.spend)
    usage: dict = field(default_factory=dict)   # [usage]: genai_prices fills (on by default)
                                                # empty cost from vendored genai-prices data
                                                # (agentflow_budget.genai_prices; false = off)
    ledger_check: dict = field(default_factory=dict)  # [ledger_check]: report-only ledger
                                                # cross-checks (agentflow_loop.ledger_crosscheck;
                                                # enabled = false by default)
    economics: dict = field(default_factory=dict)  # [economics]: claude_monthly_usd /
                                                 # devin_monthly_usd - this install's subscription
                                                 # prices for `agentflow eval economics`'s fully
                                                 # loaded column; absent = "unset", never guessed
    eval: dict = field(default_factory=dict)       # [eval]: share - the fraction of the Devin
                                                 # daily ceilings evals may consume
                                                 # (agentflow_loop.eval_run); absent = 0.10
    evals: dict = field(default_factory=dict)      # [evals]: eval-schedule tables -
                                                 # [evals.daily] the once-a-day provider
                                                 # sweep (agentflow_loop.eval_daily):
                                                 # enabled, start_hour, max_provider_fraction;
                                                 # absent = off
    harness: dict = field(default_factory=dict)  # [harness]: self_work_share_max,
                                                # self_work_window_days (agentflow_loop.self_work)
    config_warnings: tuple = ()     # unknown names with no near match (_validate_strict)
    review: dict = field(default_factory=dict)  # [review]: the tick's deterministic pre-check of Review branches (agentflow_loop.precheck)
    verify_lane: dict = field(default_factory=dict)  # [verify_lane]: the tick's automatic
                                                     # `agentflow verify` on Review branches
                                                     # (agentflow_loop.verify_lane)
    queue: dict = field(default_factory=dict)   # [queue]: delegate/commit_status are read by the
                                                # queue package itself; push_bookkeeping gates the
                                                # full level's bookkeeping sweep (agentflow_loop.bookkeeping)
    delegate: dict = field(default_factory=dict)  # [delegate]: the envelope bounding a delegated
                                                # actor's stamp - parsed and enforced per call by
                                                # directive_queue_mcp.config.delegate_envelope
    identity: dict = field(default_factory=dict)  # [identity]: rotate_days/rotation_overlap_days -
                                                # read by directive_queue_mcp.config/identity
                                                # (Smart_ID_Key_Rotate); permissive like [power]
    publish: dict = field(default_factory=dict) # [publish]: url, remote, gh_user, ssh_command -
                                                # the gated rfd62794 path (agentflow_loop.rfd_publish);
                                                # no url = the tool is off on this install
    pulse: Pulse = field(default_factory=Pulse)  # [pulse]: which check levels the minute pulse runs
    context: Context = field(default_factory=Context)  # [context]: the context-budget policy
                                                       # (agentflow_loop.context)
    audit: Audit = field(default_factory=Audit)  # [audit]: the opt-in daily portfolio audit pass
    kill: Kill = field(default_factory=Kill)     # [kill]: the opt-in evidence-tiered kill sweep
                                                 # (agentflow_loop.kill); enabled, stalled_minutes,
                                                 # grace_seconds, kill_order, cleanup_worktrees
    specialist: str = ""                         # [plugins] specialist: module:Class for the advisory lane
    specialists: dict = field(default_factory=dict)  # [specialists]: enabled + max_per_day for that lane
    agents: dict = field(default_factory=dict)       # [agents]: model lanes for packages/agents
                                                     # (lane name -> model spec); an absent lane
                                                     # disables its specialists - fail closed
    antigravity: dict = field(default_factory=dict)  # [antigravity]: the agy wrapper lane
                                                     # (agentflow_loop.antigravity_run) - agy_bin,
                                                     # model, timeout_s; permissive like [free]
    free: dict = field(default_factory=dict)         # [free]: one TOML table, two lanes that share it -
                                                     # the native free-tier lane (providers, [free.models],
                                                     # [free.limits], agentflow_free.client) and the
                                                     # free-code-agent lane (code_models, aider_bin,
                                                     # agentflow_loop.free_run) - never [agents] free
    opencode: dict = field(default_factory=dict)     # [opencode]: the OpenCode Go agent lane
                                                     # (agentflow_loop.opencode_agent) - cli,
                                                     # allowed_repos, models, max_percent, timeout_s,
                                                     # enabled; permissive like [free], absent = disabled
    allowance: dict = field(default_factory=dict)    # [allowance]: the subagent-allowance curve
                                                     # (agentflow_budget.allowance) - max_total,
                                                     # max_depth, sonnet_max, haiku_max, throttle_at,
                                                     # stop_at, spend_before_reset. Deliberately NOT
                                                     # [agents]: that section already means lane ->
                                                     # model spec for packages/agents specialists.
    collective: dict = field(default_factory=dict)   # [collective]: this install's shared status
                                                     # (agentflow_loop.collective); enabled, label,
                                                     # publish_remotes, peers, stale_minutes,
                                                     # heartbeat_minutes, publish_budget_s
    collective_publish_budget_s: int = 120           # [collective] publish_budget_s, flattened at
                                                     # load: the hard-stop budget around one
                                                     # collective publish inside flow
    propel: dict = field(default_factory=dict)       # [propel]: the roadmap propulsion engine
                                                     # (agentflow_loop.propel); enabled, tiers,
                                                     # priority_repos, max_new_per_day, auto_kinds,
                                                     # check_every_hours, focus_check_hours
    dispatch: dict = field(default_factory=dict)     # [dispatch]: cheap_model - the model slug
                                                     # cheap-lane devin dispatches launch with
                                                     # (directive_queue_mcp reads it directly)
    work_desk: dict = field(default_factory=dict)    # [work_desk]: `agentflow work-desk` - exclude, hands_off,
                                                     # stale_days, [work_desk.themes] repo -> theme
    wip: dict = field(default_factory=dict)          # [wip]: per-repo work-in-progress caps
                                                     # (agentflow_loop.wip) - review_cap,
                                                     # in_progress_cap, blocked_days, min/max_review_cap,
                                                     # review_fast_hours, review_slow_hours,
                                                     # review_cap_min_samples, review_boost_min_samples
                                                     # (+ review_boost_window_hours/max_closes); unset
                                                     # keys use the smart defaults in wip.py, never a
                                                     # schema change
    verify: dict = field(default_factory=dict)       # [verify]: per-repo verify recipes
                                                     # (agentflow_loop.verify.recipe_for) -
                                                     # [verify.recipes.<repo>] setup/build/test
                                                     # command lists, pass_rule, timeout_s and a
                                                     # [verify.recipes.<repo>.timeouts] per-step
                                                     # override table; unset = the flat
                                                     # agentflow.check / default suite path
    janitor: dict = field(default_factory=dict)      # [janitor]: the tick-time reap pass
                                                     # (agentflow_loop.janitor) - enabled,
                                                     # dry_run, [janitor.kinds] per-kind
                                                     # toggles, [janitor.caps]; unset = off
    report: dict = field(default_factory=dict)       # [report]: the daily report's own tuning
                                                     # (agentflow_loop.daily_report) -
                                                     # report_promote_count, stale_blocked_days;
                                                     # deliberately not [wip] - it is the
                                                     # report's knob, not a WIP cap
    power: dict = field(default_factory=dict)        # [power]: default_for_minutes - the expiry
                                                     # a power mode set without --for gets
                                                     # (agentflow_loop.power); 0 = never
    profile: dict = field(default_factory=dict)      # [profile]: the machine resource
                                                     # sampler's section
                                                     # (agentflow_loop.machine_sampler) -
                                                     # enabled, interval_s, max_overhead_pct,
                                                     # gpu + [profile.apps] exe->category;
                                                     # permissive like [power]
    reconcile: dict = field(default_factory=dict)    # [reconcile]: the main-reconcile step's
                                                     # opt-in (agentflow_loop.reconcile) -
                                                     # enabled, dry_run, canonical, mirrors;
                                                     # permissive like [janitor], absent = off
    web: Web = field(default_factory=Web)            # [web]: [[web.pane]] rows - the interactive
                                                     # swarm cards on the portal's /sessions page
    beat_ledger: dict = field(default_factory=dict)  # [beat_ledger]: the overseer beat
                                                     # ledger (agentflow_loop.beat_ledger) -
                                                     # enabled (default true) and
                                                     # retention_days (default 30)
    watchdog_beat: dict = field(default_factory=dict)  # [watchdog_beat]: external heartbeat
                                                     # on each pulse (agentflow_loop.watchdog_beat)
                                                     # - enabled (default false), service, url,
                                                     # token_key, timeout_s
    memory: dict = field(default_factory=dict)       # [memory]: the persistent-memory service
                                                     # (packages/memory) - db, port, bind,
                                                     # layers, sse, mcp, log_file
    memory_sse: str = ""                             # [memory] sse, else http://<bind>:<port>/sse
                                                     # when the section exists; "" = no
                                                     # rfd-memory server in headless MCP configs
    memory_mcp: str = ""                             # [memory] mcp, else http://<bind>:<port>/mcp
                                                     # when the section exists - the Streamable
                                                     # HTTP entry beside the SSE one ("" = none)
    wake: dict = field(default_factory=dict)         # [wake]: the no-model overseer wake
                                                     # watcher (agentflow_loop.wake) - enabled
                                                     # (default true in probe mode; explicit
                                                     # false = old always-RUN gate),
                                                     # probe_budget_s, mail_interval_s,
                                                     # peer_interval_s, fallback_interval_s,
                                                     # max_backoff_s, force_every_min
    beat: dict = field(default_factory=dict)         # [beat]: the sweep's own knobs
                                                     # (agentflow_loop.mail_fold) - mail_fold
                                                     # (default false), mail_fold_dry_run
                                                     # (default true), known_senders
    sessions: dict = field(default_factory=dict)     # [sessions]: the interactive-session
                                                     # ledger's knob (agentflow_loop.session_ledger)
                                                     # - dead_after_min (default 30), the stale-beat
                                                     # bound the confirmed-dead rule needs
    accounts: dict = field(default_factory=dict)     # [accounts] passthrough: the install's
                                                     # agent accounts as raw tables; a
                                                     # <name>.github / <name>.gh_user key is a
                                                     # trusted GitHub verifier login
                                                     # (merge_peer_evidence); absent = off
    judgment: dict = field(default_factory=dict)     # [judgment]: the ask-claude sweep's knobs
                                                     # (pulse_steps/judgment.py) - per_hour (6),
                                                     # timeout_s (600), max_turns (30)
    windows: dict = field(default_factory=dict)      # [windows]: hide_background_consoles (default
                                                     # true on Windows) - agentflow_loop.console_hider
    hardware: dict = field(default_factory=dict)     # [hardware]: the host health sampler
                                                     # (agentflow_loop.hardware_health) - enabled
                                                     # (default true), interval_minutes (60) and the
                                                     # warn/fail thresholds; permissive like [profile]
    rebalance: dict = field(default_factory=dict)    # [rebalance]: the deferred-row
                                                     # re-pool sweep (agentflow_loop.row_rebalancer)
                                                     # - enabled, dry_run, after_minutes, pin;
                                                     # permissive like [janitor], absent = off
    alert_triage: dict = field(default_factory=dict)  # [alert_triage]: the read-only Watchdog
                                                     # triage lane (agentflow_loop.alert_triage,
                                                     # Alert_Triage_P1) - enabled (default true),
                                                     # url, token_key, persist_reads,
                                                     # cooldown_minutes, per_beat, timeouts
    core: dict = field(default_factory=dict)          # [core]: ONE shared section, two readers -
                                                     # agentflow_loop.core_invariants (the P0
                                                     # watchdog: accounts_stale_s,
                                                     # heartbeat_stale_s, watchdog_interval_s,
                                                     # alert/escalation knobs; absent = module
                                                     # defaults) and agentflow_loop.core_up (P3:
                                                     # janitor_lane, verify_lane, runner,
                                                     # watchdog, prewarm, verify_request_max_age_s,
                                                     # layout; unset flags = off). Permissive;
                                                     # each reader .get()s only its own keys
    steward: dict = field(default_factory=dict)       # [steward]: the deterministic
                                                     # steward pass (agentflow_loop.steward) -
                                                     # enabled, repos allowlist, budget_s and
                                                     # <duty>_enabled/<duty>_dry_run flags;
                                                     # permissive, absent = disabled
    watchdog: dict = field(default_factory=dict)      # [watchdog]: the independent watchdog
                                                     # (agentflow_loop.independent_watchdog) -
                                                     # staleness thresholds, alert cadence and
                                                     # the pulse-restart gate; permissive,
                                                     # absent = module defaults
    notify: dict = field(default_factory=dict)        # [notify]: opt-in extra transports teed
                                                     # after [plugins] notifier - [notify.ntfy]
                                                     # (agentflow_loop.notify_ntfy) phone push;
                                                     # absent = off, every notifier unchanged
    reboot: dict = field(default_factory=dict)        # [reboot]: safe reboot + recovery
                                                     # (agentflow_loop.reboot_readiness,
                                                     # recover); every switch default off,
                                                     # absent = report-only by hand

    def _p(self, name: str) -> Path:
        return self.state_dir / name

    inbox = property(lambda self: self._p("inbox"))
    processing = property(lambda self: self._p("processing"))
    done = property(lambda self: self._p("done"))
    outbox = property(lambda self: self._p("outbox"))
    state_file = property(lambda self: self._p("state.json"))
    lock_file = property(lambda self: self._p("tick.lock"))
    log_file = property(lambda self: self._p("agentflow.log"))
    reviews = property(lambda self: self._p("reviews"))
    digest = property(lambda self: self._p("digest.md"))
    ledger_file = property(lambda self: self._p("ledger.jsonl"))
    # The policy file IS the approval for auto-dispatch; an install may keep it in a tracked repo.
    backlog_policy = property(lambda self: self.backlog_policy_file or self._p("backlog_policy.yaml"))
    dispatch_logs = property(lambda self: self._p("dispatch_logs"))
    backlog_state = property(lambda self: self._p("backlog.json"))
    decisions_file = property(lambda self: self._p("decisions.json"))
    decisions_sent = property(lambda self: self._p("decisions.sent"))
    # One shared brief per machine: an install may point at the file its chat side already uses.
    brief_file = property(lambda self: self.brief_file_override or self._p("brief.md"))
    alive_file = property(lambda self: self._p("resident.alive"))
    agent_leases_file = property(lambda self: self._p("agent-leases.json"))
