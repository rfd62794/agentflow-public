"""Defender_Exclusions_Doctor: the read-only exclusions check and --av-bench,
all probes faked - no real PowerShell, Defender, git worktree or uv calls.
"""
import json
import os
import subprocess
from datetime import datetime
from types import SimpleNamespace

import pytest

from agentflow_loop import defender_check

NOW = datetime(2026, 10, 4, 16, 0).astimezone()


def _settings(tmp_path):
    return SimpleNamespace(workspace=tmp_path / "repos",
                           state_dir=tmp_path / "state")


def _seams(tmp_path, ps_out='{"ExclusionPath": null}', platform="win32",
           admin=True, run=None):
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    return SimpleNamespace(
        platform=lambda: platform,
        run_powershell=lambda cmd, timeout=15: ps_out,
        run=run or run,
        uv_cache_dir=lambda: str(tmp_path / "uv-cache"),
        is_admin=lambda: admin,
        now=lambda: NOW,
        temp_root=lambda: tmp_path / "tmp",
        perf_counter=iter([i * 0.1 for i in range(200)]).__next__,
    ), calls


def _excl(*paths):
    return json.dumps({"ExclusionPath": list(paths) if len(paths) != 1
                       else paths[0], "ExclusionProcess": ["secret.exe"]})


def test_covered_and_uncovered_paths(tmp_path, monkeypatch):
    st = _settings(tmp_path)
    monkeypatch.setattr(defender_check, "_targets",
                        lambda s, se: [("workspace", r"C:\GitHub"),
                                       ("worktrees", r"C:\GitHub\.worktrees"),
                                       ("uv-cache", r"C:\U\uv\cache"),
                                       ("state", r"D:\state")])
    s, _ = _seams(tmp_path, _excl(r"C:\GitHub", r"C:\U\uv"))
    r = defender_check.check(st, s)
    assert r["state"] == "uncovered" and r["uncovered"] == ["state"]
    s, _ = _seams(tmp_path, _excl(r"C:\GitHub", r"C:\U\uv", r"D:\state"))
    r = defender_check.check(st, s)
    assert r["state"] == "ok" and r["uncovered"] == []
    rows = defender_check.lines(st, s)
    assert rows == [(True, "defender: all 4 AgentFlow hot paths excluded")]


def test_unknown_never_bad(tmp_path):
    st = _settings(tmp_path)
    for seam in (
            _seams(tmp_path, platform="linux")[0],
            _seams(tmp_path, "not json {{")[0],
            _seams(tmp_path, "")[0],
            SimpleNamespace(**{**_seams(tmp_path)[0].__dict__,
                               "run_powershell":
                                   lambda c, t=15: (_ for _ in ()).throw(
                                       subprocess.TimeoutExpired("p", 15))}),
            SimpleNamespace(**{**_seams(tmp_path)[0].__dict__,
                               "run_powershell":
                                   lambda c, t=15: (_ for _ in ()).throw(
                                       FileNotFoundError())}),
            _seams(tmp_path, '{"ExclusionPath": null}', admin=False)[0]):
        r = defender_check.check(st, seam)
        assert r["state"] == "unknown" and r["uncovered"] == []
        assert "defender: unknown" in defender_check.lines(st, seam)[0][1]


def test_exclusion_path_shapes(tmp_path):
    assert defender_check.parse_exclusions('{"ExclusionPath": null}') == []
    assert defender_check.parse_exclusions(
        '{"ExclusionPath": "C:\\\\one"}') == [r"C:\one"]
    assert defender_check.parse_exclusions(
        '{"ExclusionPath": ["a", "b"]}') == ["a", "b"]


def test_path_normalisation_and_wildcards(tmp_path):
    excl = [r"\\?\C:\GitHub/", r"c:/scratch*"]
    assert defender_check._covered(r"C:\GITHUB", excl)
    assert defender_check._covered(r"c:\github\.worktrees\AgentFlow--x", excl)
    assert defender_check._covered(r"C:\scratch42", excl)      # wildcard match
    assert not defender_check._covered(r"C:\GitHubState", excl)
    assert not defender_check._covered(r"D:\other", excl)


def test_fix_command_lists_only_uncovered(tmp_path, monkeypatch):
    st = _settings(tmp_path)
    monkeypatch.setattr(defender_check, "_targets",
                        lambda s, se: [("workspace", r"C:\GitHub"),
                                       ("worktrees", r"C:\GitHub\.worktrees"),
                                       ("uv-cache", r"C:\U\uv"),
                                       ("state", r"C:\it's")])
    s, _ = _seams(tmp_path, _excl(r"C:\GitHub"))
    r = defender_check.check(st, s)
    assert r["state"] == "uncovered"
    assert "Add-MpPreference -ExclusionPath 'C:\\U\\uv','C:\\it''s'" in r["fix"]
    assert "'C:\\GitHub'" not in r["fix"]
    assert defender_check.FIX_PREFIX in r["fix"]


