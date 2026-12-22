"""The setup wizard: writes a valid toml, detects instead of asking, never
touches the network, real CLIs or real scheduled tasks - every seam is faked."""

import json
import tomllib
from pathlib import Path

import pytest

from agentflow_loop import config, setup


def canned(*answers):
    """An `input` replacement: one canned line per call, then Enter forever."""
    it = iter(answers)
    return lambda prompt="": next(it, "")


def kwargs(tmp_path, answers=(), **overrides):
    """Seams for a scratch run: no real PATH, env, tasks, CLIs or doctor."""
    ws = tmp_path / "ws"
    args = dict(
        ask=canned("mybox", str(ws), "newcomer", *answers),
        which=lambda name: None,
        env={"LOCALAPPDATA": str(tmp_path / "local"), "APPDATA": str(tmp_path / "roaming")},
        config_path=tmp_path / "repo" / "agentflow.toml",
        repo_root=tmp_path / "repo",
        run_cmd=lambda argv: 0,
        register_task=lambda s, w: 0,
        probe=lambda argv, env: None,
        devin_default=str(tmp_path / "no-devin" / "devin.exe"),
        doctor_fn=lambda s: 0,
    )
    args.update(overrides)
    # The fake checkout carries the real beat-allowlist template - every wizard
    # run then merges it into <ws>/.claude/settings.json for real.
    template = Path(args["repo_root"]) / "docs" / "templates" / "claude-settings-beat.json"
    template.parent.mkdir(parents=True, exist_ok=True)
    template.write_text(
        (config.REPO_ROOT / setup.BEAT_SETTINGS_TEMPLATE).read_text(encoding="utf-8"),
        encoding="utf-8")
    return args


def test_wizard_writes_a_valid_toml(tmp_path):
    args = kwargs(tmp_path)
    assert setup.run(**args) == 0
    st = config.load(args["config_path"])
    assert st.name == "mybox"
    assert st.workspace == tmp_path / "ws"
    assert st.approvers == ("newcomer",)
    assert st.secrets_file == st.state_dir / setup.SECRETS_FILE
    assert st.state_dir.is_dir() and st.workspace.is_dir()
    # isolation: every collective/board knob off or absent
    assert st.collective.get("enabled") is False and st.collective.get("takeover") is False
    assert st.board_file is None and st.board_publish_repo is None
    # gitignored: agentflow.toml is covered by the repo's .gitignore
    assert not st.secrets_file.exists()          # no key pasted -> no file


def test_setup_writes_empty_protected(tmp_path):
    """2026-10-12: the wizard ships `protected = []` - no repo is protected by
    default; an install opts its own repos in by editing the key."""
    args = kwargs(tmp_path)
    assert setup.run(**args) == 0
    doc = tomllib.loads(args["config_path"].read_text(encoding="utf-8"))
    assert doc["repos"]["protected"] == []
    assert config.load(args["config_path"]).protected == frozenset()


def test_rerun_preserves_values(tmp_path):
    args = kwargs(tmp_path)
    setup.run(**args)
    before = tomllib.loads(args["config_path"].read_text(encoding="utf-8"))
    # second run: Enter on every question -> the written values come back unchanged
    args["ask"] = canned("", "", "", "")
    assert setup.run(**args) == 0
    after = tomllib.loads(args["config_path"].read_text(encoding="utf-8"))
    assert after["install"]["name"] == before["install"]["name"] == "mybox"
    assert after["install"]["workspace"] == before["install"]["workspace"]
    assert after["install"]["github_owner"] == before["install"]["github_owner"] == "newcomer"
    assert after["approvers"]["humans"] == ["newcomer"]


def test_a_pasted_key_lands_in_a_gitignored_secrets_file(tmp_path):
    args = kwargs(tmp_path, answers=("sk-or-abc123",))
    assert setup.run(**args) == 0
    st = config.load(args["config_path"])
    secrets = st.secrets_file
    assert secrets.is_file()
    assert "OPENROUTER_API_KEY=sk-or-abc123" in secrets.read_text(encoding="utf-8")
    # outside the repo (the config loader would refuse a state_dir inside one)
    assert args["repo_root"] not in secrets.resolve().parents
    assert setup.SECRETS_FILE in (secrets.parent / ".gitignore").read_text(encoding="utf-8")


