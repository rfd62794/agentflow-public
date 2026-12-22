import json
from types import SimpleNamespace

from agentflow_loop import accounts

CLAUDE_OK = json.dumps({"loggedIn": True, "authMethod": "claude.ai", "orgId": "org-1", "email": "a@b"})
DEVIN_OK = """Logged in (via Devin).

User:
  Email:             a@b
Account:
  Tier:              Devin Pro
  Team ID:           devin-team$account-abc
"""


def s(auth="claude.ai", key_env=""):
    return SimpleNamespace(
        claude=SimpleNamespace(auth_method=auth, org_id="org-1", api_key_env=key_env),
        devin=SimpleNamespace(team_id="devin-team$account-abc"),
        claude_cli="claude", devin_cli="devin")


def fake(out):
    seen = {}
    def run(cmd, env):
        seen["cmd"], seen["env"] = cmd, env
        return out
    run.seen = seen
    return run


def test_claude_match():
    assert accounts.check_claude(s(), run=fake(CLAUDE_OK)).ok


def test_claude_wrong_org_names_both():
    r = accounts.check_claude(s(), run=fake(CLAUDE_OK.replace("org-1", "org-2")))
    assert not r.ok and "org-1" in r.detail and "org-2" in r.detail


def test_claude_logged_out_fails():
    assert not accounts.check_claude(s(), run=fake(json.dumps({"loggedIn": False}))).ok


def test_unreadable_output_fails_closed():
    assert not accounts.check_claude(s(), run=fake("error: unknown command")).ok
    assert not accounts.check_claude(s(), run=fake(None)).ok
    assert not accounts.check_devin(s(), run=fake("")).ok


def test_devin_match_and_mismatch():
    assert accounts.check_devin(s(), run=fake(DEVIN_OK)).ok
    assert not accounts.check_devin(s(), run=fake(DEVIN_OK.replace("abc", "xyz"))).ok


def test_child_env_drops_ambient_key_and_venv():
    from directive_queue_mcp import runner
    env = accounts.child_env(s(), base={"ANTHROPIC_API_KEY": "k", "VIRTUAL_ENV": "v", "PYTHONPATH": "p", "PATH": "x"})
    assert env == {"PATH": "x", **runner.NO_BROWSER_ENV}


def test_child_env_passes_the_named_key_in_api_key_mode():
    env = accounts.child_env(s("api_key", "CO_KEY"), base={"ANTHROPIC_API_KEY": "ambient", "CO_KEY": "team"})
    assert env["ANTHROPIC_API_KEY"] == "team"


def test_status_is_read_with_the_child_environment():
    run = fake(CLAUDE_OK)
    accounts.check_claude(s(), run=run)
    assert run.seen["cmd"][-2:] == ["auth", "status"]
    assert "ANTHROPIC_API_KEY" not in run.seen["env"]


def test_unreadable_status_says_what_the_cli_printed():
    r = accounts.check_devin(s(), run=fake("Logged in (via Devin).\nerror: team settings unavailable"))
    assert not r.ok and "team settings unavailable" in r.detail
    assert "did not start" in accounts.check_claude(s(), run=fake(None)).detail


def test_devin_status_is_retried_when_its_server_fetch_times_out():
    # Measured 2026-09-21: 1 in 5 `devin auth status` calls prints "Failed to fetch from server:
    # Timed out after 10s" and no Account section. A transient timeout must not skip a tick.
    outs = iter(["Logged in (via Devin).\n  Failed to fetch from server: Timed out after 10s", DEVIN_OK])
    assert accounts.check_devin(s(), run=lambda cmd, env: next(outs)).ok


def test_devin_status_still_fails_closed_after_retries():
    calls = []
    r = accounts.check_devin(s(), run=lambda cmd, env: calls.append(1) or "Failed to fetch from server")
    assert not r.ok and len(calls) == 3


def test_check_all_runs_only_the_declared_accounts():
    settings = s()
    settings.accounts_required = ("devin",)
    calls = []
    def run(cmd, env):
        calls.append(cmd[0])
        return DEVIN_OK if cmd[0] == "devin" else "error: claude is not installed"
    checks = accounts.check_all(settings, run=run)
    assert calls == ["devin"]
    assert [c.tool for c in checks] == ["devin"] and all(c.ok for c in checks)


def test_check_all_defaults_to_both_accounts_in_order():
    calls = []
    def run(cmd, env):
        calls.append(cmd[0])
        return CLAUDE_OK if cmd[0] == "claude" else DEVIN_OK
    checks = accounts.check_all(s(), run=run)
    assert calls == ["claude", "devin"]
    assert [c.tool for c in checks] == ["claude", "devin"]


def test_check_all_keeps_the_declared_order():
    settings = s()
    settings.accounts_required = ("devin", "claude")
    calls = []
    def run(cmd, env):
        calls.append(cmd[0])
        return CLAUDE_OK if cmd[0] == "claude" else DEVIN_OK
    checks = accounts.check_all(settings, run=run)
    assert calls == ["devin", "claude"]
    assert [c.tool for c in checks] == ["devin", "claude"]
