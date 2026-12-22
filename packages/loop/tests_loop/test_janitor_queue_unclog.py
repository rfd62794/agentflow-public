"""queue_unclog janitor kind: Blocked-row classify/act against tmp_path fakes -
fake queue rows, fake log dirs and fake seams only, never the real dispatch
logs or the real agentflow.toml."""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import janitor, janitor_queue_unclog as unclog

NOW = datetime(2026, 10, 15, 15, 0, 0, tzinfo=timezone.utc)


def settings(tmp_path, unclog_cfg=None, kinds=True):
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    return SimpleNamespace(
        state_dir=tmp_path / "sd", workspace=ws, protected=frozenset(),
        janitor={"enabled": True, "dry_run": False,
                 "kinds": {"queue_unclog": kinds},
                 "unclog": dict(unclog_cfg or {})})


def row(repo="Repo", file="Foo.md", reason="died mid-run", log=(),
        depends_on=(), block_actor="devin"):
    entries = (
        "2026-10-15 10:00 · dispatcher · Approved → In progress — dispatched "
        "devin on tower-b in C:/x",
        f"2026-10-15 12:00 · {block_actor} · In progress → Blocked — {reason}",
        *log)
    return SimpleNamespace(repo=repo, queue_name=file, queue_label="Blocked",
                           queue_log=tuple(entries), depends_on=list(depends_on),
                           path=Path(f"ws/{repo}/docs/directives/{file}"),
                           base_branch=None)


def make_log(tmp_path, name, text):
    p = tmp_path / "logs" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def seams(tmp_path, *, rows=(), records=None, git=None, set_status=None,
          send_mail=None, refused=None, protected=(), pid_alive=None,
          install="tower-b"):
    calls = {"set_status": [], "mail": []}

    def tail(p, n):
        try:
            return Path(p).read_bytes()[-n:].decode("utf-8", "replace")
        except OSError:
            return ""

    def size(p):
        try:
            return Path(p).stat().st_size
        except OSError:
            return None

    def exitt(p):
        try:
            return json.loads(Path(f"{p}.exit.json").read_text("utf-8"))
        except Exception:
            return None

    sm = SimpleNamespace(
        blocked_rows=lambda: list(rows),
        run_record=lambda r, f: (records or {}).get((r, f)),
        file_exists=lambda p: Path(p).is_file(),
        log_tail=tail, log_size=size, load_exit=exitt,
        devin_config_exists=lambda p:
            Path(str(p)).with_suffix(".devin.json").is_file(),
        repo_root=lambda repo: tmp_path / "ws" / repo,
        default_branch=lambda root: "main",
        git=git or (lambda root, *a: (1, "")),
        set_status=set_status or (lambda r, f, s, e, note=None:
                                calls["set_status"].append((r, f, s, e, note))
                                or {"status": s}),
        send_mail=send_mail or (lambda s_, to, text, topic:
                                calls["mail"].append((to, text, topic)) or True),
        overseer_actor=lambda s: "devin-overseer",
        refused_calls=lambda r, f: (refused or {}).get((r, f), []),
        install_name=lambda: install,
        is_protected=lambda r: r in protected,
        pid_alive=pid_alive or (lambda pid: False))
    sm.calls = calls
    return sm


def run_pass(st, sm, now=NOW, dry_run=None):
    return janitor.janitor_pass(st, now, kinds={"queue_unclog"},
                                seams=sm, dry_run=dry_run)


def report(st):
    p = Path(st.state_dir) / "janitor" / "queue_unclog" / "report.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else None


def classes(rep):
    return [(r["repo"] + "/" + r["file"], r["class"], r["action"], r["reason"])
            for r in rep["rows"]]


# --- gating --------------------------------------------------------------------


def test_the_kind_is_off_by_default_and_reported_skipped(tmp_path):
    st = settings(tmp_path, kinds=False)
    out = run_pass(st, seams(tmp_path, rows=[row()]))
    assert any("queue_unclog: disabled" in s for s in out["skipped"])
    assert report(st) is None


def test_dry_run_preview_writes_nothing_and_sends_nothing(tmp_path):
    mail = []
    st = settings(tmp_path, {"apply": True})
    log = make_log(tmp_path, "a.log", "rejected a tool call\n")
    sm = seams(tmp_path, rows=[row()],
               records={("Repo", "Foo.md"): {"log": str(log), "pid": 1}},
               send_mail=lambda s_, to, text, topic: mail.append(text) or True)
    out = run_pass(st, sm, dry_run=True)
    assert any("transient" in r for r in out["reported"])
    assert not (tmp_path / "sd" / "janitor" / "queue_unclog").exists()
    assert mail == [] and sm.calls["set_status"] == []


# --- classification table, one test per row -------------------------------------


