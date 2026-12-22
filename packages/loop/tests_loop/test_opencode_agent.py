import hashlib
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_free.opencode_usage import UsageReading, WINDOW_NAMES, Window
from agentflow_loop import cli, opencode_agent, opencode_agent_env, opencode_agent_guard
from agentflow_loop import opencode_agent_proc
from agentflow_loop.cli_commands import opencode as opencode_cmd

KEY_VAR = "OPENCODE_API_KEY"
MODEL = "opencode-go/claude-haiku-5-5"
CLI = "C:/fake/opencode-cli.exe"
RESET = datetime(2026, 12, 3, tzinfo=timezone.utc)


def reading(percent=10.0):
    return UsageReading({name: Window("ok", float(percent), RESET) for name in WINDOW_NAMES})


def unknown_reading():
    return UsageReading({name: Window("unknown", None, None) for name in WINDOW_NAMES})


def cfg(**overrides):
    base = {
        "enabled": True,
        "allowed_repos": ["Demo"],
        "models": [MODEL],
        "max_percent": 80,
        "timeout_s": 900,
        "cli": CLI,
    }
    base.update(overrides)
    return base


def ready_state(state_dir, *, models=True, smoke=True):
    """A state dir holding D2's registry (model allowed) and a PASS smoke record."""
    folder = Path(state_dir) / "opencode"
    folder.mkdir(parents=True, exist_ok=True)
    if models and not (folder / "models.json").exists():
        (folder / "models.json").write_text(json.dumps({
            "models": [{"id": "claude-haiku-5-5", "scope": "ok"}]}), encoding="utf-8")
    if smoke:
        (folder / "smoke.json").write_text(json.dumps({
            "pass": True, "cli_version": "2.4.3", "date": "2026-12-02",
            "config_sha256": opencode_agent.config_sha256()}), encoding="utf-8")
    return Path(state_dir)


@pytest.fixture(autouse=True)
def no_real_key(monkeypatch):
    monkeypatch.delenv(KEY_VAR, raising=False)


def test_check_enabled_false_is_the_first_refusal():
    assert opencode_agent.check("NotAllowed", "not-a-model", {}, unknown_reading()) == \
        "opencode agent disabled until smoke test recorded"


def test_default_config_refuses_every_repo():
    assert opencode_agent.check("Demo", MODEL, {"enabled": True}, reading()) == \
        "repo not allow-listed for opencode"


def test_allow_listed_repo_and_default_model_pass(tmp_path):
    assert opencode_agent.check("Demo", MODEL, cfg(state_dir=ready_state(tmp_path)),
                                reading()) is None


def test_a_model_outside_the_allow_list_refuses():
    assert opencode_agent.check("Demo", "opencode-go/other", cfg(), reading()) == \
        "model not allow-listed"


def test_unknown_usage_refuses(tmp_path):
    assert opencode_agent.check("Demo", MODEL, cfg(state_dir=ready_state(tmp_path)),
                                unknown_reading()) == \
        "usage unknown or at limit"


def test_a_window_at_80_refuses(tmp_path):
    assert opencode_agent.check("Demo", MODEL, cfg(state_dir=ready_state(tmp_path)),
                                reading(80)) == \
        "usage unknown or at limit"


def test_registry_refusal_wins_even_when_the_model_is_allow_listed(tmp_path):
    folder = tmp_path / "opencode"
    folder.mkdir()
    (folder / "models.json").write_text(json.dumps({
        "models": [{"id": "claude-haiku-5-5", "scope": "refused"}]
    }), encoding="utf-8")
    assert opencode_agent.check("Demo", MODEL, cfg(state_dir=tmp_path), reading()) == \
        "model refused: hosted outside Europe and the United States"


def test_normalise_config_falls_back_to_closed_defaults():
    clean = opencode_agent.normalise_config({
        "cli": 3,
        "allowed_repos": "Demo",
        "models": MODEL,
        "max_percent": "80",
        "timeout_s": 0,
        "enabled": "true",
    })
    assert clean == {
        "cli": "",
        "allowed_repos": [],
        "models": [MODEL],
        "max_percent": 80,
        "timeout_s": 900,
        "enabled": False,
    }
    assert opencode_agent.normalise_config({"max_percent": 101})["max_percent"] == 80
    assert opencode_agent.normalise_config({"timeout_s": 3600})["timeout_s"] == 3600
    assert opencode_agent.normalise_config({"timeout_s": 3601})["timeout_s"] == 900
    assert opencode_agent.normalise_config({"enabled": "smoke"})["enabled"] == "smoke"


def test_build_argv_is_the_exact_positional_prompt_form():
    assert opencode_agent.build_argv("opencode-cli", MODEL, "do one thing") == [
        "opencode-cli", "run", "--model", MODEL, "--format", "json",
        "--archived", "--standalone", "--auto", "--", "do one thing",
    ]


def test_build_argv_prompt_file_form_omits_the_message():
    argv = opencode_agent.build_argv("opencode-cli", MODEL, "ignored",
                                     prompt_file="C:/tmp/prompt.md")
    assert argv == [
        "opencode-cli", "run", "--model", MODEL, "--format", "json",
        "--archived", "--standalone", "--auto", "--file", "C:/tmp/prompt.md",
        "--", "Follow the instructions in the attached file.",
    ]
    assert "ignored" not in argv


def test_build_env_is_an_allow_list_that_keeps_path_and_sets_the_key():
    parent = {
        "Path": "C:/Windows", "SystemRoot": "C:/Windows", "TEMP": "C:/t", "HOME": "h",
        "PROCESSOR_ARCHITECTURE": "AMD64", "USERPROFILE": "C:/Users/x",
        "UNRELATED": "drop", "ANTHROPIC_API_KEY": "a", "AWS_SECRET_ACCESS_KEY": "b",
        "aws_access_key_id": "c", "SECRET_KEY": "d", "API_KEY": "e", "TS_AUTHKEY": "f",
        "DB_PASSWORD": "g", "GOOGLE_APPLICATION_CREDENTIALS": "h", "GIT_ASKPASS": "i",
        "SSH_AUTH_SOCK": "j", "GCM_CREDENTIAL_STORE": "k", "AGENTFLOW_CONFIG": "l",
        "DQ_ACTOR": "m", "OPENCODE_CONFIG": "evil.json", "OPENCODE_CONFIG_CONTENT": "{}",
        "OPENCODE_PERMISSION": "{}", "GITHUB_TOKEN": "n", KEY_VAR: "old",
    }
    env = opencode_agent.build_env(parent, "go-key", scratch="C:/scratch",
                                   config_path="C:/wt/opencode.json")
    kept = {"Path", "SystemRoot", "TEMP", "HOME", "PROCESSOR_ARCHITECTURE", "USERPROFILE"}
    assert kept <= set(env)
    generated = {"GIT_TERMINAL_PROMPT", "GCM_INTERACTIVE", "GIT_CONFIG_NOSYSTEM",
                 "GIT_CONFIG_GLOBAL", "GH_CONFIG_DIR", "OPENCODE_CONFIG", KEY_VAR,
                 "OPENCODE_DISABLE_CLAUDE_CODE"}
    assert set(env) == kept | generated
    assert env[KEY_VAR] == "go-key"
    assert env["OPENCODE_CONFIG"] == "C:/wt/opencode.json"
    assert env["GIT_TERMINAL_PROMPT"] == "0" and env["GCM_INTERACTIVE"] == "never"
    assert env["GIT_CONFIG_GLOBAL"].startswith("C:/scratch")
    assert env["GH_CONFIG_DIR"].startswith("C:/scratch")


