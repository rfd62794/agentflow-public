"""alert_triage phase 2 (Alert_Triage_P2_AutoFix): the gates block
independently, an unsigned runbook never auto-fixes, rate limits, the kill
switch, argv-only execution, fix_failed suspends + escalates, the
verify_after watch, power modes, the scrubbed env and the guarded delete.
Fixture feeds and injected runners only - never a real network, subprocess
or Slack call."""

import json
import os
from datetime import timedelta

import pytest

from agentflow_loop import alert_triage as at
from agentflow_loop import alert_triage_exec as ax
from tests_loop.test_alert_triage import NOW, book, feed, st


def fixbook(path, code="failed_unit", fix=None, verify=None, **fm):
    """An auto_fix runbook. Defaults: signed off (approved_by + date +
    fix_sha256 matching the computed fix_hash), idempotent service-op fix.
    Pass fix_sha256=... in fm to sign a stale/wrong hash on purpose."""
    if fix is None:
        fix = [{"run": "tower", "cmd": ["systemctl", "restart", "x.service"]}]
    if verify is None:
        verify = [{"run": "tower", "cmd": ["cat", "/tmp/y"]}]
    front = {"action": "auto_fix", "approved_by": "robert",
             "approved_date": "2026-11-10", "idempotent": True,
             "verify_after": 10, "rollback": "restart is idempotent",
             **fm}

    def _write(extra=None):
        merged = dict(front)
        if extra:
            merged.update(extra)
        lines = ["---", f"code: {code}", "version: 1", "severity: page"]
        for key, value in merged.items():
            if isinstance(value, bool):
                lines.append(f"{key}: {'true' if value else 'false'}")
            elif isinstance(value, (int, float)):
                lines.append(f"{key}: {value}")
            elif isinstance(value, list):
                lines.append(f"{key}: [{', '.join(str(v) for v in value)}]")
            else:
                lines.append(f"{key}: {value!r}")
        lines += ["real_if: |", "  match: /hit/", "noise_if: |",
                  "  match: /clear/", "diagnose:",
                  "  - run: tower", "    cmd: ['cat', '/tmp/x']", "fix:"]
        for step in fix:
            lines.append(f"  - run: {step['run']}")
            if step.get("older_than_days"):
                lines.append(f"    older_than_days: {step['older_than_days']}")
            cmd = step["cmd"]
            if isinstance(cmd, str):
                lines.append(f"    cmd: {cmd!r}")
            else:
                lines.append(f"    cmd: [{', '.join(repr(c) for c in cmd)}]")
        lines += ["verify:"]
        for step in verify:
            lines.append(f"  - run: {step['run']}")
            cmd = step["cmd"]
            if isinstance(cmd, str):
                lines.append(f"    cmd: {cmd!r}")
            else:
                lines.append(f"    cmd: [{', '.join(repr(c) for c in cmd)}]")
        lines += ["---", "prose"]
        p = path / f"{code}.md"
        p.write_text("\n".join(lines), encoding="utf-8")
        return p

    p = _write()
    if "fix_sha256" not in fm:
        try:
            rb = at.load_runbook(p)
        except Exception:                                       # noqa: BLE001
            return p                    # intentionally-invalid books stay bare
        _write({"fix_sha256": rb.fix_hash})
    return p


def _run_once(s, rows, now=NOW, **kw):
    kw.setdefault("fetch", lambda: (rows, "alerts"))
    kw.setdefault("post", lambda *a, **k: True)
    kw.setdefault("run_cmd", lambda a, t: {"rc": 0, "out": "hit"})
    return at.run(s, now, **kw)


def _alert(**over):
    return feed(**{"alert_id": "al-1", "code": "failed_unit",
                   "service": "sample-engine", "instance": "host-1",
                   "severity": "page", **over})


def _af(s):
    return at._load_state(s)["autofix"]


def _ledger(s):
    path = s.state_dir / at.LOG_FILE
    try:
        return [json.loads(ln) for ln in
                path.read_text(encoding="utf-8").splitlines()]
    except OSError:
        return []


def _kinds(s):
    return [r.get("kind") for r in _ledger(s) if r.get("kind")]


def _last_kind(s, kind):
    """The newest ledger record of a fix `kind` (diagnosis records carry no
    kind and are appended after the fix records)."""
    return [r for r in _ledger(s) if r.get("kind") == kind][-1]


def _enabled(s, **over):
    s.alert_triage.update({"autofix": True, "autofix_dry_run": False, **over})
    return s


# --- the gates block independently -------------------------------------------


def test_unsigned_runbook_never_auto_fixes(tmp_path):
    s = _enabled(st(tmp_path, persist_reads=1))
    books = {"failed_unit": at.load_runbook(fixbook(tmp_path, approved_by=""))}
    ran = []
    out = _run_once(s, [_alert()], books=books,
                    fix_cmd=lambda a, t, e=None: ran.append(a) or {"rc": 0})
    assert out["diagnosed"] == 1 and ran == []
    assert _kinds(s) == ["fix_gate"]
    assert "not signed off" in _last_kind(s, "fix_gate")["gate"]


