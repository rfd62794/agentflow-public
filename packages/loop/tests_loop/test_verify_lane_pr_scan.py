"""verify_lane_pr_scan: open PRs with no queue row get a scoped verify request.

Everything is faked (gh listing, git, ledger, scan): the pass only files
shared-ledger request records - the lane's own request path serves them.
"""

from types import SimpleNamespace

import pytest

from agentflow_loop import verify_lane, verify_lane_pr_scan as ps, verify_reports

DOCS = "docs/notes/a.md\n"
DOCS_NUM = "1\t0\tdocs/notes/a.md\n"
PKG = "packages/loop/agentflow_loop/x.py\npackages/loop/tests_loop/test_x.py\n"
PKG_NUM = "3\t1\tpackages/loop/agentflow_loop/x.py\n2\t0\tpackages/loop/tests_loop/test_x.py\n"
FULL = "packages/loop/agentflow_loop/x.py\npackages/core/core.py\n"


class Ledger:
    def __init__(self, records=()):
        self.records = list(records)

    def read(self):
        return list(self.records)

    def append(self, rec, message=""):
        self.records.append(dict(rec))


def pr(n, branch=None, **kw):
    row = {"number": n, "headRefName": branch or f"claude/p{n}",
           "headRefOid": f"{n:040x}", "baseRefName": "main",
           "isDraft": False, "isCrossRepository": False}
    row.update(kw)
    return row


def git_for(diffs):
    """git seam: `diffs` maps head sha -> (name-only, numstat); unknown fails."""
    calls = []

    def git(repo_root, *args):
        calls.append(args)
        if args[0] == "diff":
            names, num = diffs.get(args[-1].split("...")[-1], ("", ""))
            if not names:
                return 1, ""
            return 0, names if args[1] == "--name-only" else num
        return 0, ""
    git.calls = calls
    return git


def docs_diffs(rows):
    return {r["headRefOid"]: (DOCS, DOCS_NUM) for r in rows}


@pytest.fixture(autouse=True)
def _fast(monkeypatch, tmp_path):
    monkeypatch.setattr(ps, "MIN_INTERVAL_S", 0.0)
    monkeypatch.setattr("agentflow_loop.merge_ready.slug_of", lambda root: "o/AgentFlow")
    monkeypatch.setattr(verify_reports, "_remote", lambda root, repo: "upstream")
    (tmp_path / "ws" / "AgentFlow" / ".git").mkdir(parents=True)


def run(tmp_path, rows, diffs, *, ledger=None, scan=(), settings=None, log=None):
    ledger = ledger if ledger is not None else Ledger()
    git = git_for(diffs)
    seams = SimpleNamespace(
        pr_list=rows if callable(rows) else (lambda root, slug: rows),
        git=git, ledger=ledger, scan=lambda root: list(scan),
        log=(lambda line: log.append(line)) if log is not None else (lambda line: None))
    settings = settings or SimpleNamespace(verify_lane={}, harness={})
    out = ps.scan(tmp_path / "ws", tmp_path / "sd", settings, seams)
    return out, ledger, git


def test_docs_pr_with_no_row_files_one_request_then_is_idempotent(tmp_path):
    rows = [pr(7)]
    diffs = docs_diffs(rows)
    out, ledger, git = run(tmp_path, rows, diffs)
    assert len(out) == 1
    rec = ledger.records[0]
    assert (rec["type"], rec["repo"], rec["pr"], rec["tier"]) == ("request", "AgentFlow", 7, "skip")
    assert rec["branch"] == "claude/p7" and rec["sha"] == rows[0]["headRefOid"]
    assert rec["requester"] == ps.REQUESTER and rec["base"] == "main"
    assert ("fetch", "-q", "upstream") in git.calls       # the canonical remote, not origin
    out2, ledger2, _ = run(tmp_path, rows, diffs, ledger=ledger)
    assert out2 == [] and len(ledger2.records) == 1


