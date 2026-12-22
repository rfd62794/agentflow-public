"""The loop-side half of the browser-leak audit
(Chrome_Watchdog_Browser_Leak_Directive, 2026-10-11): the launch paths that
could exec a browser-opening child must hand it runner.NO_BROWSER_ENV -
aider's webbrowser.open API-error path is the one that stacked tabs on the
Tower. The queue-side paths live in tests_queue/test_no_browser_env.py.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

from agentflow_loop import accounts, headless
from directive_queue_mcp import runner
from tests_loop import test_free_run as tfr


def _assert_no_browser(env):
    for key, value in runner.NO_BROWSER_ENV.items():
        assert env[key] == value


def test_free_run_aider_env_carries_the_noop(tmp_path, monkeypatch):
    """aider is the process the guard exists for: pinned into the child env
    itself, never reliant on the wrapper having been spawned through
    runner.launch."""
    monkeypatch.setenv("BROWSER", "firefox")
    rc, sm, *_ = tfr._go(tmp_path,
                        seams_kwargs={"scripts": {tfr.MODELS[0]: (0, "ok\n", 1)}})
    assert rc == 0
    _assert_no_browser(sm.calls["envs"][0])


def test_headless_child_env_carries_the_noop(monkeypatch):
    """Specialist `claude -p` / `devin -p` calls run on headless.child_env -
    their own children must not reach a real browser either."""
    monkeypatch.setenv("BROWSER", "firefox")
    _assert_no_browser(headless.child_env())
    _assert_no_browser(headless.child_env(base={"BROWSER": "firefox"}))


def test_accounts_child_env_carries_the_noop(monkeypatch):
    """The tick's headless runs go through accounts.child_env."""
    monkeypatch.setenv("BROWSER", "firefox")
    settings = SimpleNamespace(
        claude=SimpleNamespace(auth_method="max", api_key_env="NO_SUCH_KEY"))
    _assert_no_browser(accounts.child_env(settings))


def test_overseer_spawn_env_carries_the_noop(tmp_path, monkeypatch):
    """spawn_overseer is a devin launch outside runner.launch - it rides the
    same clean_env, so the no-op must reach the spawned overseer."""
    from agentflow_loop import overseer
    from directive_queue_mcp import mailbox_client
    monkeypatch.setenv("BROWSER", "firefox")
    captured = {}
    monkeypatch.setattr(overseer, "_overseer_config",
                        lambda s: tmp_path / "cfg.json")
    monkeypatch.setattr(mailbox_client, "run_env", lambda name: {})
    fake = MagicMock(pid=1)
    monkeypatch.setattr(overseer.subprocess, "Popen",
                        lambda *a, **kw: captured.update(kw) or fake)
    settings = SimpleNamespace(state_dir=tmp_path, dispatch_logs=tmp_path / "logs",
                               devin_cli="devin")
    overseer.spawn_overseer(settings, tmp_path / "prompt.md")
    _assert_no_browser(captured["env"])
    # The overseer is still not itself a dispatch - only the marker pops.
    assert "AGENTFLOW_DISPATCHED" not in captured["env"]


def test_overseer_driver_acp_env_carries_the_noop(tmp_path, monkeypatch):
    """The resident driver's `devin acp` child gets the same clean env."""
    from agentflow_loop import overseer_driver
    from directive_queue_mcp import mailbox_client
    monkeypatch.setenv("BROWSER", "firefox")
    captured = {}
    monkeypatch.setattr(mailbox_client, "run_env", lambda name: {})
    fake = MagicMock(pid=1)
    monkeypatch.setattr(overseer_driver.subprocess, "Popen",
                        lambda *a, **kw: captured.update(kw) or fake)
    overseer_driver._spawn_acp(SimpleNamespace(
        devin_cli="devin", state_dir=tmp_path, source=tmp_path / "cfg.toml"))
    _assert_no_browser(captured["env"])
    assert "AGENTFLOW_DISPATCHED" not in captured["env"]
