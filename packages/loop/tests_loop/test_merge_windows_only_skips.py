"""Robert, 2026-12-12 (RULES.md "Linux runs and Windows-only tests"): a green full run on
Linux whose only skips are tests marked windows-only is a valid verify for merge. Any
other skip, and any failure, still holds. Covers the merge gate's cloud evidence
(verify_cloud_evidence.accept), the ledger routing in merge_defer, and verify's own
floor on the local path.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from agentflow_loop import merge_defer, verify_cloud_evidence, verify_result_sig
from agentflow_loop.verify_recipe import honest_counts

from tests_loop.test_merge_defer import H, _keys, _ledger, _ledger_pair, _sign
from tests_loop.test_verify_cloud_evidence import (
    BASE,
    CLEAN_TREE,
    GOOD_COUNTS,
    HEAD,
    LIST_IDS,
    SKIP_LIST,
    _accept,
    _claim,
    _fake_git,
    _req,
    _res,
    _settings,
)

N = len(LIST_IDS)
FLOOR = "the floor is 0 skipped"


def _win_only_res(**over):
    """What a post-#1372 Linux cloud run writes when every skip was windows-only:
    verify's counts show 0 skipped and a safe outcome; JUnit still shows them all."""
    d = dict(counts={**GOOD_COUNTS, "skipped": 0}, junit_counts=dict(GOOD_COUNTS),
             reasons=[], outcome="safe", safe=True)
    d.update(over)
    return _res(**d)


def _cloud_setup_records(tmp_path, res):
    st = _settings(tmp_path)
    git_base = _fake_git({**CLEAN_TREE, "docs/verify/linux_platform_skips.txt": SKIP_LIST})

    def git(repo, *a):
        if a[:3] == ("rev-parse", "--verify", "-q"):
            return 0, BASE + "\n"
        return git_base(repo, *a)

    return st, [_req(id="vr-c1"), _claim(id="vr-c1"), res], git, HEAD, BASE


# ---- cloud evidence: verify_cloud_evidence.accept ---------------------------------------------


def test_linux_run_with_only_windows_only_skips_is_accepted(tmp_path):
    assert _accept(tmp_path, res=_win_only_res()) == (True, "")


def test_pre_1372_result_with_the_exact_floor_reason_is_still_accepted(tmp_path):
    assert _accept(tmp_path, res=_res()) == (True, "")


def test_linux_run_with_one_ordinary_skip_is_still_held(tmp_path):
    # One skip had no windows-only: reason, so honest_counts left it counted.
    ok, why = _accept(tmp_path, res=_win_only_res(
        counts={**GOOD_COUNTS, "skipped": 1}, reasons=[f"1 skipped ({FLOOR})"],
        outcome="not_safe", safe=False))
    assert not ok and "ordinary skip" in why


def test_an_extra_skip_beyond_the_approved_list_is_still_held(tmp_path):
    ok, why = _accept(tmp_path, res=_win_only_res(
        junit_counts={**GOOD_COUNTS, "skipped": N + 1}))
    assert not ok and "approved list count" in why


@pytest.mark.parametrize("key", ["failed", "error"])
def test_any_failure_is_still_held(tmp_path, key):
    bad = {**GOOD_COUNTS, "skipped": 0, key: 1}
    ok, why = _accept(tmp_path, res=_win_only_res(
        counts=bad, junit_counts={**GOOD_COUNTS, key: 1}))
    assert not ok and "not green" in why


@pytest.mark.parametrize("over", [
    {"reasons": ["integrity: something"]},
    {"outcome": "not_safe"},
    {"safe": False},
])
def test_excused_skips_with_any_other_hold_are_still_held(tmp_path, over):
    ok, why = _accept(tmp_path, res=_win_only_res(**over))
    assert not ok and "not a clean safe" in why


def test_head_pinning_still_holds_for_a_windows_only_run(tmp_path):
    ok, why = _accept(tmp_path, res=_win_only_res(sha="c" * 40))
    assert not ok and "40-hex head" in why


def test_report_line_counts_the_raw_skips_not_the_excused_zero():
    assert verify_cloud_evidence.raw_skipped(_win_only_res()) == N
    assert verify_cloud_evidence.raw_skipped({"counts": {"skipped": 3}}) == 3


# ---- merge_defer: the ledger-cloud evidence and its routing -----------------------------------


