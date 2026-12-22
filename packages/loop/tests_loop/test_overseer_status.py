"""`agentflow overseer status`: the seven-line digest (Overseer_Loop_Hardening).

The fixtures reuse the beat_report shapes: the swarm document's own
runs/queue layout for the queue line, runs.jsonl records for children,
doctor's (ok, msg) rows for services, overseer-driver.json's pace block and
levels.json's last map for beat. No test touches a real workspace, process
list, or mailbox - every source comes through the seams namespace.
"""

import json
import os
import time
from datetime import datetime, timedelta
from types import SimpleNamespace

from agentflow_loop import overseer_status


def settings(tmp_path, **kw):
    base = dict(name="tower", workspace=tmp_path / "ws",
                state_dir=tmp_path / "state", protected=frozenset(), publish={})
    base.update(kw)
    return SimpleNamespace(**base)


def doc(label, queue=None):
    return {"install": label, "label": label,
            "runs": {"agentflow": [], "other_count": 0},
            "queue": queue or {"agentflow": {}, "other": {}}}


def swarm(self_doc, peer_docs=()):
    return {"install": self_doc["install"], "self": self_doc, "now": "2026-10-04T09:00",
            "peers": {"items": [{"install": d["install"], "doc": d}
                                for d in peer_docs], "more": 0}}


def seams(**kw):
    base = dict(
        swarm=lambda: swarm(doc("tower")),
        mail_new=lambda: [],
        git=lambda repo, *a: (-1, ""),
        held=lambda: [],
        last_runs=lambda: {},
        record_alive=lambda rec: False,
        stale_servers=lambda: [],
        scan=lambda: [],
        review_pile=lambda repo: 0,
        review_cap=lambda repo: 6,
        driver_state=lambda: {},
        levels_last=lambda: {},
    )
    base.update(kw)
    return SimpleNamespace(**base)


def git_with_upstream(repo, *a):
    return (0, "origin\nupstream") if a == ("remote",) else (0, "0\t0")


def run_rec(pid=9, log=None, **extra):
    return {"repo": "AgentFlow", "file": "X.md", "agent": "devin", "pid": pid,
            "proc_started": 1.0, "started": "2026-10-04T08:00:00",
            "log": log, **extra}


# --- the seven lines from fixture sources ------------------------------------


def test_the_seven_lines_render_in_order(tmp_path):
    self_doc = doc("tower", queue={"agentflow": {"Review": ["A.md"]},
                                   "other": {"Approved": 2}})
    sm = seams(
        swarm=lambda: swarm(self_doc),
        mail_new=lambda: [{"id": 1, "from": "tower", "text": "a"}],
        git=git_with_upstream,
        last_runs=lambda: {("agentflow", "x.md"): run_rec(pid=9)},
        record_alive=lambda rec: True,
        driver_state=lambda: {"pace": {"last_beat": "2026-10-04T08:55:12+00:00"},
                              "next_beat": "2026-10-04T09:20:00+00:00"},
    )
    lines = overseer_status.render(settings(tmp_path), sm).splitlines()
    assert len(lines) == 7
    assert lines[0] == "mail: 1 new (tower: 1)"
    assert lines[1] == "sync: origin/main == upstream/main (0/0)"
    assert lines[2].startswith("children: 1 live (agentflow/x.md pid 9")
    assert lines[3] == "queue: 1 Review, 2 Approved waiting"
    assert lines[4] == "services: ok"
    assert lines[5] == "sweep: none recorded"
    assert lines[6] == ("beat: last 2026-10-04T08:55:12+00:00, "
                        "next 2026-10-04T09:20:00+00:00")


def test_overseer_status_render_includes_the_sweep_line(tmp_path):
    st = settings(tmp_path)
    st.state_dir.mkdir(parents=True)
    ts = (datetime.now() - timedelta(minutes=4)).isoformat(timespec="seconds")
    (st.state_dir / "dead-agents.jsonl").write_text(
        json.dumps({"ts": ts, "applied": False}) + "\n", encoding="utf-8")
    lines = overseer_status.render(st, seams(git=git_with_upstream)).splitlines()
    assert lines[5] == "sweep: last 4m ago (applied never)"
    assert lines[6].startswith("beat:")


def test_a_throwing_collector_is_unknown_and_the_rest_still_print(tmp_path):
    def boom():
        raise OSError("hub unreachable")

    lines = overseer_status.render(
        settings(tmp_path), seams(mail_new=boom, git=git_with_upstream)).splitlines()
    assert lines[0].startswith("mail: unknown (") and "hub unreachable" in lines[0]
    assert len(lines) == 7
    assert not any(line.startswith(("sync: unknown", "children: unknown"))
                   for line in lines)


def test_a_failing_swarm_marks_queue_unknown(tmp_path):
    def boom():
        raise RuntimeError("no status doc")

    lines = overseer_status.render(
        settings(tmp_path), seams(swarm=boom)).splitlines()
    assert lines[3].startswith("queue: unknown (") and "no status doc" in lines[3]
    assert len(lines) == 7


# --- children: log age and the stall rule -------------------------------------