def test_a_groq_key_gets_its_own_variable_name(tmp_path):
    args = kwargs(tmp_path, answers=("gsk_abc",))
    setup.run(**args)
    st = config.load(args["config_path"])
    assert "GROQ_API_KEY=gsk_abc" in st.secrets_file.read_text(encoding="utf-8")


def test_the_key_file_merges_instead_of_overwriting(tmp_path):
    args = kwargs(tmp_path, answers=("sk-or-first",))
    setup.run(**args)
    args["ask"] = canned("", "", "", "gsk_second")
    setup.run(**args)
    text = config.load(args["config_path"]).secrets_file.read_text(encoding="utf-8")
    assert "OPENROUTER_API_KEY=sk-or-first" in text and "GROQ_API_KEY=gsk_second" in text


def test_detected_clis_get_mcp_offers_and_real_account_ids(tmp_path):
    paths = {"claude": "C:/tools/claude.exe", "devin": "C:/tools/devin.exe",
             "openclaw": None, "gh": "C:/tools/gh.exe"}
    calls = []

    def probe(argv, env):
        if "claude" in argv[0]:
            return json.dumps({"loggedIn": True, "authMethod": "claude.ai", "orgId": "org-newcomer"})
        return "Team ID: team-9\nTier: pay-as-you-go\n"

    # answers: no key, Enter on the registration shape (the default), register both
    args = kwargs(tmp_path, answers=("", "", "y", "y"), which=lambda n: paths.get(n),
                  run_cmd=lambda argv: calls.append(argv) or 0, probe=probe)
    assert setup.run(**args) == 0

    # claude mcp add ran with forward-slash paths and the owner's actor
    [argv] = calls
    assert argv[0] == "C:/tools/claude.exe" and argv[1:4] == ["mcp", "add", "--scope"]
    assert "DQ_ACTOR=newcomer-claude" in argv
    assert "--" in argv and "directive_queue_mcp.launcher" in argv
    assert "\\" not in " ".join(argv[1:])              # the Tower bug: no backslashes

    # devin's entry was written into mcp_config.json, no human JSON paste
    mcp_cfg = tmp_path / "roaming" / "devin" / "mcp_config.json"
    entry = json.loads(mcp_cfg.read_text(encoding="utf-8"))["mcpServers"]["directive-queue"]
    assert entry["env"]["DQ_ACTOR"] == "devin"
    assert "\\" not in entry["command"]

    # detected account ids landed in the toml
    st = config.load(args["config_path"])
    assert st.claude.org_id == "org-newcomer" and st.devin.team_id == "team-9"


def _registration_paths(tmp_path):
    return dict(repo_root=tmp_path / "repo", workspace=tmp_path / "ws",
                config_path=tmp_path / "repo" / "agentflow.toml",
                state_dir=tmp_path / "state")


def test_registration_uses_the_launcher_by_default(tmp_path):
    paths = _registration_paths(tmp_path)
    argv = setup.claude_mcp_argv("claude", actor="newcomer-claude", **paths)
    assert "directive_queue_mcp.launcher" in argv
    assert "directive_queue_mcp.server" not in argv
    entry = setup.devin_mcp_entry(**paths)
    assert entry["args"] == ["-m", "directive_queue_mcp.launcher"]


def test_plain_server_opt_out_keeps_the_old_command(tmp_path):
    paths = _registration_paths(tmp_path)
    argv = setup.claude_mcp_argv("claude", actor="newcomer-claude", plain_server=True, **paths)
    assert "directive_queue_mcp.server" in argv
    assert "directive_queue_mcp.launcher" not in argv
    entry = setup.devin_mcp_entry(plain_server=True, **paths)
    assert entry["args"] == ["-m", "directive_queue_mcp.server"]


def _claude_only(tmp_path, answers, calls):
    return kwargs(tmp_path, answers=answers,
                  which=lambda n: "C:/tools/claude.exe" if n == "claude" else None,
                  run_cmd=lambda argv: calls.append(argv) or 0)


