"""verify_smell: the starvation smell on a killed suite.

The classifier runs pure (faked Reports + injected busy/clones), the live
row against fabricated started markers / slot sidecars / clone dirs, the
lane's request path through run_one on a FakeLedger, and verify() end to
end on the real git clone fixtures with a faked timed-out suite - no real
pytest suite runs here.
"""

import json
import time
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import (evidence, heavy_test_slot, os_file_lock, verify,
                            verify_lane, verify_lane_expiry, verify_reports,
                            verify_smell)
from agentflow_loop.verify_lane_started import STARTED_SUFFIX
from tests_loop.test_verify import (  # noqa: F401 - clone is a fixture
    GREEN, branch, clone, install_config, seams)
from tests_loop.test_verify_lane import (  # noqa: F401 - the lane-lock fixture
    FakeLedger, _release_held_lane_locks, _req, _req_settings, _serve_seams)


def _rep(*, timed_out=True, pct=15, tail=("<timed out>",), smell="",
         safe=False, head=""):
    return verify.Report(branch="feat", head=head, safe=safe,
                         timed_out=timed_out, timeout_s=9.0 if timed_out else None,
                         progress_pct=pct, tail=list(tail), smell=smell,
                         reasons=["timed out after 9s"] if timed_out else [])


def _live(_pid):
    return True


# --- classify(): the thresholds ---------------------------------------------------


def test_classify_starved_low_progress_on_an_idle_box():
    """The 2026-11-19 ledger shape: ~15% at kill on an under-loaded box."""
    rep = _rep(pct=15, tail=["[ 15%]", "<timed out>"])
    assert verify_smell.classify(rep, busy_pct=30.0, clones=[]) == "starved"


def test_classify_starved_on_a_live_second_clone_even_when_busy():
    """A busy reading can't clear positive contention evidence: >=2 live
    suite clones sharing the box IS the signal."""
    rep = _rep(pct=15, tail=["[ 15%]", "<timed out>"])
    clones = [{"kind": "marker", "name": "work/feat@abc", "pid": 4242}]
    assert verify_smell.classify(rep, busy_pct=90.0, clones=clones) == "starved"


def test_classify_never_reaching_a_marker_reads_low():
    """A run killed before its first [ NN%] marker never got anywhere -
    progress_pct None counts as low; on an idle box that's starved."""
    rep = _rep(pct=None, tail=["still collecting", "<timed out>"])
    assert verify_smell.classify(rep, busy_pct=30.0, clones=[]) == "starved"


def test_classify_hung_zero_progress_on_a_busy_box():
    """The liveness/tick-kill path's real target: no measured forward
    progress while the CPU reads busy."""
    rep = _rep(pct=None, tail=["nothing printable", "<timed out>"])
    assert verify_smell.classify(rep, busy_pct=90.0, clones=[]) == "hung"


def test_classify_hung_flat_progress_on_a_busy_box():
    rep = _rep(pct=15, tail=["[ 15%]", "[ 15%]", "<timed out>"])
    assert verify_smell.classify(rep, busy_pct=90.0, clones=[]) == "hung"


def test_classify_none_for_a_run_past_the_progress_floor():
    """~80% at kill is a too-tight limit, not starvation - even idle."""
    rep = _rep(pct=80, tail=["[ 80%]", "<timed out>"])
    assert verify_smell.classify(rep, busy_pct=30.0, clones=[]) == "none"


def test_classify_none_for_progressing_on_a_busy_box():
    """Progress was advancing when the limit hit: not stalled, and no
    contention proof - unchanged behavior ('failed'/'incomplete')."""
    rep = _rep(pct=40, tail=["[ 10%]", "[ 40%]", "<timed out>"])
    assert verify_smell.classify(rep, busy_pct=90.0, clones=[]) == "none"


def test_classify_none_for_a_real_failure():
    """A failed suite is not a killed suite - the smell never rewrites it."""
    rep = _rep(timed_out=False, pct=None, tail=[], safe=False)
    rep.counts = {"passed": 9, "failed": 1, "skipped": 0, "error": 0}
    rep.reasons = ["1 failed, 0 errors"]
    assert verify_smell.classify(rep, busy_pct=30.0, clones=[]) == "none"


