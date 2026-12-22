"""`agentflow beat-report`: the overseer pane's six lines (Devin_Beat_Skill_Directive).

The swarm/queue fixtures use the collective status document's own shape
(runs = {"agentflow": [...], "other_count": n}, queue = {"agentflow": {label:
[names]}, "other": {label: count}}); the peers dict is swarm_status's
{"items": [{"install", "doc"}], "more": n}.
"""

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from agentflow_loop import beat_report


def settings(tmp_path, **kw):
    base = dict(name="tower", workspace=tmp_path / "ws",
                state_dir=tmp_path / "state", protected=frozenset(), publish={})
    base.update(kw)
    return SimpleNamespace(**base)


def doc(label, runs=None, other_runs=0, queue=None):
    return {"install": label, "label": label,
            "runs": {"agentflow": runs or [], "other_count": other_runs},
            "queue": queue or {"agentflow": {}, "other": {}}}


def swarm(self_doc, peer_docs=()):
    return {"install": self_doc["install"], "self": self_doc, "now": "2026-09-25T15:00",
            "peers": {"items": [{"install": d["install"], "doc": d}
                                for d in peer_docs], "more": 0}}


def seams(**kw):
    base = dict(
        swarm=lambda: swarm(doc("tower")),
        mail_new=lambda: [],
        dead=lambda: [],
        decisions=lambda: [],
        git=lambda repo, *a: (-1, ""),
    )
    base.update(kw)
    return SimpleNamespace(**base)


def git_with_upstream(repo, *a):
    return (0, "origin\nupstream") if a == ("remote",) else (0, "0\t0")


# --- the six lines from fixture sources --------------------------------------


def test_the_six_lines_from_fixture_sources(tmp_path):
    self_doc = doc("tower",
                   runs=[{"repo": "AgentFlow", "file": "X.md"}],
                   queue={"agentflow": {"Review": ["A.md", "B.md"], "Blocked": ["C.md"]},
                          "other": {"Approved": 3, "Blocked": 3}})
    peer = doc("laptop", runs=[{"repo": "AgentFlow", "file": "Y.md"}],
               queue={"agentflow": {}, "other": {"In progress": 1}})
    sm = seams(
        swarm=lambda: swarm(self_doc, [peer]),
        mail_new=lambda: [{"id": 1, "from": "tower", "text": "a"},
                          {"id": 2, "from": "devin-overseer", "text": "b"},
                          {"id": 3, "from": "tower", "text": "c"}],
        dead=lambda: [("AgentFlow/X.md", "run pid 9 is gone")],
        decisions=lambda: [{"status": "Blocked"}, {"status": "Blocked"},
                           {"status": "Review"}],
        git=git_with_upstream,
    )
    out = beat_report.render(settings(tmp_path), sm)
    print("\n" + out)          # -s prints the sample the directive report pastes
    lines = out.splitlines()
    assert len(lines) == 6
    assert lines[0] == "mail: 3 new (devin-overseer: 1, tower: 2)"
    assert lines[1] == "sync: origin/main == upstream/main (0/0)"
    assert lines[2] == ("runs: 2 live (tower 1, laptop 1); "
                        "1 dead: AgentFlow/X.md (run pid 9 is gone)")
    assert lines[3] == "queue: 2 Review, 3 Approved waiting, 1 In progress, 4 Blocked"
    assert lines[4] == "needs Robert: 3 (2 Blocked, 1 Review)"
    assert lines[5] == "sweep: none recorded"


def test_a_quiet_swarm_reports_nones(tmp_path):
    out = beat_report.render(settings(tmp_path), seams(git=git_with_upstream))
    assert out.splitlines() == ["mail: none",
                                "sync: origin/main == upstream/main (0/0)",
                                "runs: 0 live",
                                "queue: none",
                                "needs Robert: none",
                                "sweep: none recorded"]


def test_beat_report_render_includes_the_sweep_line(tmp_path):
    st = settings(tmp_path)
    st.state_dir.mkdir(parents=True)
    ts = (datetime.now() - timedelta(minutes=7)).isoformat(timespec="seconds")
    (st.state_dir / "dead-agents.jsonl").write_text(
        json.dumps({"ts": ts, "applied": True}) + "\n", encoding="utf-8")
    lines = beat_report.render(st, seams(git=git_with_upstream)).splitlines()
    assert lines[5] == "sweep: last 7m ago (applied 7m ago)"
    assert len(lines) == 6


def test_sync_without_the_publish_remote(tmp_path):
    sm = seams(git=lambda repo, *a: (0, "origin"))
    assert beat_report.render(settings(tmp_path), sm).splitlines()[1] == \
        "sync: origin/main only - no upstream remote"


def test_the_queue_line_names_held_rows_with_their_reasons(tmp_path):
    """Approved-but-held directives (admission/dependency holds, retried on
    every flow pass) show on the queue line - what waits and why."""
    sm = seams(git=git_with_upstream,
               held=lambda: [{"key": "AgentFlow/X.md", "reasons": ["no free slots"]},
                             {"key": "R/Y.md", "reasons": []}])
    line = beat_report.render(settings(tmp_path), sm).splitlines()[3]
    assert line == "queue: none; held: AgentFlow/X.md (no free slots), R/Y.md"


