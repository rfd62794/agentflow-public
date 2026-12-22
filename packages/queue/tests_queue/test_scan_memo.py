"""scan_memo: the per-process memo for the dispatch path's workspace reads
(Dispatch_Per_Row_Cost WP2). The stat signature - never invalidate() - is the
correctness mechanism: a write another process makes calls no hook here, so a
changed file set must rescan regardless. Tests run against real files; the
scanner/spent reads are spied so a memo hit shows as no call."""

import os
from pathlib import Path
from types import SimpleNamespace

from directive_queue_mcp import admission, scan_memo, scanner, spent
from directive_queue_mcp import queue_block as qb


def _repo(root: Path, name="DemoRepo") -> Path:
    repo = root / name
    (repo / "docs" / "directives").mkdir(parents=True)
    (repo / ".git").mkdir()
    return repo


def _directive(path: Path, status: str) -> Path:
    path.write_text(f"# {path.stem}\n\n" + qb.render(qb.QueueState(status, "devin")),
                    encoding="utf-8")
    return path


def _scan_spy(monkeypatch):
    calls = {"n": 0}
    real = scanner.scan_workspace

    def spy(root):
        calls["n"] += 1
        return real(root)

    monkeypatch.setattr(scanner, "scan_workspace", spy)
    return calls


def test_a_second_scan_is_a_memo_hit(tmp_path, monkeypatch):
    root = tmp_path / "ws"
    _directive(_repo(root) / "docs" / "directives" / "A.md", "Queued")
    calls = _scan_spy(monkeypatch)
    first = scan_memo.scan_workspace(root)
    second = scan_memo.scan_workspace(root)
    assert calls["n"] == 1
    assert [d.path.name for d in second] == ["A.md"]
    assert [d.status for d in second] == [d.status for d in first]


def test_an_in_place_edit_rescans_even_with_the_dir_mtime_held(tmp_path, monkeypatch):
    """os.replace over the same path - exactly how a queue status write lands -
    does not bump the directory mtime, so the signature is what sees it."""
    root = tmp_path / "ws"
    f = _directive(_repo(root) / "docs" / "directives" / "A.md", "Queued")
    calls = _scan_spy(monkeypatch)
    assert scan_memo.scan_workspace(root)[0].status == "Queued"
    assert calls["n"] == 1
    d = f.parent
    mtime = d.stat().st_mtime
    _directive(f, "In progress")
    os.utime(d, (mtime, mtime))              # the directory mtime never moved
    rows = scan_memo.scan_workspace(root)
    assert calls["n"] == 2
    assert rows[0].status == "In progress"


def test_a_write_by_another_process_rescans(tmp_path, monkeypatch):
    """A claim written where no invalidate() runs - the CLI, a peer install's
    writer - must still be seen at the very next read."""
    root = tmp_path / "ws"
    repo = _repo(root)
    _directive(repo / "docs" / "directives" / "A.md", "In progress")
    calls = _scan_spy(monkeypatch)
    scan_memo.scan_workspace(root)
    assert calls["n"] == 1
    _directive(repo / "docs" / "directives" / "B.md", "In progress")  # no hook
    rows = scan_memo.scan_workspace(root)
    assert calls["n"] == 2
    assert sorted(d.path.name for d in rows) == ["A.md", "B.md"]


def test_a_freshly_claimed_row_counts_at_the_very_next_running(tmp_path, monkeypatch):
    """The over-admission guard: a claim another process wrote changes the
    signature, so _running sees it immediately - never undercounts a live row."""
    root = tmp_path / "ws"
    repo = _repo(root)
    _directive(repo / "docs" / "directives" / "A.md", "In progress")
    runs = {("demorepo", "a.md"): {"pid": 1}}
    seams = SimpleNamespace(
        directives=lambda: scan_memo.scan_workspace(root),
        last_runs=lambda: dict(runs),
        pid_alive=lambda *a, **kw: True)
    assert admission._running(seams) == 1
    _directive(repo / "docs" / "directives" / "B.md", "In progress")
    runs[("demorepo", "b.md")] = {"pid": 2}
    assert admission._running(seams) == 2


def test_an_entry_past_its_ttl_rescans(tmp_path, monkeypatch):
    root = tmp_path / "ws"
    _directive(_repo(root) / "docs" / "directives" / "A.md", "Queued")
    calls = _scan_spy(monkeypatch)
    monkeypatch.setattr(scan_memo, "TTL_S", 0.0)
    scan_memo.scan_workspace(root)
    scan_memo.scan_workspace(root)
    assert calls["n"] == 2


def test_invalidate_drops_the_memo(tmp_path, monkeypatch):
    root = tmp_path / "ws"
    _directive(_repo(root) / "docs" / "directives" / "A.md", "Queued")
    calls = _scan_spy(monkeypatch)
    scan_memo.scan_workspace(root)
    scan_memo.invalidate()
    scan_memo.scan_workspace(root)
    assert calls["n"] == 2


def test_index_memoizes_and_rescans_on_a_write(tmp_path, monkeypatch):
    root = tmp_path / "ws"
    repo = _repo(root)
    _directive(repo / "docs" / "directives" / "A.md", "Queued")
    calls = {"n": 0}
    real = spent.index

    def spy(path):
        calls["n"] += 1
        return real(path)

    monkeypatch.setattr(spent, "index", spy)
    idx1 = scan_memo.index(repo)
    idx2 = scan_memo.index(repo)
    assert idx1 is idx2 and calls["n"] == 1
    _directive(repo / "docs" / "directives" / "B.md", "Queued")
    idx3 = scan_memo.index(repo)
    assert calls["n"] == 2
    assert ("demorepo", "b.md") in idx3.logs or ("demorepo", "b.md") in idx3.status


def test_invalidate_drops_the_index_memo(tmp_path, monkeypatch):
    root = tmp_path / "ws"
    repo = _repo(root)
    calls = {"n": 0}
    real = spent.index

    def spy(path):
        calls["n"] += 1
        return real(path)

    monkeypatch.setattr(spent, "index", spy)
    scan_memo.index(repo)
    scan_memo.invalidate()
    scan_memo.index(repo)
    assert calls["n"] == 2


def test_commit_status_invalidation_is_wired(tmp_path, monkeypatch):
    """Every queue write funnels through store.commit_status - the hook that
    drops the memo - so a status write by this process rescans next read.
    commit_status is fail-soft (a missing repo ends in a stderr line and
    None), but the invalidate runs before the commit attempt either way."""
    from directive_queue_mcp import store
    calls = {"n": 0}
    monkeypatch.setattr(store, "scan_memo",
                        SimpleNamespace(invalidate=lambda: calls.__setitem__("n", calls["n"] + 1)))
    assert store.commit_status(tmp_path / "repo", tmp_path / "missing.md",
                               None, "Queued", actor="test") is None
    assert calls["n"] == 1
