"""janitor_ghostbuster: the kind through janitor_pass - fake runs.jsonl, fake
process table, fake leases; never a real pid, never a real state dir."""

import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import janitor, janitor_ghostbuster as gb
from agentflow_loop import janitor_ghostbuster_facts as facts

NOW = datetime(2026, 10, 15, 15, 0, 0)


def settings(tmp_path, janitor_cfg=None, protected=()):
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    return SimpleNamespace(state_dir=tmp_path / "sd", workspace=ws,
                           dispatch_logs=tmp_path / "dispatch_logs",
                           protected=protected, janitor=janitor_cfg or {})


def cfg(**ghost):
    return {"enabled": True, "dry_run": False,
            "kinds": {"ghostbuster": True}, "ghostbuster": ghost}


def run(pid=1234, hours=6, repo="AgentFlow", file="X_Directive.md", **kw):
    started = NOW - timedelta(hours=hours)
    rec = {"repo": repo, "file": file, "agent": "devin", "pid": pid,
           "proc_started": started.timestamp(), "started": started.isoformat(),
           "log": f"C:/logs/{repo}_{file[:-3]}_{pid}.log", "agent_id": f"A{pid}"}
    rec.update(kw)
    return rec


def proc(pid, name="devin.exe", created=0.0, cmdline=""):
    return {"pid": pid, "ppid": 1, "name": name, "cmdline": cmdline,
            "created": created}


def ghost_proc(rec, name="chrome.exe"):
    return proc(rec["pid"], name=name, created=rec["proc_started"] + 7200,
                cmdline='"C:/other/tool.exe" --unrelated')


def seams(tmp_path, *, records=(), procs=(), directives=None, protected=(),
          marks=None, send_mail=None, devin_record=None, devin_reap=None,
          leases_load=None, leases_drop=None, leases_path=None):
    kills = []

    def forbidden(*a, **k):
        raise AssertionError("ghostbuster must never signal a process")

    marks = [] if marks is None else marks
    sm = SimpleNamespace(
        run_records=lambda: list(records),
        list_processes=lambda: list(procs),
        is_protected=lambda r: r in protected,
        directive=lambda repo, file: (directives or {}).get((repo, file)),
        mark_run=lambda rec, cause, now: marks.append(
            {"rec": rec, "cause": cause}),
        send_mail=send_mail,
        devin_record=devin_record or (lambda rec: None),
        devin_reap=devin_reap or (lambda rec, cause, now: None),
        kill=forbidden, terminate=forbidden, taskkill=forbidden,
        signal=forbidden,
    )
    sm._kills = kills
    if leases_load is not None:
        sm.leases_load = leases_load
        sm.leases_drop = leases_drop
        sm.leases_path = leases_path
    return sm


def d(status):
    return SimpleNamespace(queue_label=status)


def runs_file(tmp_path, records):
    dlogs = tmp_path / "dispatch_logs"
    dlogs.mkdir(parents=True, exist_ok=True)
    path = dlogs / "runs.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in records),
                    encoding="utf-8")
    return path


def report(tmp_path):
    return gb.load_report(SimpleNamespace(state_dir=tmp_path / "sd"))


# --- registration and gating --------------------------------------------------------


def test_kind_registered_off_by_default():
    assert "ghostbuster" in janitor.KINDS
    st = SimpleNamespace(janitor={})
    assert janitor._cfg(st)["kinds"]["ghostbuster"] is False


def test_disabled_kind_is_skipped_and_writes_nothing(tmp_path):
    st = settings(tmp_path, {"enabled": True, "dry_run": False, "kinds": {}})
    sm = seams(tmp_path, records=[run()], procs=[ghost_proc(run())])
    out = janitor.janitor_pass(st, NOW, kinds={"ghostbuster"}, seams=sm)
    assert out["skipped"] == ["ghostbuster: disabled ([janitor.kinds] "
                            "ghostbuster = false)"]
    assert report(tmp_path) == {}


def test_report_first_pass_writes_report_without_reaping(tmp_path):
    st = settings(tmp_path, cfg())                          # apply off
    rec = run()
    sm = seams(tmp_path, records=[rec], procs=[ghost_proc(rec)],
               directives={("AgentFlow", "X_Directive.md"): d("Done")})
    out = janitor.janitor_pass(st, NOW, kinds={"ghostbuster"}, seams=sm)
    assert out["reaped"] == []
    rep = report(tmp_path)
    assert rep["rows"][0]["class"] == "ghost" and rep["reaped"] == 0
    assert rep["rows"][0]["action"] == "report-only"
    assert (tmp_path / "sd" / "janitor" / "ghostbuster" / "report.md").is_file()