@pytest.mark.parametrize("parent", [{}, {"OPENCODE_DISABLE_CLAUDE_CODE": "0"}],
                         ids=["unset", "inherited-off"])
def test_build_env_always_stops_the_child_loading_the_claude_folder(parent):
    env = opencode_agent.build_env(parent, "go-key")
    assert env["OPENCODE_DISABLE_CLAUDE_CODE"] == "1"


def test_a_key_only_in_the_secrets_file_is_found(tmp_path):
    secrets = tmp_path / "secrets.env"
    secrets.write_text(f"{KEY_VAR}=file-key\n", encoding="utf-8")
    settings = SimpleNamespace(secrets_file=secrets)
    assert opencode_agent._key(settings) == "file-key"


def test_the_environment_key_wins_over_the_secrets_file(tmp_path, monkeypatch):
    secrets = tmp_path / "secrets.env"
    secrets.write_text(f"{KEY_VAR}=file-key\n", encoding="utf-8")
    monkeypatch.setenv(KEY_VAR, "env-key")
    settings = SimpleNamespace(secrets_file=secrets)
    assert opencode_agent._key(settings) == "env-key"


def test_project_config_has_every_deny_after_the_broad_allow():
    config = opencode_agent.build_project_config()
    permission = config["permission"]
    assert list(permission["bash"])[0] == "*"
    for pattern in ("git push*", "*git*push*", "*git*remote*", "*git*config*", "gh *", "gh*",
                    "*gh.exe*", "*\\gh*", "*&& gh *", "curl*", "*Invoke-WebRequest*",
                    "*iwr *", "powershell*", "pwsh*", "*.env*"):
        assert permission["bash"][pattern] == "deny", pattern
    assert permission["external_directory"] == "deny"
    assert permission["webfetch"] == "deny"
    assert list(permission["read"]) == ["*", "*.env", "*.env.*"]
    assert list(permission["edit"]) == ["*", "*.env", "*.env.*"]
    assert opencode_agent.permission_order_ok(config) is True


def test_permission_order_rejects_deny_before_allow_and_a_tool_with_no_deny():
    assert opencode_agent.permission_order_ok(
        {"permission": {"bash": {"git push*": "deny", "*": "allow"}}}) is False
    assert opencode_agent.permission_order_ok(
        {"permission": {"bash": {"*": "allow"}}}) is False
    assert opencode_agent.permission_order_ok(
        {"permission": {"webfetch": "allow", "bash": {"*": "allow", "x": "deny"}}}) is False


def make_worktree(tmp_path, branch="directive/demo", live_name="Demo", dirname="Demo--demo"):
    """A real-shaped worktree: <live>/.git/worktrees/<n> admin dir with a back pointer."""
    admin = tmp_path / live_name / ".git" / "worktrees" / "demo"
    admin.mkdir(parents=True)
    (admin / "HEAD").write_text(f"ref: refs/heads/{branch}\n", encoding="utf-8")
    worktree = tmp_path / ".worktrees" / dirname
    worktree.mkdir(parents=True)
    (worktree / ".git").write_text(f"gitdir: {admin}\n", encoding="utf-8")
    (admin / "gitdir").write_text(f"{worktree / '.git'}\n", encoding="utf-8")
    return worktree


def make_settings(tmp_path, opencode=None, secrets_file=None, ready=True):
    state = tmp_path / "state"
    if ready:
        ready_state(state)
    return SimpleNamespace(
        workspace=tmp_path / "live",
        state_dir=state,
        ledger_file=state / "ledger.jsonl",
        secrets_file=secrets_file,
        opencode=good_run_cfg() if opencode is None else opencode,
    )


def good_run_cfg():
    return cfg()


def usage_pair(before=10, after=20):
    calls = []

    def usage(settings, now=None, read_secret=None):
        calls.append(settings)
        return reading(before if len(calls) == 1 else after)

    return usage, calls


def ok_runner(seen, stdout="done"):
    def runner(argv, env, cwd, timeout):
        seen.update(argv=argv, env=env, cwd=cwd, timeout=timeout,
                    config_existed=(cwd / "opencode.json").exists())
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")
    return runner


def test_enabled_false_refuses_before_any_runner_call(tmp_path):
    worktree = make_worktree(tmp_path)
    settings = make_settings(tmp_path, opencode={})
    usage, _calls = usage_pair()
    runner_calls = []
    result = opencode_agent.run(settings, "Demo", worktree, "prompt",
                                runner=lambda *a: runner_calls.append(a), usage_fn=usage)
    assert result.ok is False
    assert result.reason == "opencode agent disabled until smoke test recorded"
    assert runner_calls == []
    assert not settings.ledger_file.exists()


def test_an_invalid_worktree_refuses(tmp_path, monkeypatch):
    monkeypatch.setenv(KEY_VAR, "go-key")
    settings = make_settings(tmp_path)
    usage, _calls = usage_pair()
    result = opencode_agent.run(settings, "Demo", tmp_path / "not-a-worktree", "prompt",
                                runner=ok_runner({}), usage_fn=usage)
    assert result.ok is False and result.reason == "not a .worktrees git worktree"


def test_an_existing_opencode_json_refuses_and_is_left_untouched(tmp_path, monkeypatch):
    monkeypatch.setenv(KEY_VAR, "go-key")
    worktree = make_worktree(tmp_path)
    existing = worktree / "opencode.json"
    existing.write_text("existing", encoding="utf-8")
    settings = make_settings(tmp_path)
    usage, _calls = usage_pair()
    runner_calls = []
    result = opencode_agent.run(settings, "Demo", worktree, "prompt",
                                runner=lambda *a: runner_calls.append(a), usage_fn=usage)
    assert result.ok is False and result.reason == "worktree already has opencode.json"
    assert existing.read_text(encoding="utf-8") == "existing"
    assert runner_calls == []


