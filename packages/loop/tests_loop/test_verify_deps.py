"""verify_deps: a repo keeping test deps under [project.optional-dependencies]
extras gets `--extra <name>` spliced into verify's default suite (uv run never
syncs extras), and doctor names any such repo with no recipe and no check.
All hermetic: sample pyproject strings, tmp_path repos, a fake git seam."""

from types import SimpleNamespace

from agentflow_loop import verify, verify_deps, verify_workers

GROUPS = """\
[project]
name = "x"
dependencies = ["paramiko>=5.0.0"]

[dependency-groups]
dev = ["pytest"]
"""

DEV_EXTRA = """\
[project]
name = "x"
dependencies = ["paramiko>=5.0.0", "python-frontmatter"]

[project.optional-dependencies]
dev = ["playwright==1.61.0", "pytest", "pytest-mock"]
"""

DEV_TEST = """\
[project.optional-dependencies]
test = ["pytest-cov"]
dev = ["pytest"]
"""

DOCS_ONLY = """\
[project.optional-dependencies]
docs = ["sphinx"]
playwright = ["playwright"]
"""

NO_TABLES = """\
[project]
name = "x"
dependencies = ["pytest"]
"""


def _repo(tmp_path, name, pyproject):
    repo = tmp_path / name
    repo.mkdir()
    if pyproject is not None:
        (repo / "pyproject.toml").write_text(pyproject, encoding="utf-8")
    return repo


def _no_check(path, *args):
    return 1, ""


def test_a_groups_table_means_plain_uv_run():
    assert verify_deps.suite_prefix(GROUPS) == ["uv", "run"]
    assert verify_deps.deps_mode(GROUPS) == "groups"


def test_a_dev_extra_adds_one_flag():
    assert verify_deps.suite_prefix(DEV_EXTRA) == ["uv", "run", "--extra", "dev"]
    assert verify_deps.deps_mode(DEV_EXTRA) == "extras:dev"


def test_dev_and_test_extras_flag_in_fixed_order():
    # declared test-then-dev on purpose: the flag order is _TEST_EXTRAS' order
    assert verify_deps.suite_prefix(DEV_TEST) == ["uv", "run", "--extra", "dev",
                                                  "--extra", "test"]
    assert verify_deps.deps_mode(DEV_TEST) == "extras:dev,test"


def test_extras_without_a_test_name_stay_plain():
    assert verify_deps.suite_prefix(DOCS_ONLY) == ["uv", "run"]
    assert verify_deps.deps_mode(DOCS_ONLY) == "none"


def test_neither_table_and_empty_text_are_plain():
    for text in (NO_TABLES, "", "\n"):
        assert verify_deps.suite_prefix(text) == ["uv", "run"]
        assert verify_deps.deps_mode(text) == "none"


def test_garbage_toml_is_plain_and_never_raises():
    for text in ("not { toml", "[project", "\x00\x01"):
        assert verify_deps.suite_prefix(text) == ["uv", "run"]
        assert verify_deps.deps_mode(text) == "none"


def test_groups_win_over_extras():
    both = GROUPS + "\n[project.optional-dependencies]\ndev = [\"pytest\"]\n"
    assert verify_deps.suite_prefix(both) == ["uv", "run"]
    assert verify_deps.deps_mode(both) == "groups"


EXTRAS_ONLY = """\
[project]
name = "x"

[project.optional-dependencies]
dev = ["pytest>=7.0.0", "pytest-cov", "black", "ruff", "mypy"]

[dependency-groups]
dev = ["pre-commit==4.2.0"]
"""

RFD_MEMORY = """\
[project]
name = "x"

[dependency-groups]
dev = ["pytest>=8.0", "pytest-asyncio"]
"""


def test_groups_without_pytest_fall_back_to_the_dev_extra():
    # Verify_Repo_Suite_Extras: the dev GROUP holds pre-commit, the dev EXTRA pytest
    assert verify_deps.suite_prefix(EXTRAS_ONLY) == ["uv", "run", "--extra", "dev"]
    assert verify_deps.deps_mode(EXTRAS_ONLY) == "extras:dev"


