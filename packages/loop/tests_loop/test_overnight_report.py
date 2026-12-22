"""test_overnight_report.py - injected Entry rows and a fixed day; the loader
half (load_entries / load_death_events) only ever sees tmp paths."""

from datetime import date, datetime, timedelta
from types import SimpleNamespace

from agentflow_loop import daily_report, overnight_report

DAY = date(2026, 10, 10)
WINDOW = overnight_report.night_window(DAY, "22:00-07:00")


def _dt(text):
    return datetime.strptime(text, "%Y-%m-%d %H:%M")


def entry(ts, actor="devin-laptop", frm="In progress", to="Blocked",
          directive="A_Directive.md", repo="AgentFlow", note=""):
    return overnight_report.Entry(repo, directive, _dt(ts), actor, frm, to, note)


def test_night_window():
    start, end = WINDOW
    assert start == datetime(2026, 10, 10, 22, 0)
    assert end == datetime(2026, 10, 11, 7, 0)                  # crosses midnight
    same = overnight_report.night_window(DAY, "01:00-06:00")
    assert same == (datetime(2026, 10, 10, 1, 0), datetime(2026, 10, 10, 6, 0))
    # a malformed or empty spec falls back to the default
    assert overnight_report.night_window(DAY, "junk") == (start, end)
    assert overnight_report.night_window(DAY, "") == (start, end)
    assert overnight_report.night_window(DAY, "25:00-99:99") == (start, end)


def test_prep_minutes_proxy():
    entries = [
        entry("2026-10-10 18:30", actor="robert-claude-laptop",
              frm="Queued", to="Approved"),                       # before the 3h prep window
        entry("2026-10-10 20:00", actor="robert-claude-laptop",
              frm="Queued", to="Approved"),
        entry("2026-10-10 20:45", actor="agentflow-tick",
              frm="Approved", to="In progress"),                  # not a human write
        entry("2026-10-10 21:30", actor="robert",
              frm="Review", to="Done"),
        entry("2026-10-10 22:30", actor="robert",
              frm="Review", to="Done"),                           # inside the night window
    ]
    # the human writes bound 20:00 -> 21:30 = 90 minutes
    assert overnight_report.prep_minutes(entries, WINDOW, humans=("robert",)) == 90
    # no human writes in the window -> 0
    assert overnight_report.prep_minutes([], WINDOW, humans=("robert",)) == 0
    assert overnight_report.prep_minutes(entries[1:2], WINDOW, humans=("robert",)) == 0
    # robert-claude* counts even with an empty [approvers] list; a non-human
    # actor never does
    assert overnight_report.prep_minutes(
        [entry("2026-10-10 20:00", actor="robert-claude-tower",
               frm="Queued", to="Approved"),
         entry("2026-10-10 21:00", actor="devin-overseer",
               frm="Approved", to="In progress"),
         entry("2026-10-10 21:50", actor="robert-claude-laptop",
               frm="Review", to="Done")],
        WINDOW, humans=()) == 110


def test_blocks_and_signatures():
    entries = [
        entry("2026-10-10 23:00", to="Blocked"),                     # in window
        entry("2026-10-11 02:00", to="Blocked", directive="B.md"),   # in window
        entry("2026-10-11 07:00", to="Blocked", directive="C.md"),   # at end - excluded
        entry("2026-10-10 21:59", to="Blocked", directive="D.md"),   # before start
        entry("2026-10-11 03:00", to="Review", directive="E.md"),    # not a block
    ]
    events = [
        {"at": "2026-10-10T23:05:00", "signature": "refused_confirmation"},
        {"at": "2026-10-11T01:00:00", "signature": "refused_confirmation"},
        {"at": "2026-10-11T02:30:00", "signature": "daily_quota"},
        {"at": "2026-10-11T04:00:00", "signature": "stale_base_conflict"},
        {"at": "2026-10-11T05:00:00", "signature": "setup_hardlink_cap"},
        {"at": "2026-10-12T00:00:00", "signature": "outside_the_window"},
    ]
    out = overnight_report.blocks(events, entries, WINDOW)
    assert out["count"] == 2
    # top three only, insertion order kept on ties: setup_hardlink_cap is cut
    assert out["signatures"] == (("refused_confirmation", 2),
                                 ("daily_quota", 1),
                                 ("stale_base_conflict", 1))


def test_acceptance_split():
    entries = [
        # accepted: Review in window, Done inside the +6h morning (cutoff 13:00)
        entry("2026-10-11 05:00", directive="A.md", to="Review"),
        entry("2026-10-11 11:00", directive="A.md", frm="Review",
              to="Done", actor="robert"),
        # sent back: Review in window, bounced the next morning
        entry("2026-10-11 01:00", directive="B.md", to="Review"),
        entry("2026-10-11 08:00", directive="B.md", frm="Review", to="Blocked"),
        # still sitting: no move out of Review at all
        entry("2026-10-11 03:00", directive="C.md", to="Review"),
        # Done past the +6h morning reads as still sitting
        entry("2026-10-11 04:00", directive="D.md", to="Review"),
        entry("2026-10-11 15:00", directive="D.md", frm="Review",
              to="Done", actor="robert"),
        # Review outside the window never counts
        entry("2026-10-11 09:00", directive="E.md", to="Review"),
    ]
    assert overnight_report.acceptance(entries, WINDOW) == \
        {"reviewed": 4, "accepted": 1, "sent_back": 1, "waiting": 2}


