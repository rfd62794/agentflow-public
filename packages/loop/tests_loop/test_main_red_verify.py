"""The fixes-main-red verify rule (item 3): a flagged candidate on a
detector-red base verifies its head's own tree (base = the branch ref, so the
merged tree IS the head tree) and is safe only at 0 failed / 0 errors /
0 skipped. Unflagged candidates, green bases and malformed flags all behave
exactly as before."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from agentflow_loop import main_red_verify, verify_lane
from agentflow_loop.verify_reports import save_report

SHA = "a" * 40
MAIN = "b" * 40


def _cand(tmp_path, text, *, repo="Repo", branch="directive/fix", sha=SHA,
          base="main"):
    path = tmp_path / repo / "docs" / "directives" / "Fix.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return verify_lane.Candidate(repo=repo, file=path.name, path=path,
                                 branch=branch, base_branch=base, sha=sha,
                                 sha_source="head_commit")


def _report(outcome, sha=MAIN, when=None, **extra):
    rep = {"repo": "Repo", "branch": "main", "file": "X.md", "sha": sha,
           "sha_source": "remote", "outcome": outcome, "safe": outcome == "safe",
           "line": "", "reasons": ["1 failed"], "conflicts": [], "counts": {},
           "new_failures": ["t_a"], "integrity": [], "tier": "full",
           "files_checked": 1,
           "checked_at": when or datetime.now(timezone.utc).isoformat()}
    rep.update(extra)
    return rep


def _seams():
    return SimpleNamespace(git=lambda root, *a: (0, MAIN + "\n"))


def _settings(tmp_path):
    return SimpleNamespace(workspace=str(tmp_path))


def test_flagged_candidate_on_a_red_base_verifies_the_head_tree(tmp_path):
    sd = tmp_path / "state"
    save_report(sd, "Repo", "main", MAIN, _report("not_safe"))
    c = _cand(tmp_path, "## Scope\n\nfixes-main-red: t_a\n")
    base, on_head = main_red_verify.base_for(
        sd, c, _settings(tmp_path), _seams())
    assert (base, on_head) == ("directive/fix", True)


def test_flagged_candidate_on_a_green_base_stays_on_the_base(tmp_path):
    sd = tmp_path / "state"
    save_report(sd, "Repo", "main", MAIN, _report("safe", safe=True, reasons=[]))
    c = _cand(tmp_path, "## Scope\n\nfixes-main-red: t_a\n")
    base, on_head = main_red_verify.base_for(
        sd, c, _settings(tmp_path), _seams())
    assert (base, on_head) == ("main", False)


def test_flagged_candidate_with_unknown_base_evidence_stays_on_the_base(tmp_path):
    sd = tmp_path / "state"          # no main evidence at all -> unknown
    c = _cand(tmp_path, "## Scope\n\nfixes-main-red: all\n")
    base, on_head = main_red_verify.base_for(
        sd, c, _settings(tmp_path), _seams())
    assert (base, on_head) == ("main", False)


def test_flagged_candidate_with_stale_base_evidence_stays_on_the_base(tmp_path):
    sd = tmp_path / "state"
    save_report(sd, "Repo", "main", MAIN,
                _report("not_safe", when=(datetime.now(timezone.utc)
                                          - timedelta(days=2)).isoformat()))
    c = _cand(tmp_path, "fixes-main-red: t_a\n")
    base, on_head = main_red_verify.base_for(
        sd, c, _settings(tmp_path), _seams())
    assert (base, on_head) == ("main", False)


def test_flagged_candidate_whose_head_moved_stays_on_the_base(tmp_path):
    sd = tmp_path / "state"          # evidence exists, but for an old main head
    save_report(sd, "Repo", "main", "c" * 40, _report("not_safe", sha="c" * 40))
    c = _cand(tmp_path, "fixes-main-red: all\n")
    base, on_head = main_red_verify.base_for(
        sd, c, _settings(tmp_path), _seams())
    assert (base, on_head) == ("main", False)


def test_an_unflagged_candidate_is_never_relaxed_even_on_a_red_base(tmp_path):
    sd = tmp_path / "state"
    save_report(sd, "Repo", "main", MAIN, _report("not_safe"))
    c = _cand(tmp_path, "## Scope\n\nno flag here\n")
    base, on_head = main_red_verify.base_for(
        sd, c, _settings(tmp_path), _seams())
    assert (base, on_head) == ("main", False)


def test_a_malformed_flag_is_never_relaxed(tmp_path):
    sd = tmp_path / "state"
    save_report(sd, "Repo", "main", MAIN, _report("not_safe"))
    c = _cand(tmp_path, "fixes-main-red:\n")
    base, on_head = main_red_verify.base_for(
        sd, c, _settings(tmp_path), _seams())
    assert (base, on_head) == ("main", False)


def _rep(safe, failed=0, skipped=0):
    rep = SimpleNamespace(counts={"passed": 9, "failed": failed, "skipped": skipped,
                                  "error": 0},
                          safe=safe, reasons=[] if safe else ["x"],
                          line="safe-merge: verified aaaaaaa" if safe else "")
    return rep


def test_marked_greens_only_a_strictly_clean_head_run():
    rep = _rep(safe=True)
    out = main_red_verify.marked(rep, True)
    assert out.safe is True and "fixes-main-red" in out.line


def test_marked_clears_the_baseline_exemption_on_a_red_head():
    # base == head makes every failure trivially "also on base"; the strict
    # mark is what keeps such a run red.
    rep = _rep(safe=True, failed=3)
    out = main_red_verify.marked(rep, True)
    assert out.safe is False
    assert any("0 failed" in r for r in out.reasons)


def test_marked_counts_errors_and_skips_against_the_head():
    rep = _rep(safe=True, skipped=1)
    assert main_red_verify.marked(rep, True).safe is False
    rep = _rep(safe=True)
    rep.counts["error"] = 2
    assert main_red_verify.marked(rep, True).safe is False


def test_marked_leaves_an_unflagged_run_untouched():
    rep = _rep(safe=True, failed=3)
    out = main_red_verify.marked(rep, False)
    assert out.safe is True and not getattr(out, "main_red", False)