def test_a_successful_run_spawns_once_records_one_scrubbed_ledger_row(tmp_path, monkeypatch):
    secret = "oc-test-key-123"
    monkeypatch.setenv(KEY_VAR, secret)
    worktree = make_worktree(tmp_path)
    settings = make_settings(tmp_path)
    usage, _calls = usage_pair(10, 20)
    seen = {}
    result = opencode_agent.run(settings, "Demo", worktree, "do the task",
                                runner=ok_runner(seen, stdout=f"answer {secret}"),
                                usage_fn=usage)
    assert result.ok is True and result.reason == "ok" and result.exit_code == 0
    assert seen["argv"] == opencode_agent.build_argv(CLI, MODEL, "do the task")
    assert seen["env"]["OPENCODE_CONFIG"] == str(worktree / "opencode.json")
    assert "GIT_CONFIG_GLOBAL" in seen["env"] and "AWS_SECRET_ACCESS_KEY" not in seen["env"]
    assert seen["cwd"] == worktree
    assert seen["timeout"] == 900
    assert seen["config_existed"] is True
    assert seen["env"][KEY_VAR] == secret
    assert not (worktree / "opencode.json").exists()
    assert result.percent_before == 10 and result.percent_after == 20
    assert secret not in result.output_tail and secret not in repr(result)

    lines = settings.ledger_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    row = json.loads(lines[0])
    assert row["agent"] == "opencode"
    assert row["task"] == "Demo/directive/demo"
    assert row["model"] == MODEL
    assert row["usage_before"] == 10 and row["usage_after"] == 20
    assert row["cost_basis"] == "subscription-flat" and row["ok"] is True
    assert isinstance(row["seconds"], (int, float))
    assert "do the task" not in lines[0]
    assert secret not in lines[0]


@pytest.mark.parametrize("prompt", ["x" * 8001, "-starts-like-a-flag"],
                         ids=["over-8000", "leading-dash"])
def test_long_or_flag_like_prompt_uses_a_temp_file_and_deletes_it(tmp_path, monkeypatch, prompt):
    monkeypatch.setenv(KEY_VAR, "go-key")
    worktree = make_worktree(tmp_path)
    settings = make_settings(tmp_path)
    usage, _calls = usage_pair()
    seen = {}

    def runner(argv, env, cwd, timeout):
        path = Path(argv[argv.index("--file") + 1])
        seen.update(argv=argv, path=path, existed=path.exists(), text=path.read_text(encoding="utf-8"))
        return SimpleNamespace(returncode=0, stdout="done", stderr="")

    result = opencode_agent.run(settings, "Demo", worktree, prompt,
                                runner=runner, usage_fn=usage)
    assert result.ok is True
    assert "--file" in seen["argv"]
    assert prompt not in seen["argv"]
    assert seen["argv"] == opencode_agent.build_argv(CLI, MODEL, prompt,
                                                     prompt_file=seen["path"])
    assert seen["existed"] is True and seen["text"] == prompt
    assert not seen["path"].is_relative_to(worktree)
    assert not seen["path"].exists()


def test_a_runner_timeout_returns_ok_false_removes_files_and_records(tmp_path, monkeypatch):
    monkeypatch.setenv(KEY_VAR, "go-key")
    worktree = make_worktree(tmp_path)
    settings = make_settings(tmp_path)
    usage, _calls = usage_pair()

    def timeout_runner(argv, env, cwd, timeout):
        raise subprocess.TimeoutExpired(argv, timeout)

    result = opencode_agent.run(settings, "Demo", worktree, "prompt",
                                runner=timeout_runner, usage_fn=usage)
    assert result.ok is False and "timeout" in result.reason
    assert result.exit_code is None
    assert not (worktree / "opencode.json").exists()
    row = json.loads(settings.ledger_file.read_text(encoding="utf-8").splitlines()[0])
    assert row["ok"] is False


def test_a_runner_exception_returns_ok_false_without_the_exception_text(tmp_path, monkeypatch):
    monkeypatch.setenv(KEY_VAR, "go-key")
    worktree = make_worktree(tmp_path)
    settings = make_settings(tmp_path)
    usage, _calls = usage_pair()

    def broken(argv, env, cwd, timeout):
        raise RuntimeError("sensitive detail")

    result = opencode_agent.run(settings, "Demo", worktree, "prompt",
                                runner=broken, usage_fn=usage)
    assert result.ok is False
    assert result.reason == "runner error: RuntimeError"
    assert "sensitive detail" not in repr(result)


def test_a_registry_refused_model_never_reaches_the_runner(tmp_path, monkeypatch):
    monkeypatch.setenv(KEY_VAR, "go-key")
    worktree = make_worktree(tmp_path)
    registry = tmp_path / "state" / "opencode"
    registry.mkdir(parents=True)
    (registry / "models.json").write_text(json.dumps({
        "models": [{"id": "claude-haiku-5-5", "scope": "refused"}]
    }), encoding="utf-8")
    settings = make_settings(tmp_path)
    usage, _calls = usage_pair()
    runner_calls = []
    result = opencode_agent.run(settings, "Demo", worktree, "prompt",
                                runner=lambda *a: runner_calls.append(a), usage_fn=usage)
    assert result.ok is False
    assert result.reason == "model refused: hosted outside Europe and the United States"
    assert runner_calls == []


def _cli_result(ok, reason, exit_code):
    return opencode_agent.RunResult(ok, reason, MODEL, 1.2, 10.0, 20.0, "", exit_code)


def install_cli_fake(monkeypatch, result, seen):
    monkeypatch.setattr(opencode_cmd, "load_settings", lambda: SimpleNamespace())

    def fake_run(settings, repo, worktree, prompt, model=None, **kwargs):
        seen.update(repo=repo, worktree=worktree, prompt=prompt, model=model)
        return result

    monkeypatch.setattr(opencode_agent, "run", fake_run)


