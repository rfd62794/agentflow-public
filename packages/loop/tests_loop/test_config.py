import dataclasses
import os
import re
import tomllib
from pathlib import Path

import pytest

from agentflow_loop import config

GOOD = """
[install]
name = "test"
workspace = "{ws}"
state_dir = "{sd}"
[approvers]
humans = ["robert"]
[repos]
protected = ["Extra"]
[accounts.claude]
auth_method = "claude.ai"
org_id = "org-1"
[accounts.devin]
team_id = "team-1"
"""


def write(tmp_path: Path, text: str, ws: Path | None = None, sd: Path | None = None) -> Path:
    ws = ws or tmp_path / "ws"
    sd = sd or tmp_path / "state"
    ws.mkdir(exist_ok=True)
    p = tmp_path / "agentflow.toml"
    p.write_text(text.format(ws=ws.as_posix(), sd=sd.as_posix()), encoding="utf-8")
    return p


def test_loads_a_valid_config(tmp_path):
    s = config.load(write(tmp_path, GOOD))
    assert s.name == "test"
    assert s.approvers == ("robert",)
    assert s.claude.org_id == "org-1" and s.devin.team_id == "team-1"
    assert s.limits.max_concurrent_agents == 1 and s.limits.max_wakes_per_day == 12
    assert s.limits.max_wake_minutes_per_day == 480 and s.limits.wake_reserve_minutes == 60
    assert s.inbox == s.state_dir / "inbox"
    assert s.notifier == "agentflow_loop.notify:FileNotifier"


def test_the_usage_section_is_known_and_defaults_off(tmp_path):
    """[usage] genai_prices opts in to the genai-prices fill; absent = {} (off)."""
    assert config.load(write(tmp_path, GOOD)).usage == {}
    s = config.load(write(tmp_path, GOOD + "\n[usage]\ngenai_prices = true\n"))
    assert s.usage == {"genai_prices": True}
    assert not any("usage" in w for w in s.config_warnings)


def test_reboot_section_keys_are_registered(tmp_path):
    """[reboot] (Safe_Reboot_And_Recovery, phase 0): absent = {} (every switch off);
    every directive key loads without a warning; a typo is flagged."""
    assert config.load(write(tmp_path, GOOD)).reboot == {}
    keys = ("device_profile", "quiet_hours", "warn_seconds", "max_uptime_days",
            "pool_warn_gb", "min_gate_remaining", "retries", "max_reboots_per_day",
            "max_reboots_per_week", "min_uptime_minutes", "reboot_requeues_max",
            "report", "apply_lanes", "apply_reboot", "adapters")
    assert set(keys) <= config._KNOWN_KEYS["reboot"]
    s = config.load(write(tmp_path, GOOD + "\n[reboot]\nreport = true\nretries = 3\n"))
    assert s.reboot == {"report": True, "retries": 3}
    assert not any("reboot" in w for w in s.config_warnings)
    with pytest.raises(config.ConfigError, match=r"unknown key 'reprot' in \[reboot\]"):
        config.load(write(tmp_path, GOOD + "\n[reboot]\nreprot = true\n"))


def test_the_wake_minute_limits_can_be_configured(tmp_path):
    text = GOOD + "\n[limits]\nmax_wake_minutes_per_day = 300\nwake_reserve_minutes = 30\n"
    s = config.load(write(tmp_path, text))
    assert s.limits.max_wake_minutes_per_day == 300 and s.limits.wake_reserve_minutes == 30


def test_the_pacing_limits_default_to_the_opt_out(tmp_path):
    s = config.load(write(tmp_path, GOOD))
    assert s.limits.wake_burst_minutes is None and s.limits.wake_cost_minutes == 20


def test_the_pacing_limits_can_be_configured(tmp_path):
    text = GOOD + "\n[limits]\nwake_burst_minutes = 180\nwake_cost_minutes = 15\n"
    s = config.load(write(tmp_path, text))
    assert s.limits.wake_burst_minutes == 180 and s.limits.wake_cost_minutes == 15


def test_the_wake_pool_defaults_to_devin(tmp_path):
    assert config.load(write(tmp_path, GOOD)).limits.wake_pool == "devin"


@pytest.mark.parametrize("pool", ["claude", "either"])
def test_the_wake_pool_can_be_configured(tmp_path, pool):
    text = GOOD + f'\n[limits]\nwake_pool = "{pool}"\n'
    assert config.load(write(tmp_path, text)).limits.wake_pool == pool


def test_a_bad_wake_pool_is_a_config_error(tmp_path):
    with pytest.raises(config.ConfigError, match="wake_pool"):
        config.load(write(tmp_path, GOOD + '\n[limits]\nwake_pool = "both"\n'))


def test_the_admission_slot_keys_default(tmp_path):
    s = config.load(write(tmp_path, GOOD))
    assert s.limits.agent_ram_gb == 1.5 and s.limits.agent_cpu_pct == 25
    assert s.limits.solo_hours == "" and s.limits.budget_reserve_minutes == 60


def test_the_admission_slot_keys_can_be_configured(tmp_path):
    text = GOOD + ('\n[limits]\nagent_ram_gb = 4\nagent_cpu_pct = 30\n'
                   'solo_hours = "09:00-17:00"\nbudget_reserve_minutes = 90\n')
    s = config.load(write(tmp_path, text))
    assert s.limits.agent_ram_gb == 4.0 and s.limits.agent_cpu_pct == 30
    assert s.limits.solo_hours == "09:00-17:00" and s.limits.budget_reserve_minutes == 90


@pytest.mark.parametrize("value", ['"9-5"', '"nine to five"', '"09:00"',
                                   '"09:00-17:00-22:00"', '"00:00-00:00"'])
def test_bad_solo_hours_are_config_errors(tmp_path, value):
    with pytest.raises(config.ConfigError, match="solo_hours"):
        config.load(write(tmp_path, GOOD + f"\n[limits]\nsolo_hours = {value}\n"))


def test_board_focus_local_accepts_a_name_or_a_list(tmp_path):
    assert config.load(write(tmp_path, GOOD)).board_focus_local == ()
    one = GOOD + '\n[board]\nfocus_local = "external"\n'
    assert config.load(write(tmp_path, one)).board_focus_local == ("external",)
    many = GOOD + '\n[board]\nfocus_local = ["external", "Ops"]\n'
    assert config.load(write(tmp_path, many)).board_focus_local == ("external", "Ops")


def test_default_protected_set_is_empty(tmp_path):
    """Robert, 2026-10-12: no repo is protected by default - [repos] protected is
    an opt-in list; an absent key or `protected = []` both mean the empty set."""
    bare = GOOD.replace('[repos]\nprotected = ["Extra"]\n', "")
    assert config.load(write(tmp_path, bare)).protected == frozenset()
    empty = GOOD.replace('"Extra"', "")
    assert config.load(write(tmp_path, empty)).protected == frozenset()
    s = config.load(write(tmp_path, GOOD))
    assert s.protected == {"Extra"}


def test_explicit_protected_repo_is_still_refused(tmp_path):
    """`protected = ["Foo"]` still lands in the set every refusal path consults -
    here the directive linter's protected-repo check fires on it."""
    s = config.load(write(tmp_path, GOOD.replace('"Extra"', '"Foo"')))
    assert s.protected == {"Foo"}
    from types import SimpleNamespace
    from agentflow_loop import directive_lint
    ws = tmp_path / "ws"
    (ws / "Foo" / "docs" / "directives").mkdir(parents=True)
    d = ws / "Foo" / "docs" / "directives" / "D.md"
    d.write_text("# x\n", encoding="utf-8")
    seams = SimpleNamespace(
        gates=SimpleNamespace(read_state=lambda p: None,
                              default_branch=lambda r: "main",
                              merged=lambda *a: False),
        git=lambda r, *a: (0, ""), read_state=lambda p: None,
        read_text=lambda p: None,
        directive_files=lambda w, protected: [d])
    result = directive_lint.lint(d, workspace_root=ws, repo="Foo",
                               seams=seams, protected=s.protected)
    assert any(f.code == "protected-repo" for f in result.errors)