def test_dry_run_preview_touches_nothing(tmp_path):
    st = settings(tmp_path, cfg(apply=True))
    rec = run()
    marks = []
    sm = seams(tmp_path, records=[rec], procs=[ghost_proc(rec)], marks=marks,
               directives={("AgentFlow", "X_Directive.md"): d("Done")})
    janitor.janitor_pass(st, NOW, dry_run=True, kinds={"ghostbuster"}, seams=sm)
    assert marks == [] and not (tmp_path / "sd").exists()


# --- the reap -----------------------------------------------------------------------


def test_apply_marks_the_ghost_record_dead(tmp_path):
    st = settings(tmp_path, cfg(apply=True))
    rec = run()
    marks = []
    sm = seams(tmp_path, records=[rec], procs=[ghost_proc(rec)], marks=marks,
               directives={("AgentFlow", "X_Directive.md"): d("Done")})
    out = janitor.janitor_pass(st, NOW, kinds={"ghostbuster"}, seams=sm)
    assert len(out["reaped"]) == 1 and "ghost-pid-reuse" in out["reaped"][0]
    assert marks == [{"rec": rec, "cause": facts.GHOST_CAUSE}]
    assert report(tmp_path)["reaped"] == 1


def test_the_runs_marker_supersedes_the_ghost_and_carries_cause(tmp_path):
    st = settings(tmp_path, cfg(apply=True))
    rec = run()
    path = runs_file(tmp_path, [rec])
    sm = seams(tmp_path, records=[rec], procs=[ghost_proc(rec)],
               directives={("AgentFlow", "X_Directive.md"): d("Done")})
    sm.mark_run = lambda r, cause, now: gb._default_mark_run(st, r, cause, now)
    janitor.janitor_pass(st, NOW, kinds={"ghostbuster"}, seams=sm)
    marker = json.loads(path.read_text(encoding="utf-8").splitlines()[-1])
    assert marker["dead"] is True and marker["cause"] == "ghost-pid-reuse"
    assert marker["ghost_pid"] == rec["pid"] and "pid" not in marker
    # and the marker wins newest-per-row, so the ghost stops reporting
    from agentflow_loop import dead_agents_newest
    newest, superseded = dead_agents_newest.split_newest(
        [json.loads(l) for l in path.read_text().splitlines()])
    assert newest[-1]["cause"] == "ghost-pid-reuse" and superseded == 1


def test_a_second_apply_pass_over_a_reaped_record_is_a_noop(tmp_path):
    """The marker a reap writes must not reclassify as orphan_record on the
    next pass - re-reaping it would grow runs.jsonl without bound."""
    st = settings(tmp_path, cfg(apply=True))
    marker = {"repo": "AgentFlow", "file": "X_Directive.md", "agent": "devin",
              "started": (NOW - timedelta(days=9)).isoformat(),
              "ended": NOW.isoformat(), "dead": True,
              "cause": "ghost-pid-reuse", "ghost_pid": 1234}
    marks = []
    sm = seams(tmp_path, records=[marker], procs=[], marks=marks,
               directives={("AgentFlow", "X_Directive.md"): d("Done")})
    out = janitor.janitor_pass(st, NOW, kinds={"ghostbuster"}, seams=sm)
    assert out["reaped"] == [] and marks == []
    assert report(tmp_path)["counts"].get("finished") == 1


def test_apply_clears_the_devin_records_live_verdict(tmp_path):
    st = settings(tmp_path, cfg(apply=True))
    rec = run()
    devin_rec = SimpleNamespace(agent_id=rec["agent_id"], pid=rec["pid"],
                                state="running", note=None)
    sm = seams(tmp_path, records=[rec], procs=[ghost_proc(rec)], marks=[],
               devin_record=lambda r: devin_rec,
               devin_reap=lambda dr, cause, now: setattr(dr, "state",
                                                         "exited_unreported"),
               directives={("AgentFlow", "X_Directive.md"): d("Done")})
    janitor.janitor_pass(st, NOW, kinds={"ghostbuster"}, seams=sm)
    assert devin_rec.state == "exited_unreported"


def test_apply_prunes_matching_expired_leases(tmp_path):
    st = settings(tmp_path, cfg(apply=True))
    rec = run()
    leases_file = tmp_path / "sd" / "agent-leases.json"
    leases_file.parent.mkdir(parents=True)
    old = (NOW - timedelta(hours=3)).isoformat()
    leases_file.write_text(json.dumps(
        {"leases": {rec["agent_id"]: {"started": old},
                    "OTHER": {"started": old}},
         "pending": []}), encoding="utf-8")
    sm = seams(tmp_path, records=[rec], procs=[ghost_proc(rec)], marks=[],
               leases_load=gb._default_leases_load,
               leases_drop=gb._default_leases_drop,
               leases_path=lambda: leases_file,
               directives={("AgentFlow", "X_Directive.md"): d("Done")})
    out = janitor.janitor_pass(st, NOW, kinds={"ghostbuster"}, seams=sm)
    data = json.loads(leases_file.read_text(encoding="utf-8"))
    assert rec["agent_id"] not in data["leases"]
    assert "OTHER" in data["leases"]            # expired but unrelated: kept
    assert report(tmp_path)["leases_dropped"] == 1


