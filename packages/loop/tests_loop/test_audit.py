"""The daily audit pass: board-shaped gating, capped selection, one notification.

Seam-injection style like test_pulse.py - deps.run_headless and the notifier are fakes,
so no subprocess, no model call, and state files only ever land in tmp_path.
"""

import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import audit, config

NOW = datetime(2026, 9, 21, 10, 0)


def board_yaml(*rows):
    """rows: (name, tier); each project gets repo: me/<name> so folders() is {<name>}."""
    if not rows:
        return "projects: []\n"
    lines = ["projects:"]
    for name, tier in rows:
        lines.append(f"  - {{name: {name}, tier: {tier}, repo: me/{name}}}")
    return "\n".join(lines) + "\n"


def settings(tmp_path, *, enabled=True, daily_at="08:00", cap=2, board="projects: []\n"):
    sd = tmp_path / "state"
    board_file = tmp_path / "projects.yaml"
    board_file.write_text(board, encoding="utf-8")
    return SimpleNamespace(
        workspace=tmp_path / "ws", state_dir=sd, log_file=sd / "agentflow.log",
        board_file=board_file, protected=frozenset(),
        notifier="agentflow_loop.notify:FileNotifier",
        audit=SimpleNamespace(enabled=enabled, daily_at=daily_at, repos_per_day=cap, model="sonnet"))


def headless(results=None, fail=()):
    """deps.run_headless stand-in: (result, raw) per repo; `results` maps repo -> result dict."""
    calls = []
    def run(trig):
        calls.append(trig)
        if trig["repo"] in fail:
            raise RuntimeError(f"{trig['repo']} exploded")
        return (results or {}).get(trig["repo"], {"summary": "looks quiet"}), "raw"
    run.calls = calls
    return run


def run_audit(st, hl, notes, **seams):
    return audit.run(st, SimpleNamespace(run_headless=hl), NOW,
                     seams={"notify": lambda t: notes.append(t) or "sent", **seams})


def test_not_due_before_daily_at_and_due_once_after(tmp_path):
    st = settings(tmp_path, daily_at="11:00", board=board_yaml(("A", "active")))
    hl, notes = headless(), []
    assert audit.due(st, NOW) is False            # 10:00 < 11:00
    assert "skipped" in run_audit(st, hl, notes) and hl.calls == []

    later = NOW.replace(hour=11, minute=30)
    assert audit.due(st, later) is True
    out = audit.run(st, SimpleNamespace(run_headless=hl), later,
                    seams={"notify": lambda t: notes.append(t) or "sent"})
    assert [t["repo"] for t in hl.calls] == ["A"] and out["audited"] == ["A"]

    audit.mark_done(st, later)
    assert audit.due(st, later) is False          # once a day
    out = audit.run(st, SimpleNamespace(run_headless=hl), later,
                    seams={"notify": lambda t: notes.append(t) or "sent"})
    assert "skipped" in out and len(hl.calls) == 1


def test_the_marker_is_independent_of_the_boards(tmp_path):
    st = settings(tmp_path)
    st.state_dir.mkdir(parents=True)
    (st.state_dir / "board-day.txt").write_text("2026-09-21", encoding="utf-8")
    assert audit.due(st, NOW) is True             # the board already ran; the audit is still due
    audit.mark_done(st, NOW)
    assert (st.state_dir / "audit-day.txt").read_text(encoding="utf-8").strip() == "2026-09-21"
    assert audit.due(st, NOW) is False


def test_a_disabled_audit_never_makes_a_model_call(tmp_path):
    st = settings(tmp_path, enabled=False, board=board_yaml(("A", "active")))
    hl, notes = headless(), []
    out = run_audit(st, hl, notes)
    assert "skipped" in out and hl.calls == [] and notes == []
    assert audit.due(st, NOW) is False
    assert not (st.state_dir / "audit-day.txt").exists()


def test_a_missing_board_means_nothing_to_audit(tmp_path):
    st = settings(tmp_path)
    st.board_file = tmp_path / "missing.yaml"
    hl, notes = headless(), []
    out = run_audit(st, hl, notes)
    assert out["skipped"] == "board disabled" and hl.calls == [] and notes == []


def test_protected_repos_are_excluded_even_when_tiered_active(tmp_path, monkeypatch):
    from directive_queue_mcp import config as qconfig
    monkeypatch.setattr(qconfig, "PROTECTED_REPOS", {"ProtectedLists"})
    st = settings(tmp_path, cap=5, board=board_yaml(
        ("ProtectedLists", "active"), ("AlsoProtected", "active"), ("Other", "active")))
    hl, notes = headless(), []
    out = run_audit(st, hl, notes, protected=frozenset({"AlsoProtected"}))
    # ProtectedLists via the queue's opt-in PROTECTED_REPOS, AlsoProtected via the seam.
    assert out["audited"] == ["Other"]
    assert [t["repo"] for t in hl.calls] == ["Other"]