def test_old_toml_with_protected_key_loads(tmp_path):
    """A pre-2026-10-12 toml that names the old built-ins keeps working - the key
    is still recognized, it just stops being a floor."""
    text = GOOD.replace('"Extra"', '"ProtectedApp", "ProtectedLists"')
    s = config.load(write(tmp_path, text))
    assert s.protected == {"ProtectedApp", "ProtectedLists"}


def test_missing_file_names_the_example(tmp_path):
    with pytest.raises(config.ConfigError, match="agentflow.example.toml"):
        config.load(tmp_path / "nope.toml")


@pytest.mark.parametrize("drop", ['org_id = "org-1"', 'team_id = "team-1"', 'humans = ["robert"]'])
def test_required_keys(tmp_path, drop):
    with pytest.raises(config.ConfigError):
        config.load(write(tmp_path, GOOD.replace(drop, "")))


def test_state_dir_inside_workspace_is_refused(tmp_path):
    ws = tmp_path / "ws"
    with pytest.raises(config.ConfigError, match="outside"):
        config.load(write(tmp_path, GOOD, ws=ws, sd=ws / "state"))


def test_state_dir_inside_workspace_error_names_the_offending_path(tmp_path):
    """The guard's message names the state_dir it refused, not just the outer
    boundary - so a state_dir that turns out to be a pytest --basetemp left inside
    the checkout (Small_Fixes_3, 2026-09-26) is recognizable at a glance instead of
    needing a repro."""
    ws = tmp_path / "ws"
    sd = ws / "state"
    with pytest.raises(config.ConfigError, match=re.escape(str(sd))):
        config.load(write(tmp_path, GOOD, ws=ws, sd=sd))


def test_state_dir_under_a_pytest_basetemp_outside_the_checkout_loads_fine(tmp_path):
    """A state_dir nested under a pytest basetemp is fine as long as that basetemp
    itself sits outside the workspace and the repo checkout - the guard only
    refuses a state_dir *inside* one of those, never a state_dir's own nesting
    depth. Regression for the dispatch fix that moves a dispatched run's pytest
    basetemp to <state_dir>/pt/<10-hex>: that dir must never itself trip this
    guard."""
    basetemp_like = tmp_path / "pt" / "a1b2c3d4e5"
    sd = basetemp_like / "state"
    s = config.load(write(tmp_path, GOOD, sd=sd))
    assert s.state_dir == sd


def test_api_key_mode_needs_the_variable_name(tmp_path):
    text = GOOD.replace('auth_method = "claude.ai"', 'auth_method = "api_key"')
    with pytest.raises(config.ConfigError, match="api_key_env"):
        config.load(write(tmp_path, text))


def test_env_vars_in_paths_are_expanded(tmp_path, monkeypatch):
    monkeypatch.setenv("AF_TEST_ROOT", str(tmp_path / "expanded"))
    # os.path.expandvars speaks the platform's syntax: %VAR% on Windows, $VAR on POSIX.
    ref = "%AF_TEST_ROOT%" if os.name == "nt" else "${AF_TEST_ROOT}"
    p = write(tmp_path, GOOD)
    p.write_text(p.read_text(encoding="utf-8").replace(
        (tmp_path / "state").as_posix(), f"{ref}/state"), encoding="utf-8")
    assert config.load(p).state_dir == tmp_path / "expanded" / "state"


def test_agentflow_config_env_var_selects_the_file(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(write(tmp_path, GOOD)))
    assert config.load().name == "test"


def test_load_publishes_the_resolved_path_for_env_less_readers(tmp_path, monkeypatch):
    """The queue package's per-call readers and every spawned child resolve
    AGENTFLOW_CONFIG - load() exports the path it resolved so they all see the
    same install (runner.clean_env copies os.environ, and a dispatch worktree
    carries no agentflow.toml of its own)."""
    p = write(tmp_path, GOOD)
    monkeypatch.delenv("AGENTFLOW_CONFIG")
    assert config.load(p).name == "test"
    assert os.environ["AGENTFLOW_CONFIG"] == str(p)


def test_load_never_overrides_an_explicit_env_var(tmp_path, monkeypatch):
    """setdefault only: an explicit AGENTFLOW_CONFIG wins over the path load()
    was handed - the env var is how a caller pins a different install."""
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(tmp_path / "elsewhere.toml"))
    assert config.load(write(tmp_path, GOOD)).name == "test"
    assert os.environ["AGENTFLOW_CONFIG"] == str(tmp_path / "elsewhere.toml")


def test_backlog_policy_path_can_be_named(tmp_path):
    policy = tmp_path / "elsewhere" / "backlog_policy.yaml"
    text = GOOD.replace('state_dir = "{sd}"', 'state_dir = "{sd}"\nbacklog_policy = "' + policy.as_posix() + '"')
    assert config.load(write(tmp_path, text)).backlog_policy == policy


def test_backlog_policy_defaults_to_the_state_dir(tmp_path):
    s = config.load(write(tmp_path, GOOD))
    assert s.backlog_policy == s.state_dir / "backlog_policy.yaml"


def test_dispatch_logs_live_in_the_state_dir(tmp_path):
    s = config.load(write(tmp_path, GOOD))
    assert s.dispatch_logs == s.state_dir / "dispatch_logs"


def test_plugin_paths_are_read(tmp_path):
    text = GOOD + '\n[plugins]\npaths = ["C:/Somewhere"]\n'
    assert config.load(write(tmp_path, text)).plugin_paths == (Path("C:/Somewhere"),)


def test_brief_file_can_point_at_a_shared_brief(tmp_path):
    shared = tmp_path / "chat" / "session.md"
    text = GOOD.replace('state_dir = "{sd}"', 'state_dir = "{sd}"\nbrief_file = "' + shared.as_posix() + '"')
    assert config.load(write(tmp_path, text)).brief_file == shared


def test_no_pulse_section_gives_the_default_levels(tmp_path):
    s = config.load(write(tmp_path, GOOD))
    assert s.pulse.levels == ("flow",)
    assert s.pulse.liveness_minutes == (2, 2) and s.pulse.flow_minutes == (5, 5)
    assert s.pulse.attention_minutes == (10, 10) and s.pulse.full_minutes == (30, 30)
    assert s.pulse.attention_gap_minutes == 60 and s.pulse.tasks == () and s.pulse.ports == ()


def test_pulse_minutes_take_a_number_or_a_low_high_pair(tmp_path):
    text = GOOD + '\n[pulse]\nflow_minutes = [3, 5]\nattention_minutes = 15\n'
    s = config.load(write(tmp_path, text))
    assert s.pulse.flow_minutes == (3, 5) and s.pulse.attention_minutes == (15, 15)


@pytest.mark.parametrize("value", ["[5, 3]", "0", "-2", '"soon"', "[1, 2, 3]", "true"])
def test_bad_pulse_minutes_are_config_errors(tmp_path, value):
    with pytest.raises(config.ConfigError, match="flow_minutes"):
        config.load(write(tmp_path, GOOD + f'\n[pulse]\nflow_minutes = {value}\n'))


@pytest.mark.parametrize("value,expected", [("0", 0), ("900", 900)])
def test_max_tick_age_s_zero_turns_the_hung_reap_off(tmp_path, value, expected):
    """The field comment and agentflow.example.toml both document 0 = never reap;
    the loader used to reject it as not positive (laptop review, 2026-09-26)."""
    s = config.load(write(tmp_path, GOOD + f'\n[pulse]\nmax_tick_age_s = {value}\n'))
    assert s.pulse.max_tick_age_s == expected


@pytest.mark.parametrize("value", ["-1", "1.5", '"soon"', "true"])
def test_a_bad_max_tick_age_s_is_a_config_error(tmp_path, value):
    with pytest.raises(config.ConfigError, match="max_tick_age_s"):
        config.load(write(tmp_path, GOOD + f'\n[pulse]\nmax_tick_age_s = {value}\n'))


def test_tick_hard_budget_s_defaults_to_2400_and_accepts_zero(tmp_path):
    assert config.load(write(tmp_path, GOOD)).pulse.tick_hard_budget_s == 2400
    s = config.load(write(tmp_path, GOOD + '\n[pulse]\ntick_hard_budget_s = 300\n'))
    assert s.pulse.tick_hard_budget_s == 300
    s = config.load(write(tmp_path, GOOD + '\n[pulse]\ntick_hard_budget_s = 0\n'))
    assert s.pulse.tick_hard_budget_s == 0          # 0 = off, like max_tick_age_s


