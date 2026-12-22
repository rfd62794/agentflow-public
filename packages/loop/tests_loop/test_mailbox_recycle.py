"""Mailbox_Task_Recycle: mailbox_recycle's restart/is_idle/run plus the
`install-task mailbox` recycle hook - all hermetic: fake seams, a scripted git
and tmp_path configs. Nothing here reaches a real scheduled task or hub."""

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

from agentflow_loop import install_task, mail_beat, mailbox_recycle

NOW = datetime(2026, 10, 10, 12, 0)
DISK = "d" * 40
SERVING = "a" * 40
CALLS = ("stop_task", "start_task", "task_started")


def _git(disk=DISK, behind=3):
    """Scripted `git(repo, *args) -> (code, out)`: HEAD is `disk`, the hub-code
    rev-list count between the served sha and disk is `behind` (0 = fresh)."""
    def git(repo, *args):
        if args == ("rev-parse", "HEAD"):
            return 0, disk
        if args[:2] == ("rev-list", "--count"):
            return 0, str(behind)
        raise AssertionError(f"unexpected git call: {args}")
    return git


def _seams(order, **kw):
    base = dict(
        git=_git(),
        hub_health=lambda url: {"code_commit": SERVING, "idle_s": 120},
        stop_task=lambda name: order.append("stop_task") or True,
        start_task=lambda name: order.append("start_task") or True,
        task_started=lambda name: order.append("task_started") or NOW,
        notify=lambda text, urgent=False, message=None: None,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def _settings(tmp_path):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[mailbox]\nserve_bind = "127.0.0.1"\n', encoding="utf-8")
    return SimpleNamespace(source=cfg, name="test")


# --- restart(): stop, start, confirm - in that order, through seams only ------


def test_restart_stops_then_starts_then_confirms():
    order = []
    assert mailbox_recycle.restart("AgentFlow Mailbox", _seams(order), NOW) is True
    assert order == list(CALLS)


def test_restart_unconfirmed_returns_false():
    order = []
    sm = _seams(order, task_started=lambda name: order.append("task_started") or None)
    assert mailbox_recycle.restart("AgentFlow Mailbox", sm, NOW) is False
    assert order == list(CALLS)


# --- run(): the stale+idle gate, once per disk commit --------------------------


def test_stale_and_idle_recycles_once_per_commit(tmp_path):
    order, state = [], {}
    sm = _seams(order)
    out = mailbox_recycle.run(_settings(tmp_path), state, NOW, sm)
    assert out["recycled"] is True and order == list(CALLS)
    assert state["mailbox_recycle"]["commit"] == DISK
    out = mailbox_recycle.run(_settings(tmp_path), state,
                              NOW + timedelta(minutes=2), sm)
    assert out["recycled"] is False and "already" in out["why"]
    assert order == list(CALLS)                          # still one attempt


def test_stale_but_busy_does_not_recycle(tmp_path):
    order = []
    sm = _seams(order, hub_health=lambda url: {"code_commit": SERVING, "idle_s": 5})
    out = mailbox_recycle.run(_settings(tmp_path), {}, NOW, sm)
    assert out["recycled"] is False and "busy" in out["why"] and order == []


def test_hub_without_idle_s_never_recycled(tmp_path):
    order = []
    sm = _seams(order, hub_health=lambda url: {"code_commit": SERVING})
    out = mailbox_recycle.run(_settings(tmp_path), {}, NOW, sm)
    assert out["recycled"] is False and order == []


def test_fresh_hub_is_left_alone(tmp_path):
    order = []
    sm = _seams(order, git=_git(behind=0))
    out = mailbox_recycle.run(_settings(tmp_path), {}, NOW, sm)
    assert out["recycled"] is False and order == []


def _wedge_state(at=NOW):
    return {"mailbox_manager": {"recycle_requested_at": at.isoformat()}}


def test_wedge_request_on_a_busy_hub_is_not_restarted(tmp_path):
    """A flag set mid-/send must not kill a hub that is serving: idle_s=5."""
    order, state = [], _wedge_state()
    sm = _seams(order, git=_git(behind=0),
                hub_health=lambda url: {"code_commit": DISK, "idle_s": 5})
    out = mailbox_recycle.run(_settings(tmp_path), state, NOW, sm)
    assert out["recycled"] is False and "busy" in out["why"] and order == []
    assert "recycle_consumed_at" not in state["mailbox_manager"]   # still pending


def test_wedge_request_restarts_an_unreachable_hub_once_per_request(tmp_path):
    """/health unreachable ({} - the wedged-hub case) counts as a reason to act:
    restart runs once per request timestamp; a later request is honoured after
    cooldown_s."""
    order, state = [], _wedge_state()
    sm = _seams(order, git=_git(behind=0), hub_health=lambda url: {},
                task_started=lambda name: order.append("task_started")
                or NOW + timedelta(minutes=31))
    out = mailbox_recycle.run(_settings(tmp_path), state, NOW, sm)
    assert out["recycled"] is True and "manager" in out["why"]
    assert order == list(CALLS)
    mgr = state["mailbox_manager"]
    assert mgr["recycle_consumed_at"] == mgr["recycle_requested_at"]
    out = mailbox_recycle.run(_settings(tmp_path), state,
                              NOW + timedelta(minutes=5), sm)
    assert out["recycled"] is False and order == list(CALLS)   # consumed once
    later = NOW + timedelta(minutes=31)
    mgr["recycle_requested_at"] = later.isoformat()
    out = mailbox_recycle.run(_settings(tmp_path), state, later, sm)
    assert out["recycled"] is True and order == 2 * list(CALLS)


def test_wedge_request_idle_hub_is_restarted(tmp_path):
    order = []
    sm = _seams(order, git=_git(behind=0),
                hub_health=lambda url: {"code_commit": DISK, "idle_s": 120})
    out = mailbox_recycle.run(_settings(tmp_path), _wedge_state(), NOW, sm)
    assert out["recycled"] is True and order == list(CALLS)


def test_run_enforces_its_own_cooldown_against_a_fresh_request(tmp_path):
    """A manager that (wrongly) raises a new flag inside run's cooldown_s is not
    obeyed: the recycle's own wedge_at stamp wins."""
    order = []
    state = _wedge_state(NOW + timedelta(minutes=10))
    state["mailbox_recycle"] = {"wedge_at": NOW.isoformat()}
    sm = _seams(order, git=_git(behind=0), hub_health=lambda url: {})
    out = mailbox_recycle.run(_settings(tmp_path), state,
                              NOW + timedelta(minutes=10), sm)
    assert out["recycled"] is False and "cooling" in out["why"] and order == []


def test_an_expired_wedge_request_is_dropped_not_acted_on(tmp_path):
    order, state = [], _wedge_state(NOW - timedelta(hours=3))
    sm = _seams(order, git=_git(behind=0), hub_health=lambda url: {})
    out = mailbox_recycle.run(_settings(tmp_path), state, NOW, sm)
    assert out["recycled"] is False and order == []
    assert state["mailbox_manager"]["recycle_consumed_at"]


def _wired_settings(tmp_path, on=True):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[mailbox]\nserve_bind = "127.0.0.1"\n'
                   + ('[mailbox.manager]\nrecycle = true\n' if on else ""),
                   encoding="utf-8")
    sd = tmp_path / "state"
    sd.mkdir()
    (sd / mail_beat.HEALTH_FILE).write_text(
        json.dumps({"failing_rounds": 4, "last_ok": NOW.isoformat()}), "utf-8")
    return SimpleNamespace(source=cfg, name="test", state_dir=sd)