def test_only_active_projects_are_audited(tmp_path):
    st = settings(tmp_path, cap=5, board=board_yaml(
        ("A", "active"), ("B", "parked"), ("C", "infra"), ("D", "untriaged"), ("E", "external")))
    hl, notes = headless(), []
    out = run_audit(st, hl, notes)
    assert out["audited"] == ["A"]


def test_least_recently_audited_first_and_never_audited_first_of_all(tmp_path):
    st = settings(tmp_path, cap=3,
                  board=board_yaml(("A", "active"), ("B", "active"), ("C", "active")))
    st.state_dir.mkdir(parents=True)
    (st.state_dir / "audit-seen.json").write_text(
        json.dumps({"A": "2026-09-20T08:00:00", "B": "2026-09-19T08:00:00"}), encoding="utf-8")
    hl, notes = headless(), []
    run_audit(st, hl, notes)
    assert [t["repo"] for t in hl.calls] == ["C", "B", "A"]


def test_repos_per_day_is_a_hard_cap(tmp_path):
    st = settings(tmp_path, cap=2, board=board_yaml(
        ("A", "active"), ("B", "active"), ("C", "active"), ("D", "active")))
    hl, notes = headless(), []
    run_audit(st, hl, notes)
    assert [t["repo"] for t in hl.calls] == ["A", "B"]


def test_a_failed_review_does_not_stop_the_rest_and_still_counts_as_audited(tmp_path):
    st = settings(tmp_path, cap=2, board=board_yaml(("A", "active"), ("B", "active")))
    hl, notes = headless(fail={"A"}), []
    out = run_audit(st, hl, notes)
    assert [t["repo"] for t in hl.calls] == ["A", "B"]
    assert out["errors"] == ["A"] and out["audited"] == ["A", "B"]
    # Recorded either way: a repo whose review keeps failing must not eat the cap daily.
    seen = json.loads((st.state_dir / "audit-seen.json").read_text(encoding="utf-8"))
    assert set(seen) == {"A", "B"} and all(v == NOW.isoformat() for v in seen.values())


def test_a_null_status_change_means_nothing_proposed_and_no_notify(tmp_path):
    st = settings(tmp_path, board=board_yaml(("A", "active")))
    hl, notes = headless({"A": {"summary": "clean", "status_change": None}}), []
    out = run_audit(st, hl, notes)
    assert out["proposed"] == {} and out["notified"] is False and notes == []


def test_one_notification_per_pass_naming_what_was_proposed(tmp_path):
    st = settings(tmp_path, cap=3,
                  board=board_yaml(("A", "active"), ("B", "active"), ("C", "active")))
    hl, notes = headless({
        "A": {"summary": "s", "status_change": {"status": "Draft", "note": "flaky test helper"}},
        "C": {"summary": "s", "status_change": {"status": "Draft", "note": "dead config key"}},
    }), []
    out = run_audit(st, hl, notes)
    assert out["proposed"] == {"A": "flaky test helper", "C": "dead config key"}
    assert out["notified"] is True and len(notes) == 1
    assert "A" in notes[0] and "C" in notes[0] and "flaky test helper" in notes[0]


def test_the_headless_call_is_an_audit_task_in_the_repo_workdir(tmp_path):
    st = settings(tmp_path, board=board_yaml(("A", "active")))
    hl, notes = headless(), []
    run_audit(st, hl, notes)
    trig = hl.calls[0]
    assert trig["kind"] == "audit" and trig["repo"] == "A"
    assert trig["workdir"] == str(st.workspace / "A") and trig["model"] == "sonnet"


GOOD = """
[install]
name = "test"
workspace = "{ws}"
state_dir = "{sd}"
[approvers]
humans = ["robert"]
[accounts.claude]
auth_method = "claude.ai"
org_id = "org-1"
[accounts.devin]
team_id = "team-1"
"""


def write_config(tmp_path: Path, extra: str = "") -> Path:
    (tmp_path / "ws").mkdir(exist_ok=True)
    p = tmp_path / "agentflow.toml"
    p.write_text(GOOD.format(ws=(tmp_path / "ws").as_posix(), sd=(tmp_path / "state").as_posix())
                 + extra, encoding="utf-8")
    return p


def test_audit_config_is_off_by_default(tmp_path):
    s = config.load(write_config(tmp_path))
    assert s.audit == config.Audit(enabled=False, daily_at="08:00", repos_per_day=2, model="sonnet")


def test_audit_config_loads(tmp_path):
    extra = '\n[audit]\nenabled = true\ndaily_at = "09:30"\nrepos_per_day = 5\nmodel = "opus"\n'
    s = config.load(write_config(tmp_path, extra))
    assert s.audit == config.Audit(enabled=True, daily_at="09:30", repos_per_day=5, model="opus")