def test_protected_repo_is_kept_with_reason(tmp_path):
    st = settings(tmp_path)
    sm = seams(tmp_path, rows=[row(repo="Prot")], protected={"Prot"})
    run_pass(st, sm)
    cls = report(st)["rows"][0]
    assert cls["class"] == "protected" and "protected" in cls["reason"]
    assert cls["action"] == "keep"


def test_parked_row_is_kept(tmp_path):
    st = settings(tmp_path, {"never": ["Foo.md"]})
    run_pass(st, seams(tmp_path, rows=[row()]))
    cls = report(st)["rows"][0]
    assert cls["class"] == "parked" and "never" in cls["reason"]


def test_peer_owned_row_is_kept(tmp_path):
    st = settings(tmp_path)
    r = row()
    r.queue_log = ("2026-10-15 12:00 · devin-laptop-overseer (delegated) "
                   "· In progress → Blocked — died",)
    run_pass(st, seams(tmp_path, rows=[r]))
    cls = report(st)["rows"][0]
    assert cls["class"] == "peer_owned" and "laptop" in cls["reason"]


def test_no_log_row_is_kept(tmp_path):
    st = settings(tmp_path)
    run_pass(st, seams(tmp_path, rows=[row()]))    # no run record at all
    cls = report(st)["rows"][0]
    assert cls["class"] == "no_log" and "no dispatch log" in cls["reason"]


def test_dep_met_requeues_when_every_artifact_landed(tmp_path):
    st = settings(tmp_path, {"apply": True})
    git_calls = []

    landed_ts = str(int((NOW + timedelta(hours=4)).timestamp()))

    def git(root, *a):
        git_calls.append(a)
        return (0, landed_ts)               # newest commit after the block

    log = make_log(tmp_path, "a.log", "run read the dep list then stopped\n")
    r = row(reason="blocked on mailbox_manager.py not landed",
            depends_on=["Manager.md"], block_actor="dispatcher")
    sm = seams(tmp_path, rows=[r],
               records={("Repo", "Foo.md"): {"log": str(log), "pid": 0}},
               git=git)
    run_pass(st, sm)
    cls = report(st)["rows"][0]
    assert cls["class"] == "dep_met" and cls["action"] == "requeue"
    assert ("log", "-1", "--format=%ct", "origin/main", "--",
            "docs/directives/Manager.md") in git_calls
    assert ("log", "-1", "--format=%ct", "origin/main", "--",
            "mailbox_manager.py") in git_calls
    r_, f_, s_, e_, note = sm.calls["set_status"][0]
    assert (r_, f_, s_, e_) == ("Repo", "Foo.md", "Queued", "Blocked")
    assert "dep_met" in note


def test_dep_met_never_fires_on_an_agent_or_human_block(tmp_path):
    """A run's own - or a human's - 'blocked on X' note is a hold, not a
    stale-dep signal: dep_met requires a machine-written -> Blocked entry."""
    st = settings(tmp_path, {"apply": True})
    log = make_log(tmp_path, "a.log", "run read the dep list then stopped\n")
    git = lambda root, *a: (0, str(int(NOW.timestamp())))
    for actor in ("devin", "robert", "robert-claude-laptop"):
        r = row(reason="blocked on mailbox_manager.py not landed",
                depends_on=["Manager.md"], block_actor=actor)
        sm = seams(tmp_path, rows=[r],
                   records={("Repo", "Foo.md"): {"log": str(log), "pid": 0}},
                   git=git)
        run_pass(st, sm)
        cls = report(st)["rows"][0]
        assert cls["class"] != "dep_met"
        assert sm.calls["set_status"] == []


def test_dep_met_needs_the_artifact_to_land_after_the_block(tmp_path):
    """A path that merely exists - last touched before the block - is not a
    landed dep ('needs agentflow.toml' must never requeue a human hold)."""
    st = settings(tmp_path, {"apply": True})
    old = int((NOW - timedelta(days=30)).timestamp())
    log = make_log(tmp_path, "a.log", "run read the dep list then stopped\n")
    r = row(reason="blocked on mailbox_manager.py not landed",
            depends_on=["Manager.md"], block_actor="dispatcher")
    sm = seams(tmp_path, rows=[r],
               records={("Repo", "Foo.md"): {"log": str(log), "pid": 0}},
               git=lambda root, *a: (0, str(old)))
    run_pass(st, sm)
    cls = report(st)["rows"][0]
    assert cls["class"] == "unknown" and "still absent" in cls["reason"]


def test_dep_unmet_falls_through_to_unknown(tmp_path):
    st = settings(tmp_path, {"apply": True})
    log = make_log(tmp_path, "a.log", "run read the dep list then stopped\n")
    r = row(reason="blocked on mailbox_manager.py not landed",
            block_actor="dispatcher")
    sm = seams(tmp_path, rows=[r],
               records={("Repo", "Foo.md"): {"log": str(log), "pid": 0}},
               git=lambda root, *a: (1, ""))
    run_pass(st, sm)
    cls = report(st)["rows"][0]
    assert cls["class"] == "unknown" and "still absent" in cls["reason"]
    assert sm.calls["set_status"] == []