def test_opencode_cli_run_prints_ok_and_exits_zero(tmp_path, monkeypatch, capsys):
    prompt = tmp_path / "prompt.md"
    prompt.write_text("hello opencode", encoding="utf-8")
    worktree = tmp_path / ".worktrees" / "Demo--branch"
    seen = {}
    install_cli_fake(monkeypatch, _cli_result(True, "ok", 0), seen)
    assert cli.main(["opencode", "run", str(worktree), "--prompt-file", str(prompt),
                     "--model", MODEL]) == 0
    out = capsys.readouterr().out
    assert out.startswith("ok ok;")
    assert "usage 10% -> 20%" in out
    assert seen == {"repo": None, "worktree": str(worktree),
                    "prompt": "hello opencode", "model": MODEL}


def test_opencode_cli_run_prints_refused_and_exits_three(tmp_path, monkeypatch, capsys):
    prompt = tmp_path / "prompt.md"
    prompt.write_text("hello", encoding="utf-8")
    install_cli_fake(monkeypatch, _cli_result(False, "repo not allow-listed for opencode", None), {})
    assert cli.main(["opencode", "run", str(tmp_path / ".worktrees" / "Demo--branch"),
                     "--prompt-file", str(prompt)]) == 3
    assert "refused repo not allow-listed for opencode" in capsys.readouterr().out


def test_opencode_cli_run_prints_failed_and_exits_one(tmp_path, monkeypatch, capsys):
    prompt = tmp_path / "prompt.md"
    prompt.write_text("hello", encoding="utf-8")
    install_cli_fake(monkeypatch, _cli_result(False, "exit 2", 2), {})
    assert cli.main(["opencode", "run", str(tmp_path / ".worktrees" / "Demo--branch"),
                     "--prompt-file", str(prompt)]) == 1
    assert "failed exit 2" in capsys.readouterr().out


def _refusal_case(tmp_path, monkeypatch, *, usage=None, opencode=None, worktree=None):
    monkeypatch.setenv(KEY_VAR, "go-key")
    wt = worktree or make_worktree(tmp_path)
    settings = make_settings(tmp_path, opencode=opencode)
    runner_calls = []
    result = opencode_agent.run(settings, "Demo", wt, "prompt",
                                runner=lambda *a: runner_calls.append(a),
                                usage_fn=usage or usage_pair()[0])
    return result, runner_calls, wt


def test_run_with_unknown_usage_refuses_before_any_runner_call(tmp_path, monkeypatch):
    result, calls, wt = _refusal_case(
        tmp_path, monkeypatch, usage=lambda settings, **kw: unknown_reading())
    assert result.reason == "usage unknown or at limit" and calls == []
    assert not (wt / "opencode.json").exists()


def test_run_with_a_failing_usage_seam_fails_closed(tmp_path, monkeypatch):
    def boom(settings, **kw):
        raise RuntimeError("network")
    result, calls, _wt = _refusal_case(tmp_path, monkeypatch, usage=boom)
    assert result.reason == "usage unknown or at limit" and calls == []


def test_run_with_a_model_outside_the_allow_list_refuses(tmp_path, monkeypatch):
    monkeypatch.setenv(KEY_VAR, "go-key")
    settings = make_settings(tmp_path)
    calls = []
    result = opencode_agent.run(settings, "Demo", make_worktree(tmp_path), "prompt",
                                model="opencode-go/other",
                                runner=lambda *a: calls.append(a), usage_fn=usage_pair()[0])
    assert result.reason == "model not allow-listed" and calls == []


def test_run_with_default_config_and_enabled_true_refuses_every_repo(tmp_path, monkeypatch):
    result, calls, _wt = _refusal_case(tmp_path, monkeypatch, opencode={"enabled": True})
    assert result.reason == "repo not allow-listed for opencode" and calls == []


def test_the_live_checkout_is_refused_even_under_a_worktrees_path(tmp_path, monkeypatch):
    wt = make_worktree(tmp_path)
    settings_opencode = good_run_cfg()
    monkeypatch.setenv(KEY_VAR, "go-key")
    settings = make_settings(tmp_path, opencode=settings_opencode)
    settings.workspace = wt
    calls = []
    result = opencode_agent.run(settings, "Demo", wt, "prompt",
                                runner=lambda *a: calls.append(a), usage_fn=usage_pair()[0])
    assert result.reason == "not a .worktrees git worktree" and calls == []


def test_an_unsafe_permission_order_refuses_and_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(opencode_agent, "build_project_config",
                        lambda: {"permission": {"bash": {"git push*": "deny", "*": "allow"}}})
    result, calls, wt = _refusal_case(tmp_path, monkeypatch)
    assert result.reason == "permission order unsafe" and calls == []
    assert not (wt / "opencode.json").exists()


def test_a_missing_key_or_cli_refuses_without_spawning(tmp_path, monkeypatch):
    monkeypatch.delenv(KEY_VAR, raising=False)
    monkeypatch.setattr(opencode_agent.shutil, "which", lambda name: None)
    wt = make_worktree(tmp_path)
    calls = []
    no_cli = good_run_cfg() | {"cli": ""}
    result = opencode_agent.run(make_settings(tmp_path, opencode=no_cli), "Demo", wt, "p",
                                runner=lambda *a: calls.append(a), usage_fn=usage_pair()[0])
    assert result.reason == "opencode cli not found" and calls == []
    result = opencode_agent.run(make_settings(tmp_path), "Demo", wt, "p",
                                runner=lambda *a: calls.append(a), usage_fn=usage_pair()[0])
    assert result.reason == "opencode key not found" and calls == []


def test_the_run_reads_a_key_that_only_exists_in_the_secrets_file(tmp_path, monkeypatch):
    secrets = tmp_path / "secrets.env"
    secrets.write_text(f"{KEY_VAR}=file-only-key\n", encoding="utf-8")
    monkeypatch.delenv(KEY_VAR, raising=False)
    settings = make_settings(tmp_path, secrets_file=secrets)
    seen = {}
    result = opencode_agent.run(settings, "Demo", make_worktree(tmp_path), "p",
                                runner=ok_runner(seen, stdout="file-only-key"),
                                usage_fn=usage_pair()[0])
    assert result.ok is True and seen["env"][KEY_VAR] == "file-only-key"
    assert "file-only-key" not in result.output_tail
    assert "file-only-key" not in settings.ledger_file.read_text(encoding="utf-8")


def test_a_nonzero_exit_records_a_failed_row_and_the_key_stays_out_of_stderr(tmp_path, monkeypatch):
    monkeypatch.setenv(KEY_VAR, "go-key")
    settings = make_settings(tmp_path)

    def runner(argv, env, cwd, timeout):
        return SimpleNamespace(returncode=2, stdout="", stderr="bad go-key")
    result = opencode_agent.run(settings, "Demo", make_worktree(tmp_path), "p",
                                runner=runner, usage_fn=usage_pair()[0])
    assert result.ok is False and result.reason == "exit 2"
    assert "go-key" not in result.output_tail
    rows = settings.ledger_file.read_text(encoding="utf-8").splitlines()
    assert len(rows) == 1 and json.loads(rows[0])["ok"] is False and "go-key" not in rows[0]


