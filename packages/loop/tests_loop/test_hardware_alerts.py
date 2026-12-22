"""`agentflow hardware-alerts`: the debounce, the 24 h mail rule, the
opt-in rest policy and the dispatch cap - all on synthetic ledger rows
(Hardware_Health_Alerts_And_Rest_Directive).

Same seams-namespace style as test_hardware_health: a fake settings
SimpleNamespace under tmp_path, rows appended through ledgers.append, and
the mail/power doors behind evaluate's seams. Nothing reads the host."""

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

from agentflow_loop import hardware_alerts, ledgers, power

NOW = datetime(2026, 10, 12, 12, 0, 0)


def st(tmp_path, hardware=None, **kw):
    base = dict(state_dir=tmp_path, name="testinstall",
                limits=SimpleNamespace(max_concurrent_agents=4),
                hardware=dict(hardware or {}), power={}, approvers=(),
                workspace=tmp_path)
    base.update(kw)
    return SimpleNamespace(**base)


def profile(**kw):
    base = dict(rest_power_mode="low", rest_cooldown_minutes=20,
                auto_rest=False, quiet_hours="",
                max_concurrent_agents=None, thermal_hot_sustain_minutes=5)
    base.update(kw)
    return SimpleNamespace(**base)


def _mail(sent):
    def _send(settings, to, text, topic):
        sent.append({"to": to, "text": text, "topic": topic})
        return True
    return _send


def seams(sent=None, prof=None, **kw):
    base = dict(
        assess=None,                       # the real hardware_health.assess
        profile=(lambda s, prof=prof: prof) if prof is not None else None,
        send_mail=_mail(sent) if sent is not None
        else (lambda s, to, text, topic: True),
        set_power=None,                    # the real power.set_checked
        power_raw=None, power_current=None,
        overseer_actor=None,
        game_active=lambda s: (False, "test: no game"),  # never probe the host
    )
    base.update(kw)
    return SimpleNamespace(**base)


def row(**kw):
    """A healthy synthetic sample; kwargs override the healthy defaults."""
    base = {"zones_c": {"zone0": 60.0}, "cpu_perf_pct": 100.0,
            "cpu_load_pct": 20.0,
            "disks": [{"name": "disk0", "health": "Healthy"}],
            "volumes": [{"drive": "C:", "free_gb": 200.0}],
            "unexpected_or_power_cut_7d": 0, "events_7d": {},
            "fans": 3, "uptime_h": 24.0}
    base.update(kw)
    return base


def write(tmp_path, rec, ts):
    ledgers.append(tmp_path, "hardware-health", rec, now=ts)


def power_rec(tmp_path):
    try:
        return json.loads((tmp_path / "power.json").read_text())
    except OSError:
        return None


# --- debounce + the 24 h mail rule -----------------------------------------


def test_debounce_two_consecutive_samples_before_alert(tmp_path):
    s = st(tmp_path)
    sent = []
    sm = seams(sent)
    write(tmp_path, row(zones_c={"zone0": 95.0}), NOW)
    out = hardware_alerts.evaluate(s, NOW, seams=sm)
    assert sent == [] and out["mailed"] == []     # one fail row is not an alert
    assert out["action"] is None
    write(tmp_path, row(zones_c={"zone0": 96.0}), NOW + timedelta(hours=1))
    out = hardware_alerts.evaluate(s, NOW + timedelta(hours=1), seams=sm)
    assert {m["to"] for m in sent} == {"robert-claude-laptop", "all"}
    assert all(m["topic"] == "hardware-testinstall-thermal_zones"
               for m in sent)
    assert all(m["text"].startswith("hardware fail thermal_zones: ")
               for m in sent)
    assert out["mailed"] == ["thermal_zones"]
    finding = next(f for f in out["findings"]
                   if f["id"] == "thermal_zones")
    assert finding["held"] is True and finding["severity"] == "fail"