def test_tick_queue_budget_s_defaults_to_600_and_must_be_positive(tmp_path):
    assert config.load(write(tmp_path, GOOD)).pulse.tick_queue_budget_s == 600
    s = config.load(write(tmp_path, GOOD + '\n[pulse]\ntick_queue_budget_s = 300\n'))
    assert s.pulse.tick_queue_budget_s == 300
    for value in ("0", "-1", "1.5", '"soon"', "true"):
        with pytest.raises(config.ConfigError, match="tick_queue_budget_s"):
            config.load(write(tmp_path, GOOD + f'\n[pulse]\ntick_queue_budget_s = {value}\n'))


def test_an_unknown_pulse_level_is_a_config_error(tmp_path):
    with pytest.raises(config.ConfigError, match="levels"):
        config.load(write(tmp_path, GOOD + '\n[pulse]\nlevels = ["flow", "bogus"]\n'))


def test_pulse_tasks_and_ports(tmp_path):
    text = (GOOD + '\n[pulse]\nlevels = ["liveness", "flow"]\ntasks = ["AgentFlow Chat"]\n'
            'attention_gap_minutes = 30\n[pulse.ports]\n"local web" = 8787\n')
    s = config.load(write(tmp_path, text))
    assert s.pulse.levels == ("liveness", "flow")
    assert s.pulse.tasks == ("AgentFlow Chat",) and s.pulse.ports == (("local web", 8787),)
    assert s.pulse.attention_gap_minutes == 30


def test_push_remotes_take_urls_or_url_gh_user_tables(tmp_path):
    # {{ }} are literal braces: write() passes the text through str.format
    text = GOOD + '\n[pulse]\npush_remotes = ["https://a", {{url = "https://b", gh_user = "u2"}}]\n'
    s = config.load(write(tmp_path, text))
    assert s.pulse.push_remotes == ({"url": "https://a", "gh_user": None},
                                    {"url": "https://b", "gh_user": "u2"})


@pytest.mark.parametrize("value", ["[1]", '[{{gh_user = "u"}}]', '["a", 2]', '"https://a"'])
def test_bad_push_remotes_are_config_errors(tmp_path, value):
    with pytest.raises(config.ConfigError, match="push_remotes"):
        config.load(write(tmp_path, GOOD + f"\n[pulse]\npush_remotes = {value}\n"))


def test_auto_update_accepts_true_false_or_main(tmp_path):
    assert config.load(write(tmp_path, GOOD)).pulse.auto_update is False
    for value, want in (("true", True), ("false", False), ('"main"', "main")):
        s = config.load(write(tmp_path, GOOD + f"\n[pulse]\nauto_update = {value}\n"))
        assert s.pulse.auto_update == want


@pytest.mark.parametrize("value", ['"yes"', '"tags"', "2", "[true]"])
def test_bad_auto_update_is_a_config_error(tmp_path, value):
    with pytest.raises(config.ConfigError, match="auto_update"):
        config.load(write(tmp_path, GOOD + f"\n[pulse]\nauto_update = {value}\n"))


def test_collective_table_is_read_raw(tmp_path):
    text = GOOD + ('\n[collective]\nenabled = true\nlabel = "Laptop"\n'
                   'stale_minutes = 15\nheartbeat_minutes = 45\n'
                   'publish_remotes = [{{url = "https://x", gh_user = "u"}}]\n'
                   'peers = [{{install = "tower-b", repo = "org/AgentFlow",'
                   ' ref = "status/tower-b", gh_user = "u"}}]\n')
    s = config.load(write(tmp_path, text))
    assert s.collective["enabled"] is True and s.collective["label"] == "Laptop"
    assert s.collective["stale_minutes"] == 15 and s.collective["heartbeat_minutes"] == 45
    assert s.collective["publish_remotes"] == [{"url": "https://x", "gh_user": "u"}]
    assert s.collective["peers"][0]["install"] == "tower-b"


def test_no_collective_section_gives_an_empty_table(tmp_path):
    assert config.load(write(tmp_path, GOOD)).collective == {}


def test_dispatch_table_is_read_raw(tmp_path):
    text = GOOD + '\n[dispatch]\ncheap_model = "swe-1"\n'
    s = config.load(write(tmp_path, text))
    assert s.dispatch["cheap_model"] == "swe-1"


def test_no_dispatch_section_gives_an_empty_table(tmp_path):
    assert config.load(write(tmp_path, GOOD)).dispatch == {}


def test_the_dispatch_escalation_section_loads(tmp_path):
    """[dispatch.escalation] nests inside the permissive [dispatch] table:
    present it lands in settings.dispatch as a plain dict for
    escalation.policy_for to read; absent, nothing is invented - the off
    default is the policy's job, not the loader's."""
    from agentflow_loop import escalation
    text = (GOOD + '\n[dispatch]\ncheap_model = "swe-1"\n'
            '\n[dispatch.escalation]\nenabled = true\nmax_tier_ups = 2\n'
            'families = ["small-fix"]\n')
    s = config.load(write(tmp_path, text))
    assert s.dispatch["escalation"] == {"enabled": True, "max_tier_ups": 2,
                                        "families": ["small-fix"]}
    assert escalation.policy_for(s).enabled is True
    no_section = config.load(write(tmp_path, GOOD
                                   + '\n[dispatch]\ncheap_model = "swe-1"\n'))
    assert "escalation" not in no_section.dispatch
    assert escalation.policy_for(no_section).enabled is False
    assert escalation.policy_for(config.load(write(tmp_path, GOOD))).enabled is False


def test_the_economics_table_is_read_raw(tmp_path):
    """[economics] claude_monthly_usd/devin_monthly_usd parse permissively into
    settings.economics - absent means unset, never a guessed default."""
    text = GOOD + '\n[economics]\nclaude_monthly_usd = 100.0\ndevin_monthly_usd = 20\n'
    s = config.load(write(tmp_path, text))
    assert s.economics["claude_monthly_usd"] == 100.0
    assert s.economics["devin_monthly_usd"] == 20
    assert s.config_warnings == ()


def test_no_economics_section_gives_an_empty_table(tmp_path):
    assert config.load(write(tmp_path, GOOD)).economics == {}


def test_the_eval_section_is_permissive(tmp_path):
    """[eval] share (eval_run's allowance knob): a permissive raw-dict section
    like [budget] - the value's meaning lives in eval_run.parse_share, absent
    is the default."""
    s = config.load(write(tmp_path, GOOD + '\n[eval]\nshare = 0.5\n'))
    assert s.eval == {"share": 0.5} and s.config_warnings == ()
    assert config.load(write(tmp_path, GOOD)).eval == {}


def test_a_bad_eval_share_is_a_warning_not_a_refusal(tmp_path):
    """A share eval_run.parse_share cannot read falls back to the 0.10 default
    at use; load() says so via config_warnings (doctor's `config:` line) -
    never a refusal and never silent."""
    for good in ("0.5", "1.0", '"none"'):
        s = config.load(write(tmp_path, GOOD + f"\n[eval]\nshare = {good}\n"))
        assert s.config_warnings == ()
    for bad in ('"often"', "2.0", "0", "true"):
        s = config.load(write(tmp_path, GOOD + f"\n[eval]\nshare = {bad}\n"))
        assert len(s.config_warnings) == 1
        assert "[eval] share" in s.config_warnings[0]
        assert "falls back to 0.10" in s.config_warnings[0]


def test_the_sweep_ceiling_parses_and_resolves_per_install(tmp_path):
    """[economics] stage_b_ceiling_usd parses permissively like the section's
    other keys; absent it resolves per install through Eval_Harness_Adapter's
    ACCOUNT_LABELS ($10 personal, $0 team, fail-closed 0 for anything
    unmapped)."""
    from agentflow_loop import model_sweep
    s = config.load(write(tmp_path, GOOD + '\n[economics]\n'
                          'stage_b_ceiling_usd = 7.5\n'))
    assert s.economics["stage_b_ceiling_usd"] == 7.5
    assert model_sweep.stage_b_ceiling_usd(s, "tower-b") == 7.5
    plain = config.load(write(tmp_path, GOOD))
    assert "stage_b_ceiling_usd" not in plain.economics
    assert model_sweep.stage_b_ceiling_usd(plain, "personal-laptop") == 10.0
    assert model_sweep.stage_b_ceiling_usd(plain, "tower-b") == 0.0
    assert model_sweep.stage_b_ceiling_usd(plain, "unmapped") == 0.0