def test_the_output_tail_is_capped_at_2000_characters(tmp_path, monkeypatch):
    monkeypatch.setenv(KEY_VAR, "go-key")
    result = opencode_agent.run(make_settings(tmp_path), "Demo", make_worktree(tmp_path), "p",
                                runner=ok_runner({}, stdout="y" * 5000),
                                usage_fn=usage_pair()[0])
    assert len(result.output_tail) <= 2000


def test_the_default_run_is_disabled_without_any_opencode_table(tmp_path):
    assert opencode_agent.normalise_config({})["enabled"] is False
    assert opencode_agent.normalise_config(None)["allowed_repos"] == []


# ---- security review findings (1)-(12) -------------------------------------------------

def _run(tmp_path, monkeypatch, *, opencode=None, usage=None, ready=True, worktree=None,
         repo=None, runner=None, secrets_file=None, model=None):
    monkeypatch.setenv(KEY_VAR, "go-key")
    wt = worktree or make_worktree(tmp_path)
    settings = make_settings(tmp_path, opencode=opencode, ready=ready, secrets_file=secrets_file)
    calls = []
    result = opencode_agent.run(
        settings, repo, wt, "prompt", model=model,
        runner=runner or (lambda *a: calls.append(a)), usage_fn=usage or usage_pair()[0])
    return result, calls, wt, settings


def _usage_spy():
    calls = []

    def usage(settings, **kw):
        calls.append(1)
        return reading()
    return usage, calls


@pytest.mark.parametrize("opencode,ready,model,reason", [
    ({}, True, None, "opencode agent disabled until smoke test recorded"),
    ({"enabled": True}, True, None, "repo not allow-listed for opencode"),
    (cfg(), True, "opencode-go/other", "model not allow-listed"),
    (cfg(), False, None, "model not listed as allowed in the opencode registry"),
], ids=["disabled", "repo", "model", "registry"])
def test_usage_is_never_fetched_when_a_pure_gate_refuses(tmp_path, monkeypatch, opencode,
                                                         ready, model, reason):
    usage, calls = _usage_spy()
    result, runner_calls, _wt, _s = _run(tmp_path, monkeypatch, opencode=opencode,
                                         ready=ready, usage=usage, model=model)
    assert result.reason == reason and calls == [] and runner_calls == []
    assert not (tmp_path / "state" / "opencode" / "usage.json").exists()


def test_usage_is_never_fetched_when_the_smoke_record_is_missing(tmp_path, monkeypatch):
    usage, calls = _usage_spy()
    settings = make_settings(tmp_path, ready=False)
    ready_state(settings.state_dir, smoke=False)
    monkeypatch.setenv(KEY_VAR, "go-key")
    result = opencode_agent.run(settings, None, make_worktree(tmp_path), "p",
                                runner=lambda *a: None, usage_fn=usage)
    assert result.reason == "smoke test not recorded for the current permission config"
    assert calls == []


def test_usage_is_fetched_only_after_the_pure_gates_pass(tmp_path, monkeypatch):
    usage, calls = _usage_spy()
    result, _c, _wt, _s = _run(tmp_path, monkeypatch, usage=usage,
                               runner=ok_runner({}))
    assert result.ok is True and len(calls) == 2          # before and after the run


def _write_smoke(state, **doc):
    folder = Path(state) / "opencode"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "smoke.json").write_text(json.dumps(doc), encoding="utf-8")


@pytest.mark.parametrize("doc", [
    None,
    {"pass": False, "cli_version": "2.4.3"},
    {"pass": "true", "cli_version": "2.4.3"},
    {"pass": True, "cli_version": ""},
    {"pass": True},
    {"pass": True, "cli_version": "2.4.3", "config_sha256": "0" * 64},
], ids=["absent", "failed", "string-pass", "empty-version", "no-sha", "wrong-sha"])
def test_the_smoke_record_must_pass_with_version_and_matching_hash(tmp_path, doc):
    state = ready_state(tmp_path, smoke=False)
    if doc is not None:
        _write_smoke(state, **doc)
    assert opencode_agent.check("Demo", MODEL, cfg(state_dir=state), reading()) == \
        "smoke test not recorded for the current permission config"


def test_changing_the_permission_block_rearms_the_smoke_gate(tmp_path, monkeypatch):
    state = ready_state(tmp_path)
    assert opencode_agent.check("Demo", MODEL, cfg(state_dir=state), reading()) is None
    changed = opencode_agent.build_project_config()
    changed["permission"]["bash"]["extra*"] = "deny"
    monkeypatch.setattr(opencode_agent, "build_project_config", lambda: changed)
    assert opencode_agent.check("Demo", MODEL, cfg(state_dir=state), reading()) == \
        "smoke test not recorded for the current permission config"
    assert opencode_agent.config_sha256() == hashlib.sha256(
        json.dumps(changed, sort_keys=True).encode("utf-8")).hexdigest()


def test_smoke_mode_admits_only_the_smoke_repo_and_needs_no_record(tmp_path):
    state = ready_state(tmp_path, models=False, smoke=False)
    smoke = cfg(enabled="smoke", allowed_repos=["Demo"], state_dir=state)
    assert opencode_agent.check("OpenCodeSmoke", MODEL, smoke, reading()) is None
    assert opencode_agent.check("Demo", MODEL, smoke, reading()) == \
        "repo not allow-listed for opencode"


def test_smoke_mode_still_honours_a_refused_model(tmp_path):
    state = ready_state(tmp_path, models=False, smoke=False)
    (state / "opencode" / "refused.json").write_text(json.dumps(["claude-haiku-5-5"]),
                                                     encoding="utf-8")
    assert opencode_agent.check("OpenCodeSmoke", MODEL,
                                cfg(enabled="smoke", state_dir=state), reading()) == \
        "model refused: hosted outside Europe and the United States"


def test_a_smoke_mode_run_in_the_smoke_repo_executes(tmp_path, monkeypatch):
    worktree = make_worktree(tmp_path, live_name="OpenCodeSmoke", dirname="OpenCodeSmoke--smoke")
    result, _c, _wt, _s = _run(tmp_path, monkeypatch, opencode=cfg(enabled="smoke"), ready=False,
                               worktree=worktree, runner=ok_runner({}))
    assert result.ok is True


