"""Cloud-agents spec D1: ingest to Review, the poll step's outcomes, the
dead-session causes and the pulse liveness guard - all offline, injected
probe/set_status fakes, tmp_path logs."""

import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import death_classifier as dc, pulse
from agentflow_loop.cloud_agents import adapter as cloud, dead, ingest, poll


def handle(**over):
    fields = dict(where="cloud-devin", session_id="s1",
                  url="https://app.devin.ai/sessions/s1", run_id="run-1",
                  slug="x", repo="R", branch="directive/x",
                  created_at="2026-10-10T12:00:00")
    fields.update(over)
    return cloud.CloudHandle(**fields)


class _StatusLog:
    """Stands in for service.set_status; `calls` collects (status, expected, kw)."""
    def __init__(self):
        self.calls = []

    def __call__(self, repo, file, status, expected, **kw):
        self.calls.append((status, expected, kw))
        return {"status": status}


def finished(structured=None):
    return cloud.SessionStatus(
        state="finished",
        structured_output=structured if structured is not None
        else {"summary": "s", "verdict": "v", "details_md": "d",
              "status_change": None})


def test_finished_with_branch_goes_to_review():
    statuses = _StatusLog()
    result = ingest.ingest(handle(), finished(),
                           probe=lambda repo, branch: (True, True),
                           set_status=statuses,
                           result_parser=ingest.contract_verdict)
    assert result == "review"
    [(status, expected, kw)] = statuses.calls
    assert status == "Review" and expected == "In progress"
    assert kw["branch"] == "directive/x"
    assert "app.devin.ai/sessions/s1" in kw["note"]


def test_finished_without_branch_is_failed():
    statuses = _StatusLog()
    result = ingest.ingest(handle(), finished(),
                           probe=lambda repo, branch: (False, False),
                           set_status=statuses,
                           result_parser=ingest.contract_verdict)
    assert result == "failed"
    [(status, expected, kw)] = statuses.calls
    assert status == "Blocked"
    assert "app.devin.ai/sessions/s1" in kw["note"]


def test_finished_branch_not_ahead_is_failed():
    statuses = _StatusLog()
    result = ingest.ingest(handle(), finished(),
                           probe=lambda repo, branch: (True, False),
                           set_status=statuses,
                           result_parser=ingest.contract_verdict)
    assert result == "failed"
    [(status, _expected, kw)] = statuses.calls
    assert status == "Blocked" and "not ahead" in kw["note"]


def test_finished_without_a_verdict_is_failed():
    """A missing or schema-mismatched verdict is a failed run, never a pass -
    even with the branch pushed."""
    statuses = _StatusLog()
    result = ingest.ingest(handle(),
                           cloud.SessionStatus(state="finished", structured_output=None),
                           probe=lambda repo, branch: (True, True),
                           set_status=statuses,
                           result_parser=ingest.contract_verdict)
    assert result == "failed"
    [(status, _expected, kw)] = statuses.calls
    assert status == "Blocked" and "verdict" in kw["note"]


def test_blocked_twice_blocks_row():
    """Spec 1.5: one canned reply, then the row Blocks with the session URL."""
    adapter = SimpleNamespace(status=lambda h: cloud.SessionStatus(state="blocked"))
    now = datetime(2026, 10, 10, 12, 30)
    first = poll.poll_once(handle(), adapter, now=now, timeout_min=90,
                           canned_reply_sent=False)
    assert first.kind == "post_reply"
    assert "best judgment" in poll.CANNED_REPLY and "result=blocked" in poll.CANNED_REPLY
    second = poll.poll_once(handle(), adapter, now=now, timeout_min=90,
                            canned_reply_sent=True)
    assert second.kind == "block_row"