def test_agents_lanes_and_free_pools_are_read(tmp_path):
    """[agents] is lane -> spec, plus the free_pools list the `free` lane checks."""
    text = GOOD + ('\n[agents]\ncheap = "openrouter/x"\nfree = "openrouter/y:free"\n'
                   'free_pools = ["openrouter/y:free", "groq/z"]\n')
    s = config.load(write(tmp_path, text))
    assert s.agents["cheap"] == "openrouter/x" and s.agents["free"] == "openrouter/y:free"
    assert s.agents["free_pools"] == ["openrouter/y:free", "groq/z"]


def test_the_free_table_carries_both_lanes_keys(tmp_path):
    """[free] is ONE table shared by two lanes: the native free-tier lane
    (providers, [free.models], [free.limits] - agentflow_free.client) and the
    free-code-agent lane (code_models, aider_bin - agentflow_loop.free_run).
    Settings declares `free` exactly once and load() lands both lanes' keys in
    the same dict."""
    text = GOOD + ('\n[free]\nproviders = ["openrouter"]\n'
                   'code_models = ["gemini/gemini-3.8-flash"]\naider_bin = "aider"\n'
                   '\n[free.models]\nsummarize = "openrouter/x:free"\n')
    s = config.load(write(tmp_path, text))
    assert s.free["providers"] == ["openrouter"]
    assert s.free["code_models"] == ["gemini/gemini-3.8-flash"]
    assert s.free["aider_bin"] == "aider"
    assert s.free["models"] == {"summarize": "openrouter/x:free"}
    assert [f.name for f in dataclasses.fields(config.Settings)].count("free") == 1


def test_the_opencode_table_is_permissive_and_absent_means_empty(tmp_path):
    text = GOOD + ('\n[opencode]\ncli = "opencode-cli"\nenabled = true\n'
                   'allowed_repos = ["AgentFlow"]\nmodels = ["opencode-go/claude-haiku-5-5"]\n'
                   'max_percent = 80\ntimeout_s = 900\n')
    s = config.load(write(tmp_path, text))
    assert s.opencode["cli"] == "opencode-cli"
    assert s.opencode["enabled"] is True
    assert s.opencode["allowed_repos"] == ["AgentFlow"]
    assert s.config_warnings == ()
    assert config.load(write(tmp_path, GOOD)).opencode == {}


def test_allowance_section_is_its_own_table_not_agents(tmp_path):
    """[allowance] must not collide with [agents] (lane -> model spec) -
    2026-09-25: a shared section name would have corrupted both."""
    text = GOOD + ('\n[agents]\ncheap = "openrouter/x"\n'
                   '\n[allowance]\nmax_total = 4\nsonnet_max = 2\nhaiku_max = 3\n'
                   'throttle_at = 0.7\nstop_at = 0.9\nspend_before_reset = true\n')
    s = config.load(write(tmp_path, text))
    assert s.agents == {"cheap": "openrouter/x"}
    assert s.allowance["max_total"] == 4 and s.allowance["sonnet_max"] == 2
    assert s.allowance["spend_before_reset"] is True


def test_no_allowance_section_gives_an_empty_table(tmp_path):
    assert config.load(write(tmp_path, GOOD)).allowance == {}


def test_no_kill_section_defaults_to_disabled(tmp_path):
    s = config.load(write(tmp_path, GOOD))
    assert s.kill.enabled is False and s.kill.stalled_minutes == 20
    assert s.kill.grace_seconds == 30
    assert s.kill.kill_order == ("auto", "web", "generic", "framework")


def test_the_kill_table_is_read(tmp_path):
    text = GOOD + ('\n[kill]\nenabled = true\nstalled_minutes = 45\ngrace_seconds = 10\n'
                   'kill_order = ["web", "auto"]\n')
    s = config.load(write(tmp_path, text))
    assert s.kill.enabled is True and s.kill.stalled_minutes == 45
    assert s.kill.grace_seconds == 10 and s.kill.kill_order == ("web", "auto")


PANES = """
[web]
[[web.pane]]
name = "Claude"
agent = "claude"
kind = "terminal"
url = "http://127.0.0.1:7681"
[[web.pane]]
name = "Tobor"
agent = "tobor"
kind = "chat"
url = "/chat?lane=tobor"
"""


def test_web_panes_parse_into_settings(tmp_path):
    s = config.load(write(tmp_path, GOOD + PANES))
    assert s.web.panes[0] == config.Pane(name="Claude", agent="claude",
                                       kind="terminal", url="http://127.0.0.1:7681")
    assert s.web.panes[1] == config.Pane(name="Tobor", agent="tobor",
                                       kind="chat", url="/chat?lane=tobor")


def test_no_web_section_gives_empty_panes(tmp_path):
    assert config.load(write(tmp_path, GOOD)).web.panes == ()


def test_a_missing_pane_field_is_a_config_error(tmp_path):
    text = GOOD + '\n[[web.pane]]\nname = "X"\nagent = "x"\nkind = "terminal"\n'
    with pytest.raises(config.ConfigError, match="web.pane.*url"):
        config.load(write(tmp_path, text))


def test_a_bad_pane_kind_is_a_config_error(tmp_path):
    text = GOOD + '\n[[web.pane]]\nname = "X"\nagent = "x"\nkind = "bogus"\nurl = "http://x"\n'
    with pytest.raises(config.ConfigError, match="kind"):
        config.load(write(tmp_path, text))


@pytest.mark.parametrize("url", ['"javascript:alert(1)"', '"//elsewhere/x"', '"ftp://x"', '""'])
def test_a_bad_pane_url_is_a_config_error(tmp_path, url):
    text = GOOD + f'\n[[web.pane]]\nname = "X"\nagent = "x"\nkind = "link"\nurl = {url}\n'
    with pytest.raises(config.ConfigError, match="url"):
        config.load(write(tmp_path, text))


def test_pane_must_be_a_list_of_tables(tmp_path):
    with pytest.raises(config.ConfigError, match="web.pane"):
        config.load(write(tmp_path, GOOD + '\n[web]\npane = "nope"\n'))


def test_an_unknown_top_level_section_is_a_config_error(tmp_path):
    with pytest.raises(config.ConfigError, match=r"unknown section \[isntall_typo\]"):
        config.load(write(tmp_path, GOOD + "\n[isntall_typo]\nx = 1\n"))


def test_a_repoman_grant_table_is_a_known_section(tmp_path):
    # repoman_grant is read by directive_queue_mcp.repoman_grants; without this entry it
    # fuzzy-matched [report] and bricked the whole config load (2026-10-11 16:02).
    grant = (
        "\n[[repoman_grant]]\n"
        'actor = "devin-laptop-repoman"\n'
        'repo = "RFDGameStudio"\n'
        'actions = ["draft"]\n'
        'granted_at = "2026-10-11"\n'
        'granted_by = "robert"\n'
    )
    assert config.load(write(tmp_path, GOOD + grant)) is not None


def test_the_section_error_suggests_the_nearest_match(tmp_path):
    with pytest.raises(config.ConfigError, match=r"did you mean \[limits\]"):
        config.load(write(tmp_path, GOOD + "\n[limts]\nx = 1\n"))


def test_an_unknown_key_in_a_dataclass_section_is_a_config_error(tmp_path):
    with pytest.raises(config.ConfigError,
                       match=r"unknown key 'mx_wakes_per_day' in \[limits\]; "
                             r"did you mean 'max_wakes_per_day'\?"):
        config.load(write(tmp_path, GOOD + "\n[limits]\nmx_wakes_per_day = 1\n"))


def test_install_github_owner_and_allow_unknown_are_known_keys(tmp_path):
    # github_owner is written by `agentflow setup` but never read by load();
    # allow_unknown is the escape hatch. Both must be accepted.
    text = GOOD.replace('state_dir = "{sd}"',
                        'state_dir = "{sd}"\ngithub_owner = "newcomer"\nallow_unknown = false')
    assert config.load(write(tmp_path, text)).name == "test"


