"""queue_health (Queue_Health_Depth_And_Age_Directive): depth and oldest-age
per status per repo and harness-wide, the [queue] threshold tables, the
warning findings, and the doctor/daily-report wiring. Rows are SimpleNamespace
fakes in DirectiveInfo's shape - no real workspace scan, no clock reads."""
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import queue_health as qh

NOW = datetime(2026, 10, 11, 12, 0)


def row(repo="AgentFlow", fname="A_Directive.md", status="Queued",
        at="2026-10-10 08:00", log=None, mtime=None, queue_block=True):
    """One scan row: a status-log line stamped `at` unless `log` is given, and
    `last_modified` for the mtime fallback."""
    return SimpleNamespace(
        repo=repo, path=Path(fname), status=status, explicit_status=status,
        has_queue_block=queue_block,
        queue_log=tuple(log if log is not None else
                        [f"- {at} · tester · none → {status} — note"]),
        last_modified=mtime if mtime is not None else 0.0)


def test_age_hours_uses_the_newest_log_stamp():
    r = row(log=["- 2026-10-01 00:00 · a · none → Draft — note",
                 "- 2026-10-11 06:00 · b · Draft → Queued — note",
                 "- 2026-10-11 09:00 · dispatcher · worktree provisioned"])
    assert qh.age_hours(r, NOW) == 3.0


def test_age_hours_falls_back_to_file_mtime():
    r = row(log=[], mtime=(NOW - timedelta(hours=10)).timestamp())
    assert qh.age_hours(r, NOW) == 10.0
    r = row(log=[], mtime=0.0)
    assert qh.age_hours(r, NOW) == 0.0


def test_picture_depth_and_age():
    rows = [
        row(fname="A.md", at="2026-10-10 08:00"),                      # Queued, 28h
        row(fname="B.md", at="2026-10-09 12:00"),                      # Queued, 48h
        row(repo="OtherRepo", fname="C.md", at="2026-10-11 11:00"),    # Queued, 1h
        row(fname="D.md", status="Review", at="2026-10-11 00:00"),     # Review, 12h
        row(repo="ProtectedApp", fname="E.md", status="Blocked"),
        row(fname="F.md", status="Done"),           # terminal - not a live status
        row(fname="G.md", queue_block=False),       # no queue block - not queue work
    ]
    pic = qh.picture(rows, NOW, protected={"ProtectedApp"})
    q = pic["Queued"]
    assert q["depth"] == 3
    assert q["oldest_hours"] == 48.0
    assert q["oldest_file"] == "AgentFlow/B.md"
    assert q["repos"]["AgentFlow"] == {"depth": 2, "oldest_hours": 48.0,
                                       "oldest_file": "AgentFlow/B.md"}
    assert q["repos"]["OtherRepo"]["oldest_hours"] == 1.0
    assert pic["Review"]["depth"] == 1
    # protected rows never enter depth or oldest - they only report as excluded
    assert pic["Blocked"]["depth"] == 0
    assert pic["Blocked"]["oldest_hours"] is None
    assert pic["Blocked"]["protected_excluded"] == 1
    assert all(pic[s]["depth"] == 0 for s in ("Draft", "Approved", "In progress"))


def test_thresholds():
    t = qh.Thresholds()
    assert t.age_warn_hours == {"Draft": 168.0, "Queued": 72.0, "Approved": 24.0,
                              "In progress": 6.0, "Review": 48.0, "Blocked": 72.0}
    assert t.depth_warn == {"Review": 12, "Blocked": 10, "Approved": 8}
    # the [queue] tables override per status; depth_warn may add a status
    t = qh.Thresholds.from_queue({"age_warn_hours": {"Queued": 1.5},
                                  "depth_warn": {"Review": 3, "Queued": 5}})
    assert t.age_warn_hours["Queued"] == 1.5
    assert t.age_warn_hours["Draft"] == 168.0
    assert t.depth_warn == {"Review": 3, "Blocked": 10, "Approved": 8, "Queued": 5}
    # bad config falls back to the defaults, never raises
    bad = {"age_warn_hours": {"Queued": "soon", "Review": -1, "Blocked": True},
           "depth_warn": "plenty"}
    assert qh.Thresholds.from_queue(bad) == qh.Thresholds()
    assert qh.Thresholds.from_queue(None) == qh.Thresholds()
    st = SimpleNamespace(queue={"age_warn_hours": {"Draft": 2}})
    assert qh.Thresholds.from_settings(st).age_warn_hours["Draft"] == 2.0