def test_alert_mails_once_per_finding_per_24h(tmp_path):
    s = st(tmp_path)
    sent = []
    sm = seams(sent)
    t = NOW
    for i in range(2):                                  # hold the finding
        write(tmp_path, row(zones_c={"zone0": 95.0}), t + timedelta(hours=i))
        hardware_alerts.evaluate(s, t + timedelta(hours=i), seams=sm)
    assert len(sent) == 2                               # one alert, 2 actors
    for i in range(2):                                  # clear it
        write(tmp_path, row(), t + timedelta(hours=2 + i))
        hardware_alerts.evaluate(s, t + timedelta(hours=2 + i), seams=sm)
    for i in range(2):                                  # re-hold inside 24 h
        write(tmp_path, row(zones_c={"zone0": 95.0}),
              t + timedelta(hours=4 + i))
        out = hardware_alerts.evaluate(s, t + timedelta(hours=4 + i),
                                       seams=sm)
    assert out["lines"]                  # the re-hold is still reported...
    assert len(sent) == 2                # ...but not re-mailed inside 24 h
    for i in range(2):                                  # clear again
        write(tmp_path, row(), t + timedelta(hours=6 + i))
        hardware_alerts.evaluate(s, t + timedelta(hours=6 + i), seams=sm)
    t2 = t + timedelta(hours=30)                        # past the 24 h stamp
    for i in range(2):
        write(tmp_path, row(zones_c={"zone0": 95.0}), t2 + timedelta(hours=i))
        out = hardware_alerts.evaluate(s, t2 + timedelta(hours=i), seams=sm)
    assert len(sent) == 4                               # a fresh alert mails


def test_clear_after_two_clean_samples(tmp_path):
    s = st(tmp_path)
    sent = []
    sm = seams(sent)
    for i in range(2):
        write(tmp_path, row(zones_c={"zone0": 95.0}), NOW + timedelta(hours=i))
        hardware_alerts.evaluate(s, NOW + timedelta(hours=i), seams=sm)
    write(tmp_path, row(), NOW + timedelta(hours=2))    # one clean: still held
    out = hardware_alerts.evaluate(s, NOW + timedelta(hours=2), seams=sm)
    assert hardware_alerts.hardware_lines(s, NOW) != []
    write(tmp_path, row(), NOW + timedelta(hours=3))    # two clean: clears
    out = hardware_alerts.evaluate(s, NOW + timedelta(hours=3), seams=sm)
    assert any(l.startswith("hardware ok thermal_zones") for l in out["lines"])
    assert hardware_alerts.hardware_lines(s, NOW + timedelta(hours=3)) == []


def test_the_mail_line_is_the_health_line_and_counts_only(tmp_path):
    s = st(tmp_path)
    sent = []
    sm = seams(sent)
    for i in range(2):
        write(tmp_path, row(volumes=[{"drive": "C:", "free_gb": 8.0}]),
              NOW + timedelta(hours=i))
        hardware_alerts.evaluate(s, NOW + timedelta(hours=i), seams=sm)
    lines = hardware_alerts.hardware_lines(s, NOW)
    assert lines == [m["text"] for m in sent[:1]]       # same line everywhere
    text = sent[0]["text"]
    assert "8 GB free" in text                          # counts only...
    assert "EventID" not in text and "{" not in text    # ...never raw event text


# --- the rest policy ---------------------------------------------------------


def _fail_rows(tmp_path, s, sm, n=2, at=NOW):
    """Write n free_gb-fail samples, evaluating each; return the last pass's
    result (the second fail is the one that holds and decides the action)."""
    out = None
    for i in range(n):
        write(tmp_path, row(volumes=[{"drive": "C:", "free_gb": 8.0}]),
              at + timedelta(hours=i))
        out = hardware_alerts.evaluate(s, at + timedelta(hours=i), seams=sm)
    return out


def test_rest_policy_is_off_by_default(tmp_path):
    s = st(tmp_path)
    out = _fail_rows(tmp_path, s, seams())
    assert out["action"]["status"] == "skipped"
    assert power_rec(tmp_path) is None                  # nothing was written
    assert power.current(s, NOW) == "normal"


def _rest_settings(tmp_path, **hw):
    rest = {"enabled": True}
    rest.update(hw)
    return st(tmp_path, hardware={"rest": rest},
              power={"setters": ["test-overseer"]})