def test_allow_unknown_is_the_escape_hatch(tmp_path):
    text = (GOOD.replace('state_dir = "{sd}"', 'state_dir = "{sd}"\nallow_unknown = true')
            + "\n[limits]\nmx_wakes_per_day = 1\n[isntall_typo]\nx = 1\n")
    assert config.load(write(tmp_path, text)).name == "test"


def test_install_exclude_repos_loads_on_a_copy(tmp_path):
    """[install] exclude_repos (Strict Pools part 1) loads on a toml copy -
    never the live file - with entries stripped."""
    text = GOOD.replace('state_dir = "{sd}"',
                        'state_dir = "{sd}"\nexclude_repos = ["RFD_YT_Engine", " RFD_Blog_Engine "]')
    s = config.load(write(tmp_path, text))
    assert s.exclude_repos == ("RFD_YT_Engine", "RFD_Blog_Engine")


def test_install_exclude_repos_defaults_to_empty(tmp_path):
    """Absent means nothing excluded - every existing install's behaviour."""
    assert config.load(write(tmp_path, GOOD)).exclude_repos == ()


def test_install_exclude_repos_must_be_a_list_of_names(tmp_path):
    text = GOOD.replace('state_dir = "{sd}"',
                        'state_dir = "{sd}"\nexclude_repos = "RFD_YT_Engine"')
    with pytest.raises(config.ConfigError, match="exclude_repos"):
        config.load(write(tmp_path, text))


def test_exclude_repos_warns_older_code_that_lacks_the_key(tmp_path, monkeypatch):
    """The 'older process' shape (the 2026-09-24 [mailbox] watch incident): a
    _KNOWN_KEYS that never heard of the key reports it as a warning-level
    unknown key, never a load-breaking ConfigError. Same expression of 'older
    code' the existing strict-validator tests use - the validator run against
    a key set without the key."""
    raw = tomllib.loads(write(tmp_path, GOOD.replace(
        'state_dir = "{sd}"',
        'state_dir = "{sd}"\nexclude_repos = ["RFD_YT_Engine"]')).read_text(encoding="utf-8"))
    known = {section: set(keys) for section, keys in config._KNOWN_KEYS.items()}
    known["install"].discard("exclude_repos")
    monkeypatch.setattr(config, "_KNOWN_KEYS", known)
    assert config._validate_strict(raw) == [
        "unknown key 'exclude_repos' in [install] ignored - newer than this "
        "code, or remove it"]


def test_passthrough_sections_keep_arbitrary_keys(tmp_path):
    text = GOOD + ('\n[chat]\nsomething_unexpected = true\n'
                   '[chat.telegram]\nweird = 1\n'
                   '[specialists.jobs.nightly]\ncommand = ["x"]\n')
    s = config.load(write(tmp_path, text))
    assert s.chat["something_unexpected"] is True
    assert s.chat["telegram"] == {"weird": 1}
    assert s.specialists["jobs"]["nightly"]["command"] == ["x"]


def test_the_power_table_is_read_raw(tmp_path):
    text = GOOD + '\n[power]\ndefault_for_minutes = 60\n'
    assert config.load(write(tmp_path, text)).power["default_for_minutes"] == 60


def test_power_profiles_round_trip_as_a_permissive_sub_table(tmp_path):
    """[power.profiles.<name>] is ordinary permissive-[power] data: the nested
    tables land in settings.power untouched for power.known_modes to read."""
    text = GOOD + ('\n[power.profiles.relocate]\nlevels = ["liveness", "flow"]\n'
                   'max_runs_per_day = 0\nclaude_reserve = 0.0\n')
    s = config.load(write(tmp_path, text))
    assert s.power["profiles"]["relocate"] == {"levels": ["liveness", "flow"],
                                             "max_runs_per_day": 0,
                                             "claude_reserve": 0.0}
    assert s.config_warnings == ()


def test_a_profile_colliding_with_a_builtin_is_a_warning(tmp_path):
    """power.known_modes ignores the colliding entry (built-ins win); load()
    says so once per name via config_warnings - never a refusal, so a stale
    toml can never break `power`."""
    text = GOOD + '\n[power.profiles.paused]\nlevels = ["flow"]\n'
    s = config.load(write(tmp_path, text))
    assert s.config_warnings == (
        "[power.profiles.paused] ignored - 'paused' is a built-in power "
        "mode; rename or remove it",)


def test_the_example_tomls_profiles_load_and_resolve(tmp_path):
    """The shipped [power.profiles.relocate]/[overnight] defaults in
    agentflow.advanced.example.toml round-trip through config.load() and resolve as
    power modes. (The file's placeholder accounts can't load verbatim, so its
    real [power] block is spliced into the fixture - the same text an install
    copies.)"""
    from agentflow_loop import power
    text = (config.REPO_ROOT / "agentflow.advanced.example.toml").read_text(encoding="utf-8")
    block = text[text.index("\n[power]"):text.index("\n[orders]")]
    s = config.load(write(tmp_path, GOOD + block))
    assert {"relocate", "overnight"} <= set(power.known_modes(s))
    relocate = s.power["profiles"]["relocate"]
    assert relocate["levels"] == ["liveness", "flow"]
    assert relocate["max_runs_per_day"] == 0 and relocate["claude_reserve"] == 0.0
    assert "chat_allow" not in relocate                  # chat stays open
    assert s.power["profiles"]["overnight"]["levels"] == list(config.PULSE_LEVELS)
    assert power.overlay(s).chat_allow is None           # normal: nothing gated


def test_the_janitor_block_is_a_known_permissive_section(tmp_path):
    text = GOOD + ('\n[janitor]\nenabled = true\ndry_run = false\n'
                   '[janitor.kinds]\nverify_dirs = true\n'
                   '[janitor.caps]\nmax_per_pass = 5\n')
    s = config.load(write(tmp_path, text))
    assert s.janitor["enabled"] is True and s.janitor["dry_run"] is False
    assert s.janitor["kinds"] == {"verify_dirs": True}
    assert s.janitor["caps"]["max_per_pass"] == 5
    assert s.config_warnings == ()                 # not an "unknown section" warning
    assert config.load(write(tmp_path, GOOD)).janitor == {}   # absent: empty like [power]


def test_the_janitor_venv_share_block_is_tolerated(tmp_path):
    """[janitor.venv_share] is the queue package's opt-in for pooled venvs; the
    loop validator must pass it through untouched like every [janitor.*] key."""
    text = GOOD + ('\n[janitor]\nenabled = true\n'
                   '[janitor.venv_share]\nenabled = true\nmax_gb = 40\n')
    s = config.load(write(tmp_path, text))
    assert s.janitor["venv_share"] == {"enabled": True, "max_gb": 40}
    assert s.config_warnings == ()


def test_the_steward_block_is_a_known_permissive_section(tmp_path):
    text = GOOD + ('\n[steward]\nenabled = true\nrepos = ["A", "B"]\n'
                   'merge_dry_run = false\n')
    s = config.load(write(tmp_path, text))
    assert s.steward["enabled"] is True
    assert s.steward["repos"] == ["A", "B"]
    assert s.steward["merge_dry_run"] is False
    assert s.config_warnings == ()                 # not an "unknown section" warning
    assert config.load(write(tmp_path, GOOD)).steward == {}   # absent: inert


def test_the_mailbox_block_is_a_known_section_with_known_keys(tmp_path):
    ok = GOOD + '[mailbox]\nhub_url = "http://100.64.10.1:8789"\ntoken_file = "t"\n'
    config.load(write(tmp_path, ok))
    with pytest.raises(config.ConfigError, match="did you mean 'hub_url'"):
        config.load(write(tmp_path, GOOD + '[mailbox]\nhub_ur = "x"\n'))


def test_mcp_near_miss_key_is_a_config_error(tmp_path):
    ok = GOOD + "\n[mcp]\nself_refresh = true\ncheck_interval_s = 60\ndrain_timeout_s = 30\n"
    config.load(write(tmp_path, ok))
    with pytest.raises(config.ConfigError,
                       match=r"unknown key 'self_refreshh' in \[mcp\]; "
                             r"did you mean 'self_refresh'\?"):
        config.load(write(tmp_path, GOOD + "\n[mcp]\nself_refreshh = true\n"))