def test_the_default_registration_is_the_human_shape_with_no_queue_opt_in(tmp_path):
    calls = []
    args = _claude_only(tmp_path, ("", "", "y"), calls)
    assert setup.run(**args) == 0
    assert "DQ_ACTOR=newcomer-claude" in calls[0]
    assert "queue" not in tomllib.loads(args["config_path"].read_text(encoding="utf-8"))


def test_the_delegate_registration_writes_the_queue_opt_in(tmp_path):
    calls = []
    args = _claude_only(tmp_path, ("", "claude-mybox-overseer", "y"), calls)
    assert setup.run(**args) == 0
    assert "DQ_ACTOR=claude-mybox-overseer" in calls[0]
    queue = tomllib.loads(args["config_path"].read_text(encoding="utf-8"))["queue"]
    assert queue == {"delegate": True, "delegates": ["claude-mybox-overseer"]}
    config.load(args["config_path"])                    # still a valid install toml
    # a re-run's Enter keeps the delegate shape
    calls.clear()
    args["ask"] = canned("", "", "", "", "", "y")
    assert setup.run(**args) == 0
    assert "DQ_ACTOR=claude-mybox-overseer" in calls[0]
    assert "delegates" in tomllib.loads(args["config_path"].read_text(encoding="utf-8"))["queue"]


def test_missing_clis_print_suggestions_not_failures(tmp_path, capsys):
    calls = []
    args = kwargs(tmp_path, run_cmd=lambda argv: calls.append(argv) or 0)
    assert setup.run(**args) == 0
    out = capsys.readouterr().out
    assert "set [cli] devin or add devin to PATH" in out   # AGENT_HINTS["devin"]
    assert "not found" in out
    assert calls == []                                  # nothing was invoked


def test_an_ambient_anthropic_key_warns(tmp_path, capsys):
    env = {"LOCALAPPDATA": str(tmp_path / "local"), "ANTHROPIC_API_KEY": "sk-x"}
    setup.run(**kwargs(tmp_path, env=env))
    assert "ANTHROPIC_API_KEY" in capsys.readouterr().out


def test_pulse_and_web_tasks_are_registered(tmp_path):
    registered = []
    args = kwargs(tmp_path, register_task=lambda s, w: registered.append(w) or 0)
    setup.run(**args)
    assert "pulse" in registered          # the web portal is postponed in favor of the TUI


def test_pulse_and_collective_tasks_are_registered(tmp_path):
    """pulse keeps the loop alive; collective is what makes this install visible
    to its peers - an install setup never registered looks "not reachable"
    forever (the 2026-09-28 cleanroom record). The web portal stays postponed
    in favor of the TUI."""
    registered = []
    args = kwargs(tmp_path, register_task=lambda s, w: registered.append(w) or 0)
    setup.run(**args)
    assert registered == ["pulse", "collective"]


def test_the_wizard_ends_with_doctor(tmp_path):
    seen = []
    args = kwargs(tmp_path, doctor_fn=lambda s: seen.append(s) or 0)
    setup.run(**args)
    assert seen and seen[0].name == "mybox"


def test_devin_off_path_is_written_to_the_cli_section(tmp_path):
    fallback = tmp_path / "devin-bin" / "devin.exe"
    fallback.parent.mkdir(parents=True)
    fallback.write_text("x")
    args = kwargs(tmp_path, answers=("", "n"), devin_default=str(fallback))
    setup.run(**args)
    st = config.load(args["config_path"])
    assert st.devin_cli == fallback.as_posix()


def test_the_wizard_backs_up_an_existing_toml(tmp_path):
    args = kwargs(tmp_path)
    cfg = args["config_path"]
    cfg.parent.mkdir(parents=True, exist_ok=True)   # kwargs() pre-seeds the template under it
    seeded = '# hand-edited earlier\n[install]\nname = "old"\n'
    cfg.write_text(seeded, encoding="utf-8")
    original = cfg.read_bytes()          # write_text may CRLF-translate on Windows
    assert setup.run(**args) == 0
    assert cfg.with_suffix(cfg.suffix + ".bak").read_bytes() == original


