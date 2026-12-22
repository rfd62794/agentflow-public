import sys
from pathlib import Path

from directive_queue_mcp import config


def test_queue_protected_repos_has_no_floor():
    """Robert, 2026-10-12: no repo is protected by default. An install that names
    nothing protects nothing - the old ProtectedApp/ProtectedLists
    floor is gone."""
    assert config.protected_repos({}) == frozenset()


def test_union_with_agentflow_config(tmp_path):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[repos]\nprotected = ["Extra"]\n', encoding="utf-8")
    got = config.protected_repos({"DQ_PROTECTED_REPOS": "Mine", "AGENTFLOW_CONFIG": str(cfg)})
    assert got == {"Mine", "Extra"}


def test_unreadable_config_means_no_protected_repos(tmp_path):
    assert config.protected_repos({"AGENTFLOW_CONFIG": str(tmp_path / "missing.toml")}) \
        == frozenset()


def test_an_old_toml_listing_the_former_builtins_still_loads(tmp_path):
    """The key stays recognized: a pre-change toml that names the old built-ins
    keeps them protected - opt-in, not floor."""
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[repos]\nprotected = ["ProtectedApp", "ProtectedLists"]\n',
                   encoding="utf-8")
    assert config.protected_repos({"AGENTFLOW_CONFIG": str(cfg)}) \
        == {"ProtectedApp", "ProtectedLists"}


def test_install_name_reads_install_section(tmp_path):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[install]\nname = "tower-b"\n', encoding="utf-8")
    assert config.install_name({"AGENTFLOW_CONFIG": str(cfg)}) == "tower-b"


def test_install_name_missing_env_returns_empty():
    assert config.install_name({}) == ""


def test_install_name_missing_key_returns_empty(tmp_path):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[repos]\nprotected = ["Extra"]\n', encoding="utf-8")
    assert config.install_name({"AGENTFLOW_CONFIG": str(cfg)}) == ""


def test_install_name_unreadable_config_returns_empty(tmp_path):
    assert config.install_name({"AGENTFLOW_CONFIG": str(tmp_path / "missing.toml")}) == ""


def test_install_name_falls_back_to_the_checkouts_own_agentflow_toml(tmp_path, monkeypatch):
    """Unset AGENTFLOW_CONFIG in a real process means "the checkout's own file" -
    the rule config.load, mailbox_cli.resolve and the statusline already follow,
    now the queue readers too (Install_Name_Env_Propagation: an env-less
    scheduled task or queue MCP server resolves the install it runs on). The
    isolation fixture points REPO_CONFIG at a missing file; pointing it at a
    real toml is the unset-env case."""
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[install]\nname = "tower-b"\n', encoding="utf-8")
    monkeypatch.setattr(config, "REPO_CONFIG", cfg)
    monkeypatch.delenv("AGENTFLOW_CONFIG")
    assert config.install_name() == "tower-b"


def test_a_set_but_missing_env_var_is_never_defaulted_over(tmp_path, monkeypatch):
    """A configured-but-unreadable AGENTFLOW_CONFIG must not silently fall back
    to the checkout's file: set means exactly that file, and the isolation
    scrubs' "no install" is precisely this state."""
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[install]\nname = "tower-b"\n', encoding="utf-8")
    monkeypatch.setattr(config, "REPO_CONFIG", cfg)
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(tmp_path / "missing.toml"))
    assert config.install_name() == ""


def test_an_explicit_env_dict_stays_authoritative(tmp_path, monkeypatch):
    """An env dict answers only its own AGENTFLOW_CONFIG - {} is "no config"
    even with a real checkout toml behind REPO_CONFIG."""
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[install]\nname = "tower-b"\n', encoding="utf-8")
    monkeypatch.setattr(config, "REPO_CONFIG", cfg)
    assert config.install_name({}) == ""


def test_the_checkout_fallback_keeps_state_out_of_the_package(tmp_path, monkeypatch):
    """The traced leak: an env-less queue process used to land DISPATCH_LOG_DIR
    inside packages/queue, and service passed its parent as state_dir (stray
    agents.jsonl, resource-live/, resource-runs.jsonl in the checkout). With
    the repo toml found, [install].state_dir wins instead."""
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(f'[install]\nstate_dir = "{(tmp_path / "state").as_posix()}"\n',
                   encoding="utf-8")
    monkeypatch.setattr(config, "REPO_CONFIG", cfg)
    monkeypatch.delenv("AGENTFLOW_CONFIG")
    assert config._default_dispatch_log_dir() == tmp_path / "state" / "dispatch_logs"


