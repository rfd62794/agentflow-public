"""disk_guard: the [janitor.disk] admission gate, its critical-tier mail and
the opt-in auto_pause (Disk_Admission_Guard_Directive). Fake free readers,
tmp state dirs and seam fakes throughout - never a real volume read, a real
mailbox send or a real power write.
"""

import json
import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from agentflow_loop import disk_guard, verify, verify_recipe

NOW = datetime(2026, 10, 13, 12, 0, 0, tzinfo=timezone.utc)
DISK = {"guard": True, "ok_gb": 20, "aggressive_gb": 15, "critical_gb": 10}


def settings(tmp_path, **disk):
    cfg = dict(DISK)
    cfg.update(disk)
    return SimpleNamespace(state_dir=tmp_path / "sd", name="test-install",
                           approvers=(), power={}, janitor={"disk": cfg})


def paused_from(tmp_path, mode="low"):
    p = tmp_path / "sd" / "janitor" / "disk_paused_from.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"mode": mode, "at": NOW.isoformat()}),
                 encoding="utf-8")
    return p


def pause_seams(tmp_path, free, *, may=True, power_rec=None, current="normal"):
    calls, mails = [], []

    def set_power(settings, mode, for_=None, *, actor="", reason="", now=None):
        calls.append((mode, actor, reason))
        return {"mode": mode}

    sm = SimpleNamespace(
        disk_free_gb=lambda _v: free,
        may_set_power=lambda s, actor: may,
        set_power=set_power,
        power_raw=lambda s, now=None: power_rec,
        power_current=lambda s, now=None: current,
        send_mail=lambda s, to, text, topic: mails.append((to, text)) or True)
    return sm, calls, mails


# --- admit() ------------------------------------------------------------------


def test_admit_is_silent_at_ok(tmp_path):
    ok, why = disk_guard.admit(settings(tmp_path), "venv",
                               free_reader=lambda _v: 25.0, now=NOW)
    assert (ok, why) == (True, "")


def test_admit_still_admits_at_15_gb_housekeeping(tmp_path):
    ok, _why = disk_guard.admit(settings(tmp_path), "worktree",
                                free_reader=lambda _v: 15.0, now=NOW)
    assert ok is True


def test_admit_names_the_free_space_at_aggressive(tmp_path):
    ok, why = disk_guard.admit(settings(tmp_path), "venv",
                               free_reader=lambda _v: 12.0, now=NOW)
    assert (ok, why) == (True, "low disk: 12.0 GB free")


def test_admit_refuses_only_at_critical_with_an_actionable_why(tmp_path):
    ok, why = disk_guard.admit(settings(tmp_path), "venv",
                               free_reader=lambda _v: 9.9, now=NOW)
    assert ok is False
    assert why == ("refused: C: has 9.9 GB free (floor 10 GB); "
                   "run: agentflow janitor --kind disk_pressure")


def test_guard_off_admits_even_at_critical(tmp_path):
    ok, why = disk_guard.admit(settings(tmp_path, guard=False), "venv",
                               free_reader=lambda _v: 1.0, now=NOW)
    assert (ok, why) == (True, "disk guard off")


def test_an_unreadable_reading_admits_and_logs_one_errors_line(tmp_path, caplog):
    def broken(_v):
        raise OSError("wmi gone")
    with caplog.at_level(logging.WARNING, logger="agentflow_loop.disk_guard"):
        ok, why = disk_guard.admit(settings(tmp_path), "venv",
                                   free_reader=broken, now=NOW)
    assert ok is True and "unreadable" in why
    assert sum("unreadable" in r.message for r in caplog.records) == 1


# --- alert() -------------------------------------------------------------------