def test_targeted_pr_is_filed_with_its_tier(tmp_path):
    rows = [pr(8)]
    out, _, _ = run(tmp_path, rows, {rows[0]["headRefOid"]: (PKG, PKG_NUM)})
    assert [r["tier"] for r in out] == ["targeted"] and out[0]["pr"] == 8


def test_full_tier_pr_is_never_filed_and_is_memoised(tmp_path):
    rows = [pr(9)]
    diffs = {rows[0]["headRefOid"]: (FULL, "9\t0\ta\n9\t0\tb\n")}
    out, ledger, git = run(tmp_path, rows, diffs)
    assert out == [] and ledger.records == [] and git.calls
    _, _, git2 = run(tmp_path, rows, diffs)
    assert not git2.calls                                 # classified once, not every pass


def test_draft_and_fork_prs_are_not_filed(tmp_path):
    rows = [pr(1, isDraft=True), pr(2, isCrossRepository=True)]
    out, ledger, git = run(tmp_path, rows, docs_diffs(rows))
    assert out == [] and ledger.records == [] and not git.calls


def test_head_with_a_stored_report_is_not_filed(tmp_path):
    rows = [pr(3)]
    verify_reports.save_report(tmp_path / "sd", "AgentFlow", "claude/p3",
                               rows[0]["headRefOid"], {"outcome": "safe"})
    out, ledger, _ = run(tmp_path, rows, docs_diffs(rows))
    assert out == [] and ledger.records == []


def test_head_with_a_ledger_request_or_a_queue_row_is_not_filed(tmp_path):
    rows = [pr(4), pr(5)]
    ledger = Ledger([{"type": "request", "id": "vr-1", "repo": "AgentFlow",
                      "sha": rows[0]["headRefOid"]}])
    row = SimpleNamespace(repo="AgentFlow", branch="claude/p5")
    out, ledger, _ = run(tmp_path, rows, docs_diffs(rows), ledger=ledger, scan=[row])
    assert out == [] and len(ledger.records) == 1


@pytest.mark.parametrize("path", ["AGENTS.md", "CLAUDE.md", "RULES.md",
                                  "docs/COLLABORATION.md", ".github/README.md"])
def test_docs_shaped_hold_paths_are_never_filed_and_are_memoised(tmp_path, path):
    rows = [pr(7)]
    diffs = {rows[0]["headRefOid"]: (path + "\n", f"1\t0\t{path}\n")}
    out, ledger, git = run(tmp_path, rows, diffs)
    assert out == [] and ledger.records == []
    n = len(git.calls)
    out2, _, git2 = run(tmp_path, rows, diffs)            # memo: not re-classified
    assert out2 == [] and len(git2.calls) == 0 and n > 0


def test_non_numeric_scanned_at_memo_is_treated_as_stale(tmp_path):
    import json
    memo = ps._state_path(tmp_path / "sd", "AgentFlow")
    memo.parent.mkdir(parents=True)
    memo.write_text(json.dumps({"scanned_at": "garbage", "tiers": []}), encoding="utf-8")
    rows = [pr(7)]
    out, _, _ = run(tmp_path, rows, docs_diffs(rows))
    assert len(out) == 1


def test_lane_classify_fetches_the_canonical_remote(tmp_path, monkeypatch):
    monkeypatch.setattr(verify_lane, "_remote", lambda root, repo: "upstream")
    git = git_for({"upstream/claude/x": (DOCS, DOCS_NUM)})
    seams = SimpleNamespace(git=git)
    tier, _cmd, files = verify_lane._classify(
        seams, tmp_path, "AgentFlow", "upstream/main", "upstream/claude/x")
    assert tier == "skip" and files == ["docs/notes/a.md"]
    assert ("fetch", "-q", "upstream") in git.calls
    assert ("fetch", "-q", "origin") not in git.calls


def test_gh_error_files_nothing(tmp_path):
    def boom(root, slug):
        raise RuntimeError("gh down")
    log = []
    out, ledger, _ = run(tmp_path, boom, {}, log=log)
    assert out == [] and ledger.records == [] and any("gh down" in line for line in log)