def test_report_rolls_up_seven_nights_newest_first():
    entries = [
        # prep writes for the 2026-10-09 night (19:00-22:00): a 30-minute span
        entry("2026-10-09 21:00", actor="robert-claude-laptop",
              frm="Queued", to="Approved"),
        entry("2026-10-09 21:30", actor="robert-claude-laptop",
              frm="Approved", to="In progress"),
        entry("2026-10-09 23:00", directive="N1.md", to="Blocked"),
        entry("2026-10-10 06:00", directive="N1.md", to="Review"),
        entry("2026-10-10 08:00", directive="N1.md", frm="Review",
              to="Done", actor="robert"),
        entry("2026-10-10 23:00", directive="N2.md", to="Blocked"),
    ]
    rep = overnight_report.report(DAY + timedelta(days=1), days=7,
                                  quiet_hours="22:00-07:00",
                                  log_entries=entries, death_events=[])
    assert [n["day"] for n in rep["nights"]] == \
        ["2026-10-10", "2026-10-09", "2026-10-08", "2026-10-07",
         "2026-10-06", "2026-10-05", "2026-10-04"]
    n0, n1 = rep["nights"][0], rep["nights"][1]
    assert n1["prep_minutes"] == 30 and n1["blocks"] == 1
    assert n1["reviewed"] == 1 and n1["accepted"] == 1
    assert n0["blocks"] == 1 and n0["prep_minutes"] == 0 and n0["reviewed"] == 0
    t = rep["trailing"]
    assert t["nights"] == 7 and t["blocks"] == 0.3 and t["prep_minutes"] == 4.3
    assert t["reviewed"] == 1 and t["accepted"] == 1 and t["accept_rate"] == 1.0
    out = overnight_report.text(rep)
    assert "7-night trailing" in out and "proxy" in out


def test_parse_entries_reads_the_queue_log_stamp():
    log = [
        "- 2026-10-10 22:15 · devin-laptop · In progress → Blocked — refused: git push",
        "- 2026-10-10 22:20 · robert-claude-laptop · Blocked → Queued — requeued",
        "a non-log line without the stamp shape",
    ]
    out = overnight_report.parse_entries("AgentFlow", "A.md", log)
    assert [(e.actor, e.frm, e.to) for e in out] == [
        ("devin-laptop", "In progress", "Blocked"),
        ("robert-claude-laptop", "Blocked", "Queued")]
    assert out[0].when == datetime(2026, 10, 10, 22, 15)
    assert out[0].note == "refused: git push"


def test_daily_report_section(tmp_path, monkeypatch):
    """The daily report's ## Overnight section renders whatever
    overnight_report.section returns - the one-call wire-up."""
    fixed = ("last night (2026-10-10): prep 12 min (proxy) · blocks 1 · 1/1 accepted",
             "7-night: prep 9.0 min/night · blocks 1.0/night · acceptance 100% (1/1)")
    monkeypatch.setattr(overnight_report, "section",
                        lambda settings, now, gaps: fixed)
    monkeypatch.setattr(daily_report, "_try_import", lambda name: None)
    seams = SimpleNamespace(
        rows=lambda ws, sm_, since=None: [], settings=None,
        commit=lambda *a: "x", brief=lambda *a: None, mail=lambda *a: None,
        load_followups=lambda *a: [], add_followup=lambda *a: None,
        promote_followups=lambda *a: None)
    now = datetime(2026, 10, 11, 12, 0)
    rep = daily_report.build(tmp_path, now, since_24h=now - timedelta(hours=24),
                             since_7d="2026-10-04", seams=seams)
    assert rep.overnight == fixed
    text = daily_report.render_markdown(rep)
    assert "## Overnight" in text
    assert "prep 12 min (proxy) · blocks 1 · 1/1 accepted" in text


def test_section_names_a_gap_not_a_crash_without_settings():
    gaps = []
    assert overnight_report.section(None, datetime(2026, 10, 11, 12, 0), gaps) is None
    assert len(gaps) == 1 and "overnight" in gaps[0]


def test_load_death_events_reads_jsonl(tmp_path):
    logs = tmp_path / "dispatch_logs"
    logs.mkdir()
    (logs / "death_events.jsonl").write_text(
        '{"at": "2026-10-10T23:00:00", "signature": "refused_confirmation"}\n'
        "not json\n"
        '{"at": "2026-10-11T01:00:00", "signature": "daily_quota"}\n',
        encoding="utf-8")
    rows = overnight_report.load_death_events(logs)
    assert [r["signature"] for r in rows] == ["refused_confirmation", "daily_quota"]
    assert overnight_report.load_death_events(tmp_path / "missing") == []