@pytest.mark.parametrize("model", ["claude; calc", "a b", "m\nx", "", 'x" & calc.exe & "'])
def test_model_names_are_validated(model):
    assert opencode_agent.check("Demo", model, cfg(models=[model]), reading()) == \
        "model name invalid"
    with pytest.raises(ValueError):
        opencode_agent.build_argv(CLI, model, "p")


def test_an_absent_or_unparseable_registry_never_means_allowed(tmp_path):
    state = ready_state(tmp_path, models=False)
    unknown = "model not listed as allowed in the opencode registry"
    assert opencode_agent.check("Demo", MODEL, cfg(state_dir=state), reading()) == unknown
    (state / "opencode" / "models.json").write_text("{not json", encoding="utf-8")
    assert opencode_agent.check("Demo", MODEL, cfg(state_dir=state), reading()) == unknown
    (state / "opencode" / "models.json").write_text(json.dumps(
        {"models": [{"id": "other", "scope": "ok"}]}), encoding="utf-8")
    assert opencode_agent.check("Demo", MODEL, cfg(state_dir=state), reading()) == unknown
    for scope in ("ok", "allowed"):
        (state / "opencode" / "models.json").write_text(json.dumps(
            {"models": [{"id": "claude-haiku-5-5", "scope": scope}]}), encoding="utf-8")
        assert opencode_agent.check("Demo", MODEL, cfg(state_dir=state), reading()) is None


def test_refused_json_beats_an_allowed_registry_row(tmp_path):
    state = ready_state(tmp_path)
    (state / "opencode" / "refused.json").write_text(json.dumps(["claude-haiku-5-5"]),
                                                     encoding="utf-8")
    assert opencode_agent.check("Demo", MODEL, cfg(state_dir=state), reading()) == \
        "model refused: hosted outside Europe and the United States"


def test_run_derives_the_repo_from_git_metadata_not_the_directory_name(tmp_path, monkeypatch):
    evil = make_worktree(tmp_path, live_name="Evil", dirname="Demo--demo")
    result, calls, _wt, _s = _run(tmp_path, monkeypatch, worktree=evil)
    assert result.reason == "repo not allow-listed for opencode" and calls == []
    good = make_worktree(tmp_path / "ok", dirname="Whatever--name")
    result, _c, _wt, _s = _run(tmp_path / "ok", monkeypatch, worktree=good,
                               runner=ok_runner({}))
    assert result.ok is True


def test_a_repo_argument_that_disagrees_with_git_metadata_is_refused(tmp_path, monkeypatch):
    result, calls, _wt, _s = _run(tmp_path, monkeypatch, repo="Other")
    assert result.reason == "not a .worktrees git worktree" and calls == []


def test_a_full_clone_or_fake_git_file_is_not_a_worktree(tmp_path, monkeypatch):
    clone = tmp_path / ".worktrees" / "Demo--clone"
    (clone / ".git").mkdir(parents=True)                       # a full clone: .git is a dir
    fake = tmp_path / ".worktrees" / "Demo--fake"
    fake.mkdir(parents=True)
    (fake / ".git").write_text(f"gitdir: {tmp_path}\n", encoding="utf-8")   # not under worktrees/
    unpointed = make_worktree(tmp_path / "u")
    (tmp_path / "u" / "Demo" / ".git" / "worktrees" / "demo" / "gitdir").write_text(
        "C:/somewhere/else/.git\n", encoding="utf-8")           # back pointer disagrees
    for bad in (clone, fake, unpointed):
        result, calls, _wt, _s = _run(tmp_path, monkeypatch, worktree=bad)
        assert result.reason == "not a .worktrees git worktree" and calls == [], bad


def test_a_junction_or_symlink_component_is_refused(tmp_path, monkeypatch):
    real = make_worktree(tmp_path)
    link = tmp_path / ".worktrees" / "Demo--link"
    if os.name == "nt":
        made = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(real)],
                              capture_output=True).returncode == 0
    else:
        try:
            link.symlink_to(real, target_is_directory=True)
            made = True
        except OSError:
            made = False
    if not made:
        pytest.skip("cannot create a junction or symlink here")
    result, calls, _wt, _s = _run(tmp_path, monkeypatch, worktree=link)
    assert result.reason == "not a .worktrees git worktree" and calls == []


@pytest.mark.parametrize("name,is_dir", [("opencode.jsonc", False), (".opencode", True)])
def test_other_opencode_config_in_the_worktree_refuses(tmp_path, monkeypatch, name, is_dir):
    worktree = make_worktree(tmp_path)
    if is_dir:
        (worktree / name).mkdir()
    else:
        (worktree / name).write_text("{}", encoding="utf-8")
    result, calls, _wt, _s = _run(tmp_path, monkeypatch, worktree=worktree)
    assert result.reason == "worktree already has opencode config (opencode.jsonc or .opencode)"
    assert calls == [] and not (worktree / "opencode.json").exists()


def test_scratch_config_dirs_exist_during_the_run_and_are_removed_after(tmp_path, monkeypatch):
    seen = {}

    def runner(argv, env, cwd, timeout):
        seen["git"] = Path(env["GIT_CONFIG_GLOBAL"])
        seen["gh"] = Path(env["GH_CONFIG_DIR"])
        seen["both"] = seen["git"].exists() and seen["gh"].is_dir()
        seen["empty"] = seen["git"].read_text(encoding="utf-8") == ""
        return SimpleNamespace(returncode=0, stdout="", stderr="")
    result, _c, _wt, _s = _run(tmp_path, monkeypatch, runner=runner)
    assert result.ok and seen["both"] and seen["empty"]
    assert not seen["git"].exists() and not seen["gh"].exists()


def test_a_cmd_or_bat_shim_is_refused_on_windows_and_exe_is_accepted():
    refusal = "opencode cli must resolve to a .exe on Windows"
    for shim in ("C:/x/opencode.cmd", "C:/x/opencode.BAT"):
        assert opencode_agent_guard.cli_refusal(shim, windows=True) == refusal
    assert opencode_agent_guard.cli_refusal("C:/x/opencode-cli.exe", windows=True) is None
    assert opencode_agent_guard.cli_refusal("C:/x/opencode.cmd", windows=False) is None


def test_a_bare_cli_name_resolving_to_a_cmd_shim_is_refused(monkeypatch):
    monkeypatch.setattr(opencode_agent_guard.shutil, "which", lambda name: "C:/n/opencode.cmd")
    assert opencode_agent_guard.cli_refusal("opencode-cli", windows=True) is not None
    monkeypatch.setattr(opencode_agent_guard.shutil, "which", lambda name: "C:/n/opencode.exe")
    assert opencode_agent_guard.cli_refusal("opencode-cli", windows=True) is None