@pytest.fixture
def ledger_keys(monkeypatch):
    """The legacy ledger path counts only a result signed by the install it names
    (verify_result_sig): check signatures against test_merge_defer's test key
    directory, never the live checkout's docs/identity."""
    monkeypatch.setattr(verify_result_sig, "identity_root",
                        lambda seams=None: _keys()[1])


def _local_linux_pair(**kw):
    """A ledger pair whose result says it came from a local Linux install, signed
    after those fields are set (the signature covers the whole record)."""
    recs = _ledger_pair(**kw)
    recs[1] = _sign({**recs[1], "platform": "linux", "install_kind": "local"})
    return recs


def test_ledger_cloud_evidence_accepts_a_windows_only_run_report_only(tmp_path):
    st, records, git, head, _base = _cloud_setup_records(tmp_path, _win_only_res(id="vr-c1"))
    sm = SimpleNamespace(git=git, ledger=_ledger(records))
    led = merge_defer._ledger_evidence(
        st, sm, "AgentFlow", "feat/clean", head, "devin-gh",
        files=["packages/loop/agentflow_loop/clean_mod.py"],
        diff="diff --git a/clean_mod.py b/clean_mod.py\n+x = 1\n", builder="devin",
        repo_root=tmp_path)
    assert led is not None
    report, verdict = led
    assert report["tier"] == "ledger-cloud" and f"{N} linux-only skips" in report["line"]
    assert verdict is None          # a test result never stands in for the review (#1469)


def test_a_linux_local_install_result_takes_the_legacy_path(tmp_path, monkeypatch,
                                                            ledger_keys):
    monkeypatch.setattr(verify_cloud_evidence, "accept",
                        lambda *a, **k: pytest.fail("accept must not be called"))
    recs = _local_linux_pair()
    assert verify_result_sig.verified(recs[1], _keys()[1])
    led = merge_defer._ledger_evidence(
        _settings(tmp_path), SimpleNamespace(ledger=_ledger(recs)), "AgentFlow", "b", H)
    assert led is not None and led[0]["tier"] == "ledger"


@pytest.mark.parametrize("kind", [None, "cloud"])
def test_any_other_linux_result_still_routes_through_accept(tmp_path, monkeypatch, kind):
    calls = []
    monkeypatch.setattr(verify_cloud_evidence, "accept",
                        lambda *a, **k: (calls.append(a) or (False, "stub")))
    recs = _ledger_pair()
    recs[1]["platform"] = "linux"
    if kind:
        recs[1]["install_kind"] = kind
    led = merge_defer._ledger_evidence(
        _settings(tmp_path), SimpleNamespace(ledger=_ledger(recs)), "AgentFlow", "b", H)
    assert len(calls) == 1 and led is None


def test_a_cloud_peer_claiming_local_still_routes_through_accept(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(verify_cloud_evidence, "accept",
                        lambda *a, **k: (calls.append(a) or (False, "stub")))
    recs = _ledger_pair(installer="claude-cloud")
    recs[1].update(platform="linux", install_kind="local")
    led = merge_defer._ledger_evidence(
        _settings(tmp_path), SimpleNamespace(ledger=_ledger(recs)), "AgentFlow", "b", H)
    assert len(calls) == 1 and led is None


def test_an_unsafe_linux_local_result_is_not_evidence(tmp_path, ledger_keys):
    recs = _local_linux_pair(safe=False, outcome="not_safe")
    led = merge_defer._ledger_evidence(
        _settings(tmp_path), SimpleNamespace(ledger=_ledger(recs)), "AgentFlow", "b", H)
    assert led is None


# ---- verify's own floor off Windows (the local path) ------------------------------------------


_OUT = ("=========================== short test summary info ============================\n"
        "SKIPPED [2] packages/loop/tests_loop/test_wake.py:10: windows-only: win32\n"
        "{extra}"
        "======================= 100 passed, {n} skipped in 1.00s =======================\n")


def test_honest_counts_on_linux_excuses_only_windows_only_skips():
    only = _OUT.format(extra="", n=2)
    assert honest_counts(only, {"passed": 100, "skipped": 2}, windows=False)["skipped"] == 0
    mixed = _OUT.format(extra="SKIPPED [1] packages/x/test_y.py:3: needs network\n", n=3)
    assert honest_counts(mixed, {"passed": 100, "skipped": 3}, windows=False)["skipped"] == 1