def test_approved_by_without_a_date_is_not_signed(tmp_path):
    s = _enabled(st(tmp_path, persist_reads=1))
    books = {"failed_unit": at.load_runbook(
        fixbook(tmp_path, approved_by="robert", approved_date=""))}
    _run_once(s, [_alert()], books=books)
    assert "not signed off" in _last_kind(s, "fix_gate")["gate"]


def test_kill_switch_blocks_a_signed_runbook(tmp_path):
    s = st(tmp_path, persist_reads=1, autofix=False, autofix_dry_run=False)
    books = {"failed_unit": at.load_runbook(fixbook(tmp_path))}
    ran = []
    _run_once(s, [_alert()], books=books,
              fix_cmd=lambda a, t, e=None: ran.append(a) or {"rc": 0})
    assert ran == []
    assert "kill switch" in _last_kind(s, "fix_gate")["gate"]


def test_low_power_blocks_the_fix(tmp_path):
    s = _enabled(st(tmp_path, persist_reads=1))
    from agentflow_loop import power as pw
    pw.set_mode(s, "low", set_by="t", now=NOW)
    books = {"failed_unit": at.load_runbook(fixbook(tmp_path))}
    ran = []
    _run_once(s, [_alert()], books=books,
              fix_cmd=lambda a, t, e=None: ran.append(a) or {"rc": 0})
    assert ran == [] and "power mode low" in _last_kind(s, "fix_gate")["gate"]


def test_a_fix_already_in_flight_blocks_a_second(tmp_path):
    s = _enabled(st(tmp_path, persist_reads=1, cooldown_minutes=0),
                 autofix_per_hour=9, autofix_per_day=9)
    books = {"failed_unit": at.load_runbook(fixbook(tmp_path))}
    def ok(a, t, e=None):
        return {"rc": 0, "out": "ok"}
    _run_once(s, [_alert()], books=books, fix_cmd=ok)
    assert "failed_unit" in _af(s)["in_flight"]
    # Same alert re-diagnoses real on a severity bump; the in-flight fix gates.
    _run_once(s, [_alert(severity="critical")], books=books, fix_cmd=ok)
    assert "in flight" in _last_kind(s, "fix_gate")["gate"]
    assert len(_af(s)["in_flight"]) == 1


def test_rate_limit_is_one_fix_per_code_per_hour(tmp_path):
    s = _enabled(st(tmp_path, persist_reads=1, cooldown_minutes=0))
    books = {"failed_unit": at.load_runbook(fixbook(tmp_path))}
    def ok(a, t, e=None):
        return {"rc": 0, "out": "ok"}
    _run_once(s, [_alert()], books=books, fix_cmd=ok)
    state = at._load_state(s)                        # pretend it verified
    at._autofix(state)["in_flight"].pop("failed_unit")
    at._save_state(s, state)
    _run_once(s, [_alert(severity="critical")], books=books, fix_cmd=ok)
    assert "rate limited" in _last_kind(s, "fix_gate")["gate"]


def test_suspended_code_blocks_until_24h_passes(tmp_path):
    s = _enabled(st(tmp_path, persist_reads=1, cooldown_minutes=0),
                 autofix_per_hour=9, autofix_per_day=9)
    books = {"failed_unit": at.load_runbook(fixbook(tmp_path))}
    state = at._load_state(s)
    at._autofix(state)["suspended"]["failed_unit"] = (
        NOW + timedelta(hours=1)).isoformat(timespec="seconds")
    at._save_state(s, state)
    ran = []
    _run_once(s, [_alert()], books=books,
              fix_cmd=lambda a, t, e=None: ran.append(a) or {"rc": 0})
    assert ran == [] and "suspended" in _last_kind(s, "fix_gate")["gate"]


def test_write_gate_requires_the_named_write_class(tmp_path):
    s = _enabled(st(tmp_path, persist_reads=1))
    books = {"failed_unit": at.load_runbook(fixbook(
        tmp_path, idempotent=False,
        fix=[{"run": "host-1",
              "cmd": ["psql", "-d", "db", "-c", "REINDEX INDEX x"]}]))}
    ran = []
    _run_once(s, [_alert()], books=books,
              fix_cmd=lambda a, t, e=None: ran.append(a) or {"rc": 0})
    assert ran == []
    gate = _last_kind(s, "fix_gate")["gate"]
    assert "write" in gate and "db-write" in gate


def test_a_service_op_fix_requires_idempotent(tmp_path):
    s = _enabled(st(tmp_path, persist_reads=1))
    books = {"failed_unit": at.load_runbook(
        fixbook(tmp_path, idempotent=False))}
    ran = []
    _run_once(s, [_alert()], books=books,
              fix_cmd=lambda a, t, e=None: ran.append(a) or {"rc": 0})
    assert ran == [] and "idempotent" in _last_kind(s, "fix_gate")["gate"]


def test_every_gate_is_logged_with_its_name(tmp_path):
    s = st(tmp_path, persist_reads=1)                 # autofix off entirely
    books = {"failed_unit": at.load_runbook(fixbook(tmp_path))}
    _run_once(s, [_alert()], books=books)
    rec = _last_kind(s, "fix_gate")
    assert rec["decision"] == "blocked" and rec["gate"]