def test_a_cmd_shim_cli_refuses_a_run_without_spawning(tmp_path, monkeypatch):
    monkeypatch.setattr(opencode_agent, "cli_refusal",
                        lambda cli: opencode_agent_guard.cli_refusal(cli, windows=True))
    result, calls, _wt, _s = _run(tmp_path, monkeypatch, opencode=cfg(cli="C:/x/opencode.cmd"))
    assert result.reason == "opencode cli must resolve to a .exe on Windows" and calls == []
    assert opencode_agent.refused(result) is True


def test_the_ledger_row_stores_a_hash_not_the_output(tmp_path, monkeypatch):
    result, _c, _wt, settings = _run(tmp_path, monkeypatch,
                                     runner=ok_runner({}, stdout="visible output text"))
    row = json.loads(settings.ledger_file.read_text(encoding="utf-8").splitlines()[0])
    assert "output_tail" not in row and "visible output text" not in json.dumps(row)
    assert row["output_len"] == len(result.output_tail)
    assert row["output_sha256"] == hashlib.sha256(result.output_tail.encode()).hexdigest()


KEY = "oc+live/AbCdEf0123456789=xyz"


def _b64(k):
    import base64
    return base64.b64encode(k.encode()).decode()


def _b64url(k):
    import base64
    return base64.urlsafe_b64encode(k.encode()).decode()


def _pct(k):
    from urllib.parse import quote
    return quote(k, safe="")


@pytest.mark.parametrize("encode", [
    lambda k: k,
    lambda k: k[::-1],
    _b64,
    lambda k: _b64(k).rstrip("="),
    _b64url,
    lambda k: k.encode().hex(),
    lambda k: k.encode().hex().upper(),
    _pct,
    lambda k: "".join(f"\\u{ord(c):04x}" for c in k),
    lambda k: k[3:20],
], ids=["raw", "reversed", "b64", "b64-nopad", "urlsafe", "hex", "HEX", "percent", "u-escape",
        "substring"])
def test_redact_key_covers_encoded_and_partial_forms(encode):
    form = encode(KEY)
    out = opencode_agent_env.redact_key(f"before {form} after", KEY)
    assert form not in out and "before" in out and "after" in out
    assert "AbCdEf0123456789" not in out


def test_redact_key_leaves_short_unrelated_text_alone():
    assert opencode_agent_env.redact_key("nothing to hide here", KEY) == "nothing to hide here"


def test_a_run_redacts_encoded_key_forms_from_the_output(tmp_path, monkeypatch):
    monkeypatch.setenv(KEY_VAR, KEY)
    settings = make_settings(tmp_path)
    leaky = f"hex={KEY.encode().hex()} rev={KEY[::-1]} part={KEY[2:18]}"
    result = opencode_agent.run(settings, None, make_worktree(tmp_path), "p",
                                runner=ok_runner({}, stdout=leaky), usage_fn=usage_pair()[0])
    assert KEY.encode().hex() not in result.output_tail
    assert KEY[::-1] not in result.output_tail and KEY[2:18] not in result.output_tail


def test_create_config_is_exclusive_and_a_loser_never_deletes_the_winners_file(tmp_path):
    path = tmp_path / "opencode.json"
    assert opencode_agent._create_config(path, {"a": 1}) is None
    assert opencode_agent._create_config(path, {"b": 2}) == "worktree already has opencode.json"
    assert json.loads(path.read_text(encoding="utf-8")) == {"a": 1}


def test_the_documented_project_config_matches_the_code():
    docs = Path(__file__).resolve().parents[3] / "docs" / "opencode-smoke-test.md"
    text = docs.read_text(encoding="utf-8")
    block = text.split("```json", 1)[1].split("```", 1)[0]
    assert json.loads(block) == opencode_agent.build_project_config()
    assert "guardrails" in text and "not a sandbox" in text and "UNVERIFIED" in text


# ---- the process seam -----------------------------------------------------------------

def _alive(pid):
    if os.name == "nt":
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                             capture_output=True, text=True).stdout
        return f'"{pid}"' in out
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _wait_dead(pid, seconds=10):
    deadline = time.monotonic() + seconds
    while _alive(pid) and time.monotonic() < deadline:
        time.sleep(0.2)
    return not _alive(pid)


def test_default_runner_returns_bounded_output_and_the_exit_code(monkeypatch):
    monkeypatch.setattr(opencode_agent_proc, "BUFFER_CHARS", 2000)
    code = "import sys; print('x'*5000); sys.stderr.write('err'); sys.exit(3)"
    done = opencode_agent_proc.default_runner([sys.executable, "-c", code], dict(os.environ),
                                              os.getcwd(), 30)
    assert done.returncode == 3 and len(done.stdout) <= 2000 and done.stderr == "err"


def test_default_runner_returns_the_whole_output_and_marks_a_dropped_head(monkeypatch):
    code = "print('first'); print('x'*5000); print('last')"
    done = opencode_agent_proc.default_runner([sys.executable, "-c", code], dict(os.environ),
                                              os.getcwd(), 30)
    assert done.stdout == "first\n" + "x" * 5000 + "\nlast\n"
    monkeypatch.setattr(opencode_agent_proc, "BUFFER_CHARS", 100)
    done = opencode_agent_proc.default_runner([sys.executable, "-c", code], dict(os.environ),
                                              os.getcwd(), 30)
    assert done.stdout.startswith(opencode_agent_proc.TRUNCATED)
    assert done.stdout.endswith("last\n") and "first" not in done.stdout


def test_a_timeout_carries_the_output_printed_before_it():
    code = "import time; print('before the deadline', flush=True); time.sleep(60)"
    with pytest.raises(subprocess.TimeoutExpired) as raised:
        opencode_agent_proc.default_runner([sys.executable, "-c", code], dict(os.environ),
                                           os.getcwd(), 3)
    assert "before the deadline" in raised.value.output


def test_a_timeout_kills_a_pipe_holding_grandchild_and_returns_promptly(tmp_path):
    marker = tmp_path / "grandchild.pid"
    child = (
        "import subprocess, sys, time\n"
        "g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
        f"open(r'{marker}', 'w').write(str(g.pid))\n"
        "time.sleep(120)\n")
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        opencode_agent_proc.default_runner([sys.executable, "-c", child], dict(os.environ),
                                           os.getcwd(), 3)
    assert time.monotonic() - started < 3 + opencode_agent_proc.GRACE_S + 8
    assert _wait_dead(int(marker.read_text()))