def test_classify_none_when_nothing_is_provable():
    """No busy reading AND no clone - an unprovable case stays none."""
    rep = _rep(pct=15, tail=["[ 15%]", "<timed out>"])
    assert verify_smell.classify(rep, busy_pct=None, clones=[]) == "none"


def test_classify_honours_the_configured_floors():
    s = SimpleNamespace(verify={"starvation": {"busy_floor_pct": 20,
                                               "progress_floor_pct": 10}})
    rep = _rep(pct=15, tail=["[ 10%]", "[ 15%]", "<timed out>"])
    # 15 >= the 10 floor: not low any more; the marks advance so it isn't
    # stalled either - none on this install's tuning.
    assert verify_smell.classify(rep, busy_pct=30.0, clones=[],
                                 settings=s) == "none"
    rep2 = _rep(pct=5, tail=["[ 5%]", "<timed out>"])
    assert verify_smell.classify(rep2, busy_pct=10.0, clones=[],
                                 settings=s) == "starved"


# --- stamp(): the post-mortem write ------------------------------------------------


def test_stamp_sets_the_field_and_the_starved_tail_hint(monkeypatch, tmp_path):
    monkeypatch.setattr(verify_smell, "_sample_busy", lambda: 30.0)
    rep = _rep(pct=15, tail=["[ 15%]", "<timed out>"])
    assert verify_smell.stamp(rep, None, tmp_path / "sd") == "starved"
    assert rep.smell == "starved"
    assert rep.tail[-1] == verify_smell.STARVED_HINT
    # Idempotent: a second stamp never double-hints or re-classifies.
    assert verify_smell.stamp(rep, None, tmp_path / "sd") == "starved"
    assert rep.tail.count(verify_smell.STARVED_HINT) == 1


def test_stamp_never_touches_a_verdict(monkeypatch, tmp_path):
    monkeypatch.setattr(verify_smell, "_sample_busy", lambda: 30.0)
    rep = _rep(timed_out=False, pct=None, tail=[], safe=True,
               head="a" * 40)
    assert verify_smell.stamp(rep, None, tmp_path / "sd") == "none"
    assert rep.safe is True and rep.smell == "none" and rep.tail == []


# --- live_clones: the contention count -------------------------------------------


def _marker(sd, repo, name, pid, *, at=None, limit_s=1800.0):
    path = Path(sd) / "verify" / repo / f"{name}{STARTED_SUFFIX}"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(
        {"pid": pid, "at": float(time.time() if at is None else at),
         "limit_s": float(limit_s)}) + "\n", encoding="utf-8")
    return path


def _slot_info(sd, pid, i=0, verb="verify work feat"):
    info = os_file_lock.info_path(heavy_test_slot.slot_path(Path(sd), i))
    info.write_text(json.dumps({"pid": pid, "at": "t", "verb": verb}),
                    encoding="utf-8")
    return info


def _clone_dir(beside, name, pid=None):
    d = Path(beside) / name
    d.mkdir(parents=True, exist_ok=True)
    if pid is not None:
        d.with_name(d.name + ".janitor.json").write_text(
            json.dumps({"pid": pid}), encoding="utf-8")
    return d


def test_live_clones_dedupes_the_same_suite_across_its_artifacts(tmp_path):
    """One running suite shows as marker + slot holder + clone dir at once;
    the count must still be one."""
    sd = tmp_path / "sd"
    _marker(sd, "work", "feat@abc1234", 5001)
    _slot_info(sd, 5001)
    _clone_dir(tmp_path, "agentflow-verify-abc", pid=5001)
    s = SimpleNamespace(verify={})
    found = verify_smell.live_clones(s, sd, pid_alive=_live, self_pid=9,
                                     beside=[tmp_path])
    assert [c["pid"] for c in found] == [5001]