def test_human_actor_scopes_a_named_install(tmp_path):
    # The helper is generic - any base gets the install's suffix, not just robert-claude.
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[install]\nname = "tower-b"\n', encoding="utf-8")
    assert config.human_actor("someone", {"AGENTFLOW_CONFIG": str(cfg)}) == "someone-tower"
    cfg.write_text('[install]\nname = "personal-laptop"\n', encoding="utf-8")
    assert config.human_actor("someone", {"AGENTFLOW_CONFIG": str(cfg)}) == "someone-laptop"


def test_human_actor_never_invents_a_suffix(tmp_path):
    # Unset, unconfigured and unrecognised installs all fall back to the base
    # actor - the same fail-safe install_name() documents for scoped assignees.
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[install]\nname = "third-box"\n', encoding="utf-8")
    assert config.human_actor("someone", {"AGENTFLOW_CONFIG": str(cfg)}) == "someone"
    assert config.human_actor("someone", {}) == "someone"                 # no AGENTFLOW_CONFIG
    assert config.human_actor("someone", {"AGENTFLOW_CONFIG": str(tmp_path / "missing.toml")}) == "someone"
    cfg.write_text('[repos]\nprotected = ["Extra"]\n', encoding="utf-8")
    assert config.human_actor("someone", {"AGENTFLOW_CONFIG": str(cfg)}) == "someone"   # no [install]


def test_human_actor_scopes_cleanroom_and_falls_back_on_unknown(tmp_path):
    """INSTALL_SUFFIXES (queue_block) is the single source: a named install
    scopes the actor, an install with no row returns the base name."""
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[install]\nname = "cleanroom"\n', encoding="utf-8")
    assert config.human_actor("robert-claude", {"AGENTFLOW_CONFIG": str(cfg)}) \
        == "robert-claude-cleanroom"
    cfg.write_text('[install]\nname = "no-such-install"\n', encoding="utf-8")
    assert config.human_actor("robert-claude", {"AGENTFLOW_CONFIG": str(cfg)}) == "robert-claude"


def test_delegate_enabled_reads_queue_section(tmp_path):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[queue]\ndelegate = true\n', encoding="utf-8")
    assert config.delegate_enabled({"AGENTFLOW_CONFIG": str(cfg)}) is True


def test_delegate_enabled_fails_closed_on_every_absent_or_malformed_path(tmp_path):
    cfg = tmp_path / "agentflow.toml"
    assert config.delegate_enabled({}) is False                       # no AGENTFLOW_CONFIG
    assert config.delegate_enabled({"AGENTFLOW_CONFIG": str(tmp_path / "missing.toml")}) is False
    cfg.write_text('[install]\nname = "tower-b"\n', encoding="utf-8")
    assert config.delegate_enabled({"AGENTFLOW_CONFIG": str(cfg)}) is False   # no [queue]
    cfg.write_text('[queue]\ndelegate = false\n', encoding="utf-8")
    assert config.delegate_enabled({"AGENTFLOW_CONFIG": str(cfg)}) is False
    cfg.write_text('[queue]\ndelegate = "true"\n', encoding="utf-8")          # not a bool
    assert config.delegate_enabled({"AGENTFLOW_CONFIG": str(cfg)}) is False
    cfg.write_text('queue = "oops"\n', encoding="utf-8")                     # not a table
    assert config.delegate_enabled({"AGENTFLOW_CONFIG": str(cfg)}) is False
    cfg.write_text('{not toml', encoding="utf-8")
    assert config.delegate_enabled({"AGENTFLOW_CONFIG": str(cfg)}) is False


def test_queue_prefer_reads_the_queue_section(tmp_path):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[queue]\nprefer = ["AgentFlow", "RFD-Infra"]\n', encoding="utf-8")
    assert config.queue_prefer({"AGENTFLOW_CONFIG": str(cfg)}) == ("AgentFlow", "RFD-Infra")


