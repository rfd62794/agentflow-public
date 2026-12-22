"""cloud-watch verifies under the tier its diff earns - the Tower lane's own gate.

The gate itself is verify_tier (tested in test_verify_tier.py); these tests pin the
cloud-watch wiring: the classified tier/suite reach verify(), every doubt resolves to
`full` (called exactly as before, no suite/tier), and the verdict discloses the tier.
"""

from types import SimpleNamespace

from agentflow_loop import cloud_watch as cw, cloud_watch_tier, merge_ready, verify_reports
from agentflow_loop.verify import DEFAULT_SUITE

from .test_cloud_watch import Fake, beat, pr


SHA = "b" * 40


def git_for(files, numstat=None, fail=False, tip=SHA, calls=None):
    """The lane's git seam: fetch ok, the branch tip, then the two merge-base diffs."""
    numstat = "".join(f"1\t1\t{f}\n" for f in files) if numstat is None else numstat

    def git(_root, *args):
        if calls is not None:
            calls.append(args)
        if fail:
            return 1, "fatal: bad revision"
        if args[0] == "fetch":
            return 0, ""
        if args[0] == "rev-parse":
            return (0, tip + "\n") if tip else (1, "")
        return 0, "".join(f"{f}\n" for f in files) if "--name-only" in args else numstat
    return git


def run(tmp_path, files, **kw):
    """(verify's kwargs, rep) for tiered_verify over a faked diff."""
    got = {}

    def verify(repo, branch, **kwargs):
        got.update(kwargs, branch=branch)
        return SimpleNamespace(tier=kwargs.get("tier", "full"))

    rep = cloud_watch_tier.tiered_verify(tmp_path, "claude/x", "main", timing="t", verify=verify,
                                         git=git_for(files, **kw), expected_sha=SHA)
    return got, rep


def test_the_lane_settings_reach_the_gate_so_configured_guards_ride_targeted(tmp_path):
    """cloud-watch hands its settings to verify_tier.classify: the repo's
    configured guard tests join the targeted suite with no config re-read."""
    got = {}

    def verify(repo, branch, **kwargs):
        got.update(kwargs)
        return SimpleNamespace(tier=kwargs.get("tier", "full"))

    settings = SimpleNamespace(verify={"guard_tests": {
        tmp_path.resolve().name: ["tests/test_guard.py"]}})
    cloud_watch_tier.tiered_verify(
        tmp_path, "claude/x", "main", verify=verify, expected_sha=SHA,
        git=git_for(["packages/board/agentflow_board/a.py"]), settings=settings)
    assert got["tier"] == "targeted"
    assert got["suite"] == f"{DEFAULT_SUITE} packages/board/tests_board tests/test_guard.py"


def test_a_docs_only_diff_runs_the_docs_tier_with_the_scoped_lint(tmp_path):
    got, rep = run(tmp_path, ["docs/directives/A.md", "STATUS.md"])
    assert got["tier"] == "docs" and rep.tier == "docs"
    assert "-m agentflow_loop.lint_scope docs/directives/A.md" in got["suite"]
    assert got["base"] == "main" and got["timing"] == "t" and got["expected_sha"] == SHA


def test_an_eligible_single_package_diff_runs_targeted_with_its_package_suite(tmp_path):
    got, _ = run(tmp_path, ["packages/board/agentflow_board/a.py",
                            "packages/board/tests_board/test_a.py"])
    assert got["tier"] == "targeted"
    assert got["suite"] == f"{DEFAULT_SUITE} packages/board/tests_board"


def assert_full(got):
    assert "tier" not in got and "suite" not in got       # verify()'s own resolution stands
    assert got["base"] == "main" and got["timing"] == "t"


def test_a_mixed_diff_runs_full(tmp_path):
    assert_full(run(tmp_path, ["packages/board/agentflow_board/a.py", "docs/a.md"])[0])
    assert_full(run(tmp_path, ["packages/board/a.py", "packages/loop/b.py"])[0])


def test_the_verification_machinery_runs_full(tmp_path):
    assert_full(run(tmp_path, ["packages/loop/agentflow_loop/verify_tier.py"])[0])


def test_a_large_or_unmeasurable_diff_runs_full(tmp_path):
    f = ["packages/board/agentflow_board/a.py"]
    assert_full(run(tmp_path, f, numstat="900\t10\ta.py\n")[0])
    assert_full(run(tmp_path, f, numstat="-\t-\ta.png\n")[0])


def test_a_protected_repo_runs_full_even_when_docs_only(tmp_path, monkeypatch):
    monkeypatch.setattr(merge_ready, "PROTECTED", {tmp_path.name})
    assert_full(run(tmp_path, ["docs/directives/A.md"])[0])


