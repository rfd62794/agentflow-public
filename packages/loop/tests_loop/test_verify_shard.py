"""[verify] shards: the default suite as hash shards, and the cache identity."""

from types import SimpleNamespace

from agentflow_loop import verify, verify_cache, verify_recipe, verify_suite


def _no_check(*_a):
    return 1, ""


def _repo(tmp_path, plugin=True):
    repo = tmp_path / "AgentFlow"
    repo.mkdir()
    (repo / "pyproject.toml").write_text('[dependency-groups]\ndev = ["pytest-xdist"]\n')
    if plugin:
        p = repo / verify_suite.SHARD_PLUGIN
        p.parent.mkdir(parents=True)
        p.write_text("")
    return repo


def _settings(monkeypatch, shards, workers=4):
    monkeypatch.setattr(verify, "_load_settings",
                        lambda: SimpleNamespace(verify={"shards": shards}))
    monkeypatch.setattr(verify, "worker_decision", lambda _s: {"workers": workers})
    monkeypatch.setattr(verify, "_workers_why", lambda _d: "")


def test_shard_count_is_config_with_a_safe_default():
    assert verify_suite.shard_count(None) == 1
    assert verify_suite.shard_count(SimpleNamespace(verify={})) == 1
    assert verify_suite.shard_count(SimpleNamespace(verify={"shards": "x"})) == 1
    assert verify_suite.shard_count(SimpleNamespace(verify={"shards": 0})) == 1
    assert verify_suite.shard_count(SimpleNamespace(verify={"shards": 6})) == 6