def test_the_memory_block_is_a_known_section_with_known_keys(tmp_path):
    ok = GOOD + '[memory]\ndb = "m.db"\nport = 8007\n[memory.layers]\nharness = "h"\n'
    s = config.load(write(tmp_path, ok))
    assert s.memory["db"] == "m.db" and s.memory["layers"] == {"harness": "h"}
    with pytest.raises(config.ConfigError, match="unknown key 'prt' in \\[memory\\]"):
        config.load(write(tmp_path, GOOD + '[memory]\nprt = 1\n'))


def test_memory_sse_defaults_from_the_block_and_honours_an_override(tmp_path):
    s = config.load(write(tmp_path, GOOD + '[memory]\nbind = "10.0.0.5"\nport = 9099\n'))
    assert s.memory_sse == "http://10.0.0.5:9099/sse"
    s = config.load(write(tmp_path, GOOD + '[memory]\nsse = "http://tower:8007/sse"\n'))
    assert s.memory_sse == "http://tower:8007/sse"
    assert config.load(write(tmp_path, GOOD)).memory_sse == ""


def test_memory_mcp_defaults_from_the_block_and_honours_an_override(tmp_path):
    """`memory_mcp` mirrors `memory_sse`'s three cases (MCP_Compat_1): derived
    from bind+port when [memory] exists, explicit `mcp` wins, "" with no section."""
    s = config.load(write(tmp_path, GOOD + '[memory]\nbind = "10.0.0.5"\nport = 9099\n'))
    assert s.memory_mcp == "http://10.0.0.5:9099/mcp"
    s = config.load(write(tmp_path, GOOD + '[memory]\nmcp = "http://tower:8007/mcp"\n'))
    assert s.memory_mcp == "http://tower:8007/mcp"
    assert config.load(write(tmp_path, GOOD)).memory_mcp == ""


def test_budget_accepts_per_actor_budget_tables(tmp_path):
    text = GOOD + ('[budget]\ndevin_budget_usd = 100\n'
                   '[budget.actor."claude-cloud"]\nusd = 250\nsources = ["claude"]\n')
    s = config.load(write(tmp_path, text))
    assert s.budget["devin_budget_usd"] == 100
    assert s.budget["actor"]["claude-cloud"] == {"usd": 250, "sources": ["claude"]}


def test_a_pulse_port_can_name_a_host(tmp_path):
    text = GOOD + '\n[pulse.ports]\n"mailbox hub" = "100.64.10.1:8789"\nweb = 8787\n'
    s = config.load(write(tmp_path, text))
    assert s.pulse.ports == (("mailbox hub", "100.64.10.1:8789"), ("web", 8787))
    with pytest.raises(config.ConfigError, match="host:port"):
        config.load(write(tmp_path, GOOD + '\n[pulse.ports]\nhub = "100.64.10.1:x"\n'))


def test_a_name_with_no_near_match_is_a_warning_not_a_load_error(tmp_path):
    # A key a newer main introduced must not brick a process still on older code (#61).
    s = config.load(write(tmp_path, GOOD + '\n[mailbox]\nhub_url = "x"\nzqxw_future = 1\n'
                                           '\n[zqxwv]\nx = 1\n'))
    assert s.config_warnings == (
        "unknown section [zqxwv] ignored - newer than this code, or remove it",
        "unknown key 'zqxw_future' in [mailbox] ignored - newer than this code, or remove it")
    assert config.load(write(tmp_path, GOOD)).config_warnings == ()


def test_the_report_level_defaults_and_overrides(tmp_path):
    s = config.load(write(tmp_path, GOOD))
    assert s.pulse.report_minutes == (60, 60) and s.pulse.report_hour_local == 7
    s = config.load(write(tmp_path, GOOD + '\n[pulse]\nlevels = ["flow", "report"]\n'
                                         'report_minutes = 30\nreport_hour_local = 6\n'))
    assert s.pulse.levels == ("flow", "report")
    assert s.pulse.report_minutes == (30, 30) and s.pulse.report_hour_local == 6


def test_report_hour_local_must_be_an_hour_of_the_day(tmp_path):
    with pytest.raises(config.ConfigError, match="report_hour_local"):
        config.load(write(tmp_path, GOOD + '\n[pulse]\nreport_hour_local = 25\n'))


def test_the_report_section_is_a_permissive_dict(tmp_path):
    s = config.load(write(tmp_path, GOOD + '\n[report]\nreport_promote_count = 2\n'))
    assert s.report == {"report_promote_count": 2}


def test_the_harness_section_is_a_permissive_dict(tmp_path):
    """[harness] self_work_share_max / self_work_window_days (work-prioritization
    spec §6): a permissive raw-dict section like [budget]/[queue] - the defaults
    live in agentflow_loop.self_work, not here, so absent means an empty table."""
    text = GOOD + '\n[harness]\nself_work_share_max = 0.1\nself_work_window_days = 3\n'
    s = config.load(write(tmp_path, text))
    assert s.harness == {"self_work_share_max": 0.1, "self_work_window_days": 3}
    assert s.config_warnings == ()                       # a known section, no warning
    assert config.load(write(tmp_path, GOOD)).harness == {}


def test_the_delegate_section_is_a_permissive_dict(tmp_path):
    """[delegate] (Delegate_Policy_Envelope, 2026-10-02): the install's bound
    on the delegated stamp - a permissive raw-dict section like [queue]; its
    keys' semantics live in the queue package's delegate_envelope(), not here,
    so arbitrary keys pass through and absent means an empty table."""
    text = GOOD + ('\n[delegate]\napprove_bands = ["high", "normal"]\n'
                   'done_if_merged = true\napprovals_per_hour = 4\n')
    s = config.load(write(tmp_path, text))
    assert s.delegate == {"approve_bands": ["high", "normal"],
                          "done_if_merged": True, "approvals_per_hour": 4}
    assert s.config_warnings == ()                       # a known section, no warning
    assert config.load(write(tmp_path, GOOD)).delegate == {}


def test_a_near_miss_of_delegate_is_still_a_strict_error(tmp_path):
    """A typo'd section name must keep erroring - 'delegats' is not the
    envelope, and warn-and-ignore would silently leave the power off."""
    with pytest.raises(config.ConfigError, match=r"unknown section \[delegats\]"):
        config.load(write(tmp_path, GOOD + "\n[delegats]\nx = 1\n"))


def test_doctor_shows_config_warnings_and_bridge_trouble_as_warns():
    from agentflow_loop import doctor
    assert doctor._classify("config: unknown key 'x' in [mailbox] ignored", 0)[:2] == \
        ("config.unknown", "warn")
    assert doctor._classify("mailbox bridge: 3 round(s) failing", 0)[:2] == \
        ("mailbox.bridge", "warn")


def test_a_type_error_in_a_core_section_names_the_field(tmp_path):
    """The boundary schema's pre-check (Boundary_Schemas_1): `int(lim.get(...))`
    used to raise a bare ValueError naming no field; CoreConfigDocument's error
    lands in the ConfigError instead."""
    with pytest.raises(config.ConfigError, match="limits.max_concurrent_agents"):
        config.load(write(tmp_path, GOOD + '\n[limits]\nmax_concurrent_agents = "four"\n'))


def test_a_scalar_where_a_list_is_expected_is_a_config_error(tmp_path):
    """`humans = "robert"` used to become ('r', 'o', 'b', 'e', 'r', 't') via
    tuple(str) - the schema rejects the shape outright and names the field."""
    with pytest.raises(config.ConfigError, match="approvers"):
        config.load(write(tmp_path, GOOD.replace('humans = ["robert"]', 'humans = "robert"')))


# --- load()'s per-section readers (Config_Sections_Directive) ----------------------
# One test per _read_* helper: each asserts the reader extracts exactly the value
# load() lands on the matching Settings field for the same fixture TOML.


def _raw_of(p: Path) -> dict:
    return tomllib.loads(p.read_text(encoding="utf-8"))