def test_alert_mails_once_then_is_suppressed_inside_the_cooldown(tmp_path):
    sent = []
    sm = SimpleNamespace(
        send_mail=lambda s, to, text, topic: sent.append((to, text)) or True)
    disk_guard.alert(settings(tmp_path), "critical", 9.9, NOW, sm)
    disk_guard.alert(settings(tmp_path), "critical", 9.8,
                     NOW + timedelta(minutes=30), sm)
    assert sent == [("all",
                     "disk critical: C: 9.9 GB free; guard refusing new "
                     "worktrees/venvs/uploads")]
    disk_guard.alert(settings(tmp_path), "critical", 9.7,
                     NOW + timedelta(minutes=61), sm)
    assert len(sent) == 2


def test_alert_is_silent_below_critical(tmp_path):
    sent = []
    sm = SimpleNamespace(send_mail=lambda *a: sent.append(a) or True)
    for tier in ("ok", "housekeeping", "aggressive"):
        disk_guard.alert(settings(tmp_path), tier, 12.0, NOW, sm)
    assert sent == []


def test_alert_can_be_configured_off(tmp_path):
    sent = []
    sm = SimpleNamespace(send_mail=lambda *a: sent.append(a) or True)
    disk_guard.alert(settings(tmp_path, alert=False), "critical", 9.9, NOW, sm)
    assert sent == []


def test_alert_is_inert_without_a_send_mail_seam(tmp_path):
    """Absent means inert - no probe, no cooldown file."""
    disk_guard.alert(settings(tmp_path), "critical", 9.9, NOW, SimpleNamespace())
    assert not (tmp_path / "sd" / "janitor" / "disk_alert.json").exists()


# --- maybe_pause() -------------------------------------------------------------


def test_maybe_pause_pauses_at_critical_only_when_delegated(tmp_path):
    st = settings(tmp_path, auto_pause=True)
    sm, calls, mails = pause_seams(tmp_path, 5.0)
    disk_guard.maybe_pause(st, NOW, sm)
    assert calls == [("paused", "disk-guard", "disk critical: 5.0 GB free")]
    assert mails == []
    rec = json.loads(
        (tmp_path / "sd" / "janitor" / "disk_paused_from.json").read_text())
    assert rec["mode"] == "normal"


def test_maybe_pause_mails_instead_when_may_set_power_refuses(tmp_path):
    st = settings(tmp_path, auto_pause=True)
    sm, calls, mails = pause_seams(tmp_path, 5.0, may=False)
    disk_guard.maybe_pause(st, NOW, sm)
    disk_guard.maybe_pause(st, NOW, sm)
    assert calls == []
    assert len(mails) == 1 and "[power] setters" in mails[0][1]
    assert not (tmp_path / "sd" / "janitor" / "disk_paused_from.json").exists()


def test_auto_pause_off_is_a_no_op_at_critical(tmp_path):
    sm, calls, mails = pause_seams(tmp_path, 5.0)
    disk_guard.maybe_pause(settings(tmp_path), NOW, sm)
    assert calls == [] and mails == []


def test_an_already_paused_mode_is_never_re_recorded(tmp_path):
    """A live paused record - ours or a human's - is left alone, marker unstored."""
    sm, calls, mails = pause_seams(
        tmp_path, 5.0,
        power_rec={"mode": "paused", "set_by": "cli"}, current="paused")
    disk_guard.maybe_pause(settings(tmp_path, auto_pause=True), NOW, sm)
    assert calls == []
    assert not (tmp_path / "sd" / "janitor" / "disk_paused_from.json").exists()


def test_restore_only_when_still_paused_by_disk_guard(tmp_path):
    st = settings(tmp_path, auto_pause=True)
    marker = paused_from(tmp_path, "low")
    sm, calls, mails = pause_seams(
        tmp_path, 30.0, current="paused",
        power_rec={"mode": "paused", "set_by": "mcp:disk-guard"})
    disk_guard.maybe_pause(st, NOW, sm)
    assert calls == [("low", "disk-guard",
                      "disk-guard: tier ok - restoring low")]
    assert json.loads(marker.read_text()) == {}