def test_beat_report_names_a_flow_dispatch_skip(tmp_path):
    """The flow level's queue-step skip record (levels.json dispatch_skipped,
    pipeline-v2 D2 3.E) prints as its own line - and only while the key is there."""
    st_ = settings(tmp_path)
    st_.state_dir.mkdir(parents=True)
    reason = "checkout is 2 commit(s) behind origin - queue work waits for auto-update"
    (st_.state_dir / "levels.json").write_text(json.dumps(
        {"dispatch_skipped": {"at": "2026-09-28T10:00:00", "reason": reason,
                              "mode": "normal", "streak": 2}}), encoding="utf-8")
    sm = seams(git=git_with_upstream,
               dispatch_skipped=lambda: beat_report._dispatch_skipped(st_))
    out = beat_report.render(st_, sm)
    assert out.splitlines()[-1] == f"flow dispatch skipped x2 (normal): {reason}"
    # the key gone -> the line is gone too
    (st_.state_dir / "levels.json").write_text("{}", encoding="utf-8")
    assert "flow dispatch skipped" not in beat_report.render(st_, sm)


# --- a failing source is "unknown", never a crash ------------------------------


def test_a_failing_mail_source_prints_unknown(tmp_path):
    def boom():
        raise OSError("hub unreachable")

    lines = beat_report.render(settings(tmp_path), seams(mail_new=boom)).splitlines()
    assert lines[0].startswith("mail: unknown (") and "hub unreachable" in lines[0]
    assert len(lines) == 6                         # the other lines still print


def test_a_failing_swarm_marks_runs_and_queue_unknown(tmp_path):
    def boom():
        raise RuntimeError("no status doc")

    lines = beat_report.render(settings(tmp_path), seams(swarm=boom)).splitlines()
    assert lines[2].startswith("runs: unknown (") and "no status doc" in lines[2]
    assert lines[3].startswith("queue: unknown (")
    assert len(lines) == 6


def test_a_failing_git_prints_sync_unknown(tmp_path):
    lines = beat_report.render(settings(tmp_path), seams()).splitlines()
    assert lines[1].startswith("sync: unknown (")


# --- commit signing: surfaced only when the doctor row is not ok -----------------


def test_a_broken_signing_probe_adds_one_line(tmp_path):
    sm = seams(git=git_with_upstream,
               signing=lambda: (False, "commit signing: fail - too many open files"))
    lines = beat_report.render(settings(tmp_path), sm).splitlines()
    assert len(lines) == 7
    assert lines[6] == "commit signing: fail - too many open files"


def test_a_healthy_or_off_signing_probe_adds_no_line(tmp_path):
    for row in ((True, "commit signing: ok"),
                (True, "commit signing: off (commit.gpgsign is not set for this install)")):
        sm = seams(git=git_with_upstream, signing=lambda row=row: row)
        assert len(beat_report.render(settings(tmp_path), sm).splitlines()) == 6


def test_a_failing_signing_seam_surfaces_unknown(tmp_path):
    def boom():
        raise OSError("temp dir gone")

    lines = beat_report.render(settings(tmp_path), seams(signing=boom)).splitlines()
    assert lines[-1].startswith("commit signing: unknown (") and "temp dir gone" in lines[-1]


# --- the CLI line ---------------------------------------------------------------


def test_beat_report_prints_the_five_lines(tmp_path, monkeypatch, capsys):
    cfg = tmp_path / "agentflow.toml"
    ws = tmp_path / "ws"
    ws.mkdir()
    cfg.write_text(f"""
[install]
name = "t"
workspace = "{ws.as_posix()}"
state_dir = "{(tmp_path / 'state').as_posix()}"
[approvers]
humans = ["robert"]
[accounts.claude]
auth_method = "claude.ai"
org_id = "o"
[accounts.devin]
team_id = "d"
""", encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    monkeypatch.setattr(beat_report, "render",
                        lambda settings, seams=None: "mail: none\nx")
    from agentflow_loop import cli
    assert cli.main(["beat-report"]) == 0
    assert capsys.readouterr().out == "mail: none\nx\n"


# --- _held: corrupt levels.json is a read failure, not "no holds" ----------------


def test_held_returns_empty_on_missing_and_raises_on_corrupt(tmp_path):
    st = settings(tmp_path)
    assert beat_report._held(st) == []                    # no file: no holds
    (tmp_path / "state").mkdir(parents=True, exist_ok=True)
    (tmp_path / "state" / "levels.json").write_text("{corrupt")
    with pytest.raises(ValueError):
        beat_report._held(st)
    (tmp_path / "state" / "levels.json").write_text("null")
    with pytest.raises(ValueError):
        beat_report._held(st)                             # non-object JSON
