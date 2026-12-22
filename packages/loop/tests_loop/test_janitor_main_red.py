"""The `main_red` janitor kind (item 5): report-first by default - a red
reading lands in <state_dir>/janitor/main_red/report.{json,md} and one
cooldowned alert mail fires; only apply = true files the one priority fix,
through the queue write path with expected_status, capped by
max_open_fixes / cooldown_min / one-per-pass, and a refused write records
`moved`, never retried. The doctor row reads the saved report only."""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from agentflow_loop import janitor, janitor_main_red
from agentflow_loop.verify_reports import save_report

SHA = "b" * 40
NOW = datetime(2026, 10, 17, 12, 0, 0)


def _settings(tmp_path, **janitor):
    return SimpleNamespace(workspace=str(tmp_path),
                           state_dir=str(tmp_path / "state"),
                           name="t", janitor=janitor)


def _seams(tmp_path, **extra):
    sent, writes = [], []
    seams = SimpleNamespace(
        repos=lambda: ["Repo"],
        is_protected=lambda repo: False,
        git=lambda root, *a: (0, SHA + "\n"),
        actor="t",
        send_mail=lambda s, to, text, topic: sent.append((to, text, topic)) or True,
        queue_create=lambda path, root, text, status, actor:
            writes.append(("create", path.name, status, actor)),
        queue_set_status=lambda repo, fn, status, expected, **kw:
            writes.append(("set", fn, status, expected)) or {"status": status})
    seams.sent, seams.writes = sent, writes
    for k, v in extra.items():
        setattr(seams, k, v)
    return seams


def _red_report(sha=SHA, when=None):
    return {"repo": "Repo", "branch": "main", "file": "X.md", "sha": sha,
            "sha_source": "remote", "outcome": "not_safe", "safe": False,
            "line": "", "reasons": ["1 failed"], "conflicts": [], "counts": {},
            "new_failures": ["tests/test_x.py::test_a"], "integrity": [],
            "tier": "full", "files_checked": 1,
            "checked_at": when or datetime.now(timezone.utc).isoformat()}


def _repo(tmp_path, flagged_text=None):
    root = tmp_path / "Repo" / "docs" / "directives"
    root.mkdir(parents=True)
    if flagged_text is not None:
        (root / "Old_Fix_Directive.md").write_text(flagged_text, encoding="utf-8")
    return tmp_path / "Repo"


def _live_flagged(text_status="Queued"):
    return ("# fix\nfixes-main-red: all\n\n<!-- queue:start -->\n## Queue\n\n"
            "| Field | Value |\n|---|---|\n"
            f"| Status | {text_status} |\n\n**Status log**\n"
            "- 2026-10-17 09:00 · t · none → Draft\n<!-- queue:end -->\n")


def _run(tmp_path, seams, janitor_cfg, *, dry_run=None, now=None):
    settings = _settings(tmp_path, enabled=True, dry_run=False,
                         kinds={"main_red": True}, **janitor_cfg)
    return janitor.janitor_pass(settings, now or datetime.now(timezone.utc),
                                dry_run=dry_run, kinds={"main_red"},
                                seams=seams)


def test_kind_is_off_by_default(tmp_path):
    _repo(tmp_path)
    save_report(tmp_path / "state", "Repo", "main", SHA, _red_report())
    settings = _settings(tmp_path, enabled=True, dry_run=False, kinds={})
    out = janitor.janitor_pass(settings, datetime.now(timezone.utc),
                               kinds={"main_red"}, seams=_seams(tmp_path))
    assert "main_red: disabled ([janitor.kinds] main_red = false)" in out["skipped"]
    assert not (tmp_path / "state" / "janitor" / "main_red" / "report.json").exists()


def test_report_first_writes_json_and_md_and_mails_once(tmp_path):
    _repo(tmp_path)
    sd = tmp_path / "state"
    save_report(sd, "Repo", "main", SHA, _red_report())
    seams = _seams(tmp_path)
    out = _run(tmp_path, seams, {})
    assert any(l.startswith("main_red: Repo/main") for l in out["reported"])
    report = json.loads((sd / "janitor" / "main_red" / "report.json").read_text())
    assert report["apply"] is False and report["repos"][0]["status"] == "red"
    assert report["repos"][0]["action"] == "reported only (apply = false)"
    assert (sd / "janitor" / "main_red" / "report.md").read_text().find("Repo") > 0
    assert len(seams.sent) == 1 and "main red: Repo/main" in seams.sent[0][1]
    assert seams.writes == []              # report-first: no queue writes
    # a second pass inside the mail cooldown sends nothing new
    _run(tmp_path, seams, {})
    assert len(seams.sent) == 1


def test_a_dry_run_preview_writes_and_sends_nothing(tmp_path):
    _repo(tmp_path)
    sd = tmp_path / "state"
    save_report(sd, "Repo", "main", SHA, _red_report())
    seams = _seams(tmp_path)
    _run(tmp_path, seams, {"main_red": {"apply": True}}, dry_run=True)
    assert not (sd / "janitor" / "main_red" / "report.json").exists()
    assert seams.sent == [] and seams.writes == []