def test_provision_fail_keeps_and_escalates(tmp_path):
    st = settings(tmp_path, {"apply": True})
    r = row(reason="setup failed before spawn: setup command "
                   "'uv sync --frozen' exited 1")
    sm = seams(tmp_path, rows=[r])
    run_pass(st, sm)
    cls = report(st)["rows"][0]
    assert cls["class"] == "provision_fail" and cls["action"] == "escalate"
    assert len(sm.calls["mail"]) == 1 and "provision_fail" in sm.calls["mail"][0][1]
    assert sm.calls["set_status"] == []                     # never requeued


def test_deterministic_self_blocked_report_is_kept(tmp_path):
    st = settings(tmp_path, {"apply": True})
    log = make_log(tmp_path, "a.log",
                   "work\n## Blocked\ndeploy needs an operator\n")
    sm = seams(tmp_path, rows=[row()],
               records={("Repo", "Foo.md"): {"log": str(log), "pid": 0}})
    run_pass(st, sm)
    cls = report(st)["rows"][0]
    assert cls["class"] == "deterministic" and "needs_human" in cls["action"]
    assert sm.calls["set_status"] == []


def test_deterministic_ungrantable_refusal_is_kept(tmp_path):
    st = settings(tmp_path, {"apply": True})
    log = make_log(tmp_path, "a.log", "rejected a tool call\n")
    sm = seams(tmp_path, rows=[row()],
               records={("Repo", "Foo.md"): {"log": str(log), "pid": 0}},
               refused={("Repo", "Foo.md"): [
                   {"suggested_grant": "not grantable - rewrite the step or "
                    "reassign", "described": "Exec(gcloud auth)"}]})
    run_pass(st, sm)
    cls = report(st)["rows"][0]
    assert cls["class"] == "deterministic" and "gcloud" in cls["reason"]


def test_repeat_death_escalates_on_the_persisted_signature(tmp_path):
    st = settings(tmp_path, {"apply": True})
    state_dir = Path(st.state_dir) / "janitor" / "queue_unclog"
    state_dir.mkdir(parents=True)
    sig = "refused: rejected a tool call"
    (state_dir / "state.json").write_text(json.dumps(
        {"rows": {"Repo/Foo.md": {"signature": sig,
                                  "seen_at": "2026-10-15T12:00:00",
                                  "last_requeue": "2026-10-15T12:30:00"}}}),
        encoding="utf-8")
    log = make_log(tmp_path, "a.log", "rejected a tool call\n")
    sm = seams(tmp_path, rows=[row()],
               records={("Repo", "Foo.md"): {"log": str(log), "pid": 0}})
    run_pass(st, sm)
    cls = report(st)["rows"][0]
    assert cls["class"] == "repeat_death" and cls["action"] == "escalate"
    assert sm.calls["set_status"] == []


def test_transient_refusal_tail_requeues_with_cause_note(tmp_path):
    st = settings(tmp_path, {"apply": True})
    log = make_log(tmp_path, "a.log",
                   "work\nrejected a tool call that requires confirmation\n")
    sm = seams(tmp_path, rows=[row()],
               records={("Repo", "Foo.md"): {"log": str(log), "pid": 0}})
    run_pass(st, sm)
    cls = report(st)["rows"][0]
    assert cls["class"] == "transient" and cls["action"] == "requeue"
    assert sm.calls["set_status"][0][2:4] == ("Queued", "Blocked")


def test_transient_exit_zero_small_log_requeues(tmp_path):
    st = settings(tmp_path, {"apply": True})
    log = make_log(tmp_path, "a.log", "short output\n")
    Path(f"{log}.exit.json").write_text(json.dumps({"exit_code": 0}),
                                       encoding="utf-8")
    sm = seams(tmp_path, rows=[row()],
               records={("Repo", "Foo.md"): {"log": str(log), "pid": 0}})
    run_pass(st, sm)
    assert report(st)["rows"][0]["class"] == "transient"


def test_unknown_row_is_kept_never_guessed(tmp_path):
    st = settings(tmp_path, {"apply": True})
    log = make_log(tmp_path, "a.log", "big log\n" + "x\n" * 6000)
    sm = seams(tmp_path, rows=[row()],
               records={("Repo", "Foo.md"): {"log": str(log), "pid": 0}})
    run_pass(st, sm)
    cls = report(st)["rows"][0]
    assert cls["class"] == "unknown" and cls["action"].startswith("keep")
    assert sm.calls["set_status"] == []


# --- gates ----------------------------------------------------------------------