def test_no_restore_before_the_tier_returns_to_ok(tmp_path):
    marker = paused_from(tmp_path, "low")
    sm, calls, mails = pause_seams(
        tmp_path, 12.0, current="paused",
        power_rec={"mode": "paused", "set_by": "mcp:disk-guard"})
    disk_guard.maybe_pause(settings(tmp_path, auto_pause=True), NOW, sm)
    assert calls == []
    assert json.loads(marker.read_text())["mode"] == "low"


def test_a_human_set_paused_record_is_never_overwritten(tmp_path):
    """The paused record is someone else's: the marker is stale, drop it and
    leave the human's mode exactly as it stands."""
    marker = paused_from(tmp_path, "low")
    sm, calls, mails = pause_seams(
        tmp_path, 30.0, current="paused",
        power_rec={"mode": "paused", "set_by": "mcp:robert-claude-laptop"})
    disk_guard.maybe_pause(settings(tmp_path, auto_pause=True), NOW, sm)
    assert calls == []
    assert json.loads(marker.read_text()) == {}


def test_a_mode_set_after_our_pause_survives_recovery(tmp_path):
    """Current mode is a human's write (not our paused record): never touched."""
    marker = paused_from(tmp_path, "low")
    sm, calls, mails = pause_seams(
        tmp_path, 30.0, current="gaming",
        power_rec={"mode": "gaming", "set_by": "auto-detect"})
    disk_guard.maybe_pause(settings(tmp_path, auto_pause=True), NOW, sm)
    assert calls == []
    assert json.loads(marker.read_text()) == {}


def test_maybe_pause_is_inert_without_a_volume_reader(tmp_path):
    sm, calls, mails = pause_seams(tmp_path, 5.0)
    del sm.disk_free_gb
    disk_guard.maybe_pause(settings(tmp_path, auto_pause=True), NOW, sm)
    assert calls == [] and mails == []


# --- the verify_recipe call site -------------------------------------------------


def test_run_recipe_refusal_is_a_stage_failure_not_a_crash(tmp_path, monkeypatch):
    from agentflow_loop import config as loop_config
    monkeypatch.setattr(loop_config, "load",
                        lambda *a, **k: settings(tmp_path))
    monkeypatch.setattr(disk_guard, "_read_volumes", lambda _v: 3.1)
    rep = verify.Report(branch="b")
    recipe = verify_recipe.Recipe(setup=["uv sync --frozen"], build=[],
                                  test=["uv run pytest -q"])
    ran = []
    code = verify_recipe._run_recipe(
        SimpleNamespace(run=lambda *a, **k: ran.append(a) or (0, "")),
        recipe, tmp_path, 60, rep)
    assert code == 1 and ran == []                    # no setup command ran
    assert rep.steps == [{"name": "setup 0", "command": "disk-guard admit",
                          "code": 1, "seconds": 0.0}]
    assert rep.reasons == ["step 'setup 0' exited 1: refused: C: has 3.1 GB "
                           "free (floor 10 GB); run: agentflow janitor "
                           "--kind disk_pressure"]


def test_run_recipe_runs_setup_when_the_guard_admits(tmp_path, monkeypatch):
    from agentflow_loop import config as loop_config
    monkeypatch.setattr(loop_config, "load",
                        lambda *a, **k: settings(tmp_path))
    monkeypatch.setattr(disk_guard, "_read_volumes", lambda _v: 50.0)
    rep = verify.Report(branch="b")
    recipe = verify_recipe.Recipe(setup=["uv sync --frozen"], build=[],
                                  test=["echo ok"])
    code = verify_recipe._run_recipe(
        SimpleNamespace(run=lambda *a, **k: (0, "")), recipe, tmp_path, 60, rep)
    assert code == 0 and rep.reasons == []
    assert [s["name"] for s in rep.steps] == ["setup 1", "test 1"]