def test_apply_files_one_fix_through_the_queue_write_path(tmp_path):
    _repo(tmp_path)
    sd = tmp_path / "state"
    save_report(sd, "Repo", "main", SHA, _red_report())
    seams = _seams(tmp_path)
    out = _run(tmp_path, seams, {"main_red": {"apply": True}})
    creates = [w for w in seams.writes if w[0] == "create"]
    sets = [w for w in seams.writes if w[0] == "set"]
    assert len(creates) == 1 and creates[0][2] == "Draft"
    assert sets == [("set", creates[0][1], "Queued", "Draft")]
    text_report = json.loads(
        (sd / "janitor" / "main_red" / "report.json").read_text())
    assert text_report["repos"][0]["action"].startswith("filed ")
    assert out["reported"][0].endswith("filed " + creates[0][1])


def test_an_open_fix_suppresses_a_second_filing(tmp_path):
    _repo(tmp_path, flagged_text=_live_flagged("Queued"))
    sd = tmp_path / "state"
    save_report(sd, "Repo", "main", SHA, _red_report())
    seams = _seams(tmp_path)
    _run(tmp_path, seams, {"main_red": {"apply": True}})
    assert seams.writes == []


def test_a_terminal_fix_does_not_count_as_open(tmp_path):
    _repo(tmp_path, flagged_text=_live_flagged("Done"))
    sd = tmp_path / "state"
    save_report(sd, "Repo", "main", SHA, _red_report())
    seams = _seams(tmp_path)
    _run(tmp_path, seams, {"main_red": {"apply": True}})
    assert [w for w in seams.writes if w[0] == "create"]


def test_the_cooldown_suppresses_a_second_filing(tmp_path):
    _repo(tmp_path)
    sd = tmp_path / "state"
    save_report(sd, "Repo", "main", SHA, _red_report())
    root = sd / "janitor" / "main_red"
    root.mkdir(parents=True)
    (root / "state.json").write_text(
        json.dumps({"last_filed_at": datetime.now(timezone.utc).isoformat()}))
    seams = _seams(tmp_path)
    _run(tmp_path, seams, {"main_red": {"apply": True}})
    report = json.loads((root / "report.json").read_text())
    assert report["repos"][0]["action"].startswith("suppressed: cooldown")
    assert [w for w in seams.writes if w[0] == "create"] == []


def test_a_refused_write_records_moved_and_is_not_retried(tmp_path):
    _repo(tmp_path)
    sd = tmp_path / "state"
    save_report(sd, "Repo", "main", SHA, _red_report())
    seams = _seams(tmp_path, queue_set_status=lambda *a, **kw: {"error": "gone"})
    _run(tmp_path, seams, {"main_red": {"apply": True}})
    report = json.loads((sd / "janitor" / "main_red" / "report.json").read_text())
    assert report["repos"][0]["action"] == "moved: gone"
    assert not (sd / "janitor" / "main_red" / "state.json").exists()


def test_one_filing_per_pass_even_with_two_red_repos(tmp_path):
    _repo(tmp_path)
    sd = tmp_path / "state"
    save_report(sd, "Repo", "main", SHA, _red_report())
    save_report(sd, "Repo2", "main", "c" * 40,
                {**_red_report(sha="c" * 40), "repo": "Repo2"})
    seams = _seams(tmp_path, repos=lambda: ["Repo", "Repo2"],
                   git=lambda root, *a: (
                       0, ("c" * 40 if "Repo2" in str(root) else SHA) + "\n"))
    _run(tmp_path, seams, {"main_red": {"apply": True}})
    creates = [w for w in seams.writes if w[0] == "create"]
    assert len(creates) == 1
    report = json.loads((sd / "janitor" / "main_red" / "report.json").read_text())
    actions = {r["repo"]: r["action"] for r in report["repos"]}
    assert actions["Repo"].startswith("filed ")
    assert actions["Repo2"] == "suppressed: one filing per pass"


def test_a_protected_repo_is_never_written(tmp_path):
    _repo(tmp_path)
    sd = tmp_path / "state"
    save_report(sd, "Repo", "main", SHA, _red_report())
    settings = _settings(tmp_path, enabled=True, dry_run=False,
                         kinds={"main_red": True},
                         main_red={"apply": True})
    seams = _seams(tmp_path, is_protected=lambda repo: repo == "Repo")
    out = janitor.janitor_pass(settings, datetime.now(timezone.utc),
                               kinds={"main_red"}, seams=seams)
    assert out["reported"] == [] and out["reaped"] == []
    assert seams.writes == []


def test_doctor_line_reads_the_saved_report_only(tmp_path):
    settings = _settings(tmp_path)
    ok, line = janitor_main_red.doctor_line(settings)
    assert ok and line == "main-red: no report yet"
    _repo(tmp_path)
    save_report(tmp_path / "state", "Repo", "main", SHA, _red_report())
    _run(tmp_path, _seams(tmp_path), {})
    ok, line = janitor_main_red.doctor_line(settings)
    assert not ok and "main-red: Repo" in line


def test_doctor_line_is_ok_when_nothing_is_red(tmp_path):
    _repo(tmp_path)
    settings = _settings(tmp_path)
    _run(tmp_path, _seams(tmp_path), {})
    ok, line = janitor_main_red.doctor_line(settings)
    assert ok and "none red" in line