def test_expired_maps_to_dead_run_cloud_expired(tmp_path):
    log = tmp_path / "run.log"
    log.write_text("the run started\n", encoding="utf-8")
    dead.mark_dead(handle(), "cloud_expired", log_path=log,
                   now=datetime(2026, 10, 10, 13, 0), final_status="expired")
    tail = log.read_text(encoding="utf-8")
    assert "[cloud_expired]" in tail and "s1" in tail and "final_status=expired" in tail
    record = json.loads(Path(f"{log}.exit.json").read_text(encoding="utf-8"))
    assert record["pid"] == 0 and record["where"] == "cloud-devin"
    assert record["session_id"] == "s1" and record["cause"] == "cloud_expired"
    assert dc.classify(tail, {}).name == "cloud_expired"


def test_timeout_and_quota_causes(tmp_path):
    # the log lines classify under their own signatures
    for cause in ("cloud_timeout", "cloud_quota"):
        log = tmp_path / f"{cause}.log"
        dead.mark_dead(handle(), cause, log_path=log,
                       now=datetime(2026, 10, 10, 13, 0), final_status="working")
        tail = log.read_text(encoding="utf-8")
        assert dc.classify(tail, {}).name == cause
        record = json.loads(Path(f"{log}.exit.json").read_text(encoding="utf-8"))
        assert record["cause"] == cause
    # and the poll step produces them: a working session past timeout_min, and
    # a 402/429 answer on the status call
    now = datetime(2026, 10, 10, 14, 0)
    stale = handle(created_at="2026-10-10T12:00:00")
    working = SimpleNamespace(status=lambda h: cloud.SessionStatus(state="working"))
    out = poll.poll_once(stale, working, now=now, timeout_min=90,
                         canned_reply_sent=False)
    assert out.kind == "dead" and out.cause == "cloud_timeout"
    fresh = handle(created_at="2026-10-10T13:59:00")
    out = poll.poll_once(fresh, working, now=now, timeout_min=90,
                         canned_reply_sent=False)
    assert out.kind == "keep_polling"

    def raise402(h):
        raise cloud.AdapterError("HTTP 402: quota exhausted", status=402)
    out = poll.poll_once(fresh, SimpleNamespace(status=raise402), now=now,
                         timeout_min=90, canned_reply_sent=False)
    assert out.kind == "dead" and out.cause == "cloud_quota"


def test_policies_for_cloud_causes():
    for name in ("cloud_expired", "cloud_timeout"):
        policy = dc.POLICIES[name]
        assert policy.action == "requeue" and policy.max_requeues == 1
        assert policy.note_template.startswith("death-classifier: {reason} - ")
    policy = dc.POLICIES["cloud_quota"]
    assert policy.action == "block_human" and policy.max_requeues == 0
    assert policy.note_template.startswith("death-classifier: {reason} - ")


def test_pulse_skips_cloud_records(tmp_path):
    """A cloud row's pid is 0 by construction - pulse must not read it as a
    dead local pid; the cloud poll owns its liveness."""
    st = SimpleNamespace(workspace=tmp_path / "ws")
    scan = lambda ws: [SimpleNamespace(
        repo="R", path=Path("ws/R/docs/directives/Dead.md"),
        queue_label="In progress", assigned_to="devin-laptop")]
    cloud_rec = {"pid": 0, "where": "cloud-devin",
                 "provider_session_id": "s1"}
    dead_found = pulse._dead_dispatches(
        st, scan=scan, last_runs=lambda: {("r", "dead.md"): cloud_rec},
        pid_alive=lambda pid, proc_started=None: False)
    assert dead_found == []
    # the contrast: a local row at pid 0 IS the dead-pid report
    local_rec = {"pid": 0}
    dead_found = pulse._dead_dispatches(
        st, scan=scan, last_runs=lambda: {("r", "dead.md"): local_rec},
        pid_alive=lambda pid, proc_started=None: False)
    assert [key for key, _rec, _why in dead_found] == ["R/Dead.md"]


def test_is_cloud_record():
    from agentflow_loop.cloud_agents import ledger
    assert ledger.is_cloud_record({"where": "cloud-devin"})
    assert ledger.is_cloud_record({"where": "cloud-claude"})
    assert not ledger.is_cloud_record({"pid": 4242})
    assert not ledger.is_cloud_record({"where": "local"})
    assert not ledger.is_cloud_record({"where": None})