# --- dry-run prints the fix it would run ---------------------------------------


def test_dry_run_logs_would_run_and_executes_nothing(tmp_path):
    s = _enabled(st(tmp_path, persist_reads=1), autofix_dry_run=True)
    books = {"failed_unit": at.load_runbook(fixbook(tmp_path))}
    ran = []
    _run_once(s, [_alert()], books=books,
              fix_cmd=lambda a, t, e=None: ran.append(a) or {"rc": 0})
    assert ran == [] and "failed_unit" not in _af(s)["in_flight"]
    rec = _last_kind(s, "fix_dry_run")
    assert rec["would_run"][0]["argv"] == ["systemctl", "restart", "x.service"]


def test_dry_run_does_not_consume_the_rate_budget(tmp_path):
    s = _enabled(st(tmp_path, persist_reads=1, cooldown_minutes=0),
                 autofix_dry_run=True)
    books = {"failed_unit": at.load_runbook(fixbook(tmp_path))}
    _run_once(s, [_alert()], books=books)
    _run_once(s, [_alert(severity="critical")], books=books)
    assert _kinds(s).count("fix_dry_run") == 2       # second dry-run allowed


# --- the fix itself --------------------------------------------------------------


def test_a_signed_fix_runs_fixed_argv_and_marks_the_watch(tmp_path):
    s = _enabled(st(tmp_path, persist_reads=1))
    books = {"failed_unit": at.load_runbook(fixbook(tmp_path))}
    ran = []
    out = _run_once(s, [_alert()], books=books,
                    fix_cmd=lambda a, t, e=None:
                        ran.append(a) or {"rc": 0, "out": "ok"})
    assert ran == [["systemctl", "restart", "x.service"]]
    assert _kinds(s) == ["fix_attempted"]
    fl = _af(s)["in_flight"]["failed_unit"]
    assert fl["alert_key"] == "al-1"
    until = at._parse_ts(fl["verify_until"])
    assert until == NOW + timedelta(minutes=10)
    assert out["autofix"]["events"] == ["failed_unit:attempted"]


def test_fix_argv_never_interpolates_alert_text(tmp_path):
    s = _enabled(st(tmp_path, persist_reads=1))
    books = {"failed_unit": at.load_runbook(fixbook(tmp_path))}
    ran = []
    evil = _alert(message="; rm -rf / $(reboot) `id`",
                  instance="host-1; rm -rf /")
    _run_once(s, [evil], books=books,
              fix_cmd=lambda a, t, e=None: ran.append(a) or {"rc": 0})
    assert ran == [["systemctl", "restart", "x.service"]]


def test_fix_env_is_scrubbed_of_secrets(tmp_path):
    s = _enabled(st(tmp_path, persist_reads=1))
    books = {"failed_unit": at.load_runbook(fixbook(tmp_path))}
    envs = []
    os.environ["AF_TEST_SECRET"] = "hunter2"
    try:
        _run_once(s, [_alert()], books=books,
                  fix_cmd=lambda a, t, e=None:
                      envs.append(e) or {"rc": 0})
    finally:
        os.environ.pop("AF_TEST_SECRET", None)
    assert envs and "AF_TEST_SECRET" not in envs[0]
    assert any(k.upper() == "PATH" for k in envs[0])


def test_an_exec_error_is_fix_failed_not_a_retry(tmp_path):
    s = _enabled(st(tmp_path, persist_reads=1))
    books = {"failed_unit": at.load_runbook(fixbook(tmp_path))}
    posts = []
    _run_once(s, [_alert()], books=books,
              fix_cmd=lambda a, t, e=None: {"rc": 3, "out": "boom"},
              post=lambda *a, **k: posts.append(a) or True)
    assert _kinds(s) == ["fix_failed"]
    assert "failed_unit" not in _af(s)["in_flight"]
    assert "failed_unit" in _af(s)["suspended"]
    assert any("fix_failed" in str(p[0]) for p in posts)


# --- the verify watch ------------------------------------------------------------


def test_alert_still_open_past_verify_after_is_fix_failed(tmp_path):
    s = _enabled(st(tmp_path, persist_reads=1, cooldown_minutes=0))
    books = {"failed_unit": at.load_runbook(fixbook(tmp_path))}
    def ok(a, t, e=None):
        return {"rc": 0, "out": "ok"}
    _run_once(s, [_alert()], books=books, fix_cmd=ok)
    posts = []
    later = NOW + timedelta(minutes=11)
    _run_once(s, [_alert()], now=later, books=books, fix_cmd=ok,
                    run_cmd=lambda a, t: {"rc": 0, "out": "verify"},
                    post=lambda *a, **k: posts.append(a) or True)
    rec = _last_kind(s, "fix_outcome")
    assert rec["outcome"] == "fix_failed"
    assert rec["verify_evidence"]
    assert "failed_unit" in _af(s)["suspended"]
    assert any("fix_failed" in str(p[0]) for p in posts)