def test_age_finding():
    pic = qh.picture([row(fname="Old.md", at="2026-10-07 12:00"),      # 96h > 72h
                      row(fname="New.md", at="2026-10-11 11:00")],     # 1h - fine
                     NOW)
    found = qh.findings(pic, qh.Thresholds())
    assert len(found) == 1                                            # one per (status, repo)
    f = found[0]
    assert f.check_id.startswith("queue-age") and f.severity == "warn"
    assert "Old.md" in f.message and "96.0h" in f.message and "72h" in f.message
    assert f.data["status"] == "Queued" and f.data["repo"] == "AgentFlow"


def test_depth_finding():
    rows = [row(fname=f"R{i}.md", status="Review") for i in range(13)]
    pic = qh.picture(rows, NOW)
    found = qh.findings(pic, qh.Thresholds())
    assert len(found) == 1                                            # the Review ages are all fine
    f = found[0]
    assert f.check_id == "queue-depth.review" and f.severity == "warn"
    assert f.data == {"status": "Review", "depth": 13, "threshold": 12}
    # exactly at the threshold is not over it
    assert qh.findings(qh.picture(rows[:12], NOW), qh.Thresholds()) == []


def test_wiring(tmp_path, monkeypatch):
    """doctor.findings() carries the warnings as doctor Findings at warning
    severity (an unreadable check is an ok row, never a crash), and the daily
    report's build/render carries the Queue health table."""
    from agentflow_loop import daily_report, doctor

    sentinel = qh.Finding(check_id="queue-age.agentflow.queued", severity="warn",
                          message="queue-age: probe")
    monkeypatch.setattr(qh, "doctor_findings", lambda settings, **kw: [sentinel])
    monkeypatch.setattr(doctor, "checks", lambda *a, **kw: [])
    found = doctor.findings(SimpleNamespace())
    assert len(found) == 1 and isinstance(found[0], doctor.Finding)
    assert found[0].check_id == "queue-age.agentflow.queued"
    assert found[0].severity == "warn"
    monkeypatch.setattr(qh, "doctor_findings",
                        lambda settings, **kw: (_ for _ in ()).throw(RuntimeError("dead")))
    found = doctor.findings(SimpleNamespace())
    assert [f for f in found if f.check_id == "queue_health.checks"
            and f.severity == "ok"]

    st = SimpleNamespace(protected=frozenset(), queue={}, name="t",
                         workspace=tmp_path / "ws", state_dir=tmp_path / "state",
                         brief_file=tmp_path / "b.md", source=tmp_path / "t.toml",
                         log_file=tmp_path / "l.log", report={})
    seams = SimpleNamespace(
        rows=lambda *a, **k: [], settings=st,
        scan=lambda ws: [row(fname="Q.md", at="2026-10-10 08:00")],
        commit=lambda *a, **k: "x", brief=lambda *a, **k: None,
        mail=lambda *a, **k: None,
        load_followups=lambda *a, **k: [], add_followup=lambda *a, **k: None,
        promote_followups=lambda *a, **k: None, eval_records=lambda: ())
    report = daily_report.build(tmp_path, NOW,
                                since_24h=NOW - timedelta(hours=24),
                                since_7d="2026-10-04", seams=seams)
    assert report.queue_health is not None
    text = daily_report.render_markdown(report)
    assert "## Queue health" in text
    assert "| Queued | 1 | 28.0 | AgentFlow/Q.md | 0 |" in text