def test_passthrough_is_the_shared_permissive_shape():
    raw = {"chat": {"scalar": 1, "nested": {"a": True}}}
    assert config._passthrough(raw, "chat") == {"scalar": 1, "nested": {"a": True}}
    assert config._passthrough(raw, "missing") == {}
    assert config._passthrough({}, "chat") == {}


def test_read_install_extracts_every_install_value(tmp_path):
    p = write(tmp_path, GOOD)
    s = config.load(p)
    inst = config._read_install(_raw_of(p))
    assert inst["name"] == s.name
    assert inst["workspace"] == s.workspace and inst["state_dir"] == s.state_dir
    assert inst["backlog_policy_file"] == s.backlog_policy_file
    assert inst["brief_file_override"] == s.brief_file_override
    assert inst["secrets_file"] == s.secrets_file


def test_read_install_keeps_the_state_dir_guard(tmp_path):
    ws = tmp_path / "ws"
    p = write(tmp_path, GOOD, ws=ws, sd=ws / "state")
    with pytest.raises(config.ConfigError, match="outside"):
        config._read_install(_raw_of(p))


def test_read_accounts_extracts_both_sub_tables(tmp_path):
    p = write(tmp_path, GOOD)
    s = config.load(p)
    claude, devin = config._read_accounts(_raw_of(p))
    assert claude == s.claude and devin == s.devin


def test_read_accounts_keeps_the_api_key_env_requirement(tmp_path):
    text = GOOD.replace('auth_method = "claude.ai"', 'auth_method = "api_key"')
    with pytest.raises(config.ConfigError, match="api_key_env"):
        config._read_accounts(_raw_of(write(tmp_path, text)))


def test_accounts_required_defaults_to_both(tmp_path):
    assert config.load(write(tmp_path, GOOD)).accounts_required == ("claude", "devin")


def test_accounts_required_parses_the_declared_list(tmp_path):
    text = GOOD.replace("[accounts.claude]",
                        '[accounts]\nrequired = ["devin"]\n\n[accounts.claude]')
    assert config.load(write(tmp_path, text)).accounts_required == ("devin",)


def test_accounts_required_rejects_an_unknown_account_naming_it(tmp_path):
    text = GOOD.replace("[accounts.claude]",
                        '[accounts]\nrequired = ["tobor"]\n\n[accounts.claude]')
    with pytest.raises(config.ConfigError, match="tobor"):
        config.load(write(tmp_path, text))


def test_read_approvers_extracts_the_humans_tuple(tmp_path):
    p = write(tmp_path, GOOD)
    assert config._read_approvers(_raw_of(p)) == config.load(p).approvers == ("robert",)


def test_read_repos_reads_the_configured_list(tmp_path):
    p = write(tmp_path, GOOD)
    assert config._read_repos(_raw_of(p)) == config.load(p).protected == {"Extra"}


def test_read_plugins_extracts_defaults_and_overrides(tmp_path):
    p = write(tmp_path, GOOD + '\n[plugins]\npaths = ["C:/Somewhere"]\nspecialist = "m:C"\n')
    s = config.load(p)
    plugins = config._read_plugins(_raw_of(p))
    assert plugins["notifier"] == s.notifier and plugins["ledger"] == s.ledger
    assert plugins["paths"] == s.plugin_paths and plugins["specialist"] == s.specialist


def test_read_schedule_extracts_tick_minutes_and_quiet_hours(tmp_path):
    p = write(tmp_path, GOOD + '\n[schedule]\ntick_minutes = 9\nquiet_hours = "01:00-02:00"\n')
    s = config.load(p)
    sched = config._read_schedule(_raw_of(p))
    assert sched["tick_minutes"] == s.tick_minutes == 9
    assert sched["quiet_hours"] == s.quiet_hours == "01:00-02:00"


def test_read_limits_builds_the_limits_dataclass(tmp_path):
    p = write(tmp_path, GOOD + '\n[limits]\nmax_concurrent_agents = 3\n'
                               'solo_hours = "09:00-17:00"\n')
    s = config.load(p)
    assert config._read_limits(_raw_of(p)) == s.limits
    assert s.limits.max_concurrent_agents == 3 and s.limits.solo_hours == "09:00-17:00"


def test_read_cli_extracts_both_entries(tmp_path):
    p = write(tmp_path, GOOD + '\n[cli]\nclaude = "claude-x"\ndevin = "devin-y"\n')
    s = config.load(p)
    cli = config._read_cli(_raw_of(p))
    assert cli["claude"] == s.claude_cli == "claude-x"
    assert cli["devin"] == s.devin_cli == "devin-y"


def test_read_features_extracts_memory_triage(tmp_path):
    p = write(tmp_path, GOOD + '\n[features]\nmemory_triage = true\n')
    assert config._read_features(_raw_of(p)) is True
    assert config._read_features({}) is False
    assert config.load(p).memory_triage is True


def test_read_board_extracts_every_board_field(tmp_path):
    p = write(tmp_path, GOOD + '\n[board]\ntitle = "Ops"\nfocus_local = "external"\n')
    s = config.load(p)
    board = config._read_board(_raw_of(p))
    assert board["file"] == s.board_file and board["out"] == s.board_out
    assert board["daily_at"] == s.board_daily_at
    assert board["title"] == s.board_title == "Ops"
    assert board["publish_repo"] == s.board_publish_repo
    assert board["remotes"] == s.board_remotes
    assert board["focus_local"] == s.board_focus_local == ("external",)


def test_read_audit_builds_the_audit_dataclass(tmp_path):
    p = write(tmp_path, GOOD + '\n[audit]\nenabled = true\nrepos_per_day = 5\n')
    s = config.load(p)
    assert config._read_audit(_raw_of(p)) == s.audit
    assert s.audit.enabled is True and s.audit.repos_per_day == 5


def test_read_kill_builds_the_kill_dataclass(tmp_path):
    p = write(tmp_path, GOOD + '\n[kill]\nenabled = true\nkill_order = ["web"]\n')
    s = config.load(p)
    assert config._read_kill(_raw_of(p)) == s.kill
    assert s.kill.enabled is True and s.kill.kill_order == ("web",)


def test_read_pulse_delegates_to__pulse(tmp_path):
    p = write(tmp_path, GOOD + '\n[pulse]\nflow_minutes = [3, 5]\n')
    s = config.load(p)
    assert config._read_pulse(_raw_of(p)) == s.pulse
    assert s.pulse.flow_minutes == (3, 5)


def test_read_web_delegates_to__web(tmp_path):
    p = write(tmp_path, GOOD + PANES)
    s = config.load(p)
    assert config._read_web(_raw_of(p)) == s.web
    assert len(s.web.panes) == 2


def test_read_agents_coerces_specs_and_keeps_lists(tmp_path):
    p = write(tmp_path, GOOD + ('\n[agents]\ncheap = "openrouter/x"\n'
                                'free_pools = ["openrouter/y:free", "groq/z"]\n'))
    s = config.load(p)
    assert config._read_agents(_raw_of(p)) == s.agents
    assert s.agents["cheap"] == "openrouter/x"
    assert s.agents["free_pools"] == ["openrouter/y:free", "groq/z"]


@pytest.mark.parametrize("name", ["chat", "budget", "queue", "delegate", "identity", "power",
                                  "publish", "specialists", "free", "opencode", "allowance",
                                  "collective", "propel", "dispatch", "wip",
                                  "verify", "janitor", "report"])
def test_read_passthrough_sections_extract_their_table(tmp_path, name):
    text = GOOD + f'\n[{name}]\nmarker = "x"\n[{name}.nested]\nflag = true\n'
    p = write(tmp_path, text)
    s = config.load(p)
    reader = getattr(config, f"_read_{name}")
    assert reader(_raw_of(p)) == getattr(s, name) == {"marker": "x", "nested": {"flag": True}}


def test_read_review_extracts_the_review_table(tmp_path):
    # [review] is strict-keyed (enabled/checks/timeout_s/max_workers) though its
    # value lands as a permissive dict.
    p = write(tmp_path, GOOD + '\n[review]\nenabled = true\ntimeout_s = 30\n')
    s = config.load(p)
    assert config._read_review(_raw_of(p)) == s.review == {"enabled": True, "timeout_s": 30}


