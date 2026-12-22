"""Untracked files in the live checkout must not stop the fast-forward
(2026-12-03: dispatch starved for hours behind "checkout is dirty")."""

import subprocess
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import dirt, levels, live_checkout, update


def _g(repo, *args):
    r = subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
                        "-c", "commit.gpgsign=false", *args],
                       capture_output=True, text=True, check=True)
    return r.stdout.strip()


def _commit(repo, name, text="x\n"):
    f = repo / name
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text, encoding="utf-8")
    _g(repo, "add", name)
    _g(repo, "commit", "-m", f"add {name}")


def _live(tmp_path):
    """A 'live' clone on main, one commit behind a remote named `upstream`."""
    remote = tmp_path / "remote"
    remote.mkdir()
    _g(remote, "init", "-b", "main")
    _commit(remote, "base.txt")
    live = tmp_path / "live"
    _g(tmp_path, "clone", str(remote), str(live))
    _g(live, "remote", "rename", "origin", "upstream")
    return remote, live


def _heal(live, monkeypatch, tmp_path):
    monkeypatch.setattr(levels, "REPO_ROOT", live)
    sm = SimpleNamespace(git=dirt._git, canonical_remote=lambda repo: "upstream")
    st_ = SimpleNamespace(state_dir=tmp_path / "state")
    monkeypatch.setattr(levels.tick, "_log", lambda *a, **k: None)
    return levels._ff_only_self_heal(st_, sm, 1, "full")


def _fetch(live):
    _g(live, "fetch", "upstream")


def test_untracked_only_checkout_fast_forwards(tmp_path, monkeypatch):
    remote, live = _live(tmp_path)
    _commit(remote, "new.txt")
    _fetch(live)
    (live / "docs" / "notes").mkdir(parents=True)
    (live / "docs" / "notes" / "n1.md").write_text("note", encoding="utf-8")
    assert _heal(live, monkeypatch, tmp_path) is None
    assert (live / "new.txt").exists()
    assert (live / "docs" / "notes" / "n1.md").exists()      # untracked file untouched


def test_tracked_modification_still_blocks(tmp_path, monkeypatch):
    remote, live = _live(tmp_path)
    _commit(remote, "new.txt")
    _fetch(live)
    (live / "base.txt").write_text("changed\n", encoding="utf-8")
    assert _heal(live, monkeypatch, tmp_path) == "checkout is dirty"
    assert not (live / "new.txt").exists()


def test_staged_change_still_blocks(tmp_path, monkeypatch):
    remote, live = _live(tmp_path)
    _commit(remote, "new.txt")
    _fetch(live)
    (live / "staged.txt").write_text("s\n", encoding="utf-8")
    _g(live, "add", "staged.txt")
    assert _heal(live, monkeypatch, tmp_path) == "checkout is dirty"


def test_untracked_collision_blocks_and_names_the_file(tmp_path, monkeypatch):
    remote, live = _live(tmp_path)
    _commit(remote, "docs/notes/clash.md", "from main\n")
    _fetch(live)
    (live / "docs" / "notes").mkdir(parents=True)
    (live / "docs" / "notes" / "clash.md").write_text("mine\n", encoding="utf-8")
    (live / "other.md").write_text("fine\n", encoding="utf-8")
    out = _heal(live, monkeypatch, tmp_path)
    assert out is not None and "docs/notes/clash.md" in out and "other.md" not in out
    assert (live / "docs" / "notes" / "clash.md").read_text(encoding="utf-8") == "mine\n"
    assert not (live / "new.txt").exists()


def test_update_run_path_also_fast_forwards_past_untracked(tmp_path):
    """update.run never had a dirty gate: its plain ff-only merge must keep working."""
    remote, live = _live(tmp_path)
    _commit(remote, "new.txt")
    _fetch(live)
    (live / "scratch.md").write_text("n", encoding="utf-8")
    code, _ = dirt._git(live, "merge", "--ff-only", "upstream/main")
    assert code == 0 and (live / "new.txt").exists() and (live / "scratch.md").exists()


def test_strict_callers_are_unchanged():
    """dirt.state_tags (the queue-push flush blocker) still counts untracked as dirty;
    store._tracked_dirty and reconcile keep their own tracked-only rule."""
    import inspect
    src = inspect.getsource(dirt.state_tags)
    assert '"--untracked-files=normal"' in src and 'tags.add("dirty")' in src
    assert "--untracked-files=no" not in inspect.getsource(update)


def test_state_tags_still_dirty_with_untracked_only(tmp_path):
    _, live = _live(tmp_path)
    (live / "u.md").write_text("u", encoding="utf-8")
    assert "dirty" in dirt.state_tags(live)


def test_summary_line_counts_and_names_top_folders():
    paths = [f"docs/notes/n{i}.md" for i in range(14)]
    assert live_checkout.summary(paths) == "live checkout: 14 untracked (docs/notes 14)"
    mixed = ["a/x", "a/y", "b/z", "c/w", "d/v", "root.md"]
    assert live_checkout.summary(mixed) == \
        "live checkout: 6 untracked (a 2, . 1, b 1, +2 more folders)"
    assert live_checkout.summary([]) is None


def test_doctor_row_shows_untracked_and_is_silent_when_clean(tmp_path):
    _, live = _live(tmp_path)
    assert live_checkout.doctor_rows(dirt._git, live) == []
    (live / "docs").mkdir()
    for i in range(3):
        (live / "docs" / f"n{i}.md").write_text("n", encoding="utf-8")
    rows = live_checkout.doctor_rows(dirt._git, live)
    assert len(rows) == 1 and rows[0][0] is True
    assert rows[0][1].startswith("live checkout: 3 untracked (docs 3)")


def test_doctor_classifies_the_row_without_shifting_fastpath_ids():
    from agentflow_loop import doctor
    cid, sev, _ = doctor._classify("live checkout: 3 untracked (docs 3) - clean them up", 1)
    assert cid == "live_checkout.untracked" and sev == "warn"
    assert doctor._classify("live checkout: checks unreadable (x)", 1)[0] == "live_checkout.checks"