def test_groups_with_pytest_keep_plain_uv_run_byte_identical(tmp_path, monkeypatch):
    assert verify_deps.suite_prefix(RFD_MEMORY) == ["uv", "run"]
    assert verify_deps.deps_mode(RFD_MEMORY) == "groups"
    monkeypatch.setattr(verify, "_load_settings", lambda: None)
    repo = _repo(tmp_path, "Mem", RFD_MEMORY)
    assert verify.suite_decision(repo, git=_no_check)[0] == verify.DEFAULT_SUITE
    brown = _repo(tmp_path, "ExtrasRepo", EXTRAS_ONLY)
    cmd, _ = verify.suite_decision(brown, git=_no_check)
    assert cmd == verify_deps.suite_with_prefix(verify.DEFAULT_SUITE,
                                                ["uv", "run", "--extra", "dev"])


def test_pytest_through_include_group_counts_and_cycles_are_safe():
    text = """\
[project.optional-dependencies]
dev = ["pytest"]

[dependency-groups]
test = ["pytest[testing]>=8; python_version > '3.9'", {include-group = "dev"}]
dev = ["ruff", {include-group = "test"}]
"""
    assert verify_deps.suite_prefix(text) == ["uv", "run"]
    looped = text.replace('"pytest[testing]>=8; python_version > \'3.9\'", ', "")
    assert verify_deps.suite_prefix(looped) == ["uv", "run", "--extra", "dev"]


def test_pytest_plugins_alone_do_not_count():
    text = """\
[project.optional-dependencies]
test = ["pytest"]

[dependency-groups]
dev = ["pytest-asyncio", "pytest_cov", "pytest-mock>=3"]
"""
    assert verify_deps.suite_prefix(text) == ["uv", "run", "--extra", "test"]
    assert verify_deps.deps_mode(text) == "extras:test"


def test_default_groups_decide_which_groups_count():
    lint_only = """\
[tool.uv]
default-groups = ["lint"]

[dependency-groups]
lint = ["ruff"]
dev = ["pytest"]
"""
    assert verify_deps.suite_prefix(lint_only) == ["uv", "run"]       # no extra to fall back on
    assert verify_deps.deps_mode(lint_only) == "groups"
    with_extra = lint_only + "\n[project.optional-dependencies]\ndev = [\"pytest\"]\n"
    with_extra = with_extra.replace("[tool.uv]", "[project]\nname = \"x\"\n\n[tool.uv]")
    assert verify_deps.suite_prefix(with_extra) == ["uv", "run", "--extra", "dev"]
    every = with_extra.replace('default-groups = ["lint"]', 'default-groups = "all"')
    assert verify_deps.suite_prefix(every) == ["uv", "run"]


def test_group_names_normalise_and_legacy_dev_dependencies_count():
    extra = "\n[project.optional-dependencies]\ndev = [\"pytest\"]\n"
    mixed = "[tool.uv]\ndefault-groups = [\"Test_Deps\"]\n\n[dependency-groups]\n" \
            "test-deps = [{include-group = \"Lint\"}]\nlint = [\"PyTest ==8\"]\n"
    assert verify_deps.suite_prefix(mixed + extra) == ["uv", "run"]
    legacy = "[tool.uv]\ndev-dependencies = [\"pytest\"]\n\n[dependency-groups]\n" \
             "lint = [\"ruff\"]\n"
    assert verify_deps.suite_prefix(legacy + extra) == ["uv", "run"]
    assert verify_deps.suite_prefix(legacy.replace("pytest", "pre-commit") + extra) == \
        ["uv", "run", "--extra", "dev"]


def test_groups_without_pytest_and_no_test_extra_stay_plain():
    text = "[dependency-groups]\ndev = [\"pre-commit\"]\n" + DOCS_ONLY
    assert verify_deps.suite_prefix(text) == ["uv", "run"]
    assert verify_deps.deps_mode(text) == "groups"