def test_foreign_entries_never_printed(tmp_path, monkeypatch):
    st = _settings(tmp_path)
    foreign = r"C:\Users\Someone\Documents\private"
    monkeypatch.setattr(defender_check, "_targets",
                        lambda s, se: [("workspace", r"C:\GitHub")])
    s, _ = _seams(tmp_path, _excl(foreign))
    for _, msg in defender_check.lines(st, s):
        assert foreign not in msg and "secret.exe" not in msg
    data = defender_check.last_result()
    assert foreign not in json.dumps(data) and "secret.exe" not in json.dumps(data)


def test_only_read_command_issued(tmp_path):
    issued = []
    s, _ = _seams(tmp_path)
    s.run_powershell = lambda cmd, timeout=15: issued.append(cmd) or "{}"
    defender_check.check(_settings(tmp_path), s)
    assert issued and all("Get-MpPreference" in c for c in issued)
    assert not any(w in c for c in issued
                   for w in ("Add-MpPreference", "Set-MpPreference",
                             "Remove-MpPreference", "-Verb RunAs"))


def test_av_bench_times_records_and_cleans_up(tmp_path, monkeypatch):
    st = _settings(tmp_path)
    st.state_dir.mkdir(parents=True)
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        if cmd[:3] == ["git", "worktree", "add"]:
            import pathlib
            pathlib.Path(cmd[4]).mkdir(parents=True, exist_ok=True)
        if cmd[:3] == ["git", "worktree", "remove"]:
            import shutil as sh
            sh.rmtree(cmd[4], ignore_errors=True)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("agentflow_loop.kill._worktrees_root",
                        lambda s: tmp_path / "wt")
    (tmp_path / "wt").mkdir()
    s, _ = _seams(tmp_path, _excl(str(tmp_path)))
    s.run = run
    s.now = lambda: NOW
    lines, code = defender_check.bench(st, s)
    assert code == 0 and any("median of 3" in l for l in lines)
    joined = "\n".join(lines)
    assert "[temp]" in joined and "[worktrees]" in joined
    assert (tmp_path / "state" / defender_check.BENCH_LOG).exists()
    adds = [c for c in calls if c[:3] == ["git", "worktree", "add"]]
    removes = [c for c in calls if c[:3] == ["git", "worktree", "remove"]]
    assert len(adds) == len(removes) == 2
    assert any(c[:3] == ["git", "worktree", "prune"] for c in calls)
    # every scratch was removed: no agentflow-av-bench dir survives
    for add in adds:
        import pathlib
        assert not pathlib.Path(add[4]).exists()


def test_bench_only_with_flag():
    """Plain `agentflow doctor` must never benchmark: bench only runs through
    main(av_bench=True), which delegates straight out before any checks."""
    import inspect
    from agentflow_loop import doctor
    sig = inspect.signature(doctor.main)
    assert "av_bench" in sig.parameters
    src = inspect.getsource(doctor.main)
    assert src.index("if av_bench") < src.index("if reconcile")


def test_doctor_row_is_registered(tmp_path, monkeypatch):
    """The plain-doctor line comes through checks() and carries the warn
    classification + the json data field."""
    from agentflow_loop import doctor
    st = SimpleNamespace(workspace=tmp_path, state_dir=tmp_path,
                         chat={}, config_warnings=(), protected=())
    defender_check._LAST = {"state": "uncovered", "uncovered": ["uv-cache"],
                            "reason": "", "fix": "Add-MpPreference X"}
    monkeypatch.setattr(defender_check, "check",
                        lambda s, seams=None: defender_check._LAST)
    rows = defender_check.lines(st)
    assert rows[0] == (False, "defender: NOT excluded: uv-cache")
    assert rows[1][0] is True and "agentflow defender fix" in rows[1][1]
    check_id, sev, hint = doctor._classify(rows[0][1], 1)
    assert check_id == "defender.exclusions" and sev == "warn" and hint
    check_id2, _, _ = doctor._classify(rows[1][1], 1)
    assert check_id2 == "defender.exclusions.fix"
    assert defender_check.last_result()["state"] == "uncovered"


def test_default_spawns_pass_no_window(monkeypatch):
    """Pulse runs under pythonw: every real child (uv cache dir, the bench
    git/pytest spawns via the default run seam) must carry
    creationflags=_NO_WINDOW - CREATE_NO_WINDOW on Windows, 0 elsewhere -
    so no conhost window flashes per tick."""
    seen = []

    def run(cmd, **kw):
        seen.append(kw)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(defender_check.subprocess, "run", run)
    defender_check._seams().run(["git", "status", "--porcelain"])
    defender_check._uv_cache_dir()
    assert seen and all(kw.get("creationflags") == defender_check._NO_WINDOW
                        for kw in seen)
    if os.name == "nt":
        assert defender_check._NO_WINDOW == subprocess.CREATE_NO_WINDOW