def test_read_verify_lane_extracts_the_verify_lane_table(tmp_path):
    p = write(tmp_path, GOOD + '\n[verify_lane]\nenabled = true\n')
    s = config.load(p)
    assert config._read_verify_lane(_raw_of(p)) == s.verify_lane == {"enabled": True}


def test_read_verify_lane_passes_the_repos_allowlist_through(tmp_path):
    """[verify_lane] repos = ["PokeAgent"] is a known key and reaches
    settings.verify_lane - the allow-list every lane path reads."""
    p = write(tmp_path, GOOD + '\n[verify_lane]\nrepos = ["PokeAgent"]\n')
    s = config.load(p)
    assert config._read_verify_lane(_raw_of(p)) == s.verify_lane == \
        {"repos": ["PokeAgent"]}


def test_read_memory_extracts_the_memory_table(tmp_path):
    p = write(tmp_path, GOOD + '\n[memory]\ndb = "m.db"\n[memory.layers]\nharness = "h"\n')
    s = config.load(p)
    assert config._read_memory(_raw_of(p)) == s.memory == {"db": "m.db",
                                                         "layers": {"harness": "h"}}


# ---- [context] (Context_Budget_Directive 3.2) ------------------------------------

def test_the_context_policy_defaults(tmp_path):
    c = config.load(write(tmp_path, GOOD)).context
    assert (c.session_soft, c.session_hard, c.subagent_max, c.beat_max) == \
        (120000, 180000, 60000, 12000)
    assert c.nudge is True and c.smart_size is False


def test_the_context_table_is_read(tmp_path):
    text = GOOD + ('\n[context]\nsession_soft = 90000\nsession_hard = 200000\n'
                   'subagent_max = 40000\nbeat_max = 8000\nnudge = false\n'
                   'smart_size = true\n')
    c = config.load(write(tmp_path, text)).context
    assert (c.session_soft, c.session_hard, c.subagent_max, c.beat_max) == \
        (90000, 200000, 40000, 8000)
    assert c.nudge is False and c.smart_size is True


def test_read_context_delegates_to__context(tmp_path):
    p = write(tmp_path, GOOD + '\n[context]\nsession_soft = 90000\n')
    s = config.load(p)
    assert config._read_context(_raw_of(p)) == s.context


@pytest.mark.parametrize("key,value", [("session_soft", "0"), ("session_soft", "-5"),
                                       ("session_hard", '"many"'), ("beat_max", "1.5"),
                                       ("subagent_max", "true")])
def test_a_bad_context_ceiling_is_a_config_error(tmp_path, key, value):
    with pytest.raises(config.ConfigError, match=f"context.{key}"):
        config.load(write(tmp_path, GOOD + f"\n[context]\n{key} = {value}\n"))


@pytest.mark.parametrize("key", ["nudge", "smart_size"])
def test_a_non_bool_context_flag_is_a_config_error(tmp_path, key):
    with pytest.raises(config.ConfigError, match=f"context.{key} must be true or false"):
        config.load(write(tmp_path, GOOD + f"\n[context]\n{key} = 1\n"))


def test_an_unknown_context_key_is_a_config_error(tmp_path):
    with pytest.raises(config.ConfigError,
                       match=r"unknown key 'session_sft' in \[context\]; "
                             r"did you mean 'session_soft'\?"):
        config.load(write(tmp_path, GOOD + "\n[context]\nsession_sft = 1\n"))


def test_level_hard_stop_s_defaults_and_overrides(tmp_path):
    s = config.load(write(tmp_path, GOOD))
    assert s.pulse.level_hard_stop_s == {"liveness": 120, "flow": 300,
                                       "attention": 120, "full": 300,
                                       "cloud": 120}
    text = GOOD + '\n[pulse.level_hard_stop_s]\nflow = 600\nliveness = 0\n'
    s = config.load(write(tmp_path, text))
    assert s.pulse.level_hard_stop_s["flow"] == 600.0
    assert s.pulse.level_hard_stop_s["liveness"] == 0.0   # 0 = never abandoned


def test_level_hard_stop_s_rejects_unknown_levels_and_bad_values(tmp_path):
    with pytest.raises(config.ConfigError, match="level_hard_stop_s"):
        config.load(write(tmp_path, GOOD + '\n[pulse.level_hard_stop_s]\nbogus = 30\n'))
    with pytest.raises(config.ConfigError, match="level_hard_stop_s"):
        config.load(write(tmp_path, GOOD + '\n[pulse.level_hard_stop_s]\nflow = "soon"\n'))
    with pytest.raises(config.ConfigError, match="level_hard_stop_s"):
        config.load(write(tmp_path, GOOD + '\n[pulse]\nlevel_hard_stop_s = 5\n'))


def test_the_profile_section_is_permissive(tmp_path):
    """[profile] + [profile.apps] (the machine sampler): a permissive raw-dict
    section like [report], and registered in _KNOWN_SECTIONS so strict
    validation cannot fuzzy-match it to a neighbour."""
    text = GOOD + ('\n[profile]\nenabled = true\ninterval_s = 45\n'
                   '\n[profile.apps]\n"mygame.exe" = "game"\n')
    s = config.load(write(tmp_path, text))
    assert "profile" in config._KNOWN_SECTIONS
    assert s.profile["enabled"] is True and s.profile["interval_s"] == 45
    assert s.profile["apps"] == {"mygame.exe": "game"}
    assert s.config_warnings == ()
    assert config.load(write(tmp_path, GOOD)).profile == {}


def test_lane_limit_defaults_are_inert(tmp_path):
    """Lane limit detection ships dry-run: nothing is held or requeued by default."""
    s = config.load(write(tmp_path, GOOD))
    assert s.limits.lane_block_dry_run is True
    assert s.limits.lane_default_backoff_min == 30 and s.limits.lane_backoff_cap_min == 360
    assert s.config_warnings == ()
    # a recorded block holds no dispatch under the default config
    from datetime import datetime
    from agentflow_budget import lane_blocks
    from agentflow_budget.lane_limit import LimitEvent
    from directive_queue_mcp import lane_gate
    now = datetime.now().astimezone()
    lane_blocks.record(s.state_dir, "devin:free",
                       LimitEvent("devin", "free_model_rate_limit", None, "default", "x"),
                       now, None, run="a")
    assert lane_blocks.active(s.state_dir, "devin:free", now)[0] is not None
    assert lane_gate.hold("devin", s, "swe-2-high") is None


@pytest.mark.parametrize("value,dry_run", [("false", False), ("true", True),
                                           ('"false"', True), ("0", True)])
def test_only_a_literal_false_leaves_lane_block_dry_run(tmp_path, value, dry_run):
    text = GOOD + (f"\n[limits]\nlane_block_dry_run = {value}\n"
                   "lane_default_backoff_min = 15\nlane_backoff_cap_min = 120\n")
    try:
        s = config.load(write(tmp_path, text))
    except config.ConfigError:
        assert dry_run                       # a mistyped switch never turns blocking on
        return
    assert s.limits.lane_block_dry_run is dry_run
    assert s.limits.lane_default_backoff_min == 15 and s.limits.lane_backoff_cap_min == 120
    assert not [w for w in s.config_warnings if "lane_" in w]


def test_the_watchdog_beat_block_is_a_known_section_with_known_keys(tmp_path):
    """[watchdog_beat] is the external heartbeat's own table - kept apart
    from [watchdog], which belongs to the independent watchdog."""
    ok = GOOD + ('\n[watchdog_beat]\nenabled = true\nservice = "agentflow-x"\n'
                 'url = "http://127.0.0.1:9"\ntoken_key = "WD"\ntimeout_s = 3\n'
                 '\n[watchdog]\npulse_stale_s = 600\n')
    s = config.load(write(tmp_path, ok))
    assert s.watchdog_beat == {"enabled": True, "service": "agentflow-x",
                               "url": "http://127.0.0.1:9", "token_key": "WD",
                               "timeout_s": 3}
    assert s.watchdog == {"pulse_stale_s": 600}
    assert s.config_warnings == ()
    assert config.load(write(tmp_path, GOOD)).watchdog_beat == {}   # absent: off
    with pytest.raises(config.ConfigError, match="did you mean 'enabled'"):
        config.load(write(tmp_path, GOOD + '\n[watchdog_beat]\nenabeld = true\n'))