def test_alert_cleared_inside_verify_window_is_fixed(tmp_path):
    s = _enabled(st(tmp_path, persist_reads=1, cooldown_minutes=0))
    books = {"failed_unit": at.load_runbook(fixbook(tmp_path))}
    def ok(a, t, e=None):
        return {"rc": 0, "out": "ok"}
    _run_once(s, [_alert()], books=books, fix_cmd=ok)
    posts = []
    out = _run_once(s, [], now=NOW + timedelta(minutes=3), books=books,
                    run_cmd=lambda a, t: {"rc": 0, "out": "verify"},
                    post=lambda *a, **k: posts.append(a) or True)
    assert out["resolved"] == ["fixed"]
    rec = _last_kind(s, "fix_outcome")
    assert rec["outcome"] == "fixed" and rec["verify_evidence"]
    assert "failed_unit" not in _af(s)["in_flight"]
    assert any("fixed" in str(p[0]) for p in posts)


def test_inside_the_verify_window_the_fix_keeps_watching(tmp_path):
    s = _enabled(st(tmp_path, persist_reads=1, cooldown_minutes=0))
    books = {"failed_unit": at.load_runbook(fixbook(tmp_path))}
    def ok(a, t, e=None):
        return {"rc": 0, "out": "ok"}
    _run_once(s, [_alert()], books=books, fix_cmd=ok)
    _run_once(s, [_alert()], now=NOW + timedelta(minutes=5), books=books,
              fix_cmd=ok)
    assert "failed_unit" in _af(s)["in_flight"]
    assert _kinds(s).count("fix_outcome") == 0


def test_a_fix_failed_code_is_not_retried_automatically(tmp_path):
    s = _enabled(st(tmp_path, persist_reads=1, cooldown_minutes=0),
                 autofix_per_hour=9, autofix_per_day=9)
    books = {"failed_unit": at.load_runbook(fixbook(tmp_path))}
    ran = []
    _run_once(s, [_alert()], books=books,
              fix_cmd=lambda a, t, e=None: ran.append(a) or {"rc": 0})
    _run_once(s, [_alert()], now=NOW + timedelta(minutes=11), books=books,
              fix_cmd=lambda a, t, e=None: ran.append(a) or {"rc": 0})
    assert _last_kind(s, "fix_outcome")["outcome"] == "fix_failed"
    # the next real diagnosis hits the suspension gate, not a new attempt
    _run_once(s, [_alert(severity="critical")],
              now=NOW + timedelta(minutes=30), books=books,
              fix_cmd=lambda a, t, e=None: ran.append(a) or {"rc": 0})
    assert len(ran) == 1
    assert "suspended" in _last_kind(s, "fix_gate")["gate"]


# --- the guarded delete (prefix + age) -------------------------------------------

_LS = ("     100  2026-10-01T00:00:00Z  gs://b/ops/alerts/old-1.json\n"
       "     100  2026-10-02T00:00:00Z  gs://b/ops/alerts/old-2.json\n"
       "     100  2026-11-10T11:00:00Z  gs://b/ops/alerts/fresh.json\n"
       "TOTAL: 3 objects 300 bytes\n")


def _gc_book(path, size_bound="50 objects"):
    return at.load_runbook(fixbook(
        path, code="stale_ops_alerts", idempotent=False,
        write_classes=["object-delete"], size_bound=size_bound,
        fix=[{"run": "gcs", "older_than_days": 7,
              "cmd": ["gcloud", "storage", "rm", "gs://b/ops/alerts/**"]}],
        approved_by="robert"))


def test_guarded_delete_removes_only_objects_older_than_the_bound(tmp_path):
    s = _enabled(st(tmp_path, persist_reads=1))
    books = {"stale_ops_alerts": _gc_book(tmp_path)}
    calls = []

    def fx(argv, t, e=None):
        calls.append(argv)
        if argv[:3] == ["gcloud", "storage", "ls"]:
            return {"rc": 0, "out": _LS}
        return {"rc": 0, "out": ""}

    _run_once(s, [_alert(code="stale_ops_alerts")], books=books, fix_cmd=fx)
    rms = [a for a in calls if a[:3] == ["gcloud", "storage", "rm"]]
    assert rms == [["gcloud", "storage", "rm", "gs://b/ops/alerts/old-1.json"],
                   ["gcloud", "storage", "rm", "gs://b/ops/alerts/old-2.json"]]


def test_guarded_delete_over_size_bound_refuses(tmp_path):
    s = _enabled(st(tmp_path, persist_reads=1))
    books = {"stale_ops_alerts": _gc_book(tmp_path, size_bound="1 objects")}
    rms = []

    def fx(argv, t, e=None):
        if argv[:3] == ["gcloud", "storage", "rm"]:
            rms.append(argv)
        if argv[:3] == ["gcloud", "storage", "ls"]:
            return {"rc": 0, "out": _LS}
        return {"rc": 0, "out": ""}

    _run_once(s, [_alert(code="stale_ops_alerts")], books=books, fix_cmd=fx)
    assert rms == []
    assert _kinds(s) == ["fix_blocked"]


def test_guarded_delete_list_failure_blocks_not_deletes(tmp_path):
    s = _enabled(st(tmp_path, persist_reads=1))
    books = {"stale_ops_alerts": _gc_book(tmp_path)}
    rms = []

    def fx(argv, t, e=None):
        if argv[:3] == ["gcloud", "storage", "rm"]:
            rms.append(argv)
        return {"rc": 1, "out": "denied"}

    _run_once(s, [_alert(code="stale_ops_alerts")], books=books, fix_cmd=fx)
    assert rms == [] and _kinds(s) == ["fix_blocked"]