def test_queue_followup_names_the_row_but_never_writes_it(tmp_path):
    st = settings(tmp_path, cfg(apply=True))
    rec = run()
    sm = seams(tmp_path, records=[rec], procs=[ghost_proc(rec)], marks=[],
               directives={("AgentFlow", "X_Directive.md"): d("In progress")})
    janitor.janitor_pass(st, NOW, kinds={"ghostbuster"}, seams=sm)
    rep = report(tmp_path)
    assert rep["queue_followup"] == ["AgentFlow/X_Directive.md still In "
                                    "progress; the beat owns the row move"]
    # the janitor only reports: the row's own status object is untouched
    assert sm.directive("AgentFlow", "X_Directive.md").queue_label == "In progress"


def test_max_reaps_per_pass_caps_the_reap(tmp_path):
    st = settings(tmp_path, cfg(apply=True, max_reaps_per_pass=1))
    r1, r2 = run(pid=1, file="A.md"), run(pid=2, file="B.md")
    sm = seams(tmp_path, records=[r1, r2],
               procs=[ghost_proc(r1), ghost_proc(r2)], marks=[])
    out = janitor.janitor_pass(st, NOW, kinds={"ghostbuster"}, seams=sm)
    rep = report(tmp_path)
    assert rep["reaped"] == 1
    assert any(r["action"].startswith("cap:") for r in rep["rows"])


def test_cooldown_and_identical_text_never_resent(tmp_path):
    st = settings(tmp_path, cfg(apply=True, mail_cooldown_min=360))
    rec = run()
    sent = []
    sm = seams(tmp_path, records=[rec], procs=[ghost_proc(rec)], marks=[],
               send_mail=lambda s, to, text, topic: sent.append(text) or True,
               directives={("AgentFlow", "X_Directive.md"): d("Done")})
    janitor.janitor_pass(st, NOW, kinds={"ghostbuster"}, seams=sm)
    janitor.janitor_pass(st, NOW + timedelta(hours=1), kinds={"ghostbuster"}, seams=sm)
    assert len(sent) == 1                              # inside the cooldown
    janitor.janitor_pass(st, NOW + timedelta(hours=10), kinds={"ghostbuster"}, seams=sm)
    assert len(sent) == 1                              # identical text: never re-sent


def test_no_kill_path_exists_in_an_apply_pass(tmp_path):
    """The forbidden seams raise if the kind ever reaches for one."""
    st = settings(tmp_path, cfg(apply=True))
    rec = run()
    sm = seams(tmp_path, records=[rec], procs=[ghost_proc(rec)], marks=[])
    out = janitor.janitor_pass(st, NOW, kinds={"ghostbuster"}, seams=sm)
    assert len(out["reaped"]) == 1                     # reaped without signalling


# --- doctor -------------------------------------------------------------------------


def test_doctor_reads_the_saved_report_only(tmp_path):
    st = settings(tmp_path)
    assert gb.doctor_checks(st) == [
        (True, "ghosts: no ghostbuster pass recorded yet")]
    st = settings(tmp_path, cfg())
    rec = run()
    sm = seams(tmp_path, records=[rec], procs=[ghost_proc(rec)])
    janitor.janitor_pass(st, NOW, kinds={"ghostbuster"}, seams=sm)
    rows = gb.doctor_checks(SimpleNamespace(state_dir=tmp_path / "sd"), now=NOW)
    assert rows[0][0] is False and "1 ghost record(s)" in rows[0][1]


# --- config ---------------------------------------------------------------------------


def test_janitor_ghostbuster_config_loads(tmp_path):
    cfg_file = tmp_path / "agentflow.toml"
    ws = tmp_path / "ws"
    ws.mkdir()
    cfg_file.write_text(f"""
[install]
name = "t"
workspace = "{ws.as_posix()}"
state_dir = "{(tmp_path / 'sd').as_posix()}"
[approvers]
humans = ["robert"]
[accounts.claude]
auth_method = "claude.ai"
org_id = "o"
[accounts.devin]
team_id = "d"
[janitor.kinds]
ghostbuster = true
[janitor.ghostbuster]
min_age_min = 30
apply = false
""", encoding="utf-8")
    from agentflow_loop import config
    st = config.load(cfg_file)
    assert st.janitor["ghostbuster"]["min_age_min"] == 30
    assert st.janitor["kinds"]["ghostbuster"] is True


def test_janitor_py_stays_under_the_ratchet():
    src = Path(janitor.__file__).read_text(encoding="utf-8")
    assert len(src.splitlines()) <= 600