def test_live_clones_skips_dead_pids_and_self(tmp_path):
    sd = tmp_path / "sd"
    _marker(sd, "work", "feat@abc", 5001)
    _marker(sd, "work", "fix@def", 5002)
    live = {5002}
    found = verify_smell.live_clones(None, sd,
                                     pid_alive=lambda p: p in live,
                                     self_pid=9)
    assert [c["pid"] for c in found] == [5002]
    # self never contends with itself
    found = verify_smell.live_clones(None, sd, pid_alive=_live, self_pid=5002)
    assert [c["pid"] for c in found] == [5001]


def test_live_clones_a_dead_janitor_pid_is_a_leftover_not_a_contender(
        tmp_path):
    _clone_dir(tmp_path, "agentflow-verify-live", pid=6001)
    _clone_dir(tmp_path, "agentflow-verify-dead", pid=6002)
    _clone_dir(tmp_path, "agentflow-verify-unmarked")      # no .janitor.json
    found = verify_smell.live_clones(
        None, None, pid_alive=lambda p: p == 6001, self_pid=9,
        beside=[tmp_path])
    names = {c["name"] for c in found}
    assert names == {"agentflow-verify-live", "agentflow-verify-unmarked"}


# --- the `verify-smell:` doctor row ----------------------------------------------


def _doc_settings(sd, ws):
    return SimpleNamespace(state_dir=sd, workspace=ws, verify={})


def test_doctor_row_names_the_contenders_on_an_idle_box(tmp_path):
    sd, ws = tmp_path / "sd", tmp_path / "ws"
    ws.mkdir()
    _marker(sd, "work", "feat@abc", 7001)
    _marker(sd, "other", "fix@def", 7002)
    rows = verify_smell.doctor_checks(_doc_settings(sd, ws), busy=30.0,
                                      pid_alive=_live)
    assert len(rows) == 1 and rows[0][0] is False
    assert rows[0][1].startswith("verify-smell: 2 suite clones")
    assert "work/feat@abc" in rows[0][1] and "other/fix@def" in rows[0][1]


def test_doctor_row_stays_quiet_without_the_signature(tmp_path):
    sd, ws = tmp_path / "sd", tmp_path / "ws"
    ws.mkdir()
    _marker(sd, "work", "feat@abc", 7001)
    _marker(sd, "other", "fix@def", 7002)
    s = _doc_settings(sd, ws)
    # Busy box: two clones is just two suites working - no row.
    assert verify_smell.doctor_checks(s, busy=90.0, pid_alive=_live) == []
    # One live clone: nothing contends.
    only = tmp_path / "sd1"
    _marker(only, "work", "feat@abc", 7001)
    assert verify_smell.doctor_checks(_doc_settings(only, ws), busy=30.0,
                                      pid_alive=_live) == []


def test_doctor_row_warns_a_suite_past_its_limit_while_peers_run(tmp_path):
    sd, ws = tmp_path / "sd", tmp_path / "ws"
    ws.mkdir()
    now = time.time()
    _marker(sd, "work", "feat@abc", 7001, at=now - 1900, limit_s=1800)
    _marker(sd, "other", "fix@def", 7002, at=now - 10, limit_s=1800)
    rows = verify_smell.doctor_checks(_doc_settings(sd, ws), now=now,
                                      busy=90.0, pid_alive=_live)
    assert len(rows) == 1 and rows[0][0] is False
    assert "work/feat@abc" in rows[0][1] and "1800s limit" in rows[0][1]


def test_doctor_row_reads_nothing_as_nothing(tmp_path):
    """No state_dir/workspace resolvable, or empty of contenders: no rows."""
    s = SimpleNamespace(state_dir=None, workspace=None, verify={})
    assert verify_smell.doctor_checks(s, busy=30.0, pid_alive=_live) == []
    ws = tmp_path / "ws"
    ws.mkdir()
    s = _doc_settings(tmp_path / "sd", ws)
    assert verify_smell.doctor_checks(s, busy=30.0, pid_alive=_live) == []


# --- records carry the field ------------------------------------------------------