def test_queue_prefer_empty_or_absent_means_no_preference(tmp_path):
    cfg = tmp_path / "agentflow.toml"
    assert config.queue_prefer({}) == ()                                     # no AGENTFLOW_CONFIG
    assert config.queue_prefer({"AGENTFLOW_CONFIG": str(tmp_path / "missing.toml")}) == ()
    cfg.write_text('[install]\nname = "tower-b"\n', encoding="utf-8")
    assert config.queue_prefer({"AGENTFLOW_CONFIG": str(cfg)}) == ()         # no [queue]
    cfg.write_text('[queue]\ndelegate = true\n', encoding="utf-8")
    assert config.queue_prefer({"AGENTFLOW_CONFIG": str(cfg)}) == ()         # no prefer key
    cfg.write_text('[queue]\nprefer = []\n', encoding="utf-8")
    assert config.queue_prefer({"AGENTFLOW_CONFIG": str(cfg)}) == ()
    cfg.write_text('{not toml', encoding="utf-8")
    assert config.queue_prefer({"AGENTFLOW_CONFIG": str(cfg)}) == ()


def test_queue_prefer_accepts_a_single_string_and_skips_junk(tmp_path):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[queue]\nprefer = "AgentFlow"\n', encoding="utf-8")
    assert config.queue_prefer({"AGENTFLOW_CONFIG": str(cfg)}) == ("AgentFlow",)
    cfg.write_text('[queue]\nprefer = ["AgentFlow", "", 42]\n', encoding="utf-8")
    assert config.queue_prefer({"AGENTFLOW_CONFIG": str(cfg)}) == ("AgentFlow", "42")


def test_cheap_model_reads_the_dispatch_section(tmp_path):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[dispatch]\ncheap_model = "swe-1"\n', encoding="utf-8")
    assert config.cheap_model({"AGENTFLOW_CONFIG": str(cfg)}) == "swe-1"


def test_cheap_model_unset_or_malformed_is_no_cheap_lane(tmp_path):
    cfg = tmp_path / "agentflow.toml"
    assert config.cheap_model({}) == ""                                     # no AGENTFLOW_CONFIG
    assert config.cheap_model({"AGENTFLOW_CONFIG": str(tmp_path / "missing.toml")}) == ""
    cfg.write_text('[queue]\ndelegate = true\n', encoding="utf-8")
    assert config.cheap_model({"AGENTFLOW_CONFIG": str(cfg)}) == ""          # no [dispatch]
    cfg.write_text('dispatch = "oops"\n', encoding="utf-8")                   # not a table
    assert config.cheap_model({"AGENTFLOW_CONFIG": str(cfg)}) == ""
    cfg.write_text('[dispatch]\ncheap_model = 42\n', encoding="utf-8")        # not a string
    assert config.cheap_model({"AGENTFLOW_CONFIG": str(cfg)}) == ""
    cfg.write_text('{not toml', encoding="utf-8")
    assert config.cheap_model({"AGENTFLOW_CONFIG": str(cfg)}) == ""


def test_default_model_reads_the_dispatch_section(tmp_path):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[dispatch]\ndefault_model = "swe-2-high"\n', encoding="utf-8")
    assert config.default_model({"AGENTFLOW_CONFIG": str(cfg)}) == "swe-2-high"


def test_default_model_unset_or_malformed_is_no_default(tmp_path):
    cfg = tmp_path / "agentflow.toml"
    assert config.default_model({}) == ""                                    # no AGENTFLOW_CONFIG
    assert config.default_model({"AGENTFLOW_CONFIG": str(tmp_path / "missing.toml")}) == ""
    cfg.write_text('[queue]\ndelegate = true\n', encoding="utf-8")
    assert config.default_model({"AGENTFLOW_CONFIG": str(cfg)}) == ""         # no [dispatch]
    cfg.write_text('dispatch = "oops"\n', encoding="utf-8")                    # not a table
    assert config.default_model({"AGENTFLOW_CONFIG": str(cfg)}) == ""
    cfg.write_text('[dispatch]\ndefault_model = 42\n', encoding="utf-8")       # not a string
    assert config.default_model({"AGENTFLOW_CONFIG": str(cfg)}) == ""
    cfg.write_text('{not toml', encoding="utf-8")
    assert config.default_model({"AGENTFLOW_CONFIG": str(cfg)}) == ""


def test_free_fallback_model_reads_the_dispatch_section(tmp_path):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[dispatch]\nfree_fallback_model = "swe-2-1-high"\n', encoding="utf-8")
    assert config.free_fallback_model({"AGENTFLOW_CONFIG": str(cfg)}) == "swe-2-1-high"


