"""hidden_children_guard + the doctor row + the tick_watchdog ensure step: a
pythonw-image venv gets the hook files, idempotently; console venvs are left
alone. Fake venvs under tmp_path; nothing real is touched."""

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import doctor, hidden_children_guard as g, tick_watchdog

IMAGE = b"MZ-pythonw-image" * 8


@pytest.fixture(autouse=True)
def _windows(monkeypatch):
    monkeypatch.setattr(g.os, "name", "nt")


def make_venv(root, name=".venv", *, swapped=True, cfg=True):
    venv = root / name
    scripts = venv / "Scripts"
    scripts.mkdir(parents=True)
    (scripts / "pythonw.exe").write_bytes(IMAGE)
    (scripts / "python.exe").write_bytes(IMAGE if swapped else b"MZ-console" * 8)
    if cfg:
        (venv / "pyvenv.cfg").write_text("home = C:/Python\n")
    return venv


def test_ensure_writes_module_and_pth_into_a_swapped_venv(tmp_path):
    venv = make_venv(tmp_path)
    assert g.status(venv) == "unhooked"
    assert g.ensure(venv) is True
    site = venv / "Lib" / "site-packages"
    assert (site / g.PTH_NAME).read_text() == (
        "import _agentflow_hidden_children; _agentflow_hidden_children.install()\n")
    assert (site / g.MODULE_FILE).read_bytes() == g._source()
    assert g.status(venv) == "hooked"


def test_ensure_is_idempotent(tmp_path):
    venv = make_venv(tmp_path)
    assert g.ensure(venv) is True
    site = venv / "Lib" / "site-packages"
    before = {p.name: p.stat().st_mtime_ns for p in site.iterdir()}
    assert g.ensure(venv) is False
    assert {p.name: p.stat().st_mtime_ns for p in site.iterdir()} == before


def test_ensure_rewrites_a_stale_module_and_legacy_pth(tmp_path):
    venv = make_venv(tmp_path)
    site = venv / "Lib" / "site-packages"
    site.mkdir(parents=True)
    (site / g.PTH_NAME).write_text("import _agentflow_hidden_children\n")
    (site / g.MODULE_FILE).write_text("# old prototype\n")
    assert g.status(venv) == "unhooked"
    assert g.ensure(venv) is True
    assert g.status(venv) == "hooked"


def test_console_venv_is_hooked_too(tmp_path):
    """Workspace-wide: the hook goes into every venv, not only pythonw images
    (it is a no-op in a process that owns a console)."""
    venv = make_venv(tmp_path, swapped=False)
    assert g.status(venv) == "unhooked"
    assert g.ensure(venv) is True
    assert g.status(venv) == "hooked"


def test_not_a_venv_and_off_windows_are_noops(tmp_path, monkeypatch):
    assert g.ensure(tmp_path / "nope") is False
    no_cfg = make_venv(tmp_path, "nocfg", cfg=False)
    assert g.status(no_cfg) == "absent" and g.ensure(no_cfg) is False
    assert not (no_cfg / "Lib").exists()
    venv = make_venv(tmp_path)
    monkeypatch.setattr(g.os, "name", "posix")
    assert g.status(venv) == "absent"
    assert g.ensure(venv) is False
    assert g.ensure_all(tmp_path, tmp_path) == []


def test_link_venvs_are_skipped(tmp_path, monkeypatch):
    real = make_venv(tmp_path / "elsewhere")
    link = tmp_path / "linked"
    try:
        link.symlink_to(real, target_is_directory=True)
    except OSError:                                     # no symlink privilege: an NTFS junction
        made = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(real)],
                              capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
        if made.returncode:
            pytest.skip("cannot create a symlink or junction")
    assert g.status(link) == "absent" and g.ensure(link) is False
    assert not (real / "Lib").exists()
    # a junction / reparse point is detected through the file attributes
    plain = make_venv(tmp_path / "plain")
    monkeypatch.setattr(g, "_is_link", lambda p: Path(p) == plain)
    assert g.status(plain) == "absent"


def test_ensure_never_raises_on_a_write_failure(tmp_path, monkeypatch):
    venv = make_venv(tmp_path)
    monkeypatch.setattr(g, "_replace", lambda *a: (_ for _ in ()).throw(OSError("denied")))
    assert g.ensure(venv) is False


def test_ensure_all_covers_checkout_repos_worktrees_and_wt_venvs(tmp_path):
    ws = tmp_path / "ws"
    repo = ws / "AgentFlow"
    main = make_venv(repo)
    other = make_venv(ws / "ExampleScraper")
    dash = make_venv(ws / "sample_project")
    wt1 = make_venv(ws / ".worktrees" / "a")
    wt2 = make_venv(ws / "AgentFlow" / ".worktrees" / "b")
    wt3 = make_venv(ws / ".wt" / "c", swapped=False)
    wt4 = make_venv(ws / "ExampleScraper" / ".wt" / "d")
    plain_dir = ws / "docs"
    plain_dir.mkdir()
    changed = g.ensure_all(ws, repo)
    assert set(changed) == {main, other, dash, wt1, wt2, wt3, wt4}
    assert not (plain_dir / ".venv").exists()
    assert g.ensure_all(ws, repo) == []                         # second pass: nothing to do


def test_ensure_all_includes_a_checkout_outside_the_workspace(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    repo = tmp_path / "elsewhere" / "AgentFlow"
    venv = make_venv(repo)
    assert g.ensure_all(ws, repo) == [venv]


def test_a_current_hook_is_a_stat_and_two_reads_not_a_rewrite(tmp_path):
    venv = make_venv(tmp_path)
    g.ensure(venv)
    site = venv / "Lib" / "site-packages"
    before = {p.name: p.stat().st_mtime_ns for p in site.iterdir()}
    for _ in range(3):
        assert g.ensure_all(tmp_path, tmp_path) == []
    assert {p.name: p.stat().st_mtime_ns for p in site.iterdir()} == before
    assert not list(site.glob("*.tmp"))


def test_tick_watchdog_ensure_step_runs_the_sweep_and_never_raises(tmp_path):
    ws = tmp_path / "ws"
    repo = ws / "AgentFlow"
    venv = make_venv(repo)
    settings = SimpleNamespace(workspace=ws)
    assert tick_watchdog.ensure_hidden_children(settings, repo_root=repo) == [venv]
    assert tick_watchdog.ensure_hidden_children(settings, repo_root=repo) == []
    assert tick_watchdog.ensure_hidden_children(SimpleNamespace(), repo_root=repo) == []


def test_doctor_fails_for_a_pythonw_venv_without_the_hook(tmp_path):
    venv = make_venv(tmp_path)
    [(ok, msg)] = doctor.hidden_children_checks(None, venv=venv)
    assert ok is False and msg.startswith("console children hidden:")
    assert doctor._classify(msg, 1)[:2] == ("console_children_hidden", "fail")


def test_doctor_passes_once_hooked_and_is_informational_for_console_venvs(tmp_path):
    venv = make_venv(tmp_path)
    g.ensure(venv)
    assert doctor.hidden_children_checks(None, venv=venv)[0][0] is True
    console = make_venv(tmp_path, "c", swapped=False)
    ok, msg = doctor.hidden_children_checks(None, venv=console)[0]
    assert ok is True and "hook missing" in msg
    g.ensure(console)
    ok, msg = doctor.hidden_children_checks(None, venv=console, venv_list=[venv, console])[0]
    assert ok is True and "hook installed" in msg and "workspace venvs hooked 2/2" in msg