def test_a_missing_owner_aborts_before_writing(tmp_path):
    args = kwargs(tmp_path, ask=canned("mybox", str(tmp_path / "ws"), ""))
    assert setup.run(**args) == 2
    assert not args["config_path"].exists()


# --- the beat's read-only permission allowlist (Beat_Read_Allowlist_Directive) -

# The whole grant, verbatim from the directive's section 3.1: reads only, plus
# the beat's own bookkeeping verbs as exact matches (Setup_Allowlist_Flag). No
# write, merge, send, set or approve tool is ever in it - those stay behind the
# classifier by design.
BEAT_RULES = [
    "Bash(git fetch:*)",
    "Bash(git status:*)",
    "Bash(git log:*)",
    "Bash(git diff:*)",
    "Bash(git worktree list:*)",
    "Bash(gh pr view:*)",
    "Bash(gh pr list:*)",
    "Bash(uv run agentflow mailbox read:*)",
    "Bash(uv run agentflow lint:*)",
    "Bash(uv run agentflow power)",
    "Bash(uv run agentflow doctor:*)",
    "Bash(uv run agentflow beat-digest)",
    "Bash(uv run agentflow beat-report)",
    "Bash(uv run agentflow wake check)",
    "Bash(uv run agentflow overseer status)",
    "Bash(date:*)",
    "mcp__directive-queue__mailbox_read",
    "mcp__directive-queue__swarm_status",
    "mcp__directive-queue__runs",
    "mcp__directive-queue__doctor",
    "mcp__directive-queue__whoami",
    "mcp__directive-queue__list_pending_directives",
    "mcp__directive-queue__get_directive_status",
]

# Verbs that would turn a read allowlist into a write one. `power` alone is a
# read (it prints the mode); "power:" would match `power <mode>`, so the
# colon form is forbidden while the bare rule stays allowed.
FORBIDDEN_VERBS = ("commit", "push", "merge", "rebase", "reset", "checkout",
                   "stash", "cherry-pick", "send", "set", "create", "approve",
                   "dispatch", "publish", "write", "edit", "delete", "update",
                   "install", "remove", "kill", "add", "power:", "ack", "watch")


def test_the_template_is_exactly_the_beat_reads():
    assert setup.beat_allowlist_rules() == BEAT_RULES


def test_the_template_has_no_write_shaped_rule():
    rules = setup.beat_allowlist_rules()
    assert "Bash(uv run agentflow:*)" not in rules       # never the wholesale form
    for rule in rules:
        hit = [verb for verb in FORBIDDEN_VERBS if verb in rule]
        assert not hit, f"{rule} contains write-shaped {hit}"


def test_merge_creates_an_absent_settings_file(tmp_path):
    path = tmp_path / "ws" / ".claude" / "settings.json"
    assert setup.merge_beat_allowlist(path, BEAT_RULES) == BEAT_RULES
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data == {"permissions": {"allow": BEAT_RULES}}


def test_merge_adds_only_missing_rules_and_preserves_everything_else(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({
        "permissions": {"allow": ["Bash(git status:*)", "Read(C:/tmp/**)"],
                        "deny": ["Bash(git push:*)"]},
        "statusLine": {"type": "command", "command": "x"}}), encoding="utf-8")
    added = setup.merge_beat_allowlist(path, BEAT_RULES)
    data = json.loads(path.read_text(encoding="utf-8"))
    assert added == [r for r in BEAT_RULES if r != "Bash(git status:*)"]
    allow = data["permissions"]["allow"]
    assert allow[:2] == ["Bash(git status:*)", "Read(C:/tmp/**)"]   # kept in place
    assert set(BEAT_RULES) <= set(allow)
    assert data["permissions"]["deny"] == ["Bash(git push:*)"]     # deny never touched
    assert data["statusLine"]["command"] == "x"                    # unknown keys preserved


def test_merge_on_a_complete_file_changes_nothing_not_even_the_bytes(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"permissions": {"allow": list(BEAT_RULES),
                                                "deny": ["Bash(x)"]}}),
                    encoding="utf-8")
    before = path.read_bytes()
    assert setup.merge_beat_allowlist(path, BEAT_RULES) == []
    assert path.read_bytes() == before                            # idempotent: no rewrite


