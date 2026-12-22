"""Reclaim's guard rails: nothing outside the CLI verb may reach the close or
suggest modules, no config surface carries them, the catalog stays a pure
allowlist, and snapshot() fails safe. Every process row here is synthetic; the
subprocess and os.name seams are patched, so no PowerShell runs and no real
process is touched (Reclaim Memory directive)."""

import json
from types import SimpleNamespace

import pytest

from agentflow_loop import cli, reclaim_classify as rc, reclaim_snapshot as rs
from agentflow_loop.config import REPO_ROOT

LOOP = REPO_ROOT / "packages" / "loop" / "agentflow_loop"

_EXEMPT = {"cli.py", "reclaim_snapshot.py", "reclaim_classify.py",
           "reclaim_suggest.py", "reclaim_close.py", "reclaim_auto.py"}


def _other_sources():
    files = [p for p in LOOP.glob("*.py") if p.name not in _EXEMPT]
    files += [p for p in (LOOP / "cli_commands").glob("*.py")
              if p.name != "reclaim.py"]
    return files


# --- nobody reaches the reclaim modules but their verb -----------------------------

def test_nothing_but_the_verb_reaches_reclaim_modules():
    """A tick, beat, doctor or janitor importing reclaim_close would turn a
    person-invoked ladder into an autonomous one - that edge stays absent."""
    offenders = [p.relative_to(REPO_ROOT).as_posix() for p in _other_sources()
                 if "reclaim_close" in p.read_text(encoding="utf-8")
                 or "reclaim_suggest" in p.read_text(encoding="utf-8")]
    assert offenders == []


def test_the_gate_and_doctor_reach_reclaim_only_through_reclaim_auto():
    """The automatic caller (heavy_gate) and the kernel-pool check (doctor)
    may name reclaim_auto - never reclaim_close or reclaim_suggest, which
    stay person-invoked modules reached only by the verb."""
    for name in ("heavy_gate.py", "doctor.py"):
        text = (LOOP / name).read_text(encoding="utf-8")
        assert "reclaim_auto" in text, name
        assert "reclaim_close" not in text, name
        assert "reclaim_suggest" not in text, name


def test_no_config_surface_mentions_reclaim():
    """The catalog is a packaged data file, not a config section: an
    unregistered [reclaim] would brick every older running process."""
    for rel in ("agentflow.toml", "agentflow.example.toml",
                "packages/loop/agentflow_loop/config_schema.py"):
        path = REPO_ROOT / rel
        if not path.is_file():          # agentflow.toml is the gitignored live file
            continue
        assert "reclaim" not in path.read_text(encoding="utf-8"), rel


# --- the catalog ----------------------------------------------------------------

def test_the_catalog_is_a_pure_allowlist():
    forbidden = {"claude", "devin", "python", "node", "chromedriver", "cmd",
                 "powershell"}
    apps = {a["id"]: a for a in rc.load_catalog()}
    for app_id, app in apps.items():
        assert {"id", "label", "exes", "kind", "unsaved_risk", "quit_cmd",
                "force_ok"} <= set(app), app_id
        assert app["kind"] in ("background", "user"), app_id
        assert app_id not in forbidden
        for exe in app["exes"]:
            assert str(exe).lower() not in forbidden
            assert str(exe).lower().removesuffix(".exe") not in forbidden
    assert apps["onedrive"]["quit_cmd"] == ["OneDrive.exe", "/shutdown"]


# --- snapshot() fails safe --------------------------------------------------------

def _fake_run(result):
    return lambda *a, **k: result


def test_snapshot_parses_a_single_row_dict(monkeypatch):
    monkeypatch.setattr(rs.os, "name", "nt")     # snapshot() is Windows-only
    row = {"ProcessId": 10, "ParentProcessId": 4, "Name": "app.exe",
           "CommandLine": "app.exe --x", "WorkingSetSize": 104857600,
           "Created": 1700000000}
    monkeypatch.setattr(rs.subprocess, "run",
                        _fake_run(SimpleNamespace(returncode=0,
                                                  stdout=json.dumps(row))))
    assert rs.snapshot() == [{"pid": 10, "ppid": 4, "name": "app.exe",
                              "cmdline": "app.exe --x", "rss_mb": 100.0,
                              "created": 1700000000.0}]


def test_snapshot_marks_an_empty_command_line_unreadable(monkeypatch):
    monkeypatch.setattr(rs.os, "name", "nt")     # snapshot() is Windows-only
    row = {"ProcessId": 10, "ParentProcessId": 4, "Name": "app.exe",
           "CommandLine": None, "WorkingSetSize": 1024, "Created": 1}
    monkeypatch.setattr(rs.subprocess, "run",
                        _fake_run(SimpleNamespace(returncode=0,
                                                  stdout=json.dumps([row]))))
    assert rs.snapshot()[0]["cmdline"] is None


def test_snapshot_fails_safe_on_bad_output(monkeypatch):
    for stdout in ("not json {", "", "[]"):
        monkeypatch.setattr(rs.subprocess, "run",
                            _fake_run(SimpleNamespace(returncode=0,
                                                      stdout=stdout)))
        assert rs.snapshot() == [], stdout
    monkeypatch.setattr(rs.subprocess, "run",
                        _fake_run(SimpleNamespace(returncode=1,
                                                  stdout="error text")))
    assert rs.snapshot() == []

    def boom(*a, **k):
        raise OSError("no powershell")

    monkeypatch.setattr(rs.subprocess, "run", boom)
    assert rs.snapshot() == []


def test_snapshot_is_empty_off_windows(monkeypatch):
    # Patch the module's os binding, not os.name: a global name patch would
    # flip pathlib to PosixPath and break unrelated code in the same test.
    monkeypatch.setattr(rs, "os", SimpleNamespace(name="posix"))
    assert rs.snapshot() == []


# --- the verb ------------------------------------------------------------------

def test_reclaim_help_lists_both_verbs(capsys):
    """`agentflow reclaim --help` - argparse exits 0 after printing; the real
    text is printed below so the report can carry it."""
    with pytest.raises(SystemExit) as exc:
        cli.main(["reclaim", "--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    print("\n" + out)
    assert "suggest" in out and "close" in out


def test_reclaim_is_a_noop_off_windows(monkeypatch, capsys):
    from agentflow_loop.cli_commands import reclaim as reclaim_cli
    monkeypatch.setattr(reclaim_cli, "os", SimpleNamespace(name="posix"))
    assert cli.main(["reclaim", "suggest"]) == 0
    assert "not supported on this platform" in capsys.readouterr().out
    assert cli.main(["reclaim", "close", "spotify"]) == 1
    assert "not supported on this platform" in capsys.readouterr().out
