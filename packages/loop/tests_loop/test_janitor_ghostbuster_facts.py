"""janitor_ghostbuster_facts: pure classification - fake process rows, fake
records, a fake clock; never a real pid."""

from datetime import datetime, timedelta

from agentflow_loop import janitor_ghostbuster_facts as facts

NOW = datetime(2026, 10, 15, 15, 0, 0)

CFG = dict(now=NOW, min_age_min=120.0, orphan_age_days=7.0, protected=False,
           row_status="Done")


def run(pid=1234, hours=6, agent="devin", **kw):
    started = NOW - timedelta(hours=hours)
    rec = {"repo": "AgentFlow", "file": "X_Directive.md", "agent": agent,
           "pid": pid, "proc_started": started.timestamp(),
           "started": started.isoformat(),
           "log": f"C:/logs/AgentFlow_X_{pid}.log", "agent_id": f"A{pid}"}
    rec.update(kw)
    return rec


def proc(pid, name="devin.exe", created=None, cmdline=""):
    return {"pid": pid, "ppid": 1, "name": name, "cmdline": cmdline,
            "created": created if created is not None else NOW.timestamp()}


def matching_proc(rec, **kw):
    return proc(rec["pid"], created=rec["proc_started"],
                cmdline=f'devin.exe --config "{rec["log"][:-4]}.devin.json"', **kw)


def classify(rec, p, **over):
    return facts.classify(rec, p, **{**CFG, **over})


# --- one per classification-table row ---------------------------------------------


def test_protected_repo_is_kept_reason_only():
    rec = run()
    out = classify(rec, matching_proc(rec), protected=True)
    assert out["class"] == "protected" and "protected repo" in out["reason"]


def test_too_young_record_is_kept():
    rec = run(hours=1)                                   # 60m < 120m default
    out = classify(rec, matching_proc(rec))
    assert out["class"] == "too_young"


def test_live_ok_when_all_three_signals_match():
    rec = run()
    out = classify(rec, matching_proc(rec))
    assert out["class"] == "live_ok"


def test_pid_dead_is_skipped_for_dead_agents():
    rec = run()
    out = classify(rec, None, row_status="In progress")
    assert out["class"] == "pid_dead"


def test_ghost_on_a_wrong_image_name():
    """A live pid owned by another binary: no proc_started to match, no
    signature in the cmdline - the wrong image name decides."""
    rec = run(proc_started=None)
    p = proc(rec["pid"], name="chrome.exe", cmdline="", created=None)
    p.pop("created")
    out = classify(rec, p)
    assert out["class"] == "ghost" and "wrong image name" in out["reason"]


def test_ghost_on_a_signatureless_cmdline():
    rec = run()
    p = proc(rec["pid"], name="devin.exe", created=rec["proc_started"] + 9999,
             cmdline='"C:/other/tool.exe" --unrelated')
    out = classify(rec, p)
    assert out["class"] == "ghost" and "not the recorded run" in out["reason"]


def test_ghost_on_a_process_started_after_launch():
    rec = run()
    p = proc(rec["pid"], name="devin.exe",
             created=rec["proc_started"] + 3600,
             cmdline=f'devin.exe --config "{rec["log"][:-4]}.devin.json"')
    out = classify(rec, p)
    # signature present but start contradicts: never guess
    assert out["class"] == "ambiguous"
    p["cmdline"] = ""
    out = classify(rec, p)
    assert out["class"] == "ghost" and "started" in out["reason"]


def test_orphan_record_reaps_an_old_unreferenced_dead_pid():
    rec = run(hours=24 * 9)
    out = classify(rec, None, row_status="Done")
    assert out["class"] == "orphan_record"
    out = classify(rec, None, row_status=None)
    assert out["class"] == "orphan_record"


def test_a_finished_record_is_never_re_reaped():
    """A reap marker or normal exit line carries ended/dead/cause: it is
    finished work, whatever its pid or age, and never orphans again."""
    rec = run(hours=24 * 9, pid=None, proc_started=None,
              ended=NOW.isoformat(), dead=True, cause="ghost-pid-reuse",
              ghost_pid=1234)
    out = classify(rec, None, row_status="Done")
    assert out["class"] == "finished"
    # an ended-only exit line qualifies the same way
    rec2 = run(hours=24 * 9)
    rec2["ended"] = NOW.isoformat()
    out = classify(rec2, None, row_status="Done")
    assert out["class"] == "finished"


def test_ambiguous_when_nothing_decides():
    """No start time, no cmdline, and an agent with no name rule: the row can
    only be ambiguous - never a guess."""
    rec = run(proc_started=None, agent="weird")
    p = proc(rec["pid"], name="anything.exe", cmdline="", created=None)
    p.pop("created")
    out = classify(rec, p)
    assert out["class"] == "ambiguous"
    out = classify(rec, p, table_ok=False)
    assert out["class"] == "ambiguous" and "unreadable" in out["reason"]


def test_live_ok_on_cmdline_signature_when_proc_started_absent():
    """Old records carry no proc_started: the cmdline signature is the proof."""
    rec = run(proc_started=None)
    p = proc(rec["pid"], name="devin.exe",
             created=datetime.fromisoformat(rec["started"]).timestamp() + 30,
             cmdline=f'devin.exe --config "{rec["log"][:-4]}.devin.json"')
    out = classify(rec, p)
    assert out["class"] == "live_ok"


def test_a_record_with_no_pid_reads_dead_not_live():
    rec = run(pid=None)
    out = classify(rec, None, row_status="In progress")
    assert out["class"] == "pid_dead"


# --- stale_lease_matches -------------------------------------------------------------


def test_stale_lease_matches_expired_keys_and_pending():
    old = (NOW - timedelta(hours=3)).isoformat()
    fresh = NOW.isoformat()
    data = {"leases": {"A1": {"started": old, "work_id": "x"},
                       "A2": {"started": fresh, "work_id": "x"},
                       "B9": {"started": old, "work_id": "other"}},
            "pending": [{"work_id": "x", "ts": old},
                        {"work_id": "x", "ts": fresh}]}
    out = facts.stale_lease_matches(data, NOW, ttl_minutes=60,
                                    pending_ttl_minutes=2,
                                    agent_ids={"A1", "A2"}, work_ids={"x"})
    # A1: expired + matching agent_id -> drop. A2: matching but live -> keep.
    # B9: expired but unrelated -> keep. pending[0] expired+matching -> drop.
    assert out["leases"] == ["A1"] and out["pending"] == [0]
