from directive_queue_mcp.xdist_probe import repo_has_timeout, repo_has_xdist


def test_lock_mentioning_xdist_is_true(tmp_path):
    (tmp_path / "uv.lock").write_text('name = "pytest-xdist"\n')
    assert repo_has_xdist(tmp_path)


def test_pyproject_dev_group_mentioning_xdist_is_true(tmp_path):
    (tmp_path / "pyproject.toml").write_text('dev = ["pytest-xdist>=3"]\n')
    assert repo_has_xdist(None, tmp_path)


def test_manifests_without_xdist_or_no_manifests_are_false(tmp_path):
    assert not repo_has_xdist(tmp_path)
    (tmp_path / "uv.lock").write_text('name = "pytest-rerunfailures"\n')
    (tmp_path / "pyproject.toml").write_text('dev = ["pytest"]\n')
    assert not repo_has_xdist(tmp_path, tmp_path / "missing")


# --- repo_has_timeout (Agent_Resource_Tracking item 8) -------------------------
# The same static posture as repo_has_xdist: `--timeout` into a repo without
# pytest-timeout makes pytest exit 4 on the unrecognized flag.

def test_lock_mentioning_timeout_is_true(tmp_path):
    (tmp_path / "uv.lock").write_text('name = "pytest-timeout"\n')
    assert repo_has_timeout(tmp_path)


def test_pyproject_mentioning_timeout_either_spelling_is_true(tmp_path):
    (tmp_path / "pyproject.toml").write_text('dev = ["pytest-timeout>=2.3"]\n')
    assert repo_has_timeout(None, tmp_path)
    (tmp_path / "pyproject.toml").write_text('[tool.pytest]\ntimeout = 300\n'
                                            '# plugin: pytest_timeout\n')
    assert repo_has_timeout(tmp_path)


def test_manifests_without_timeout_or_no_manifests_are_false(tmp_path):
    assert not repo_has_timeout(tmp_path)
    (tmp_path / "uv.lock").write_text('name = "pytest-xdist"\n')
    (tmp_path / "pyproject.toml").write_text('dev = ["pytest"]\n')
    assert not repo_has_timeout(tmp_path, tmp_path / "missing")