def test_dry_run_lists_what_it_would_delete(tmp_path):
    s = _enabled(st(tmp_path, persist_reads=1), autofix_dry_run=True)
    books = {"stale_ops_alerts": _gc_book(tmp_path)}
    _run_once(s, [_alert(code="stale_ops_alerts")], books=books,
              fix_cmd=lambda a, t, e=None: {"rc": 0, "out": _LS})
    rec = _last_kind(s, "fix_dry_run")
    assert rec["would_run"][0]["would_delete"] == [
        "gs://b/ops/alerts/old-1.json", "gs://b/ops/alerts/old-2.json"]


# --- the runbook schema ------------------------------------------------------------


def test_auto_fix_runbooks_need_fix_and_rollback(tmp_path):
    with pytest.raises(at.RunbookError):
        fixbook(tmp_path, code="bad1", fix=[]) and \
            at.load_runbook(tmp_path / "bad1.md")
    with pytest.raises(at.RunbookError):
        fixbook(tmp_path, code="bad2", rollback="") and \
            at.load_runbook(tmp_path / "bad2.md")


def test_fix_steps_reject_shells_metachars_and_deploy_tools(tmp_path):
    for cmd in (["sh", "-c", "id"], ["bash", "-c", "id"],
                ["python", "-c", "x"], "systemctl restart x ; id",
                ["git", "push"], ["curl", "http://x"],
                ["gcloud", "compute", "ssh", "h", "--command", "id"]):
        with pytest.raises(at.RunbookError):
            p = fixbook(tmp_path, code="badfx",
                        fix=[{"run": "tower", "cmd": cmd}])
            at.load_runbook(p)
            p.unlink()


def test_older_than_days_only_on_gcs_rm(tmp_path):
    with pytest.raises(at.RunbookError):
        at.load_runbook(fixbook(
            tmp_path, code="badold",
            fix=[{"run": "tower", "older_than_days": 7,
                  "cmd": ["rm", "-rf", "/x"]}]))


def test_write_class_classification(tmp_path):
    rb = at.load_runbook(fixbook(tmp_path))
    assert at.fix_write_class(rb.fix[0].argv) == "service-op"
    assert at.fix_write_class(["psql", "-c", "REINDEX INDEX x"]) == "db-write"
    assert at.fix_write_class(["psql", "-c", "SELECT 1"]) == "read-only"
    assert at.fix_write_class(
        ["gcloud", "storage", "rm", "gs://b/x/**"]) == "object-delete"
    assert at.fix_write_class(["rm", "-rf", "/x"]) == "object-delete"
    assert at.fix_write_class(["find", "/p", "-delete"]) == "object-delete"
    assert at.fix_write_class(["cat", "/x"]) == "read-only"
    assert at.fix_write_class(["systemctl", "status", "x"]) == "read-only"
    # a read verb as a positional arg never launders a gcloud write into
    # the read-only class (the write-class gate would skip it otherwise)
    assert at.fix_write_class(
        ["gcloud", "compute", "instances", "delete", "describe"]
    ) == "other-write"


# --- the daily summary ---------------------------------------------------------


def test_daily_fix_lines_counts_attempts_outcomes_and_gates(tmp_path):
    s = _enabled(st(tmp_path, persist_reads=1, cooldown_minutes=0))
    books = {"failed_unit": at.load_runbook(fixbook(tmp_path))}
    def ok(a, t, e=None):
        return {"rc": 0, "out": "ok"}
    _run_once(s, [_alert()], books=books, fix_cmd=ok)          # attempted
    _run_once(s, [_alert(severity="critical")], books=books,
              fix_cmd=ok)                                    # gate: in flight
    _run_once(s, [], now=NOW + timedelta(minutes=3),
              books=books, run_cmd=lambda a, t: {"rc": 0, "out": ""})
    lines = at.daily_fix_lines(s.state_dir, NOW - timedelta(hours=24))
    assert len(lines) == 1
    line = lines[0]
    assert "1 attempted" in line and "1 fixed" in line
    assert "gate-blocked" in line


def test_the_shipped_runbooks_load_and_the_p2_three_are_unsigned(tmp_path):
    """The repo's own docs/runbooks/alerts tree: every file parses, the
    three P2 fixes are action auto_fix with a fix list, and none is
    signed off yet (eligible but disabled until Robert signs)."""
    from agentflow_loop.config import REPO_ROOT
    books, bad = {}, {}
    for f in sorted((REPO_ROOT / "docs" / "runbooks" / "alerts").glob("*.md")):
        if f.name.startswith("_") or f.name == "README.md":
            continue
        try:
            books[f.stem] = at.load_runbook(f)
        except Exception as exc:                                   # noqa: BLE001
            bad[f.name] = str(exc)
    assert not bad, bad
    assert len(books) >= 10  # shipped set grows; exact count was stale after runbook coverage landed
    for code in ("invalid_index", "failed_unit", "stale_ops_alerts"):
        rb = books[code]
        assert rb.action == "auto_fix" and rb.fix
        assert not at.signed_off(rb)
        assert rb.rollback