def test_an_unreadable_diff_runs_full(tmp_path):
    got = {}
    cloud_watch_tier.tiered_verify(
        tmp_path, "claude/x", "main", timing="t", git=git_for([], fail=True), expected_sha=SHA,
        verify=lambda repo, branch, **kw: got.update(kw))
    assert_full(got)


def test_a_failing_gate_runs_full(tmp_path):
    def boom(*_a):
        raise OSError("git vanished")
    got = {}
    cloud_watch_tier.tiered_verify(tmp_path, "claude/x", "main", timing="t", git=boom,
                                   expected_sha=SHA, verify=lambda repo, branch, **kw: got.update(kw))
    assert_full(got)


def test_the_default_seam_wires_the_tier_into_verify(tmp_path, monkeypatch):
    from agentflow_loop import verify as verify_mod
    got = {}
    monkeypatch.setattr(verify_mod, "verify", lambda repo, branch, **kw: got.update(kw))
    monkeypatch.setattr(verify_mod, "_git", git_for(["docs/directives/A.md"]))
    seams = cw.default_seams(SimpleNamespace(state_dir=tmp_path / "state"), tmp_path)
    seams.verify("claude/x", "main", SHA)
    assert got["tier"] == "docs" and got["suite"]


def classify_with(tmp_path, monkeypatch, remote="upstream", expected=SHA, **kw):
    """(classify's answer, git calls) where the lane resolves `remote` as canonical."""
    monkeypatch.setattr(verify_reports, "_remote", lambda _root, _repo: remote)
    calls = []
    out = cloud_watch_tier.classify(tmp_path, "claude/x", "main", expected_sha=expected,
                                    git=git_for(["docs/directives/A.md"], calls=calls, **kw))
    return out, calls


def test_classify_uses_the_canonical_remote_not_origin(tmp_path, monkeypatch):
    (tier, _suite), calls = classify_with(tmp_path, monkeypatch)
    assert tier == "docs"
    assert ("fetch", "-q", "upstream") in calls
    assert ("diff", "--name-only", "--no-renames", "upstream/main...upstream/claude/x") in calls
    assert ("fetch", "-q", "origin") not in calls
    assert ("rev-parse", "--verify", "-q", "upstream/claude/x") in calls
    assert not any("origin/claude/x" in " ".join(c) for c in calls)


def test_a_head_sha_mismatch_runs_full(tmp_path, monkeypatch):
    assert classify_with(tmp_path, monkeypatch, tip="c" * 40)[0] == ("full", None)
    assert classify_with(tmp_path, monkeypatch, expected=None)[0] == ("full", None)


def test_an_unresolved_remote_or_branch_tip_runs_full(tmp_path, monkeypatch):
    assert classify_with(tmp_path, monkeypatch, tip=None)[0] == ("full", None)
    def boom(*_a):
        raise RuntimeError("no remote")
    monkeypatch.setattr(verify_reports, "_remote", boom)
    assert cloud_watch_tier.classify(tmp_path, "claude/x", "main", expected_sha=SHA,
                                     git=git_for(["docs/directives/A.md"])) == ("full", None)


def test_a_failed_canonical_fetch_runs_full(tmp_path, monkeypatch):
    def git(_root, *args):
        ok = git_for(["docs/directives/A.md"])
        return (1, "no such remote") if args[0] == "fetch" else ok(_root, *args)
    monkeypatch.setattr(verify_reports, "_remote", lambda _root, _repo: "upstream")
    assert cloud_watch_tier.classify(tmp_path, "claude/x", "main", expected_sha=SHA,
                                     git=git) == ("full", None)


class TieredFake(Fake):
    def __init__(self, tier=None, **kw):
        super().__init__(**kw)
        self.tier = tier

    def verify(self, branch, base, sha=None):
        rep = super().verify(branch, base, sha)
        if self.tier:
            rep.tier = self.tier
        return rep


def test_the_comment_and_record_disclose_the_tier(tmp_path):
    for tier in ("docs", "targeted", "full"):
        fake = TieredFake(tier, prs=[pr(7, sha="a" * 40)], files={7: ["a.md"]})
        beat(tmp_path / tier, fake)
        assert f"`tier={tier}`" in fake.commented[0][1]
        rec = cw.load_facts(tmp_path / tier / "state").verified["a" * 40]
        assert rec["tier"] == tier


def test_a_report_without_a_tier_is_disclosed_as_full(tmp_path):
    fake = TieredFake(None, prs=[pr(7)])
    beat(tmp_path, fake)
    assert "`tier=full`" in fake.commented[0][1]