def test_suite_with_prefix_swaps_only_the_leading_uv_run():
    out = verify_deps.suite_with_prefix(verify.DEFAULT_SUITE,
                                        ["uv", "run", "--extra", "dev"])
    assert out == ("uv run --extra dev pytest -q -p no:cacheprovider -rfEs "
                   "--durations=25")
    assert verify_deps.suite_with_prefix(verify.DEFAULT_SUITE,
                                         ["uv", "run"]) == verify.DEFAULT_SUITE
    assert verify_deps.suite_with_prefix("scripts/check.sh",
                                         ["uv", "run"]) == "scripts/check.sh"


def test_suite_decision_passes_the_extra_for_an_extras_only_repo(tmp_path, monkeypatch):
    monkeypatch.setattr(verify, "_load_settings", lambda: None)
    repo = _repo(tmp_path, "extrasrepo", DEV_EXTRA)
    cmd, why = verify.suite_decision(repo, git=_no_check)
    assert cmd == ("uv run --extra dev pytest -q -p no:cacheprovider -rfEs "
                   "--durations=25")


def test_suite_decision_is_byte_identical_for_groups_and_plain_repos(tmp_path, monkeypatch):
    monkeypatch.setattr(verify, "_load_settings", lambda: None)
    for i, pyproject in enumerate((GROUPS, NO_TABLES)):
        repo = _repo(tmp_path, f"r{i}", pyproject)
        cmd, _ = verify.suite_decision(repo, git=_no_check)
        assert cmd == verify.DEFAULT_SUITE
    # no manifest at all is no longer "plain": the declared-suite gate
    # (Merge_Gate_Fork_Safe_Resolution WP3) refuses to invent a pytest
    # environment for a repo that never declared one.
    repo = _repo(tmp_path, "bare", None)
    assert verify.suite_decision(repo, git=_no_check) == ("", "")


def test_an_unreadable_pyproject_is_todays_command(tmp_path, monkeypatch):
    monkeypatch.setattr(verify, "_load_settings", lambda: None)
    repo = tmp_path / "weird"
    (repo / "pyproject.toml").mkdir(parents=True)   # a directory: read_text fails
    cmd, _ = verify.suite_decision(repo, git=_no_check)
    assert cmd == verify.DEFAULT_SUITE


def test_agentflow_check_still_wins_over_the_manifest(tmp_path, monkeypatch):
    monkeypatch.setattr(verify, "_load_settings", lambda: None)
    repo = _repo(tmp_path, "checked", DEV_EXTRA)
    cmd, why = verify.suite_decision(repo, git=lambda path, *args: (0, "my check\n"))
    assert cmd == "my check" and why == ""


def test_the_extra_flag_survives_worker_widening(tmp_path, monkeypatch):
    monkeypatch.setattr(verify, "_load_settings",
                        lambda: SimpleNamespace(verify={"workers": 3}))
    monkeypatch.setattr("agentflow_loop.resources.free_ram_gb", lambda: 64.0)
    monkeypatch.setattr(verify_workers.os, "cpu_count", lambda: 32)   # not the host's cores
    repo = _repo(tmp_path, "extrasrepo", DEV_EXTRA)
    # `-n` widening needs a declared pytest-xdist (verify_xdist.parallel_flags).
    (repo / "requirements-dev.txt").write_text("pytest-xdist\n", encoding="utf-8")
    cmd, _ = verify.suite_decision(repo, git=_no_check)
    assert cmd.startswith("uv run --extra dev pytest") and cmd.endswith(" -n 3")