def _rest_seams(sent=None, prof=None):
    return seams(sent, prof or profile(),
                 overseer_actor=lambda s: "test-overseer")


def test_enabled_rest_asks_low_for_rest_hours(tmp_path):
    s = _rest_settings(tmp_path, rest_hours=2)
    sm = _rest_seams()
    out = _fail_rows(tmp_path, s, sm)
    assert out["action"]["status"] == "set"
    assert out["action"]["mode"] == "low"
    assert out["action"]["for_hours"] == 2
    rec = power_rec(tmp_path)
    assert rec["mode"] == "low" and rec["set_by"] == "hardware-alerts"
    assert rec["set_by_actor"] == "test-overseer"
    until = datetime.fromisoformat(rec["until"])
    assert until > NOW                                  # ~now + 2h
    assert power.current(s, NOW) == "low"
    # a second pass over the same held fail while the rest is still live
    # holds - no rewrite
    out2 = hardware_alerts.evaluate(s, NOW + timedelta(hours=1),
                                    seams=_rest_seams())
    assert out2["action"]["status"] == "holding"


def test_rest_never_overrides_a_manual_power_setting(tmp_path):
    s = _rest_settings(tmp_path)
    power.set_mode(s, "full", set_by="cli",
                   set_by_actor="robert-claude-tower", now=NOW)
    sm = _rest_seams()
    out = _fail_rows(tmp_path, s, sm)
    assert out["action"]["status"] == "skipped"
    assert "manual" in out["action"]["why"]
    rec = power_rec(tmp_path)                           # untouched
    assert rec["mode"] == "full" and rec["set_by"] == "cli"


def test_rest_never_fights_gaming_mode(tmp_path):
    s = _rest_settings(tmp_path)
    power.set_mode(s, "gaming", set_by="auto-detect", now=NOW)
    sm = _rest_seams()
    out = _fail_rows(tmp_path, s, sm)
    assert out["action"]["status"] == "skipped"
    assert "gaming" in out["action"]["why"]
    rec = power_rec(tmp_path)
    assert rec["mode"] == "gaming"                      # never raised, never moved


def test_rest_refused_when_the_actor_lacks_authority(tmp_path):
    s = st(tmp_path, hardware={"rest": {"enabled": True}})
    out = _fail_rows(tmp_path, s, seams(prof=profile()))
    assert out["action"]["status"] == "skipped"
    assert power_rec(tmp_path) is None


def test_resolved_paused_mode_is_never_set(tmp_path):
    s = _rest_settings(tmp_path)
    sm = _rest_seams(prof=profile(rest_power_mode="paused"))
    out = _fail_rows(tmp_path, s, sm)
    assert out["action"]["status"] == "skipped"
    assert "paused" in out["action"]["why"]
    assert power_rec(tmp_path) is None


def test_warn_only_caps_agents_to_half(tmp_path):
    s = _rest_settings(tmp_path)
    sm = _rest_seams()
    for i in range(2):                                   # held warn, no fail
        write(tmp_path, row(zones_c={"zone0": 85.0}),
              NOW + timedelta(hours=i))
        out = hardware_alerts.evaluate(s, NOW + timedelta(hours=i), seams=sm)
    assert out["action"]["kind"] == "cap_agents"
    assert out["action"]["limit"] == 2
    assert hardware_alerts.agent_cap(s, NOW) == 2
    assert power_rec(tmp_path) is None                   # a warn never rests


# --- the quiet window + the cap ------------------------------------------------


def test_agent_cap_is_the_configured_limit_when_off(tmp_path):
    s = st(tmp_path)
    assert hardware_alerts.agent_cap(s, NOW) == 4


def test_quiet_window_pins_agent_slots_to_one_wrapping_midnight(tmp_path):
    s = _rest_settings(tmp_path, quiet_hours="22:00-07:00")
    write(tmp_path, row(), NOW)
    hardware_alerts.evaluate(s, NOW, seams=_rest_seams())
    inside = datetime(2026, 10, 12, 23, 30)
    before_dawn = datetime(2026, 10, 13, 3, 0)
    daytime = datetime(2026, 10, 13, 12, 0)
    assert hardware_alerts.agent_cap(s, inside) == 1
    assert hardware_alerts.agent_cap(s, before_dawn) == 1
    assert hardware_alerts.agent_cap(s, daytime) == 4


