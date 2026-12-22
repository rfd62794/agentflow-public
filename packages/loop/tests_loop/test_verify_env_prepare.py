"""verify_setup_env.env_prepare + verify()'s pre-suite `uv sync`.

A uv worktree's cold `.venv` build used to spend the suite's own timed limit
(docs/notes/2026-11-10-verify-lane-timeout-and-starvation.md): env_prepare runs
`uv sync` BEFORE suite_t0 with its own ENV_PREP_TIMEOUT_S, no-ops without a
uv.lock, and a failed build fails the verify run before the suite starts.
"""

from types import SimpleNamespace

from agentflow_loop import verify, verify_setup_env as vse

from tests_loop.test_verify import GREEN, branch, commit, git, make_clone, seams  # noqa: F401


def _uv_clone(tmp_path):
    """A clone whose main carries a uv.lock, plus a feature branch off it."""
    work = make_clone(tmp_path)
    commit(work, "uv.lock", 'version = 1\nrevision = 3\n', "add a lockfile")
    git(work, "push", "-q", "origin", "main")
    branch(work, "feature", {"app.py": "x = 2\n"})
    return work


def test_no_uv_lock_means_the_run_seam_is_untouched(tmp_path):
    seen = []
    s = SimpleNamespace(run=lambda c, cwd, t: seen.append(c) or (0, ""))
    assert vse.env_prepare(s, tmp_path) == (0, "")
    assert seen == []


def test_uv_lock_runs_uv_sync_under_the_prep_timeout(tmp_path):
    (tmp_path / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    seen = []

    def run(command, cwd, timeout):
        seen.append((command, timeout))
        return 0, "ok"

    assert vse.env_prepare(SimpleNamespace(run=run), tmp_path) == (0, "ok")
    assert seen == [("uv sync", vse.ENV_PREP_TIMEOUT_S)]
    assert vse.ENV_PREP_TIMEOUT_S == 1800


def test_the_default_run_seam_gets_the_setup_env_overrides(tmp_path, monkeypatch):
    """When seams.run IS this module's _run, UV_LINK_MODE=copy rides along -
    the same NTFS hard-link-cap guard recipe setup steps get."""
    captured = {}

    def fake_run(command, cwd, timeout, extra_env=None, **_kw):
        captured["extra_env"] = extra_env
        return 0, ""

    monkeypatch.setattr(vse, "_run", fake_run)
    (tmp_path / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    vse.env_prepare(SimpleNamespace(run=vse._run), tmp_path)
    assert captured["extra_env"] == vse.SETUP_ENV_OVERRIDES


def test_a_foreign_run_seam_is_used_unchanged(tmp_path):
    """A test seam that is not _run gets the plain (command, cwd, timeout)
    call - env_prepare never reaches inside it."""
    (tmp_path / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    seen = []
    s = SimpleNamespace(run=lambda c, cwd, t: seen.append((c, cwd, t)) or (0, ""))
    vse.env_prepare(s, tmp_path)
    assert [c for c, _cwd, _t in seen] == ["uv sync"]


def test_verify_runs_uv_sync_before_the_suite_on_a_uv_tree(tmp_path):
    """End to end through verify(): `uv sync` is the first run-seam call and
    carries ENV_PREP_TIMEOUT_S; the suite command follows it."""
    work = _uv_clone(tmp_path)
    seen = []

    def run(command, cwd, timeout):
        seen.append((command, timeout))
        return 0, GREEN

    rep = verify.verify(work, "feature",
                        seams=SimpleNamespace(git=verify._git, run=run))
    assert rep.safe, rep.reasons
    assert seen[0] == ("uv sync", vse.ENV_PREP_TIMEOUT_S)
    assert seen[1][0].startswith("uv run pytest")


def test_a_failed_uv_sync_fails_the_run_before_the_suite(tmp_path):
    work = _uv_clone(tmp_path)
    seen = []

    def run(command, cwd, timeout):
        seen.append(command)
        return (1, "sync boom") if command == "uv sync" else (0, GREEN)

    rep = verify.verify(work, "feature",
                        seams=SimpleNamespace(git=verify._git, run=run))
    assert not rep.safe
    assert any("uv sync failed" in r for r in rep.reasons)
    assert not any(str(c).startswith("uv run pytest") for c in seen)


def test_a_uv_sync_timeout_is_a_failed_run_not_a_suite_timeout(tmp_path):
    """The prep kill surfaces as `uv sync failed ... timed out`, never as the
    suite's own `<timed out>` verdict."""
    work = _uv_clone(tmp_path)

    def run(command, cwd, timeout):
        if command == "uv sync":
            return "timeout", "timed out after 1800s; process tree killed"
        return 0, GREEN

    rep = verify.verify(work, "feature",
                        seams=SimpleNamespace(git=verify._git, run=run))
    assert not rep.safe
    assert rep.timed_out is False
    assert any("uv sync failed" in r and "timed out" in r for r in rep.reasons)


def test_a_cache_hit_never_pays_the_env_build(tmp_path, monkeypatch):
    """env_prepare sits on the cache-miss branch only: a stored green verdict
    skips the sync exactly as it skips the suite."""
    monkeypatch.setattr(verify, "_load_settings",
                        lambda: SimpleNamespace(name="self", verify={}))
    work = _uv_clone(tmp_path)
    # Prime the result cache with a passing run, then re-verify the same diff.
    seen1 = []
    rep1 = verify.verify(work, "feature", state_dir=tmp_path / "sd",
                         seams=seams([GREEN, GREEN], seen1))
    assert rep1.safe, rep1.reasons
    seen2 = []
    rep2 = verify.verify(work, "feature", state_dir=tmp_path / "sd",
                         seams=seams([GREEN], seen2))
    assert rep2.cached is not None
    cmds2 = [c for c, _cwd in seen2]
    assert "uv sync" not in cmds2
    assert not any(str(c).startswith("uv run pytest") for c in cmds2)