def test_result_records_and_reports_carry_the_smell(tmp_path):
    rep = _rep(timed_out=False, pct=None, tail=[], head="a" * 40)
    rep.smell = "starved"
    c = SimpleNamespace(repo="work", branch="feat", file="D.md",
                        sha="a" * 40, sha_source="rev-parse")
    assert verify_lane._payload(c, rep)["smell"] == "starved"
    assert verify_reports.run_payload("work", "feat", rep)["smell"] == "starved"
    rep.smell = ""
    assert verify_reports.run_payload("work", "feat", rep)["smell"] == "none"
    # the synthetic closes never pretend a smell they cannot know
    assert verify_lane_expiry.expire_record(_req(), "t")["smell"] == "none"


# --- the bounded starved requeue ----------------------------------------------------


def _starved_rep(sha):
    rep = _rep(timed_out=True, pct=15,
               tail=["[ 15%]", "<timed out>"], smell="starved",
               head=sha)
    return rep


def _served_result(tmp_path, ledger, rep, settings=None):
    sha = rep.head or "a" * 40
    seams = _serve_seams(ledger, free_ram=20.0,
                         git_fn=lambda repo, *a, **k: (0, sha),
                         verify_fn=lambda *a, **k: rep)
    return verify_lane.run_one(tmp_path, tmp_path / "sd", "tower",
                               seams=seams,
                               settings=settings or _req_settings())


def test_a_starved_timeout_carries_smell_hint_and_one_requeue(tmp_path):
    sha = "a" * 40
    ledger = FakeLedger([_req(sha=sha)])
    out = _served_result(tmp_path, ledger, _starved_rep(sha))
    # a timed-out suite records `inconclusive` (adaptive limits), never a pass
    assert out["outcome"] == "inconclusive" and out["smell"] == "starved"
    assert verify_smell.STARVED_HINT in out["tail"]
    kinds = [r["type"] for r in ledger.records]
    assert kinds == ["request", "claim", "result", "request"]
    new = ledger.records[-1]
    assert new["starved_requeue"] is True and new["priority"] == "urgent"
    assert new["requeues"] == 1 and new["requeue_of"] == "vr-1"
    assert new["origin_at"] == "2026-01-01T00:00:00+00:00"
    assert "queue_timeout_requeue" not in new


def test_a_second_starved_timeout_stores_the_final_result(tmp_path):
    """`starved_requeue` stamped: the budget is spent once, never a free
    pass - a requeued starved run that starves again just records."""
    sha = "a" * 40
    ledger = FakeLedger([_req(sha=sha, starved_requeue=True, requeues=1)])
    out = _served_result(tmp_path, ledger, _starved_rep(sha))
    assert out["smell"] == "starved"
    assert [r["type"] for r in ledger.records] == \
        ["request", "claim", "result"]


def test_the_requeue_spends_the_request_requeues_budget(tmp_path):
    """request_requeues = 0 (or requeues already at it): no starved requeue -
    the same budget the expiry requeue draws on."""
    sha = "a" * 40
    ledger = FakeLedger([_req(sha=sha)])
    out = _served_result(tmp_path, ledger, _starved_rep(sha),
                         settings=_req_settings(requeues=0))
    assert out["smell"] == "starved"
    assert [r["type"] for r in ledger.records] == \
        ["request", "claim", "result"]
    ledger2 = FakeLedger([_req(sha=sha, requeues=1)])
    out = _served_result(tmp_path, ledger2, _starved_rep(sha))
    assert out["smell"] == "starved"
    assert [r["type"] for r in ledger2.records] == \
        ["request", "claim", "result"]


def test_a_hung_or_plain_timeout_gets_no_requeue(tmp_path):
    sha = "a" * 40
    rep = _starved_rep(sha)
    rep.smell = "hung"
    ledger = FakeLedger([_req(sha=sha)])
    out = _served_result(tmp_path, ledger, rep)
    assert out["smell"] == "hung" and verify_smell.STARVED_HINT not in out["tail"]
    assert [r["type"] for r in ledger.records] == \
        ["request", "claim", "result"]
    rep.smell = "none"
    ledger = FakeLedger([_req(sha=sha)])
    out = _served_result(tmp_path, ledger, rep)
    assert out["smell"] == "none"
    assert [r["type"] for r in ledger.records] == \
        ["request", "claim", "result"]


