"""`agentflow pr-platform`: reads and writes the flag through `gh api` (faked)."""

import argparse
import json
import subprocess

from agentflow_loop.cli_commands import pr_platform as cmd


def _args(**kw):
    base = {"slug": "o/r", "pr": 5, "flag": None, "apply_suggestion": False, "json": True}
    return argparse.Namespace(**{**base, **kw})


def _fake(monkeypatch, body, files=(("a.ps1", "+Get-Item x"),), view_raw=None):
    calls = []

    def gh(*args, stdin=None):
        calls.append((args, stdin))
        if args[0] == "-X":
            return "{}"
        if "/files" in args[0]:
            return json.dumps([{"filename": f, "patch": p} for f, p in files])
        return view_raw if view_raw is not None else json.dumps({"body": body, "labels": []})

    monkeypatch.setattr(cmd, "_gh", gh)
    return calls


def test_show_reports_flag_and_suggestion(monkeypatch, capsys):
    calls = _fake(monkeypatch, "Platform-safe: both\n")
    assert cmd.dispatch(_args()) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["flag"] == "both" and out["suggested"] == "windows" and not out["wrote"]
    assert not any(a[0] == "-X" for a, _ in calls)


def test_set_writes_the_body_once_with_the_emoji_intact(monkeypatch, capsys):
    calls = _fake(monkeypatch, "Before: x\n\n🤖 Generated\n")
    assert cmd.dispatch(_args(flag="Windows")) == 0
    (args, stdin), = [c for c in calls if c[0][0] == "-X"]
    assert args[:3] == ("-X", "PATCH", "repos/o/r/pulls/5")
    body = json.loads(stdin)["body"]
    assert "🤖 Generated" in body and body.endswith("Platform-safe: windows\n")
    assert json.loads(capsys.readouterr().out)["wrote"] is True


def test_apply_suggestion_only_when_unflagged(monkeypatch, capsys):
    calls = _fake(monkeypatch, "Platform-safe: linux\n")
    assert cmd.dispatch(_args(apply_suggestion=True)) == 0
    assert not any(a[0] == "-X" for a, _ in calls)


def test_bad_flag_and_unreadable_view_exit_2(monkeypatch, capsys):
    assert cmd.dispatch(_args(flag="mac")) == 2
    _fake(monkeypatch, "", view_raw="not json")
    assert cmd.dispatch(_args()) == 2


def test_gh_runs_utf8_with_no_inherited_stdin(monkeypatch):
    seen = {}

    def run(argv, **kw):
        seen.update(kw, argv=argv)
        return subprocess.CompletedProcess(argv, 0, stdout="{}", stderr="")

    monkeypatch.setattr(cmd.subprocess, "run", run)
    monkeypatch.setenv("GH_TOKEN_O", "tok")
    assert cmd._gh("repos/o/r/pulls/5") == "{}"
    assert seen["encoding"] == "utf-8" and seen["errors"] == "replace"
    assert seen["stdin"] is subprocess.DEVNULL and "input" not in seen
    assert seen["env"]["GH_TOKEN"] == "tok"