def test_doctor_line_names_the_autofix_switch(tmp_path):
    s = _enabled(st(tmp_path, persist_reads=1), autofix_dry_run=True)
    books = {"failed_unit": at.load_runbook(fixbook(tmp_path))}
    _run_once(s, [_alert()], books=books)
    ok, line = at.doctor_line(s)
    assert ok and "autofix dry-run" in line


# --- review fixes: sign-off hash, guard listing tail, per-alert isolation ------


def test_signoff_binds_to_the_fix_content(tmp_path):
    """approved_by+date alone is not enough: fix_sha256 must equal the
    runbook's computed fix_hash, so editing the fix list invalidates the
    signature instead of keeping it."""
    rb1 = at.load_runbook(fixbook(tmp_path, code="h1"))
    assert at.signed_off(rb1)
    # Same approval fields, a DIFFERENT fix argv, and h1's hash -> unsigned.
    rb2 = at.load_runbook(fixbook(
        tmp_path, code="h2",
        fix=[{"run": "tower",
              "cmd": ["systemctl", "restart", "y.service"]}],
        fix_sha256=rb1.fix_hash))
    assert rb2.fix_hash != rb1.fix_hash
    assert not at.signed_off(rb2)
    # No hash at all is unsigned too.
    rb3 = at.load_runbook(fixbook(tmp_path, code="h3", fix_sha256=""))
    assert not at.signed_off(rb3)
    # End to end: the stale-hash book never reaches fix_cmd.
    s = _enabled(st(tmp_path, persist_reads=1))
    ran = []
    _run_once(s, [_alert(code="h2")], books={"h2": rb2},
              fix_cmd=lambda a, t, e=None: ran.append(a) or {"rc": 0})
    assert ran == []
    assert "not signed off" in _last_kind(s, "fix_gate")["gate"]


def test_signoff_binds_to_the_run_target(tmp_path):
    """`run:` is the execution target (`_wrap` sends non tower/gcs tags
    through gcloud compute ssh), so re-aiming a signed fix from
    `run: tower` to `run: host-1` must invalidate fix_sha256 - on fix
    steps AND on verify steps."""
    rb1 = at.load_runbook(fixbook(tmp_path, code="w1"))
    assert at.signed_off(rb1)
    # Same argv and approval, fix re-aimed at host-1, stale hash.
    rb2 = at.load_runbook(fixbook(
        tmp_path, code="w2",
        fix=[{"run": "host-1",
              "cmd": ["systemctl", "restart", "x.service"]}],
        fix_sha256=rb1.fix_hash))
    assert rb2.fix_hash != rb1.fix_hash
    assert not at.signed_off(rb2)
    # Same fix, but the VERIFY step moved hosts - still a different hash.
    rb3 = at.load_runbook(fixbook(
        tmp_path, code="w3",
        verify=[{"run": "host-1", "cmd": ["cat", "/tmp/y"]}],
        fix_sha256=rb1.fix_hash))
    assert not at.signed_off(rb3)
    # A book consistently aimed at host-1 signs fine with its own hash.
    rb4 = at.load_runbook(fixbook(
        tmp_path, code="w4",
        fix=[{"run": "host-1",
              "cmd": ["systemctl", "restart", "x.service"]}],
        verify=[{"run": "host-1", "cmd": ["cat", "/tmp/y"]}]))
    assert at.signed_off(rb4)


def test_unsigned_gate_logs_once_per_code_per_day(tmp_path):
    """While the seeded runbooks sit unsigned, the gate must not write a
    fix_gate ledger row on every eligible beat."""
    s = st(tmp_path, persist_reads=1, cooldown_minutes=0)
    books = {"failed_unit": at.load_runbook(fixbook(tmp_path, approved_by=""))}
    _run_once(s, [_alert()], books=books)
    _run_once(s, [_alert()], books=books)
    assert _kinds(s).count("fix_gate") == 1
    _run_once(s, [_alert()], now=NOW + timedelta(hours=25), books=books)
    assert _kinds(s).count("fix_gate") == 2


def _ls_big(n: int, fresh: int = 0) -> str:
    """An `ls -l` listing of n stale objects plus `fresh` fresh ones."""
    lines = [f"     100  2026-10-01T00:00:00Z  gs://b/ops/alerts/o-{i}.json"
             for i in range(n)]
    lines += [f"     100  2026-11-10T11:00:00Z  gs://b/ops/alerts/f-{i}.json"
              for i in range(fresh)]
    return "\n".join(lines) + f"\nTOTAL: {n + fresh} objects\n"


def test_guarded_delete_listing_asks_for_the_full_tail(tmp_path):
    """The size-bound cap counts listing lines, so the guard listing must
    request the big tail - the 800-char evidence tail held ~8 lines and the
    cap could never fire (review blocker)."""
    s = _enabled(st(tmp_path, persist_reads=1))
    books = {"stale_ops_alerts": _gc_book(tmp_path)}
    tails = []

    def fx(argv, t, e=None, tail=None):
        if argv[:3] == ["gcloud", "storage", "ls"]:
            tails.append(tail)
            return {"rc": 0, "out": _LS}
        return {"rc": 0, "out": ""}

    _run_once(s, [_alert(code="stale_ops_alerts")], books=books, fix_cmd=fx)
    assert tails == [ax.GUARD_LIST_TAIL]
    assert ax.GUARD_LIST_TAIL > 800