def test_profile_quiet_hours_and_agent_cap_apply_when_rest_is_enabled(tmp_path):
    s = st(tmp_path, hardware={"device_class": "laptop",
                               "rest": {"enabled": True}})
    write(tmp_path, row(), NOW)
    hardware_alerts.evaluate(s, NOW, seams=seams(prof=profile(
        quiet_hours="22:00-07:00", max_concurrent_agents=2)))
    # the seam resolves the profile only for evaluate; agent_cap re-resolves
    # from the install config - a laptop profile carries cap 2 + the window
    inside = datetime(2026, 10, 12, 23, 30)
    daytime = datetime(2026, 10, 13, 12, 0)
    assert hardware_alerts.agent_cap(s, inside) == 1
    assert hardware_alerts.agent_cap(s, daytime) == 2   # profile cap beats 4


# --- history -------------------------------------------------------------------


def test_history_trends_one_line_per_day(tmp_path):
    s = st(tmp_path)
    days = [NOW - timedelta(days=2), NOW - timedelta(days=1), NOW]
    temps = [70.0, 82.0, 91.0]
    for i, day in enumerate(days):
        write(tmp_path, row(zones_c={"zone0": temps[i]},
                            cpu_perf_pct=100.0 - i * 10,
                            volumes=[{"drive": "C:",
                                      "free_gb": 30.0 - i * 5}],
                            unexpected_or_power_cut_7d=i), day)
    lines = hardware_alerts.history_lines(s, days=3, now=NOW)
    assert len(lines) == 3
    last = lines[-1]
    assert "max_zone 91" in last and "min_cpu 80" in last
    assert "free_gb 20" in last and "shutdowns 2" in last
    older = hardware_alerts.history_lines(s, days=1, now=NOW)
    assert len(older) == 1


# --- hostile + missing data --------------------------------------------------


def test_missing_ledger_and_state_is_no_alert_no_action(tmp_path):
    s = st(tmp_path)
    out = hardware_alerts.evaluate(s, NOW, seams=seams())
    assert out == {"findings": [], "action": None, "lines": [],
                   "mailed": []}
    assert hardware_alerts.hardware_lines(s, NOW) == []
    assert hardware_alerts.agent_cap(s, NOW) == 4


def test_garbage_rows_and_state_never_alert_or_rest(tmp_path):
    s = _rest_settings(tmp_path)
    sent = []
    sm = _rest_seams(sent)
    (tmp_path / "hardware-alerts.json").write_text("not json {")
    for i in range(3):                                   # empty rows assess ok
        write(tmp_path, {}, NOW + timedelta(hours=i))
        out = hardware_alerts.evaluate(s, NOW + timedelta(hours=i), seams=sm)
    assert sent == [] and out["mailed"] == []
    assert power_rec(tmp_path) is None
    assert all(f["severity"] == "ok" for f in out["findings"])


def test_a_game_during_a_rest_releases_the_record(tmp_path):
    s = _rest_settings(tmp_path)
    out = _fail_rows(tmp_path, s, _rest_seams())
    assert out["action"]["status"] == "set"
    assert power_rec(tmp_path)["set_by"] == "hardware-alerts"
    # a game starts while the rest record is live: the record is released
    # through the public setter so auto_game_step's manual guard passes
    sm = _rest_seams()
    sm.game_active = lambda st_: (True, "process testgame.exe")
    out = hardware_alerts.evaluate(s, NOW + timedelta(hours=1), seams=sm)
    assert out["action"]["kind"] == "rest_release"
    assert out["action"]["status"] == "released"
    assert power_rec(tmp_path) is None
    state = {}
    t = NOW + timedelta(hours=1)
    power.auto_game_step(s, state, True, "testgame.exe", now=t)
    power.auto_game_step(s, state, True, "testgame.exe",
                         now=t + timedelta(seconds=61))
    assert power.current(s, t + timedelta(minutes=2)) == "gaming"