def test_classify_error_files_nothing(tmp_path, monkeypatch):
    rows = [pr(6)]

    def boom(*a, **k):
        raise RuntimeError("git exploded")
    monkeypatch.setattr("agentflow_loop.verify_tier.classify", boom)
    out, ledger, _ = run(tmp_path, rows, docs_diffs(rows))
    assert out == [] and ledger.records == []


def test_unreadable_diff_fails_closed_to_full(tmp_path):
    out, ledger, _ = run(tmp_path, [pr(6)], {})           # every diff call fails
    assert out == [] and ledger.records == []


def test_queue_scan_error_files_nothing(tmp_path):
    rows = [pr(6)]

    def no_scan(root):
        raise OSError("no scan")
    seams = SimpleNamespace(pr_list=lambda r, s: rows, git=git_for(docs_diffs(rows)),
                            ledger=Ledger(), scan=no_scan, log=lambda line: None)
    settings = SimpleNamespace(verify_lane={}, harness={})
    assert ps.scan(tmp_path / "ws", tmp_path / "sd", settings, seams) == []
    assert seams.ledger.records == []


def test_per_pass_cap(tmp_path):
    rows = [pr(n) for n in range(10, 16)]
    out, ledger, _ = run(tmp_path, rows, docs_diffs(rows))
    assert [r["pr"] for r in out] == [10, 11, 12] and ps.CAP == 3
    out2, _, _ = run(tmp_path, rows, docs_diffs(rows), ledger=ledger)
    assert [r["pr"] for r in out2] == [13, 14, 15]        # the rest drain next pass


def test_off_switch(tmp_path):
    rows = [pr(7)]
    settings = SimpleNamespace(verify_lane={"pr_scan": False}, harness={})
    out, ledger, git = run(tmp_path, rows, docs_diffs(rows), settings=settings)
    assert out == [] and ledger.records == [] and not git.calls
    assert ps.enabled(SimpleNamespace(verify_lane={})) and ps.enabled(SimpleNamespace())


def test_throttle_skips_a_second_pass_inside_the_interval(tmp_path, monkeypatch):
    monkeypatch.setattr(ps, "MIN_INTERVAL_S", 3600.0)
    rows = [pr(7)]
    calls = []

    def listing(root, slug):
        calls.append(1)
        return rows
    out, _, _ = run(tmp_path, listing, docs_diffs(rows))
    assert len(out) == 1
    out2, _, _ = run(tmp_path, listing, docs_diffs(rows))
    assert out2 == [] and len(calls) == 1


def test_a_repo_without_a_checkout_is_skipped(tmp_path):
    settings = SimpleNamespace(verify_lane={"pr_scan_repos": ["Other"]}, harness={})
    rows = [pr(7)]
    out, ledger, _ = run(tmp_path, rows, docs_diffs(rows), settings=settings)
    assert out == [] and ledger.records == []             # Other has no checkout


def test_scan_repos_default_custom_and_malformed():
    def S(**vl):
        return SimpleNamespace(verify_lane=vl)
    assert ps.scan_repos(S()) == ("AgentFlow",) and ps.scan_repos(SimpleNamespace()) == ("AgentFlow",)
    assert ps.scan_repos(S(pr_scan_repos=["A", " B ", ""])) == ("A", "B")
    assert ps.scan_repos(S(pr_scan_repos=("A",))) == ("A",)
    for bad in ([], [""], "AgentFlow2", 5, None, {"a": 1}, [3, None]):
        assert ps.scan_repos(S(pr_scan_repos=bad)) == ("AgentFlow",)


def test_allowed_repos_parses_defensively():
    def S(**vl):
        return SimpleNamespace(verify_lane=vl)
    assert ps.allowed_repos(S()) is None and ps.allowed_repos(SimpleNamespace()) is None
    assert ps.allowed_repos(S(repos=["A", " B ", ""])) == ("A", "B")
    assert ps.allowed_repos(S(repos=("A",))) == ("A",)
    for bad in ([], [""], "A", 5, None, {"a": 1}, [3, None]):
        assert ps.allowed_repos(S(repos=bad)) is None