def test_free_fallback_model_unset_or_malformed_is_no_fallback(tmp_path):
    cfg = tmp_path / "agentflow.toml"
    assert config.free_fallback_model({}) == ""                              # no AGENTFLOW_CONFIG
    assert config.free_fallback_model({"AGENTFLOW_CONFIG": str(tmp_path / "missing.toml")}) == ""
    cfg.write_text('[queue]\ndelegate = true\n', encoding="utf-8")
    assert config.free_fallback_model({"AGENTFLOW_CONFIG": str(cfg)}) == ""   # no [dispatch]
    cfg.write_text('dispatch = "oops"\n', encoding="utf-8")                    # not a table
    assert config.free_fallback_model({"AGENTFLOW_CONFIG": str(cfg)}) == ""
    cfg.write_text('[dispatch]\nfree_fallback_model = 42\n', encoding="utf-8")  # not a string
    assert config.free_fallback_model({"AGENTFLOW_CONFIG": str(cfg)}) == ""
    cfg.write_text('{not toml', encoding="utf-8")
    assert config.free_fallback_model({"AGENTFLOW_CONFIG": str(cfg)}) == ""


def test_backlog_policy_path_named_or_defaulted(tmp_path):
    cfg = tmp_path / "agentflow.toml"
    assert config.backlog_policy_path({}) is None                           # no AGENTFLOW_CONFIG
    cfg.write_text('[install]\nstate_dir = "C:/state"\n', encoding="utf-8")
    assert config.backlog_policy_path({"AGENTFLOW_CONFIG": str(cfg)}) \
        == Path("C:/state") / "backlog_policy.yaml"
    cfg.write_text('[install]\nstate_dir = "C:/state"\n'
                   'backlog_policy = "C:/elsewhere/policy.yaml"\n', encoding="utf-8")
    assert config.backlog_policy_path({"AGENTFLOW_CONFIG": str(cfg)}) \
        == Path("C:/elsewhere/policy.yaml")
    cfg.write_text('{not toml', encoding="utf-8")
    assert config.backlog_policy_path({"AGENTFLOW_CONFIG": str(cfg)}) is None


def test_claude_cli_reads_the_cli_section(tmp_path):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[cli]\nclaude = "C:/bin/claude.exe"\n', encoding="utf-8")
    assert config.claude_cli({"AGENTFLOW_CONFIG": str(cfg)}) == "C:/bin/claude.exe"


def test_claude_cli_falls_back_to_plain_claude(tmp_path):
    assert config.claude_cli({}) == "claude"                                        # no AGENTFLOW_CONFIG
    assert config.claude_cli({"AGENTFLOW_CONFIG": str(tmp_path / "missing.toml")}) == "claude"
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[install]\nname = "tower-b"\n', encoding="utf-8")
    assert config.claude_cli({"AGENTFLOW_CONFIG": str(cfg)}) == "claude"            # no [cli]
    assert config.claude_cli({"DQ_CLAUDE_CLI": "env-claude"}) == "env-claude"       # env wins


def test_claude_cli_rereads_the_environment_per_call(tmp_path, monkeypatch):
    """The hermetic-suite regression guard: bound at import, the old CLAUDE_CLI
    constant resolved AGENTFLOW_CONFIG once, before conftest's env scrub, so
    resolve_cli returned the real install's path on a configured machine and
    the test's mocked shutil.which never ran (Tower, 2026-09-22). Read per
    call, the same env a test controls decides."""
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[cli]\nclaude = "C:/bin/claude.exe"\n', encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    assert config.claude_cli() == "C:/bin/claude.exe"
    monkeypatch.delenv("AGENTFLOW_CONFIG")
    assert config.claude_cli() == "claude"


def test_devin_cli_path_reads_the_cli_section(tmp_path):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[cli]\ndevin = "C:/bin/devin.exe"\n', encoding="utf-8")
    assert config.devin_cli_path({"AGENTFLOW_CONFIG": str(cfg)}) == "C:/bin/devin.exe"


def test_devin_cli_path_rereads_the_environment_per_call(tmp_path, monkeypatch):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[cli]\ndevin = "C:/bin/devin.exe"\n', encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    assert config.devin_cli_path() == "C:/bin/devin.exe"
    monkeypatch.delenv("AGENTFLOW_CONFIG")
    assert config.devin_cli_path({}, which=lambda _n: None) is None     # no personal fallback
    monkeypatch.setenv("DEVIN_CLI_PATH", "env-devin")                               # env wins
    assert config.devin_cli_path() == "env-devin"


def test_devin_cli_path_is_none_when_nothing_resolves():
    assert config.devin_cli_path({}, which=lambda _n: None) is None


