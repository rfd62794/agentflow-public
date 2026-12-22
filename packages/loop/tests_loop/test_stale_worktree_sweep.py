"""stale_worktree_sweep: the budgeted, cached merged-and-clean worktree scan.

A fake clock advances only when `git status` runs, so budget tests are
deterministic and never sleep. Git is an injected seam that counts calls.
"""

from __future__ import annotations

import json
from pathlib import Path

from agentflow_loop import checks, stale_worktree_sweep as sws

N = 6
PORCELAIN = "worktree C:/repo\nHEAD aaa\nbranch refs/heads/main\n\n" + "\n\n".join(
    f"worktree C:/wt/w{i}\nHEAD h{i}\nbranch refs/heads/b{i}" for i in range(N)) + "\n"


class Fake:
    """h0..h4 merged, h5 not; w1 dirty. status costs 10 fake seconds."""

    def __init__(self):
        self.t = 0.0
        self.calls: list[tuple] = []
        self.dirty = {"w1"}

    def clock(self):
        return self.t

    def git(self, repo, *args):
        self.calls.append(args)
        if args[:2] == ("worktree", "list"):
            return 0, PORCELAIN
        if args[0] == "rev-list":
            return (0, "aaa\n" + "\n".join(f"h{i}" for i in range(5))) if args[1] == "main" \
                else (128, "")
        if args[0] == "status":
            self.t += 10.0
            return 0, (" M x\n" if Path(repo).name in self.dirty else "")
        return 1, ""

    def n(self, verb):
        return sum(1 for c in self.calls if c[0] == verb)


def run(f, state_dir, now=None, **kw):
    stats: dict = {}
    repo = Path("C:/repo")
    kw = dict(kw, **({"now": now} if now else {}))
    out = sws.sweep(repo, checks._worktree_list(repo, f.git), git=f.git, state_dir=state_dir,
                    stats=stats, clock=f.clock, **kw)
    return out, stats


def test_one_rev_list_per_base_ref_and_no_merge_base(tmp_path):
    f = Fake()
    out, stats = run(f, tmp_path)
    assert [p for p, _ in out] == ["C:/wt/w0", "C:/wt/w2", "C:/wt/w3", "C:/wt/w4"]
    assert f.n("rev-list") == 2 and f.n("merge-base") == 0
    assert f.n("status") == 5                      # merged only; w5 (unmerged) never asked
    assert stats["partial"] is False and stats["total"] == 5


def test_budget_truncates_and_progress_persists_across_passes(tmp_path):
    f = Fake()
    out, stats = run(f, tmp_path, budget_s=25.0)   # 3 statuses fit (10s each), then spent
    assert f.n("status") == 3 and stats["partial"] and stats["deferred"] == 2
    assert stats["omitted"] == 2                   # never checked -> omitted, not guessed
    assert (tmp_path / sws.CACHE_FILE).is_file()
    first = {p for p, _ in out}
    out2, stats2 = run(f, tmp_path, budget_s=25.0)  # next pass: cached 3 skipped, rest done
    assert f.n("status") == 5 and not stats2["partial"] and stats2["cached"] == 3
    assert first <= {p for p, _ in out2} and len(out2) == 4


def test_deferred_worktree_reports_its_last_cached_verdict(tmp_path):
    f = Fake()
    run(f, tmp_path)                                # warm: all five checked
    # age every verdict past the TTL so all are due, then give the pass no budget
    cache = json.loads((tmp_path / sws.CACHE_FILE).read_text())
    for e in cache.values():
        e["at"] -= 10_000
    (tmp_path / sws.CACHE_FILE).write_text(json.dumps(cache))
    before = f.n("status")
    out, stats = run(f, tmp_path, budget_s=0.0)
    assert f.n("status") == before and stats["partial"] and stats["omitted"] == 0
    assert [p for p, _ in out] == ["C:/wt/w0", "C:/wt/w2", "C:/wt/w3", "C:/wt/w4"]


def test_changed_head_invalidates_the_cached_verdict(tmp_path):
    f = Fake()
    run(f, tmp_path)
    cache = json.loads((tmp_path / sws.CACHE_FILE).read_text())
    cache["C:/wt/w0"]["head"] = "old"
    (tmp_path / sws.CACHE_FILE).write_text(json.dumps(cache))
    before = f.n("status")
    run(f, tmp_path)
    assert f.n("status") == before + 1             # only the changed one re-asked


def test_cache_hit_avoids_status_calls(tmp_path):
    f = Fake()
    run(f, tmp_path)
    before = f.n("status")
    out, stats = run(f, tmp_path)
    assert f.n("status") == before and stats["cached"] == 5 and len(out) == 4


def test_ttl_expiry_rechecks(tmp_path):
    f = Fake()
    run(f, tmp_path)
    out, _ = run(f, tmp_path, now=lambda: 1e12)
    assert f.n("status") == 10


def test_corrupt_cache_is_a_cold_pass(tmp_path):
    (tmp_path / sws.CACHE_FILE).write_text("{not json", encoding="utf-8")
    f = Fake()
    out, stats = run(f, tmp_path)
    assert len(out) == 4 and f.n("status") == 5
    json.loads((tmp_path / sws.CACHE_FILE).read_text())       # rewritten whole


def test_malformed_cache_entries_are_ignored(tmp_path):
    (tmp_path / sws.CACHE_FILE).write_text(json.dumps(
        {"C:/wt/w0": {"head": "h0", "clean": "yes", "at": "x"}, "C:/wt/w2": 7, "x": []}))
    f = Fake()
    out, _ = run(f, tmp_path)
    assert len(out) == 4 and f.n("status") == 5


def test_gone_worktrees_are_pruned_from_the_cache(tmp_path):
    (tmp_path / sws.CACHE_FILE).write_text(json.dumps(
        {"C:/wt/gone": {"head": "z", "clean": True, "at": 1.0}}))
    run(Fake(), tmp_path)
    assert "C:/wt/gone" not in json.loads((tmp_path / sws.CACHE_FILE).read_text())


def test_checks_entry_point_takes_the_same_kwargs(tmp_path):
    f, stats = Fake(), {}
    out = checks.stale_worktrees(Path("C:/repo"), git=f.git, state_dir=tmp_path,
                                 budget_s=1000.0, stats=stats)
    assert len(out) == 4 and stats["partial"] is False and stats["checked"] == 5


def test_without_state_dir_nothing_is_written_and_behaviour_is_unchanged(tmp_path):
    f = Fake()
    out = checks.stale_worktrees(Path("C:/repo"), git=f.git)
    assert len(out) == 4 and f.n("status") == 5
    assert list(tmp_path.iterdir()) == []


def test_partial_text_names_budget_and_counts_and_is_empty_when_complete():
    assert sws.partial_text({"partial": False}) == ""
    t = sws.partial_text({"partial": True, "budget_s": 45.0, "deferred": 12, "total": 31})
    assert t == ("stale worktrees: partial (budget 45s, 12 of 31 merged worktree(s) "
                 "not re-checked this pass)")


def test_no_worktrees_makes_no_ref_walk(tmp_path):
    calls = []
    out = sws.sweep(Path("C:/repo"), [], git=lambda *a: calls.append(a) or (0, ""),
                    state_dir=tmp_path)
    assert out == [] and calls == []