def test_repos_allowlist_is_the_scan_master_list():
    """With `[verify_lane] repos` set it is the master allow-list: an explicit
    pr_scan_repos intersects it; an unset (or malformed) one leaves the scan
    set at repos itself - the ("AgentFlow",) default must not silently empty
    a lane pinned to another repo. repos unset is exactly today's behaviour."""
    def S(**vl):
        return SimpleNamespace(verify_lane=vl)
    assert ps.scan_repos(S(repos=["PokeAgent"])) == ("PokeAgent",)
    assert ps.scan_repos(S(repos=["A", "B"], pr_scan_repos=["B", "C"])) == ("B",)
    assert ps.scan_repos(S(repos=["A"], pr_scan_repos=["Z"])) == ()
    assert ps.scan_repos(S(repos=["A"], pr_scan_repos="nope")) == ("A",)
    assert ps.scan_repos(S(repos=["A"], pr_scan_repos=[])) == ("A",)
    assert ps.scan_repos(S(pr_scan_repos=["Z"])) == ("Z",)


def test_custom_pr_scan_repos_is_respected(tmp_path):
    (tmp_path / "ws" / "Other" / ".git").mkdir(parents=True)
    rows = [pr(7)]
    settings = SimpleNamespace(verify_lane={"pr_scan_repos": ["Other"]}, harness={})
    out, ledger, _ = run(tmp_path, rows, docs_diffs(rows), settings=settings)
    assert [r["repo"] for r in out] == ["Other"]


def test_harness_repos_placeholder_does_not_change_what_is_scanned(tmp_path):
    rows = [pr(7)]
    settings = SimpleNamespace(verify_lane={}, harness={"harness_repos": ["no-such-repo"]})
    out, ledger, _ = run(tmp_path, rows, docs_diffs(rows), settings=settings)
    assert [r["repo"] for r in out] == ["AgentFlow"]      # still the default
    (tmp_path / "ws" / "Other" / ".git").mkdir(parents=True)
    settings = SimpleNamespace(verify_lane={"pr_scan_repos": ["Other"]},
                               harness={"harness_repos": ["AgentFlow"]})
    out, _, _ = run(tmp_path, rows, docs_diffs(rows), settings=settings)
    assert [r["repo"] for r in out] == ["Other"]          # harness_repos not consulted


def test_the_scan_reads_the_allowlist_when_pr_scan_repos_is_unset(tmp_path):
    """The laptop's single line: repos = ["Other"] alone scans Other, not the
    ("AgentFlow",) pr_scan_repos default."""
    (tmp_path / "ws" / "Other" / ".git").mkdir(parents=True)
    rows = [pr(7)]
    settings = SimpleNamespace(verify_lane={"repos": ["Other"]}, harness={})
    out, ledger, _ = run(tmp_path, rows, docs_diffs(rows), settings=settings)
    assert [r["repo"] for r in out] == ["Other"]


def test_the_scan_intersects_an_explicit_pr_scan_repos_with_the_allowlist(tmp_path):
    rows = [pr(7)]
    settings = SimpleNamespace(
        verify_lane={"repos": ["Other"], "pr_scan_repos": ["AgentFlow"]},
        harness={})
    out, ledger, _ = run(tmp_path, rows, docs_diffs(rows), settings=settings)
    assert out == [] and ledger.records == []       # AgentFlow is not allowed here


def test_pr_scan_key_is_a_known_verify_lane_config_key():
    from agentflow_loop import config
    assert "pr_scan" in config._KNOWN_KEYS["verify_lane"]
    assert "pr_scan_repos" in config._KNOWN_KEYS["verify_lane"]
    assert "repos" in config._KNOWN_KEYS["verify_lane"]
    assert "urgent_labels" in config._KNOWN_KEYS["verify_lane"]
    assert "urgent_prs" in config._KNOWN_KEYS["verify_lane"]


# ---- gate-critical labels file the request at urgent priority ----------------