def test_guarded_delete_over_cap_with_a_realistic_listing(tmp_path):
    """250 stale objects against a 50-object bound: the whole listing comes
    back, the cap fires, and nothing is deleted."""
    s = _enabled(st(tmp_path, persist_reads=1))
    books = {"stale_ops_alerts": _gc_book(tmp_path)}   # size_bound "50 objects"
    rms = []

    def fx(argv, t, e=None):
        if argv[:3] == ["gcloud", "storage", "rm"]:
            rms.append(argv)
        if argv[:3] == ["gcloud", "storage", "ls"]:
            return {"rc": 0, "out": _ls_big(250)}
        return {"rc": 0, "out": ""}

    _run_once(s, [_alert(code="stale_ops_alerts")], books=books, fix_cmd=fx)
    assert rms == []
    assert _kinds(s) == ["fix_blocked"]


def test_guarded_delete_at_the_cap_deletes_every_stale_object(tmp_path):
    """50 stale + 2 fresh against a 50-object bound: all 50 stale objects
    are deleted (the old 800-char tail would have seen ~8 and stopped)."""
    s = _enabled(st(tmp_path, persist_reads=1))
    books = {"stale_ops_alerts": _gc_book(tmp_path)}
    rms = []

    def fx(argv, t, e=None):
        if argv[:3] == ["gcloud", "storage", "rm"]:
            rms.append(argv)
        if argv[:3] == ["gcloud", "storage", "ls"]:
            return {"rc": 0, "out": _ls_big(50, fresh=2)}
        return {"rc": 0, "out": ""}

    _run_once(s, [_alert(code="stale_ops_alerts")], books=books, fix_cmd=fx)
    assert len(rms) == 50
    assert all(a[3].startswith("gs://b/ops/alerts/o-") for a in rms)
    assert _kinds(s) == ["fix_attempted"]


def test_a_fix_executor_exception_is_fix_failed_and_stamped(tmp_path):
    """run_fix itself raising mid-fix must not lose the rate-limit stamp or
    skip the suspension - it is a failed fix, not a silent retry."""
    s = _enabled(st(tmp_path, persist_reads=1))
    books = {"failed_unit": at.load_runbook(fixbook(tmp_path))}

    def boom(a, t, e=None):
        raise RuntimeError("executor died")

    _run_once(s, [_alert()], books=books, fix_cmd=boom)
    assert _kinds(s) == ["fix_failed"]
    assert "failed_unit" in _af(s)["suspended"]
    assert len(_af(s)["history"].get("failed_unit") or []) == 1


def test_one_bad_alert_does_not_stop_the_rest_of_the_beat(tmp_path):
    """Per-alert isolation: a diagnose that raises is a 'triage error'
    finding for THAT alert; the next alert still diagnoses, and state is
    persisted either way."""
    s = _enabled(st(tmp_path, persist_reads=1, per_beat=5))
    book(tmp_path, code="badcode",
         diagnose=[{"run": "tower", "cmd": ["cat", "/tmp/bad"]}])
    books = {"badcode": at.load_runbook(tmp_path / "badcode.md"),
             "failed_unit": at.load_runbook(fixbook(tmp_path))}
    rows = [feed(alert_id="al-bad", code="AUDIT:badcode", instance="",
                 service="svc-bad", severity="page"),
            feed(alert_id="al-fix", code="failed_unit",
                 service="sample-engine", instance="host-1",
                 severity="page")]

    def run_cmd(argv, t):
        if "/tmp/bad" in argv:
            raise RuntimeError("diagnose exploded")
        return {"rc": 0, "out": "hit"}

    ran = []
    out = _run_once(s, rows, books=books, run_cmd=run_cmd,
                    fix_cmd=lambda a, t, e=None: ran.append(a) or {"rc": 0})
    assert out["diagnosed"] == 1            # the failed_unit alert only
    verdicts = {f["alert"]: f["verdict"] for f in out["findings"]}
    assert verdicts["al-bad"] == "triage error"
    assert "failed_unit" in _af(s)["in_flight"]      # its fix still ran+watched
    assert ran == [["systemctl", "restart", "x.service"]]


# --- review fixes: no deploy/delete, wrapper laundering, Robert escalation ----


def test_fix_steps_never_deploy_or_delete_cloud_resources(tmp_path):
    """P2 never deploys and never deletes cloud resources: a gcloud deploy
    or delete verb refuses the fix step at load - it is not a write class
    the runbook can name its way past (review blocker on PR #1034)."""
    for cmd in (["gcloud", "run", "deploy", "svc"],
                ["gcloud", "app", "deploy", "app.yaml"],
                ["gcloud", "compute", "instances", "delete", "vm-1"],
                ["gcloud", "compute", "instances", "delete-access-config",
                 "vm-1"],
                ["gcloud", "sql", "instances", "delete", "inst"]):
        with pytest.raises(at.RunbookError):
            p = fixbook(tmp_path, code="baddep",
                        fix=[{"run": "tower", "cmd": cmd}])
            at.load_runbook(p)
            p.unlink()


