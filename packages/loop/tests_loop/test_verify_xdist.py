"""verify_xdist: the default suite carries ` -p xdist -n N` only when the repo
declares pytest-xdist (on an autoload-off host a bare `-n` exits 4), a repo
without it runs serial with a named reason, a `paused` power mode resolves 1
worker, and a bare-pytest recipe reports the serial hint on workers_why while
its command text runs byte-identical."""

from types import SimpleNamespace

from agentflow_loop import (verify, verify_recipe, verify_workers,
                            verify_xdist, xdist_calibration)

XDIST_PYPROJECT = '[project]\nname = "x"\ndependencies = ["pytest-xdist"]\n'
PLAIN_PYPROJECT = '[project]\nname = "x"\n'


def _repo(tmp_path, name, pyproject):
    repo = tmp_path / name
    repo.mkdir()
    (repo / "pyproject.toml").write_text(pyproject, encoding="utf-8")
    return repo


def test_parallel_flags(tmp_path):
    assert verify_xdist.parallel_flags(tmp_path, 1) == ("", "")
    repo = _repo(tmp_path, "xd", XDIST_PYPROJECT)
    assert verify_xdist.parallel_flags(repo, 3) == (" -p xdist -n 3", "")
    plain = _repo(tmp_path, "plain", PLAIN_PYPROJECT)
    flags, why = verify_xdist.parallel_flags(plain, 3)
    assert flags == "" and "plain" in why and "pytest-xdist" in why


def test_has_xdist(tmp_path):
    assert not verify_xdist.has_xdist(tmp_path)               # empty dir
    assert not verify_xdist.has_xdist(tmp_path / "missing")   # missing path
    locked = tmp_path / "locked"
    locked.mkdir()
    (locked / "uv.lock").write_text('name = "pytest-xdist"\n', encoding="utf-8")
    assert verify_xdist.has_xdist(locked)


def test_serial_recipe_hint(tmp_path):
    repo = _repo(tmp_path, "xd", XDIST_PYPROJECT)
    hint = "serial recipe: no -n {workers} in the test command"
    assert verify_xdist.serial_recipe_hint(repo, ["uv run pytest -q"]) == hint
    for cmd in ("uv run pytest -q -n {workers}", "uv run pytest -q -n 28"):
        assert verify_xdist.serial_recipe_hint(repo, [cmd]) == ""
    assert verify_xdist.serial_recipe_hint(repo, ["npm test"]) == ""
    plain = _repo(tmp_path, "plain", PLAIN_PYPROJECT)
    assert verify_xdist.serial_recipe_hint(plain, ["uv run pytest -q"]) == ""


def _four_workers(monkeypatch):
    monkeypatch.setattr(verify, "_load_settings",
                        lambda: SimpleNamespace(verify={}))
    monkeypatch.setattr(verify, "worker_decision", lambda s: {
        "workers": 4, "cpu": 16, "free_mb": 65536.0, "worker_mb": 1024.0,
        "source": "flat guess", "min_free_mb": 2048, "configured": "auto",
        "reserve": 4, "busy_pct": None, "core_cap": 12})


def test_suite_decision_widens_only_when_the_repo_declares_xdist(
        tmp_path, monkeypatch):
    _four_workers(monkeypatch)
    repo = _repo(tmp_path, "xd", XDIST_PYPROJECT)
    cmd, _ = verify.suite_decision(repo, git=lambda *a: (1, ""))
    assert cmd == f"{verify.DEFAULT_SUITE} -p xdist -n 4"
    plain = _repo(tmp_path, "plain", PLAIN_PYPROJECT)
    cmd, why = verify.suite_decision(plain, git=lambda *a: (1, ""))
    assert cmd == verify.DEFAULT_SUITE and "serial: pytest-xdist" in why


def test_paused_power_resolves_a_serial_decision():
    d = verify_workers.worker_decision(
        SimpleNamespace(verify={}), cpu_count=28, free_ram_gb=64.0,
        mode="paused", cpu_busy_pct=0.0)
    assert d["workers"] == 1 and d["source"] == "power:paused"


def _settings_with_state(state_dir):
    return SimpleNamespace(verify={}, state_dir=state_dir)