def test_record_mode_names_recipe_explicit_and_the_repo_mode(tmp_path):
    repo = _repo(tmp_path, "extrasrepo", DEV_EXTRA)
    default = "uv run --extra dev" + verify.DEFAULT_SUITE[len("uv run"):]
    assert verify_deps.record_mode(repo, default, verify.DEFAULT_SUITE) == "extras:dev"
    assert verify_deps.record_mode(repo, default + " -n 3",
                                   verify.DEFAULT_SUITE) == "extras:dev"
    assert verify_deps.record_mode(repo, "recipe:extrasrepo",
                                   verify.DEFAULT_SUITE) == "recipe"
    assert verify_deps.record_mode(repo, "scripts/check.sh",
                                   verify.DEFAULT_SUITE) == "explicit"
    sharded = default + " -p directive_queue_mcp.testing_shard --shards 4"
    assert verify_deps.record_mode(repo, sharded,
                                   verify.DEFAULT_SUITE) == "extras:dev"
    plain = _repo(tmp_path, "plain", NO_TABLES)
    assert verify_deps.record_mode(plain, verify.DEFAULT_SUITE,
                                   verify.DEFAULT_SUITE) == "none"


def _git_repo(path):
    (path / ".git").mkdir(parents=True)       # discover_repos' only marker


def test_doctor_flags_an_extras_only_repo_and_stays_silent_for_groups(tmp_path):
    ws = tmp_path / "ws"
    extras = ws / "ExtrasRepo"
    _git_repo(extras)
    (extras / "pyproject.toml").write_text(DEV_EXTRA, encoding="utf-8")
    groups = ws / "GroupsRepo"
    _git_repo(groups)
    (groups / "pyproject.toml").write_text(GROUPS, encoding="utf-8")
    rows = verify_deps.no_test_deps_checks(ws, lambda repo: None)
    assert rows == [(False, "verify: ExtrasRepo keeps test deps only under extras "
                            "(dev), no dependency-groups, no recipe - verify passes "
                            "--extra for it; confirm the suite runs")]


def test_doctor_names_the_true_reason_for_a_groups_repo_without_pytest(tmp_path):
    # Extras-only shape: groups exist, but the ones uv run syncs lack pytest, so
    # verify passes --extra dev - the line must not claim "no dependency-groups"
    ws = tmp_path / "ws"
    for name, text in (("ExtrasRepo", EXTRAS_ONLY), ("Mem", RFD_MEMORY),
                       ("NoExtra", "[dependency-groups]\ndev = [\"pre-commit\"]\n"
                                   + DOCS_ONLY)):
        _git_repo(ws / name)
        (ws / name / "pyproject.toml").write_text(text, encoding="utf-8")
    lint = ("[project]\nname = \"x\"\n\n[tool.uv]\ndefault-groups = [\"lint\", \"docs\"]"
            "\n\n[dependency-groups]\nlint = [\"ruff\"]\ndocs = [\"sphinx\"]\n"
            "dev = [\"pytest\"]\n\n[project.optional-dependencies]\ntest = [\"pytest\"]\n")
    _git_repo(ws / "Lint")
    (ws / "Lint" / "pyproject.toml").write_text(lint, encoding="utf-8")
    rows = sorted(verify_deps.no_test_deps_checks(ws, lambda repo: None))
    assert rows == [
        (False, "verify: ExtrasRepo has dependency-groups but its default groups (dev) "
                "lack pytest; test deps come from extras (dev), no recipe - verify "
                "passes --extra for it; confirm the suite runs"),
        (False, "verify: Lint has dependency-groups but its default groups (lint,docs) "
                "lack pytest; test deps come from extras (test), no recipe - verify "
                "passes --extra for it; confirm the suite runs"),
    ]


def test_a_recipe_or_a_check_silences_the_doctor_line(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    repo = ws / "Repo"
    _git_repo(repo)
    (repo / "pyproject.toml").write_text(DEV_EXTRA, encoding="utf-8")
    recipe = verify.Recipe(setup=[], build=[], test=["t"])
    assert verify_deps.no_test_deps_checks(ws, lambda r: recipe) == []
    monkeypatch.setattr(verify_deps, "_agentflow_check", lambda r: "x")
    assert verify_deps.no_test_deps_checks(ws, lambda r: None) == []