def test_merge_refuses_a_file_it_cannot_read(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text("{ not json", encoding="utf-8")
    with pytest.raises(ValueError):
        setup.merge_beat_allowlist(path, BEAT_RULES)
    assert path.read_text(encoding="utf-8") == "{ not json"       # never merged blind
    path.write_text("[1, 2]", encoding="utf-8")                   # parses, wrong shape
    with pytest.raises(ValueError):
        setup.merge_beat_allowlist(path, BEAT_RULES)


def test_the_wizard_merges_the_allowlist_into_project_settings(tmp_path):
    args = kwargs(tmp_path)
    assert setup.run(**args) == 0
    data = json.loads((tmp_path / "ws" / ".claude" / "settings.json")
                      .read_text(encoding="utf-8"))
    assert data["permissions"]["allow"] == BEAT_RULES


def test_allowlist_only_merges_without_running_the_wizard(tmp_path):
    """`--allowlist` runs only 3.1: no questions, no toml write, no MCP/task
    registration, no doctor - just the merge, here re-adding dropped rules."""
    args = kwargs(tmp_path)
    setup.run(**args)
    path = tmp_path / "ws" / ".claude" / "settings.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["permissions"]["allow"] = data["permissions"]["allow"][:5]
    path.write_text(json.dumps(data), encoding="utf-8")

    def no_ask(prompt=""):
        raise AssertionError("--allowlist must never ask")

    ran = []
    assert setup.run(**{**args, "allowlist_only": True, "ask": no_ask,
                        "doctor_fn": lambda s: ran.append("doctor") or 0,
                        "register_task": lambda s, w: ran.append("task") or 0,
                        "run_cmd": lambda argv: ran.append("cmd") or 0}) == 0
    assert ran == []
    allow = json.loads(path.read_text(encoding="utf-8"))["permissions"]["allow"]
    assert allow == BEAT_RULES


def test_allowlist_only_without_a_config_uses_the_overseer_project_dir(tmp_path, capsys):
    """No [install] workspace to read: the overseer's project dir (the repo's
    parent) is the settings scope the beat reads anyway."""
    repo_root = tmp_path / "Github" / "AgentFlow"
    args = kwargs(tmp_path, config_path=tmp_path / "absent" / "agentflow.toml",
                  repo_root=repo_root)
    assert setup.run(**{**args, "allowlist_only": True}) == 0
    path = repo_root.parent / ".claude" / "settings.json"
    assert json.loads(path.read_text(encoding="utf-8"))["permissions"]["allow"] \
        == BEAT_RULES
    assert "overseer's project dir" in capsys.readouterr().out


def test_setup_cli_exposes_allowlist_flag(monkeypatch):
    """Setup_Allowlist_Flag: doctor's advice is a runnable command."""
    import argparse

    from agentflow_loop import cli
    from agentflow_loop.cli_commands import setup as setup_cmd
    ap = argparse.ArgumentParser(prog="agentflow")
    setup_cmd.add_parser(ap.add_subparsers(dest="cmd", required=True))
    assert ap.parse_args(["setup", "--allowlist"]).allowlist is True
    assert ap.parse_args(["setup"]).allowlist is False
    calls = []
    monkeypatch.setattr(setup, "run", lambda allowlist_only=False: calls.append(allowlist_only) or 0)
    assert cli.main(["setup", "--allowlist"]) == 0
    assert cli.main(["setup"]) == 0
    assert calls == [True, False]


def test_the_four_beat_commands_are_granted_exactly():
    rules = setup.beat_allowlist_rules()
    granted = ["Bash(uv run agentflow beat-digest)", "Bash(uv run agentflow beat-report)",
               "Bash(uv run agentflow wake check)", "Bash(uv run agentflow overseer status)"]
    assert all(r in rules for r in granted)
    assert not any(r.endswith(":*)") for r in granted)
    for absent in ("Bash(uv run agentflow wake)", "Bash(uv run agentflow wake ack)",
                   "Bash(uv run agentflow wake watch)",
                   "Bash(uv run agentflow beat-digest --ack)",
                   "Bash(uv run agentflow merge)", "Bash(uv run agentflow mailbox send)"):
        assert absent not in rules
    assert len(rules) == 23