def test_devin_cli_path_falls_back_to_path():
    assert config.devin_cli_path({}, which=lambda _n: "C:/PATH/devin.exe") == "C:/PATH/devin.exe"


def test_devin_cli_path_prefers_configuration_over_path(tmp_path):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[cli]\ndevin = "C:/bin/devin.exe"\n', encoding="utf-8")
    on_path = lambda _n: "C:/PATH/devin.exe"
    assert config.devin_cli_path({"AGENTFLOW_CONFIG": str(cfg)}, which=on_path) == "C:/bin/devin.exe"
    assert config.devin_cli_path({"DEVIN_CLI_PATH": "env-devin"}, which=on_path) == "env-devin"


def test_antigravity_cli_path_reads_the_cli_section(tmp_path):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[cli]\nantigravity = "C:/bin/agy.exe"\n', encoding="utf-8")
    assert config.antigravity_cli_path({"AGENTFLOW_CONFIG": str(cfg)}) == "C:/bin/agy.exe"


def test_antigravity_cli_path_is_none_when_nothing_resolves():
    assert config.antigravity_cli_path({}, which=lambda _n: None) is None


def test_antigravity_cli_path_falls_back_to_path():
    # agy is not on PATH even when installed - but an install that put it there
    # still resolves, and `agy` (not a path to someone else's profile) is asked.
    assert config.antigravity_cli_path({}, which=lambda _n: "C:/PATH/agy.exe") == "C:/PATH/agy.exe"


def test_antigravity_cli_path_prefers_configuration_over_path(tmp_path):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[cli]\nantigravity = "C:/bin/agy.exe"\n', encoding="utf-8")
    on_path = lambda _n: "C:/PATH/agy.exe"
    assert config.antigravity_cli_path({"AGENTFLOW_CONFIG": str(cfg)}, which=on_path) == "C:/bin/agy.exe"
    assert config.antigravity_cli_path({"ANTIGRAVITY_CLI_PATH": "env-agy"}, which=on_path) == "env-agy"


def test_loop_state_file_reads_state_dir_and_appends_state_json(tmp_path):
    """loop_state_file() returns <state_dir>/state.json, the file the loop writes."""
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[install]\nstate_dir = "C:/state"\n', encoding="utf-8")
    assert config.loop_state_file({"AGENTFLOW_CONFIG": str(cfg)}) == Path("C:/state") / "state.json"


def test_loop_state_file_expands_env_vars_in_state_dir(tmp_path, monkeypatch):
    """loop_state_file() applies ~/env-var expansion like agentflow_loop does -
    os.path.expandvars, so the variable is written in this platform's syntax
    (%VAR% on Windows, $VAR elsewhere) and set by the test, not inherited."""
    monkeypatch.setenv("AF_TEST_STATE_ROOT", str(tmp_path))
    var = "%AF_TEST_STATE_ROOT%" if sys.platform == "win32" else "$AF_TEST_STATE_ROOT"
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(f'[install]\nstate_dir = "{var}/agentflow_state"\n', encoding="utf-8")
    result = config.loop_state_file({"AGENTFLOW_CONFIG": str(cfg)})
    assert result == tmp_path / "agentflow_state" / "state.json"


def test_loop_state_file_missing_env_returns_none():
    """No AGENTFLOW_CONFIG env var → None."""
    assert config.loop_state_file({}) is None


def test_loop_state_file_missing_config_file_returns_none(tmp_path):
    """Unreadable config file → None."""
    assert config.loop_state_file({"AGENTFLOW_CONFIG": str(tmp_path / "missing.toml")}) is None


def test_loop_state_file_missing_install_section_returns_none(tmp_path):
    """No [install] section → None."""
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[queue]\ndelegate = true\n', encoding="utf-8")
    assert config.loop_state_file({"AGENTFLOW_CONFIG": str(cfg)}) is None


def test_loop_state_file_missing_state_dir_returns_none(tmp_path):
    """[install] present but no state_dir key → None."""
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[install]\nname = "tower-b"\n', encoding="utf-8")
    assert config.loop_state_file({"AGENTFLOW_CONFIG": str(cfg)}) is None


def test_loop_state_file_malformed_toml_returns_none(tmp_path):
    """Invalid TOML → None."""
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('{not valid toml', encoding="utf-8")
    assert config.loop_state_file({"AGENTFLOW_CONFIG": str(cfg)}) is None