def test_a_live_child_with_a_stale_log_is_flagged_stalled(tmp_path):
    log = tmp_path / "x.log"
    log.write_text("run\n", encoding="utf-8")
    old = time.time() - 1000                      # past the ~900 s stall rule
    os.utime(log, (old, old))
    runs = {("agentflow", "x.md"): run_rec(pid=9, log=str(log))}
    line = overseer_status.render(
        settings(tmp_path),
        seams(last_runs=lambda: runs, record_alive=lambda rec: True,
              git=git_with_upstream)).splitlines()[2]
    assert "stalled" in line and "log 1000s" in line


def test_a_fresh_log_and_a_dead_pid_are_not_stalled(tmp_path):
    log = tmp_path / "x.log"
    log.write_text("run\n", encoding="utf-8")
    runs = {("agentflow", "x.md"): run_rec(pid=9, log=str(log)),
            ("agentflow", "dead.md"): run_rec(pid=4, log=str(log))}
    line = overseer_status.render(
        settings(tmp_path),
        seams(last_runs=lambda: runs,
              record_alive=lambda rec: rec["pid"] == 9,     # a reused pid is not a run
              git=git_with_upstream)).splitlines()[2]
    assert line == "children: 1 live (agentflow/x.md pid 9 log 0s)"
    assert "dead.md" not in line and "stalled" not in line


# --- queue: Review pile vs cap -------------------------------------------------


def test_the_queue_line_names_review_piles_against_their_caps(tmp_path):
    scan_docs = [SimpleNamespace(repo="AgentFlow"), SimpleNamespace(repo="Other"),
                 SimpleNamespace(repo="AgentFlow")]
    piles = {"AgentFlow": 24, "Other": 3}
    sm = seams(git=git_with_upstream,
               scan=lambda: scan_docs,
               review_pile=lambda repo: piles.get(repo, 0),
               review_cap=lambda repo: 6)
    line = overseer_status.render(settings(tmp_path), sm).splitlines()[3]
    assert line == "queue: none; AgentFlow pile 24/6, Other pile 3/6"


def test_piles_are_sorted_biggest_first_and_capped(tmp_path):
    scan_docs = [SimpleNamespace(repo=n) for n in ("A", "B", "C", "D")]
    piles = {"A": 2, "B": 9, "C": 5, "D": 1}
    sm = seams(git=git_with_upstream,
               scan=lambda: scan_docs,
               review_pile=lambda repo: piles.get(repo, 0),
               review_cap=lambda repo: 6)
    line = overseer_status.render(settings(tmp_path), sm).splitlines()[3]
    assert line == "queue: none; B pile 9/6, C pile 5/6, A pile 2/6"


def test_a_repo_with_no_review_pile_gets_no_segment(tmp_path):
    sm = seams(git=git_with_upstream,
               scan=lambda: [SimpleNamespace(repo="AgentFlow")],
               review_pile=lambda repo: 0)
    line = overseer_status.render(settings(tmp_path), sm).splitlines()[3]
    assert line == "queue: none" and "pile" not in line


# --- services: the stale-server row passes through verbatim --------------------


def test_a_stale_queue_server_shows_doctors_row_verbatim(tmp_path):
    rows = [(False, "queue mcp: c:\\github\\agentflow server (pid 10) predates "
                    "the newest packages/queue commit - missing: abc fix; "
                    "reconnect matters now - reconnect the queue MCP (/mcp in Claude Code)")]
    line = overseer_status.render(
        settings(tmp_path), seams(stale_servers=lambda: rows)).splitlines()[4]
    assert line == "services: " + rows[0][1]


def test_a_throwing_services_probe_is_unknown(tmp_path):
    def boom():
        raise OSError("no powershell")

    line = overseer_status.render(
        settings(tmp_path), seams(stale_servers=boom)).splitlines()[4]
    assert line.startswith("services: unknown (") and "no powershell" in line


# --- beat: driver state, levels fallback, no record ----------------------------


def test_beat_falls_back_to_the_newest_levels_timestamp(tmp_path):
    """No driver state file: the newest timestamp in levels.json's last map is
    the closest record of a beat having run."""
    sm = seams(driver_state=lambda: {},
               levels_last=lambda: {"pulse": "2026-10-04T07:00:00",
                                    "flow": "2026-10-04T09:00:00",
                                    "collective": "2026-10-04T08:00:00"})
    line = overseer_status.render(settings(tmp_path), sm).splitlines()[6]
    assert line == "beat: last level flow at 2026-10-04T09:00:00"


def test_beat_is_no_record_when_neither_source_has_one(tmp_path):
    line = overseer_status.render(
        settings(tmp_path),
        seams(driver_state=lambda: {}, levels_last=lambda: {})).splitlines()[6]
    assert line == "beat: no record"


def test_beat_reports_next_alone_when_no_beat_has_run_yet(tmp_path):
    sm = seams(driver_state=lambda: {"pace": {}, "next_beat": "2026-10-04T09:20:00"})
    line = overseer_status.render(settings(tmp_path), sm).splitlines()[6]
    assert line == "beat: next 2026-10-04T09:20:00"


# --- the CLI line ---------------------------------------------------------------


def test_overseer_status_prints_the_six_lines(tmp_path, monkeypatch, capsys):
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
    monkeypatch.setattr(overseer_status, "render",
                        lambda settings, seams=None: "mail: none\nx")
    from agentflow_loop import cli
    assert cli.main(["overseer", "status"]) == 0
    assert capsys.readouterr().out == "mail: none\nx\n"