def test_a_decided_off_record_runs_serial_with_its_reason(tmp_path,
                                                        monkeypatch):
    repo = _repo(tmp_path, "xd", XDIST_PYPROJECT)
    state = tmp_path / "state"
    monkeypatch.setattr(verify, "_load_settings",
                        lambda: _settings_with_state(state))
    xdist_calibration.save(state, "xd", {
        "enabled": False, "reason": "outcomes differ on 2 test(s)",
        "pending": False})
    flags, why = verify_xdist.parallel_flags(repo, 4)
    assert flags == "" and "xdist calibration off" in why \
           and "outcomes differ" in why


def test_an_enabled_record_caps_n_and_a_tiny_n_runs_serial(
        tmp_path, monkeypatch):
    repo = _repo(tmp_path, "xd", XDIST_PYPROJECT)
    state = tmp_path / "state"
    monkeypatch.setattr(verify, "_load_settings",
                        lambda: _settings_with_state(state))
    xdist_calibration.save(state, "xd",
                           {"enabled": True, "n": 2, "pending": False})
    assert verify_xdist.parallel_flags(repo, 6) == (" -p xdist -n 2", "")
    xdist_calibration.save(state, "xd",
                           {"enabled": True, "n": 1, "pending": False})
    flags, why = verify_xdist.parallel_flags(repo, 6)
    assert flags == "" and "too small" in why


def test_a_pending_marker_keeps_the_old_flags(tmp_path, monkeypatch):
    repo = _repo(tmp_path, "xd", XDIST_PYPROJECT)
    state = tmp_path / "state"
    monkeypatch.setattr(verify, "_load_settings",
                        lambda: _settings_with_state(state))
    xdist_calibration.save(state, "xd", {"pending": True})
    assert verify_xdist.parallel_flags(repo, 3) == (" -p xdist -n 3", "")


def test_no_record_requests_calibration_and_runs_as_before(
        tmp_path, monkeypatch):
    repo = _repo(tmp_path, "xd", XDIST_PYPROJECT)
    state = tmp_path / "state"
    monkeypatch.setattr(verify, "_load_settings",
                        lambda: _settings_with_state(state))
    assert verify_xdist.parallel_flags(repo, 3) == (" -p xdist -n 3", "")
    assert xdist_calibration.load(state, "xd") == {"pending": True}


def test_a_bare_pytest_recipe_reports_the_serial_hint(tmp_path):
    tree = _repo(tmp_path, "xd", XDIST_PYPROJECT)
    recipe = verify_recipe.Recipe(setup=[], build=[], test=["uv run pytest -q"])
    ran, rep = [], verify.Report(branch="b")
    code = verify_recipe._run_recipe(
        SimpleNamespace(run=lambda cmd, cwd, t: ran.append(cmd) or (0, "")),
        recipe, tree, 60, rep)
    assert code == 0 and ran == ["uv run pytest -q"]      # byte-identical
    assert rep.workers_why == \
        "serial recipe: no -n {workers} in the test command"


def test_an_outgrown_not_declared_record_is_requeued_and_runs_parallel(
        tmp_path, monkeypatch):
    """The xdist-absent PR landed: the old 'not declared' record must not keep
    the repo serial forever - it is replaced by a pending marker and the repo
    runs as an unproven one (parallel) until calibration decides."""
    repo = _repo(tmp_path, "xd", XDIST_PYPROJECT)
    state = tmp_path / "state"
    monkeypatch.setattr(verify, "_load_settings",
                        lambda: _settings_with_state(state))
    xdist_calibration.save(state, "xd", {
        "enabled": False, "reason": verify_xdist.NOT_DECLARED,
        "pending": False, "recommendation": "add pytest-xdist"})
    assert verify_xdist.outgrown(xdist_calibration.load(state, "xd"), repo)
    assert verify_xdist.parallel_flags(repo, 3) == (" -p xdist -n 3", "")
    assert xdist_calibration.load(state, "xd") == {"pending": True}


def test_a_not_declared_record_is_not_outgrown_while_xdist_is_absent(tmp_path):
    plain = _repo(tmp_path, "plain", PLAIN_PYPROJECT)
    rec = {"enabled": False, "reason": verify_xdist.NOT_DECLARED}
    assert not verify_xdist.outgrown(rec, plain)
    assert not verify_xdist.outgrown(None, plain)
    assert not verify_xdist.outgrown({"enabled": False, "reason": "not faster"},
                                     _repo(tmp_path, "xd", XDIST_PYPROJECT))