def test_one_tick_observes_real_state_requests_and_recycles(tmp_path, monkeypatch):
    """The liveness wiring: observe(real state) -> recycle_request -> run, with
    the idle guard, all on the persisted state dict - only when
    [mailbox.manager] recycle = true."""
    monkeypatch.setattr(mailbox_recycle.mailbox_relay, "open_relay",
                        lambda block: None)
    order, state = [], {}
    sm = _seams(order, git=_git(behind=0),
                hub_health=lambda url: {"code_commit": DISK, "idle_s": 120})
    st = _wired_settings(tmp_path)
    out = mailbox_recycle.run(st, state, NOW, sm)
    assert out["recycled"] is True and order == list(CALLS)
    assert state["mailbox_manager"]["recycle_requested_at"]
    assert state["mailbox_recycle"]["wedge_at"]
    out = mailbox_recycle.run(st, state, NOW + timedelta(minutes=1), sm)
    assert out["recycled"] is False and order == list(CALLS)   # once


def test_wiring_is_inert_unless_the_recycle_flag_is_set(tmp_path, monkeypatch):
    monkeypatch.setattr(mailbox_recycle.mailbox_relay, "open_relay",
                        lambda block: None)
    order, state = [], {}
    sm = _seams(order, git=_git(behind=0), hub_health=lambda url: {})
    out = mailbox_recycle.run(_wired_settings(tmp_path, on=False), state, NOW, sm)
    assert out["recycled"] is False and order == [] and "mailbox_manager" not in state


def test_no_manager_request_means_the_normal_gate_only(tmp_path):
    order = []
    sm = _seams(order, git=_git(behind=0))
    out = mailbox_recycle.run(_settings(tmp_path), {}, NOW, sm)
    assert out["recycled"] is False and order == []


def test_unconfirmed_restart_notifies_once(tmp_path):
    order, seen, state = [], [], {}
    sm = _seams(order,
                task_started=lambda name: order.append("task_started") or None,
                notify=lambda text, urgent=False, message=None: seen.append(message))
    out = mailbox_recycle.run(_settings(tmp_path), state, NOW, sm)
    assert out["recycled"] is False and "unconfirmed" in out["why"]
    assert len(seen) == 1 and seen[0].category == "alert"
    mailbox_recycle.run(_settings(tmp_path), state, NOW + timedelta(minutes=2), sm)
    assert len(seen) == 1 and order == list(CALLS)       # same commit: no retry


# --- install-task mailbox: register, then recycle through the injected seams ---


def test_install_task_mailbox_recycles_and_other_tasks_do_not(tmp_path, monkeypatch,
                                                              capsys):
    from agentflow_loop import doctor
    monkeypatch.setattr(doctor, "checks", lambda settings: [(True, "state dir: ok")])
    ran = []
    monkeypatch.setattr(install_task.subprocess, "run",
                        lambda *a, **k: ran.append(a) or SimpleNamespace(
                            returncode=0, stdout="", stderr=""))
    order, st = [], SimpleNamespace(tick_minutes=30, name="test")
    sm = _seams(order, task_started=lambda name: order.append("task_started")
                                    or datetime.now())
    assert install_task.main(st, "mailbox", seams=sm) == 0
    assert ran and "Register-ScheduledTask" in str(ran[0])
    assert order == list(CALLS)
    assert f"recycled: {install_task.SERVERS['mailbox'][0]}" in capsys.readouterr().out
    order.clear()
    assert install_task.main(st, "chat", seams=_seams(order)) == 0
    assert order == []                                   # chat is never recycled
    assert install_task.main(st, "mailbox", seams=_seams(order), recycle=False) == 0
    assert order == []                                   # --no-recycle skips it