def test_a_detected_game_stands_down_a_pending_rest(tmp_path):
    s = _rest_settings(tmp_path)
    sm = _rest_seams()
    sm.game_active = lambda st_: (True, "fullscreen (QUNS=1)")
    out = _fail_rows(tmp_path, s, sm)
    assert out["action"]["status"] == "skipped"
    assert "game" in out["action"]["why"]
    assert power_rec(tmp_path) is None


def test_free_gb_on_a_data_volume_never_rests(tmp_path):
    s = _rest_settings(tmp_path)
    sm = _rest_seams()
    out = None
    for i in range(2):                        # D: under the fail line, C: fine
        write(tmp_path, row(volumes=[{"drive": "C:", "free_gb": 200.0},
                                     {"drive": "D:", "free_gb": 8.0}]),
              NOW + timedelta(hours=i))
        out = hardware_alerts.evaluate(s, NOW + timedelta(hours=i), seams=sm)
    assert out["action"] is None              # no rest write for a data drive
    assert power_rec(tmp_path) is None
    finding = next(f for f in out["findings"] if f["id"] == "free_gb")
    assert finding["held"] is True            # it still alerts, just no pause


def test_a_failed_mail_is_not_stamped_sent(tmp_path):
    s = st(tmp_path)
    calls = []
    sm = seams()
    sm.send_mail = lambda s_, to, text, topic: calls.append(to) or False
    for i in range(2):
        write(tmp_path, row(zones_c={"zone0": 95.0}), NOW + timedelta(hours=i))
        out = hardware_alerts.evaluate(s, NOW + timedelta(hours=i), seams=sm)
    assert calls and out["mailed"] == []
    findings = json.loads(
        (tmp_path / "hardware-alerts.json").read_text())["findings"]
    assert findings["thermal_zones"]["sent_at"] == ""


def test_privileged_mail_uses_index_labels_never_raw_disk_ids(tmp_path):
    s = st(tmp_path)
    sent = []
    sm = seams(sent)
    write(tmp_path, row(), NOW)
    hardware_alerts.evaluate(s, NOW, seams=sm)
    for h in (1, 2):                          # two writes = the held finding
        (tmp_path / "hardware-privileged.json").write_text(json.dumps({
            "v": 1, "at": (NOW + timedelta(hours=h)).isoformat(),
            "disks": [{"id": "PHYSICALDRIVE1-SN-WD-WCC7K3XX91",
                       "health": "Fail"}]}))
        hardware_alerts.evaluate(s, NOW + timedelta(hours=h), seams=sm)
    assert sent
    assert all("PHYSICALDRIVE1" not in m["text"] for m in sent)
    assert "disk0:" in sent[0]["text"]


def test_the_privileged_file_folds_as_its_own_finding(tmp_path):
    s = st(tmp_path)
    sent = []
    sm = seams(sent)
    write(tmp_path, row(), NOW)
    hardware_alerts.evaluate(s, NOW, seams=sm)
    (tmp_path / "hardware-privileged.json").write_text(json.dumps({
        "v": 1, "at": NOW.isoformat(),
        "disks": [{"id": "disk0", "media": "SSD", "health": "Warning",
                   "temp_c": 55, "wear_pct": 82}]}))
    hardware_alerts.evaluate(s, NOW + timedelta(hours=1), seams=sm)
    assert sent == []                                    # one write: streak 1
    (tmp_path / "hardware-privileged.json").write_text(json.dumps({
        "v": 1, "at": (NOW + timedelta(hours=1)).isoformat(),
        "disks": [{"id": "disk0", "media": "SSD", "health": "Warning",
                   "temp_c": 55, "wear_pct": 82}]}))
    hardware_alerts.evaluate(s, NOW + timedelta(hours=2), seams=sm)
    assert {m["to"] for m in sent} == {"robert-claude-laptop", "all"}
    assert sent[0]["topic"] == "hardware-testinstall-disk_privileged"
    assert "wear 82%" in sent[0]["text"]