def test_a_safe_result_records_smell_none(tmp_path):
    sha = "a" * 40
    rep = verify.Report(branch="feat", head=sha, safe=True, base="main",
                        counts={"passed": 3, "failed": 0, "error": 0,
                                "skipped": 0},
                        line="safe-merge: verified aaaaa")
    ledger = FakeLedger([_req(sha=sha)])
    out = _served_result(tmp_path, ledger, rep)
    assert out["outcome"] == "safe" and out["smell"] == "none"


# --- verify() end to end: the fixture suite -----------------------------------------


TIMED_OUT_SLOW = ("partial .. . [ 15%]\nstill collecting\n"
                  "timed out after 9s; process tree killed\n<timed out>")
TIMED_OUT_FLAT = ("[ 40%]\n[ 40%]\nstill collecting\n"
                  "timed out after 9s; process tree killed\n<timed out>")
TIMED_OUT_ZERO = ("still collecting\n"
                  "timed out after 9s; process tree killed\n<timed out>")


def _run_timed(work, tmp_path, monkeypatch, out, busy):
    """A full verify() whose suite seam returns a killed run's output, with
    the smell's own probes faked (busy sampled, no contenders anywhere)."""
    cfg = install_config(tmp_path)
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    monkeypatch.setattr(verify_smell, "_sample_busy", lambda: busy)
    branch(work, "feature", {"lib.py": "y = 2\n"})
    seen = []

    def run(command, cwd, timeout):
        seen.append(command)
        return 1, out
    rep = verify.verify(work, "feature", timeout=9,
                        seams=SimpleNamespace(git=verify._git, run=run))
    return rep, tmp_path / "sd"


def test_verify_a_slow_suite_on_an_idle_box_smells_starved(
        clone, tmp_path, monkeypatch):
    """The acceptance fixture: ~15% at kill + busy under the floor - the
    ledger's `not_safe - timed out after 7200s at ~15%` shape, annotated."""
    rep, sd = _run_timed(clone, tmp_path, monkeypatch, TIMED_OUT_SLOW, 30.0)
    assert rep.timed_out is True and rep.safe is False      # verdict unchanged
    assert rep.smell == "starved"
    assert rep.tail[-1] == verify_smell.STARVED_HINT
    assert verify_smell.STARVED_HINT in verify.render(rep)
    ev = evidence.read("work", rep.head, sd)
    assert ev is not None and ev.suite["smell"] == "starved"
    assert ev.suite["timed_out"] is True and ev.suite["progress_pct"] == 15


def test_verify_a_zero_progress_busy_box_smells_hung(
        clone, tmp_path, monkeypatch):
    """No progress markers + a busy box at kill = hung, the liveness path's
    real target - with the same not_safe verdict."""
    rep, sd = _run_timed(clone, tmp_path, monkeypatch, TIMED_OUT_ZERO, 90.0)
    assert rep.timed_out is True and rep.safe is False
    assert rep.smell == "hung"
    assert verify_smell.STARVED_HINT not in rep.tail
    ev = evidence.read("work", rep.head, sd)
    assert ev is not None and ev.suite["smell"] == "hung"


def test_verify_a_flat_busy_box_smells_hung(clone, tmp_path, monkeypatch):
    rep, _sd = _run_timed(clone, tmp_path, monkeypatch, TIMED_OUT_FLAT, 90.0)
    assert rep.smell == "hung"


def test_verify_a_green_run_smells_none(clone, tmp_path, monkeypatch):
    cfg = install_config(tmp_path)
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    monkeypatch.setattr(verify_smell, "_sample_busy", lambda: 30.0)
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    rep = verify.verify(clone, "feature", seams=seams([GREEN]))
    assert rep.safe and rep.smell == "none"
