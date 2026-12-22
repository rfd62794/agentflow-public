"""The lane's live seams: the scrubbed environment for generated code and the process
registry the wall-clock guard kills. Everything here is local and harmless."""

from __future__ import annotations

import subprocess
import sys

from agentflow_loop import opencode_lane_seams as live


def test_scrubbed_env_drops_secrets_and_points_home_at_a_throwaway(tmp_path, monkeypatch):
    for name in ("OPENCODE_API_KEY", "GH_TOKEN", "GITHUB_TOKEN", "ANTHROPIC_API_KEY",
                 "AWS_SECRET_ACCESS_KEY", "GOOGLE_APPLICATION_CREDENTIALS", "AZURE_CLIENT_SECRET",
                 "CLOUDSDK_CORE_PROJECT", "MY_PASSWORD", "AGENTFLOW_STATE", "RANDOM_OTHER"):
        monkeypatch.setenv(name, "leak")
    monkeypatch.setenv("PATH", "/bin")
    env = live.scrubbed_env(tmp_path / "wt", tmp_path / "home")
    assert not [k for k in env if "leak" == env[k]]
    for name in ("OPENCODE_API_KEY", "GH_TOKEN", "GITHUB_TOKEN", "ANTHROPIC_API_KEY",
                 "AWS_SECRET_ACCESS_KEY", "GOOGLE_APPLICATION_CREDENTIALS", "AZURE_CLIENT_SECRET",
                 "CLOUDSDK_CORE_PROJECT", "MY_PASSWORD", "AGENTFLOW_STATE", "RANDOM_OTHER"):
        assert name not in env
    assert env["PATH"] == "/bin"
    home = str(tmp_path / "home")
    assert env["HOME"] == home and env["USERPROFILE"] == home and env["TEMP"].startswith(home)
    assert env["PYTEST_ADDOPTS"] == "-p no:cacheprovider"
    assert env["HTTP_PROXY"] == env["https_proxy"] == live.DEAD_PROXY and env["NO_PROXY"] == ""


def test_pytest_runs_in_the_scrubbed_env(tmp_path, monkeypatch):
    seen = {}
    monkeypatch.setattr(live, "run_cmd", lambda argv, cwd=None, env=None, timeout=0:
                        seen.update(env=env, argv=argv) or (0, ""))
    monkeypatch.setenv("OPENCODE_API_KEY", "leak")
    assert live.pytest(tmp_path, ["x.py"]) == (0, "")
    assert "OPENCODE_API_KEY" not in seen["env"] and seen["env"]["HOME"] != str(tmp_path)


def test_kill_children_kills_a_registered_command_tree():
    import threading
    out = []
    t = threading.Thread(target=lambda: out.append(live.run_cmd(
        [sys.executable, "-c", "import time; time.sleep(60)"], timeout=120)))
    t.start()
    for _ in range(100):
        if live._LIVE:
            break
        threading.Event().wait(0.1)
    live.kill_children()
    t.join(30)
    assert not t.is_alive() and out and out[0][0] != 0 and not live._LIVE


def test_run_cmd_reports_output_and_missing_binary():
    rc, text = live.run_cmd([sys.executable, "-c", "print('hi')"])
    assert rc == 0 and "hi" in text
    assert live.run_cmd(["definitely-not-a-binary-xyz"])[0] == -1