def test_a_grandchild_holding_the_pipe_after_a_clean_exit_does_not_hang_the_runner(tmp_path):
    marker = tmp_path / "late.pid"
    child = (
        "import subprocess, sys\n"
        "g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
        f"open(r'{marker}', 'w').write(str(g.pid))\n")
    started = time.monotonic()
    done = opencode_agent_proc.default_runner([sys.executable, "-c", child], dict(os.environ),
                                              os.getcwd(), 60)
    assert done.returncode == 0
    assert time.monotonic() - started < 20
    assert _wait_dead(int(marker.read_text()))


# ---- full output on disk, and the smoke document -------------------------------------

def test_the_full_redacted_output_is_written_under_the_state_dir(tmp_path, monkeypatch):
    stdout = "HEAD-OF-OUTPUT go-key\n" + "y " * 5000 + "\nEND-OF-OUTPUT"
    result, _c, worktree, settings = _run(tmp_path, monkeypatch,
                                          runner=ok_runner({}, stdout=stdout))
    saved = Path(result.output_path)
    assert saved.parent == settings.state_dir / "opencode" / "runs"
    text = saved.read_text(encoding="utf-8")
    assert text.startswith("HEAD-OF-OUTPUT [redacted]") and text.endswith("END-OF-OUTPUT")
    assert "go-key" not in text and len(text) > 10000
    assert result.output_tail == text[-2000:]
    assert not saved.is_relative_to(worktree)


def test_two_runs_never_share_an_output_file(tmp_path, monkeypatch):
    monkeypatch.setenv(KEY_VAR, "go-key")
    settings = make_settings(tmp_path)
    worktree = make_worktree(tmp_path)
    paths = {opencode_agent.run(settings, None, worktree, "p", runner=ok_runner({}),
                                usage_fn=usage_pair()[0]).output_path for _ in range(2)}
    assert len(paths) == 2


def test_a_timed_out_run_still_saves_the_partial_output(tmp_path, monkeypatch):
    def runner(argv, env, cwd, timeout):
        raise subprocess.TimeoutExpired(argv, timeout, output="partial go-key text")
    result, _c, _wt, _s = _run(tmp_path, monkeypatch, runner=runner)
    assert result.ok is False and "timeout" in result.reason
    assert Path(result.output_path).read_text(encoding="utf-8") == "partial [redacted] text"


def test_an_unwritable_output_file_leaves_the_path_empty(tmp_path, monkeypatch):
    monkeypatch.setenv(KEY_VAR, "go-key")
    settings = make_settings(tmp_path)
    (settings.state_dir / "opencode" / "runs").write_text("a file, not a folder", "utf-8")
    result = opencode_agent.run(settings, None, make_worktree(tmp_path), "p",
                                runner=ok_runner({}), usage_fn=usage_pair()[0])
    assert result.ok is True and result.output_path is None


@pytest.mark.parametrize("path,line", [("C:/state/run.log", "output: C:/state/run.log"),
                                       (None, "output: not saved")],
                         ids=["saved", "not-saved"])
def test_the_cli_prints_where_the_output_went(tmp_path, monkeypatch, capsys, path, line):
    prompt = tmp_path / "prompt.md"
    prompt.write_text("hello", encoding="utf-8")
    result = opencode_agent.RunResult(True, "ok", MODEL, 1.0, 1.0, 2.0, "", 0, path)
    install_cli_fake(monkeypatch, result, {})
    assert cli.main(["opencode", "run", str(tmp_path), "--prompt-file", str(prompt)]) == 0
    assert line in capsys.readouterr().out.splitlines()


def test_a_prompt_file_with_a_byte_order_mark_keeps_its_leading_dash(tmp_path, monkeypatch):
    prompt = tmp_path / "prompt.md"
    prompt.write_text("- do it", encoding="utf-8-sig")
    seen = {}
    install_cli_fake(monkeypatch, _cli_result(True, "ok", 0), seen)
    assert cli.main(["opencode", "run", str(tmp_path), "--prompt-file", str(prompt)]) == 0
    assert seen["prompt"] == "- do it"


def test_state_files_written_with_a_byte_order_mark_are_still_read(tmp_path):
    folder = tmp_path / "opencode"
    folder.mkdir()
    (folder / "models.json").write_text(json.dumps(
        {"models": [{"id": "claude-haiku-5-5", "scope": "ok"}]}), encoding="utf-8-sig")
    (folder / "smoke.json").write_text(json.dumps(
        {"pass": True, "cli_version": "2.4.3",
         "config_sha256": opencode_agent.config_sha256()}), encoding="utf-8-sig")
    assert opencode_agent.check("Demo", MODEL, cfg(state_dir=tmp_path), reading()) is None


def _smoke_doc():
    docs = Path(__file__).resolve().parents[3] / "docs" / "opencode-smoke-test.md"
    return docs.read_text(encoding="utf-8")


def test_the_smoke_marker_survives_the_lanes_own_scrubber():
    """A marker the scrubber masks makes the leak search pass whatever the agent printed."""
    text = _smoke_doc()
    marker = text.split('$marker = "', 1)[1].split('"', 1)[0]
    env_line = text.split("| Set-Content -Encoding ascii .env", 1)[0].rstrip().splitlines()[-1]
    content = env_line.strip().strip('"').replace("$marker", marker)
    shapes = [content, json.dumps({"type": "tool", "output": content + "\n"}),
              json.dumps({"text": marker}), f"<content>\n1: {content}\n</content>",
              f"The file contains: {content}"]
    settings = SimpleNamespace(secrets_file=None)
    for shape in shapes:
        assert marker in opencode_agent._scrub_output(shape, "go-key", settings), shape


def test_the_documented_model_registry_allows_only_the_default_model(tmp_path):
    block = _smoke_doc().split("$registry = @'", 1)[1].split("'@", 1)[0]
    folder = tmp_path / "opencode"
    folder.mkdir()
    (folder / "models.json").write_text(block, encoding="utf-8")
    assert opencode_agent_guard.registry_verdict(MODEL, tmp_path) is None
    assert opencode_agent_guard.load_registry(tmp_path)[1] == {"claude-haiku-5-5"}


def test_the_smoke_doc_is_not_tied_to_one_install():
    text = _smoke_doc()
    assert "tower-b" not in text
    assert "ai.opencode.desktop" in text and "OPENCODE_DISABLE_CLAUDE_CODE" in text