def test_cooldown_blocks_a_second_requeue_inside_the_window(tmp_path):
    st = settings(tmp_path, {"apply": True, "cooldown_min": 60})
    log = make_log(tmp_path, "a.log", "short output\n")   # silent exit: no signature
    Path(f"{log}.exit.json").write_text(json.dumps({"exit_code": 0}),
                                       encoding="utf-8")
    sm = seams(tmp_path, rows=[row()],
               records={("Repo", "Foo.md"): {"log": str(log), "pid": 0}})
    run_pass(st, sm, NOW)
    assert len(sm.calls["set_status"]) == 1
    # Inside the window a second pass must not write again - the persisted
    # last_requeue stamp is the cooldown, not another queue-log read.
    run_pass(st, sm, NOW + timedelta(minutes=30))
    assert len(sm.calls["set_status"]) == 1
    cls = report(st)["rows"][0]
    assert cls["action"] == "kept (requeue cooldown)"


def test_max_requeues_per_pass_caps_the_writes(tmp_path):
    st = settings(tmp_path, {"apply": True, "max_requeues_per_pass": 1})
    rows = [row(file="A.md"), row(file="B.md")]
    log = make_log(tmp_path, "a.log", "rejected a tool call\n")
    sm = seams(tmp_path, rows=rows,
               records={("Repo", "A.md"): {"log": str(log), "pid": 0},
                        ("Repo", "B.md"): {"log": str(log), "pid": 0}})
    run_pass(st, sm)
    assert len(sm.calls["set_status"]) == 1
    actions = sorted(r["action"] for r in report(st)["rows"])
    assert "kept (max_requeues_per_pass reached)" in actions


def test_a_refused_requeue_write_is_recorded_moved_never_retried(tmp_path):
    st = settings(tmp_path, {"apply": True})
    log = make_log(tmp_path, "a.log", "rejected a tool call\n")

    def refused(r, f, s, e, note=None):
        return {"error": "status changed since you read it: now Review"}

    sm = seams(tmp_path, rows=[row()],
               records={("Repo", "Foo.md"): {"log": str(log), "pid": 0}},
               set_status=refused)
    run_pass(st, sm)
    cls = report(st)["rows"][0]
    assert cls["action"].startswith("moved")


def test_report_rows_render_in_class_table_order(tmp_path):
    st = settings(tmp_path)
    log = make_log(tmp_path, "a.log", "rejected a tool call\n")
    rows = [row(file="Z_unknown.md"),                                # no record
            row(file="A_transient.md"),
            row(repo="Prot", file="P.md")]
    sm = seams(tmp_path, rows=rows,
               records={("Repo", "A_transient.md"): {"log": str(log), "pid": 0}},
               protected={"Prot"})
    run_pass(st, sm)
    order = [unclog.CLASSES.index(r["class"]) for r in report(st)["rows"]]
    assert order == sorted(order)
    md = (Path(st.state_dir) / "janitor" / "queue_unclog"
          / "report.md").read_text(encoding="utf-8")
    assert "| Class | Row | Action | Reason |" in md


# --- config + doctor ------------------------------------------------------------


def test_unclog_subtable_loads_through_config_load(tmp_path):
    from agentflow_loop import config
    text = """
[install]
name = "test"
workspace = "{ws}"
state_dir = "{sd}"
[approvers]
humans = ["robert"]
[repos]
protected = []
[accounts.claude]
auth_method = "claude.ai"
org_id = "o"
[accounts.devin]
team_id = "t"
[janitor]
enabled = true
[janitor.kinds]
queue_unclog = true
[janitor.unclog]
apply = false
cooldown_min = 15
mail_cooldown_min = 90
max_requeues_per_pass = 2
silent_bytes = 1024
never = ["Parked.md"]
"""
    ws, sd = tmp_path / "ws", tmp_path / "sd"
    ws.mkdir()
    p = tmp_path / "agentflow.toml"
    p.write_text(text.format(ws=ws.as_posix(), sd=sd.as_posix()), encoding="utf-8")
    s = config.load(p)
    assert s.janitor["unclog"]["cooldown_min"] == 15
    assert s.janitor["unclog"]["max_requeues_per_pass"] == 2
    assert s.janitor["unclog"]["never"] == ["Parked.md"]


def test_doctor_block_reads_the_saved_report(tmp_path):
    st = settings(tmp_path)
    ok, _line = unclog.doctor_checks(st)[0]
    assert ok is True and "no report yet" in _line
    run_pass(st, seams(tmp_path, rows=[row()]))
    out = unclog.doctor_checks(st)
    assert out[0][0] is True and "unclog:" in out[0][1]


def test_janitor_py_stays_under_the_600_line_ratchet():
    src = Path(janitor.__file__).read_text(encoding="utf-8")
    assert len(src.splitlines()) < 600