def test_a_gate_critical_pr_files_urgent(tmp_path):
    """A docs/targeted PR carrying the gate-critical label goes in `urgent` -
    the queue-jump the 2026-11-15/16 slot starvation needed for the doctor-
    lint-budget and verify-docs-tier PRs behind pid 16228."""
    rows = [pr(7, labels=[{"name": "gate-critical"}]), pr(8)]
    out, ledger, _ = run(tmp_path, rows, docs_diffs(rows))
    assert [r["pr"] for r in out] == [7, 8]
    urgent = next(r for r in ledger.records if r.get("pr") == 7)
    normal = next(r for r in ledger.records if r.get("pr") == 8)
    assert urgent["priority"] == "urgent"
    assert "priority" not in normal


def test_urgent_labels_is_configurable(tmp_path):
    def S(**vl):
        return SimpleNamespace(verify_lane=vl)
    assert ps.urgent_labels(S()) == ("gate-critical",)
    assert ps.urgent_labels(S(urgent_labels=["hot", " gate "])) == ("hot", "gate")
    for bad in ([], [""], "gate-critical", 5, None, {"a": 1}, [3, None]):
        assert ps.urgent_labels(S(urgent_labels=bad)) == ("gate-critical",)
    rows = [pr(9, labels=[{"name": "hot"}])]
    settings = SimpleNamespace(verify_lane={"urgent_labels": ["hot"]}, harness={})
    out, ledger, _ = run(tmp_path, rows, docs_diffs(rows), settings=settings)
    assert out[0]["priority"] == "urgent"


def test_the_gh_listing_asks_for_labels():
    """_gh_pr_list must request `labels` - the priority inference reads them."""
    import inspect
    src = inspect.getsource(ps._gh_pr_list)
    assert "labels" in src


def test_run_one_hook_files_the_request_on_an_accepting_install(tmp_path):
    """On an accept_requests install the lane pass files the request; the claim
    path (RAM fit, heavy gate) is the existing one - here no RAM, so it stays open."""
    rows = [pr(7)]
    ledger = Ledger()
    seams = SimpleNamespace(
        pr_list=lambda r, s: rows, git=git_for(docs_diffs(rows)), ledger=ledger,
        scan=lambda root: [], free_ram=lambda: 0.1, mail=lambda *a: None,
        log=lambda line: None)
    settings = SimpleNamespace(verify={"accept_requests": True}, verify_lane={},
                               harness={}, limits=SimpleNamespace(min_free_ram_gb=4.0))
    verify_lane.run_one(tmp_path / "ws", tmp_path / "sd", "tower", seams=seams,
                        settings=settings)
    reqs = [r for r in ledger.records if r["type"] == "request"]
    assert len(reqs) == 1 and reqs[0]["pr"] == 7 and reqs[0]["tier"] == "skip"
    assert not any(r["type"] == "claim" for r in ledger.records)


def test_scan_filed_docs_requests_carry_tier_mode_docs(tmp_path):
    rows = [pr(31)]
    out, ledger, _ = run(tmp_path, rows, docs_diffs(rows))
    assert [r["tier"] for r in ledger.records] == ["skip"]
    assert ledger.records[0]["tier_mode"] == "auto"
    dirs = {r["headRefOid"]: ("docs/directives/D.md\n", "1\t0\tdocs/directives/D.md\n")
            for r in [pr(32)]}
    out, ledger, _ = run(tmp_path, [pr(32)], dirs)
    assert [(r["tier"], r["tier_mode"]) for r in ledger.records] == [("docs", "docs")]


@pytest.mark.parametrize("path", ["packages/agents/agentflow_agents/defs/p.md",
                                  ".devin/skills/x/SKILL.md",
                                  "docs/repo_manager_prompt.md"])
def test_runtime_md_is_never_auto_filed_as_docs(tmp_path, path):
    rows = [pr(33)]
    out, ledger, _ = run(tmp_path, rows,
                         {rows[0]["headRefOid"]: (f"{path}\n", f"1\t0\t{path}\n")})
    assert all(r["tier"] not in ("docs", "skip") for r in ledger.records)