def test_a_guarded_storage_rm_fix_still_loads(tmp_path):
    """The one sanctioned gcloud write - the guarded storage rm - is
    untouched by the deploy/delete refusal."""
    rb = _gc_book(tmp_path)          # loads a Runbook, not a path
    assert rb.fix and list(rb.fix[0].argv[:3]) == ["gcloud", "storage", "rm"]


def test_fix_steps_refuse_launcher_wrappers_laundering_denied_heads(tmp_path):
    """env/xargs/nohup/timeout/nice/setsid/stdbuf/ionice (and the refused
    shell-ish runners) cannot wrap a denied head: the checks judge the
    command that actually runs (review blocker on PR #1034)."""
    for cmd in (["env", "bash", "-c", "id"],
                ["env", "FOO=1", "sh", "-c", "id"],
                ["env", "-i", "python3", "-c", "x"],
                ["env", "-S", "bash -c id"],
                ["env", "--split-string=bash -c id"],
                ["xargs", "bash", "-c", "id"],
                ["nohup", "python", "-c", "x"],
                ["timeout", "5", "bash", "-c", "id"],
                ["timeout", "-k", "2", "10", "env", "sh", "-c", "id"],
                ["nice", "-n", "5", "dash", "-c", "id"],
                ["setsid", "bash", "-c", "id"],
                ["stdbuf", "-oL", "bash", "-c", "id"],
                ["ionice", "-c", "2", "-n", "4", "bash", "-c", "id"],
                ["watch", "bash", "-c", "id"],
                ["flock", "/tmp/l", "bash", "-c", "id"],
                ["chrt", "-f", "10", "bash", "-c", "id"]):
        with pytest.raises(at.RunbookError):
            p = fixbook(tmp_path, code="badwrap",
                        fix=[{"run": "tower", "cmd": cmd}])
            at.load_runbook(p)
            p.unlink()


def test_a_wrapper_around_an_allowed_fix_still_loads(tmp_path):
    """Transparent launchers around an allowed fix are fine - and the
    write class is judged by the INNER command, not the wrapper."""
    rb = at.load_runbook(fixbook(
        tmp_path, code="wrapok",
        fix=[{"run": "tower",
              "cmd": ["env", "FOO=1", "timeout", "30",
                      "systemctl", "restart", "x.service"]}]))
    assert rb.fix[0].argv[0] == "env"
    assert at.fix_write_class(rb.fix[0].argv) == "service-op"


def test_fix_failed_escalates_to_robert_by_mailbox(tmp_path):
    """WP3's 'one escalation to Robert': besides the threaded Slack reply,
    a fix_failed mails robert-claude-laptop through the fail-soft mailbox
    road and records the outcome on the ledger row."""
    s = _enabled(st(tmp_path, persist_reads=1))
    books = {"failed_unit": at.load_runbook(fixbook(tmp_path))}
    mails = []
    _run_once(s, [_alert()], books=books,
              fix_cmd=lambda a, t, e=None: {"rc": 3, "out": "boom"},
              mail=lambda settings, to, text, topic:
                  mails.append((to, text, topic)) or True)
    assert mails and mails[0][0] == "robert-claude-laptop"
    assert "fix_failed" in mails[0][1] and "failed_unit" in mails[0][1]
    assert mails[0][2].startswith("alert-triage-fix_failed-")
    assert _last_kind(s, "fix_failed")["escalation"] == "mailed"


def test_verify_watch_fix_failed_also_mails_robert(tmp_path):
    """The same escalation fires when the verify watch - not the executor -
    is what declares fix_failed."""
    s = _enabled(st(tmp_path, persist_reads=1, cooldown_minutes=0))
    books = {"failed_unit": at.load_runbook(fixbook(tmp_path))}

    def ok(a, t, e=None):
        return {"rc": 0, "out": "ok"}

    _run_once(s, [_alert()], books=books, fix_cmd=ok)
    mails = []
    _run_once(s, [_alert()], now=NOW + timedelta(minutes=11), books=books,
              fix_cmd=ok,
              run_cmd=lambda a, t: {"rc": 0, "out": "verify"},
              mail=lambda settings, to, text, topic:
                  mails.append((to, text, topic)) or True)
    assert _last_kind(s, "fix_outcome")["outcome"] == "fix_failed"
    assert _last_kind(s, "fix_outcome")["escalation"] == "mailed"
    assert mails and "still open" in mails[0][1]


def test_escalation_is_fail_soft_without_a_mailbox(tmp_path):
    """No mail seam and no configured hub: the escalation records
    'mail failed' and nothing raises into the pass."""
    s = _enabled(st(tmp_path, persist_reads=1))
    books = {"failed_unit": at.load_runbook(fixbook(tmp_path))}
    _run_once(s, [_alert()], books=books,
              fix_cmd=lambda a, t, e=None: {"rc": 3, "out": "boom"})
    assert _last_kind(s, "fix_failed")["escalation"] in (
        "mail failed", "no mailbox")
