import shutil
import subprocess

import pytest

from directive_queue_mcp import store
from tests_queue.conftest import run_git

NOW = "2026-09-21 18:00"


def write_directive(repo, text="# Phase 1\n\nBody.\n", name="Phase_1_Directive.md"):
    path = repo / "docs" / "directives" / name
    path.write_bytes(text.encode("utf-8"))
    return path


def configure(monkeypatch, tmp_path, body):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(body, encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    return cfg


def commit_count(repo):
    return run_git(repo, "rev-list", "--count", "HEAD").strip()


def committed_files(repo):
    return run_git(repo, "show", "--pretty=format:", "--name-only", "HEAD").split()


def test_no_commit_when_the_flag_is_off(repo, tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path, "[queue]\ncommit_status = false\n")
    path = write_directive(repo)
    store.update_status(path, repo, "Queued", None, "robert-claude", now=NOW)
    assert commit_count(repo) == "1"
    assert "??" in run_git(repo, "status", "--porcelain", "--", "docs/directives")


def test_no_commit_when_the_flag_is_absent(repo, tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path, "[queue]\ndelegate = true\n")
    path = write_directive(repo)
    store.update_status(path, repo, "Queued", None, "robert-claude", now=NOW)
    assert commit_count(repo) == "1"


def test_no_commit_when_there_is_no_config_at_all(repo, monkeypatch):
    monkeypatch.delenv("AGENTFLOW_CONFIG", raising=False)
    path = write_directive(repo)
    store.update_status(path, repo, "Queued", None, "robert-claude", now=NOW)
    assert commit_count(repo) == "1"


def test_bad_toml_fails_closed(repo, tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path, "[queue]\ncommit_status = \n")
    path = write_directive(repo)
    store.update_status(path, repo, "Queued", None, "robert-claude", now=NOW)
    assert commit_count(repo) == "1"


def test_on_main_a_status_change_commits_only_that_file(repo, tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path, "[queue]\ncommit_status = true\n")
    # Something else staged in the same checkout must NOT be swept into the commit.
    (repo / "other.txt").write_text("unrelated\n", encoding="utf-8")
    run_git(repo, "add", "other.txt")

    path = write_directive(repo)
    state = store.update_status(path, repo, "Queued", None, "robert-claude", now=NOW)

    assert state.status == "Queued"
    assert commit_count(repo) == "2"
    assert committed_files(repo) == ["docs/directives/Phase_1_Directive.md"]
    subject = run_git(repo, "log", "-1", "--pretty=%s").strip()
    assert subject == "Queue: Phase_1_Directive.md none -> Queued (robert-claude)"
    # other.txt is still staged, uncommitted.
    assert run_git(repo, "status", "--porcelain", "--", "other.txt").startswith("A ")


def test_commit_status_returns_the_new_short_sha(repo, tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path, "[queue]\ncommit_status = true\n")
    path = write_directive(repo)
    sha = store.commit_status(repo, path, "Queued", "Review", "devin")
    assert sha == run_git(repo, "rev-parse", "--short", "HEAD").strip()


def test_on_a_feature_branch_nothing_is_committed(repo, tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path, "[queue]\ncommit_status = true\n")
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    path = write_directive(repo)
    state = store.update_status(path, repo, "Queued", None, "robert-claude", now=NOW)
    assert state.status == "Queued"
    assert commit_count(repo) == "1"
    assert "??" in run_git(repo, "status", "--porcelain", "--", "docs/directives")


def test_on_a_feature_branch_the_skip_is_logged(repo, tmp_path, monkeypatch, capsys):
    configure(monkeypatch, tmp_path, "[queue]\ncommit_status = true\n")
    run_git(repo, "checkout", "-q", "-b", "whisperx")
    path = write_directive(repo)
    state = store.update_status(path, repo, "Queued", None, "robert-claude", now=NOW)
    assert state.status == "Queued"
    assert commit_count(repo) == "1"
    err = capsys.readouterr().err
    assert "whisperx" in err and "uncommitted" in err


def test_a_git_failure_still_leaves_the_status_written(repo, tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path, "[queue]\ncommit_status = true\n")
    path = write_directive(repo)

    real_git = store.git

    def failing_git(root, *args, **kw):
        if args and args[0] == "commit":
            return subprocess.CompletedProcess(args, 1, "", "boom")
        return real_git(root, *args, **kw)

    monkeypatch.setattr(store, "git", failing_git)
    state = store.update_status(path, repo, "Queued", None, "robert-claude", now=NOW)
    assert state.status == "Queued"                    # the write is not blocked
    assert "| Queued |" in path.read_text(encoding="utf-8")
    assert commit_count(repo) == "1"                   # and no commit was made
    assert store.commit_status(repo, path, None, "Queued", "robert-claude") is None


def origin_count(repo):
    return run_git(repo, "rev-list", "--count", "origin/main").strip()


def test_only_a_claim_pushes_at_once_the_rest_wait_for_one_flush(repo, tmp_path, monkeypatch):
    """A repo whose pre-push hook runs its suite paid it on every queue write (laptop,
    2026-09-24). Non-claim writes now commit and wait; a claim pushes everything at once."""
    sd = tmp_path / "state"
    configure(monkeypatch, tmp_path, f'[install]\nstate_dir = "{sd.as_posix()}"\n'
                                     "[queue]\ncommit_status = true\n")
    path = write_directive(repo)
    store.update_status(path, repo, "Queued", None, "robert-claude", now=NOW)
    run_git(repo, "fetch", "-q", "origin")
    assert origin_count(repo) == "1"                              # committed, not pushed
    assert store.pending_repos() == [str(repo.resolve())]
    store.update_status(path, repo, "Approved", "Queued", "robert-claude", now=NOW)
    run_git(repo, "fetch", "-q", "origin")
    assert origin_count(repo) == "1" and commit_count(repo) == "3"
    store.update_status(path, repo, "In progress", "Approved", "dispatcher", branch="directive/x",
                        now=NOW)
    run_git(repo, "fetch", "-q", "origin")
    assert origin_count(repo) == "4"                              # the claim carried all three
    assert store.pending_repos() == []


def test_the_flow_beat_flushes_pending_pushes_once(repo, tmp_path, monkeypatch):
    sd = tmp_path / "state"
    configure(monkeypatch, tmp_path, f'[install]\nstate_dir = "{sd.as_posix()}"\n'
                                     "[queue]\ncommit_status = true\n")
    pushes = []
    real = store.push_status
    monkeypatch.setattr(store, "push_status", lambda root: pushes.append(root) or real(root))
    path = write_directive(repo)
    store.update_status(path, repo, "Queued", None, "robert-claude", now=NOW)
    store.update_status(path, repo, "Approved", "Queued", "robert-claude", now=NOW)
    assert pushes == []
    got = store.flush_pending()
    assert got == {"pushed": [str(repo.resolve())], "pending": [], "dropped": 0} \
        and len(pushes) == 1
    run_git(repo, "fetch", "-q", "origin")
    assert origin_count(repo) == "3"
    assert store.flush_pending() == {"pushed": [], "pending": [], "dropped": 0}


def test_flush_drops_a_pending_entry_whose_repo_is_gone(repo, tmp_path, monkeypatch):
    """queue-push-pending.json accumulates paths that can never push again -
    deleted dispatch worktrees and pytest tmp dirs (2026-11-17: 56 of 61 live
    entries were dead tmp dirs, retried and reported as pending every beat).
    A dead path is dropped from the file at the next flush, not kept forever."""
    sd = tmp_path / "state"
    configure(monkeypatch, tmp_path, f'[install]\nstate_dir = "{sd.as_posix()}"\n'
                                     "[queue]\ncommit_status = true\n")
    path = write_directive(repo)
    store.update_status(path, repo, "Queued", None, "robert-claude", now=NOW)
    dead = tmp_path / "dead-repo"
    dead.mkdir()
    store._set_pending(store.pending_repos() + [str(dead.resolve())])
    shutil.rmtree(dead)

    pushes = []
    real = store.push_status
    monkeypatch.setattr(store, "push_status", lambda root: pushes.append(root) or real(root))
    got = store.flush_pending()

    assert got == {"pushed": [str(repo.resolve())], "pending": [], "dropped": 1}
    assert [str(p) for p in pushes] == [str(repo.resolve())]  # the dead path was never tried
    assert store.pending_repos() == []


def test_without_a_state_dir_every_write_pushes_as_before(repo, tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path, "[queue]\ncommit_status = true\n")
    path = write_directive(repo)
    store.update_status(path, repo, "Queued", None, "robert-claude", now=NOW)
    run_git(repo, "fetch", "-q", "origin")
    assert origin_count(repo) == "2"