def test_configured_shards_replace_n_and_are_capped_by_workers(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _settings(monkeypatch, 3)
    cmd, why = verify.suite_decision(repo, git=_no_check)
    assert cmd.startswith(verify.DEFAULT_SUITE)
    assert cmd.endswith(" -p directive_queue_mcp.testing_shard --shards 3")
    assert " -n " not in cmd and "3 shards (" in why and "shards = 3" in why
    assert verify_suite._suite_workers(cmd) == 3
    _settings(monkeypatch, 8, workers=2)                           # RAM/CPU cap binds
    assert verify.suite_decision(repo, git=_no_check)[0].endswith("--shards 2")
    _settings(monkeypatch, 8, workers=1)                           # no room: one run
    assert "--shards" not in verify.suite_decision(repo, git=_no_check)[0]


def test_unsharded_when_off_or_the_repo_lacks_the_plugin(tmp_path, monkeypatch):
    _settings(monkeypatch, 1)
    cmd, _ = verify.suite_decision(_repo(tmp_path), git=_no_check)
    assert "--shards" not in cmd and cmd == verify.DEFAULT_SUITE + " -p xdist -n 4"
    _settings(monkeypatch, 4)
    other = tmp_path / "o"
    other.mkdir()
    cmd, _ = verify.suite_decision(_repo(other, plugin=False), git=_no_check)
    assert "--shards" not in cmd


def _plugin_tree(tmp_path, plugin=True):
    """A worktree-shaped dir: the shard plugin file is what has_shard_plugin reads."""
    tree = tmp_path / "tree"
    if plugin:
        p = tree / verify_suite.SHARD_PLUGIN
        p.parent.mkdir(parents=True)
        p.write_text("")
    else:
        tree.mkdir(parents=True)
    return tree


def _run_recipe_capture(recipe, tree, monkeypatch):
    ran, rep = [], verify.Report(branch="b")
    code = verify_recipe._run_recipe(
        SimpleNamespace(run=lambda cmd, cwd, t: ran.append(cmd) or (0, "")),
        recipe, tree, 60, rep)
    assert code == 0
    return ran


def test_a_recipe_test_command_with_shards_reaches_the_shard_path(tmp_path, monkeypatch):
    """The blocker: a repo WITH a [verify.recipes.*] entry and shards enabled
    must actually run sharded - the {shards} placeholder is how the recipe's
    flat test command opts in (verify() still prefers the recipe)."""
    _settings(monkeypatch, 3)
    recipe = verify_recipe.Recipe(
        setup=["uv sync"], build=[],
        test=["uv run pytest -q -p no:cacheprovider -rfEs {shards}"])
    ran = _run_recipe_capture(recipe, _plugin_tree(tmp_path), monkeypatch)
    assert ran[0] == "uv sync"
    assert ran[1].endswith("-p directive_queue_mcp.testing_shard --shards 3")
    assert "{shards}" not in ran[1]


def test_shards_expand_to_nothing_without_the_plugin_or_the_key(tmp_path, monkeypatch):
    recipe = verify_recipe.Recipe(setup=[], build=[],
                                  test=["uv run pytest -q {shards}"])
    _settings(monkeypatch, 4)
    ran = _run_recipe_capture(recipe, _plugin_tree(tmp_path / "np", plugin=False),
                              monkeypatch)
    assert ran == ["uv run pytest -q "]                     # plugin absent: as written
    _settings(monkeypatch, 1)
    ran = _run_recipe_capture(recipe, _plugin_tree(tmp_path / "off"), monkeypatch)
    assert ran == ["uv run pytest -q "]                     # shards off: as written


def test_shards_configured_but_no_placeholder_warns_and_still_runs(tmp_path,
                                                                   monkeypatch,
                                                                   capsys):
    """A recipe that never spells {shards} cannot shard: with [verify] shards
    > 1 the run must say so loudly yet still proceed unsharded (a hard failure
    would break installs mid-config)."""
    _settings(monkeypatch, 3)
    recipe = verify_recipe.Recipe(setup=[], build=[],
                                  test=["uv run pytest -q -n {workers}"])
    rep = verify.Report(branch="b", suite_cmd="recipe:AgentFlow")
    ran = []
    code = verify_recipe._run_recipe(
        SimpleNamespace(run=lambda cmd, cwd, t: ran.append(cmd) or (0, "")),
        recipe, _plugin_tree(tmp_path), 60, rep)
    assert code == 0
    assert ran == ["uv run pytest -q -n 4"]             # unsharded, as written
    out = capsys.readouterr().out
    assert "recipe AgentFlow has no {shards} placeholder" in out
    assert "runs unsharded" in out


def test_shards_are_capped_by_the_worker_decision(tmp_path, monkeypatch):
    _settings(monkeypatch, 8, workers=2)
    recipe = verify_recipe.Recipe(setup=[], build=[], test=["pytest {shards}"])
    ran = _run_recipe_capture(recipe, _plugin_tree(tmp_path), monkeypatch)
    assert ran == ["pytest  -p directive_queue_mcp.testing_shard --shards 2"]


def test_sharded_serial_and_parallel_runs_share_one_cache_identity():
    base = verify.DEFAULT_SUITE
    keys = {verify_cache.key_for("tree1", c, "full", "env")
            for c in (base, base + " -p directive_queue_mcp.testing_shard --shards 4",
                      base + " -p directive_queue_mcp.testing_shard --shards 2")}
    assert len(keys) == 1
    assert verify_cache.key_for("tree2", base, "full", "env") not in keys     # any tree diff
    assert verify_cache.key_for("tree1", base, "targeted", "env") not in keys  # other tier
    assert verify_cache.key_for("tree1", base + " -k x", "full", "env") not in keys


# ---- "auto" (the default): the shard count comes from the saved calibration ----

def _auto(monkeypatch, workers=4, cal=None, key=None):
    from agentflow_loop import verify_xdist
    verify_cfg = {} if key is None else {"shards": key}
    monkeypatch.setattr(verify, "_load_settings",
                        lambda: SimpleNamespace(verify=verify_cfg))
    monkeypatch.setattr(verify, "worker_decision", lambda _s: {"workers": workers})
    monkeypatch.setattr(verify, "_workers_why", lambda _d: "")
    pending = []
    monkeypatch.setattr(verify_xdist, "_calibration", lambda _r: cal)
    monkeypatch.setattr(verify_xdist, "_request_pending",
                        lambda r, replace=False: pending.append(r))
    return pending


def test_shards_setting_defaults_to_auto():
    assert verify_suite.shard_setting(None) == "auto"
    assert verify_suite.shard_setting(SimpleNamespace(verify={})) == "auto"
    assert verify_suite.shard_setting(SimpleNamespace(verify={"shards": "auto"})) == "auto"
    assert verify_suite.shard_setting(SimpleNamespace(verify={"shards": "junk"})) == "auto"
    assert verify_suite.shard_setting(SimpleNamespace(verify={"shards": 1})) == 1
    assert verify_suite.shard_setting(SimpleNamespace(verify={"shards": "4"})) == 4


def test_auto_follows_a_proven_calibration(tmp_path, monkeypatch):
    cal = {"enabled": True, "n": 3, "serial_s": 90.0, "parallel_s": 40.0}
    _auto(monkeypatch, workers=8, cal=cal)
    cmd, why = verify.suite_decision(_repo(tmp_path), git=_no_check)
    assert cmd.endswith("--shards 3") and "auto: calibrated n=3" in why


def test_auto_caps_at_the_ram_and_cpu_workers(tmp_path, monkeypatch):
    cal = {"enabled": True, "n": 6}
    _auto(monkeypatch, workers=2, cal=cal)
    assert verify.suite_decision(_repo(tmp_path), git=_no_check)[0].endswith("--shards 2")


def test_auto_falls_back_to_one_when_calibration_shows_no_gain(tmp_path, monkeypatch):
    _auto(monkeypatch, workers=8, cal={"enabled": False, "reason": "speedup 1.05 < 1.25"})
    cmd, why = verify.suite_decision(_repo(tmp_path), git=_no_check)
    assert "--shards" not in cmd
    n, w = verify_suite.shards_decision(SimpleNamespace(verify={}), tmp_path, 8)
    assert n == 1 and "no gain" in w


def test_auto_unproven_repo_shards_at_workers_and_queues_calibration(tmp_path, monkeypatch):
    pending = _auto(monkeypatch, workers=4, cal=None)
    cmd, why = verify.suite_decision(_repo(tmp_path), git=_no_check)
    assert cmd.endswith("--shards 4") and "unproven" in why and pending


def test_auto_with_one_worker_stays_single(tmp_path, monkeypatch):
    _auto(monkeypatch, workers=1, cal=None)
    assert "--shards" not in verify.suite_decision(_repo(tmp_path), git=_no_check)[0]


def test_an_explicit_integer_beats_the_calibration(tmp_path, monkeypatch):
    _auto(monkeypatch, workers=8, cal={"enabled": False, "reason": "no gain"}, key=3)
    assert verify.suite_decision(_repo(tmp_path), git=_no_check)[0].endswith("--shards 3")
    _auto(monkeypatch, workers=8, cal={"enabled": True, "n": 6}, key=1)
    other = tmp_path / "x"
    other.mkdir()
    assert "--shards" not in verify.suite_decision(_repo(other), git=_no_check)[0]


def test_a_committed_durations_file_rides_the_shard_command(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    (repo / ".test_durations").write_text('{"t.py::a": 1.0}')
    _auto(monkeypatch, workers=4, cal={"enabled": True, "n": 4})
    cmd, _ = verify.suite_decision(repo, git=_no_check)
    assert cmd.endswith("--shards 4 --shard-durations .test_durations")
    assert verify_cache.strip_workers(cmd) == verify_cache.strip_workers(verify.DEFAULT_SUITE)


def test_recipe_shards_placeholder_follows_auto(tmp_path, monkeypatch):
    _auto(monkeypatch, workers=4, cal={"enabled": True, "n": 2})
    recipe = verify_recipe.Recipe(setup=[], build=[], test=["pytest {shards}"])
    ran = _run_recipe_capture(recipe, _plugin_tree(tmp_path), monkeypatch)
    assert ran == ["pytest  -p directive_queue_mcp.testing_shard --shards 2"]
