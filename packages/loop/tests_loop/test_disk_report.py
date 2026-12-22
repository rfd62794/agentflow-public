"""disk_report: the daily disk report's pure-ish half
(Disk_Report_Doctor_Directive).

Fake volumes, fake sizes and tmp_path state dirs throughout - never a real
volume read, a real directory walk of the machine, a real `uv` call or a
real mailbox send.
"""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import disk_report as dr
from agentflow_loop import disk_report_io, ledgers

NOW = datetime(2026, 10, 14, 12, 0, 0, tzinfo=timezone.utc)
DISK = {"ok_gb": 20, "aggressive_gb": 15, "critical_gb": 10}
GB = 1024 ** 3


def settings(tmp_path, **disk):
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    cfg = dict(DISK)
    cfg.update(disk)
    return SimpleNamespace(state_dir=tmp_path / "sd", workspace=ws,
                           janitor={"disk": cfg})


def seams(tmp_path, *, free=42.0, sizes=None, run=None):
    sizes = sizes or {}
    return SimpleNamespace(
        read_volumes=lambda: [{"drive": "C:", "free_gb": free},
                              {"drive": "D:", "free_gb": 500.0}],
        dir_size=lambda p: {"bytes": int(sizes.get(Path(p).name, 0)),
                            "truncated": False},
        jsonl_bytes=lambda p: {"bytes": int(sizes.get("*.jsonl", 0)),
                               "truncated": False},
        run=run or (lambda argv, timeout=None: SimpleNamespace(
            returncode=0, stdout=str(tmp_path / "uvcache"))),
        temp_root=lambda: tmp_path / "temp",
        venv_report=lambda root: None,
        worktrees_root=lambda s: tmp_path / ".worktrees")


def ledger_rows(tmp_path):
    recs, bad = ledgers.read(tmp_path / "sd", "disk-report")
    assert bad == 0
    return recs


def synth_row(day_offset, free_gb, critical_gb=10.0):
    return {"ts": (NOW - timedelta(days=day_offset)).isoformat(),
            "free_gb": free_gb, "critical_gb": critical_gb}


# --- the registry row -------------------------------------------------------------


def test_the_ledger_is_registered_with_30_day_retention():
    entry = ledgers.ledger("disk-report")
    assert entry.relpath == "disk-report.jsonl"
    assert entry.schema_version == 1 and entry.retention_days == 30
    assert entry.owner_module == "agentflow_loop.disk_report"


# --- sample() ---------------------------------------------------------------------


def test_sample_mines_the_configured_volume_and_tier(tmp_path):
    row = dr.sample(settings(tmp_path), seams(tmp_path, free=12.0), NOW)
    assert row["volume"] == "C:" and row["free_gb"] == 12.0
    assert row["tier"] == "aggressive"
    assert row["critical_gb"] == 10.0
    assert row["volumes"] == [{"drive": "C:", "free_gb": 12.0},
                              {"drive": "D:", "free_gb": 500.0}]
    assert row["last_janitor"] is None            # no janitor record yet


def test_sample_is_fail_soft_on_a_dead_reader(tmp_path):
    sm = seams(tmp_path)
    sm.read_volumes = lambda: (_ for _ in ()).throw(OSError("wmi gone"))
    row = dr.sample(settings(tmp_path), sm, NOW)
    assert row["free_gb"] is None and row["tier"] == "ok"
    assert row["volumes"] is None


# --- maybe_sample: the 15-minute throttle ------------------------------------------


def test_maybe_sample_appends_at_most_every_15_minutes(tmp_path):
    st = settings(tmp_path)
    sm = seams(tmp_path)
    row = dr.maybe_sample(st, NOW, seams=sm)
    assert row is not None and row["free_gb"] == 42.0
    assert len(ledger_rows(tmp_path)) == 1
    assert dr.maybe_sample(st, NOW + timedelta(minutes=10), seams=sm) is None
    assert len(ledger_rows(tmp_path)) == 1
    again = dr.maybe_sample(st, NOW + timedelta(minutes=16), seams=sm)
    assert again is not None
    assert len(ledger_rows(tmp_path)) == 2


def test_maybe_sample_is_inert_without_a_state_dir(tmp_path):
    st = settings(tmp_path)
    st.state_dir = None
    assert dr.maybe_sample(st, NOW, seams=seams(tmp_path)) is None


# --- the daily top-consumers file -----------------------------------------------------


def test_top_consumers_runs_once_a_day_and_writes_the_cache(tmp_path):
    st = settings(tmp_path)
    calls = []
    sm = seams(tmp_path, sizes={".worktrees": 100 * GB, "dispatch_logs": 5 * GB,
                                "*.jsonl": 2 * GB, "temp": 3 * GB})
    real_dir_size = sm.dir_size
    sm.dir_size = lambda p: calls.append(Path(p).name) or real_dir_size(p)
    assert dr.maybe_sample(st, NOW, seams=sm) is not None
    top = json.loads((tmp_path / "sd" / "janitor" / "disk_top.json")
                     .read_text(encoding="utf-8"))
    assert top["ts"].startswith(NOW.date().isoformat())
    cats = [r["category"] for r in top["rows"]]
    assert cats[0] == "worktrees"                  # largest first
    assert "uv cache" in cats and "ledgers" in cats and "temp" in cats
    walked = set(calls)
    calls.clear()
    # a second sample inside the day reads the file, never re-walks
    assert dr.maybe_sample(st, NOW + timedelta(minutes=20), seams=sm) is not None
    assert calls == []
    # next day: the scan re-runs
    assert dr.maybe_sample(st, NOW + timedelta(hours=25), seams=sm) is not None
    assert set(calls) == walked


def test_top_consumers_categories_and_safe_tags(tmp_path):
    sm = seams(tmp_path,
               sizes={".worktrees": 90 * GB, ".worktrees-tmp": 10 * GB,
                      "uvcache": 19 * GB, "dispatch_logs": 4 * GB,
                      "trash": 1 * GB, "*.jsonl": 2 * GB, "temp": 3 * GB,
                      "claude": 1 * GB, ".venv": 39 * GB})
    for wt in ("b", "c"):
        (tmp_path / ".worktrees" / wt / ".venv").mkdir(parents=True)
    (tmp_path / ".worktrees" / "b" / ".venv" / "Lib" / "site-packages"
     / "torch").mkdir(parents=True)
    (tmp_path / ".worktrees" / "d").mkdir()              # no venv at all
    rows = {r["category"]: r for r in dr.top_consumers(settings(tmp_path), sm)}
    wt = rows["worktrees"]
    assert wt["bytes"] == 100 * GB                 # root + .worktrees-tmp
    assert wt["venv_count"] == 2 and wt["venv_bytes"] == 78 * GB
    assert wt["torch_venvs"] == 1
    assert wt["safe"] == "REVIEW"
    assert rows["uv cache"]["bytes"] == 19 * GB
    assert rows["uv cache"]["safe"] == "SAFE"
    assert rows["janitor/trash"]["safe"] == "SAFE"
    assert rows["ledgers"]["bytes"] == 2 * GB
    assert rows["temp"]["claude_bytes"] == 1 * GB


def test_top_consumers_skips_the_uv_row_when_uv_is_missing(tmp_path):
    def boom(argv, timeout=None):
        raise FileNotFoundError("uv")
    sm = seams(tmp_path, run=boom)
    cats = [r["category"] for r in dr.top_consumers(settings(tmp_path), sm)]
    assert "uv cache" not in cats
    assert "worktrees" in cats


def test_top_consumers_skips_uv_on_a_bad_exit(tmp_path):
    sm = seams(tmp_path, run=lambda argv, timeout=None: SimpleNamespace(
        returncode=1, stdout=""))
    cats = [r["category"] for r in dr.top_consumers(settings(tmp_path), sm)]
    assert "uv cache" not in cats


# --- dir_size: the bounded, junction-skipping walk -------------------------------------


def test_dir_size_counts_real_files(tmp_path):
    d = tmp_path / "d"
    (d / "sub").mkdir(parents=True)
    (d / "a.bin").write_bytes(b"x" * 10)
    (d / "sub" / "b.bin").write_bytes(b"y" * 25)
    assert disk_report_io.dir_size(d) == {"bytes": 35, "truncated": False}


def test_dir_size_never_descends_a_junction(tmp_path):
    """A junction's target bytes are the pool's own, never this tree's - the
    walk skips the link entirely (the venv-pool shape this report measures)."""
    from directive_queue_mcp import venv_pool
    target = tmp_path / "pool"
    (target / "pkg").mkdir(parents=True)
    (target / "pkg" / "mod.py").write_bytes(b"y" * 50)
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / "real.txt").write_bytes(b"x" * 10)
    assert venv_pool.link_venv(target, wt)        # wt/.venv junction -> target
    out = disk_report_io.dir_size(wt)
    assert out == {"bytes": 10, "truncated": False}
    assert (wt / ".venv" / "pkg" / "mod.py").is_file()   # target untouched


def test_dir_size_flags_truncated_past_the_wall_clock_budget(tmp_path):
    ticks = [0.0]

    def clock():
        ticks[0] += 10.0
        return ticks[0]

    d = tmp_path / "big"
    (d / "a").mkdir(parents=True)
    (d / "a" / "f.bin").write_bytes(b"z" * 10)
    out = disk_report_io.dir_size(d, budget_s=15.0, clock=clock)
    assert out["truncated"] is True


# --- trend ----------------------------------------------------------------------------


def test_trend_falling_two_gb_a_day_from_12_is_one_day_to_critical():
    rows = [synth_row(i, 12.0 + 2.0 * i) for i in range(7)]
    # free_now 12, free_24h_ago 14, delta -2 GB/day, crit 10 -> 1 day
    tr = dr.trend(rows, NOW)
    assert tr["free_now"] == 12.0 and tr["free_24h_ago"] == 14.0
    assert tr["delta_gb_per_day"] == -2.0
    assert tr["days_to_critical"] == 1.0


def test_trend_flat_or_rising_gives_no_days_to_critical():
    flat = [synth_row(2, 30.0), synth_row(1, 30.0), synth_row(0, 30.0)]
    tr = dr.trend(flat, NOW)
    assert tr["delta_gb_per_day"] == 0.0 and tr["days_to_critical"] is None
    rising = [synth_row(1, 10.0), synth_row(0, 20.0)]
    tr = dr.trend(rising, NOW)
    assert tr["delta_gb_per_day"] == 10.0 and tr["days_to_critical"] is None


def _ago_h(hours, free_gb):
    return {"ts": (NOW - timedelta(hours=hours)).isoformat(),
            "free_gb": free_gb, "critical_gb": 10.0}


def test_trend_short_span_reports_no_rate():
    # a 5 GB download in 30 minutes must not extrapolate to -240 GB/day
    tr = dr.trend([_ago_h(0.5, 30.0), _ago_h(0, 25.0)], NOW)
    assert tr["free_now"] == 25.0
    assert tr["delta_gb_per_day"] is None and tr["days_to_critical"] is None
    day1 = dr.trend([_ago_h(5.9, 30.0), _ago_h(0, 12.0)], NOW)
    assert day1["delta_gb_per_day"] is None and day1["days_to_critical"] is None


def test_trend_exactly_six_hours_is_enough_history():
    tr = dr.trend([_ago_h(6, 14.0), _ago_h(0, 12.0)], NOW)
    assert tr["delta_gb_per_day"] == -8.0              # -2 GB over 0.25 day
    assert tr["days_to_critical"] == 0.25


def test_trend_ignores_old_rows_and_missing_readings():
    rows = [synth_row(30, 99.0),                          # outside the 7-day window
            {"ts": "not-a-date", "free_gb": 1.0},
            synth_row(2, None),                            # unreadable reading
            synth_row(0, 40.0)]
    tr = dr.trend(rows, NOW)
    assert tr["free_now"] == 40.0 and tr["free_24h_ago"] == 40.0
    assert tr["delta_gb_per_day"] is None


# --- last_janitor ---------------------------------------------------------------------


def test_last_janitor_combines_the_state_file_and_the_log(tmp_path):
    sd = tmp_path / "sd"
    (sd / "janitor").mkdir(parents=True)
    (sd / "janitor" / "disk_pressure.json").write_text(json.dumps(
        {"ts": "2026-10-14T08:00:00+00:00", "volume": "C:",
         "free_gb": 12.0, "tier": "aggressive"}), encoding="utf-8")
    (sd / "janitor.jsonl").write_text("\n".join([
        json.dumps({"kind": "pass", "ts": "2026-10-13T08:00:00Z", "reaped": 1}),
        json.dumps({"kind": "disk_pressure", "action": "temp_task_outputs",
                    "bytes": 3 * GB}),
        json.dumps({"kind": "done_worktrees", "bytes": 2 * GB}),
        json.dumps({"kind": "pass", "ts": "2026-10-14T08:00:00Z", "reaped": 2}),
    ]), encoding="utf-8")
    last = disk_report_io.last_janitor(settings(tmp_path))
    assert last["ts"].startswith("2026-10-14")
    assert last["tier"] == "aggressive" and last["reaped"] == 2
    assert last["would_free_gb"] == 5.0


def test_last_janitor_is_none_with_no_records(tmp_path):
    (tmp_path / "sd").mkdir(parents=True)
    assert disk_report_io.last_janitor(settings(tmp_path)) is None


# --- maybe_alert ---------------------------------------------------------------------


def test_maybe_alert_mails_once_per_cooldown_through_disk_guard(tmp_path):
    st = settings(tmp_path)
    sent = []
    mail = SimpleNamespace(
        read_volumes=lambda: [{"drive": "C:", "free_gb": 12.0}],
        send_mail=lambda s, to, text, topic:
        sent.append((to, text, topic)) or True)
    rows = [synth_row(i, 12.0 + 2.0 * i) for i in range(7)]  # 1 day to critical
    assert dr.maybe_alert(st, rows, NOW, seams=mail) is True
    assert len(sent) == 1
    assert "to critical" in sent[0][1] and "disk_pressure" in sent[0][1]
    dr.maybe_alert(st, rows, NOW + timedelta(minutes=30), seams=mail)
    assert len(sent) == 1                              # inside the 60-min cooldown
    dr.maybe_alert(st, rows, NOW + timedelta(minutes=61), seams=mail)
    assert len(sent) == 2


def test_maybe_alert_is_silent_on_a_healthy_disk(tmp_path):
    sent = []
    mail = SimpleNamespace(send_mail=lambda *a: sent.append(a) or True)
    rows = [synth_row(1, 40.0), synth_row(0, 40.0)]
    assert dr.maybe_alert(settings(tmp_path), rows, NOW, seams=mail) is False
    assert sent == []


def test_maybe_alert_fires_on_an_aggressive_tier_even_without_a_trend(tmp_path):
    sent = []
    mail = SimpleNamespace(
        read_volumes=lambda: [{"drive": "C:", "free_gb": 12.0}],
        send_mail=lambda s, to, text, topic: sent.append(text) or True)
    rows = [{"ts": NOW.isoformat(), "free_gb": 12.0, "tier": "aggressive",
             "critical_gb": 10.0}]                     # one point: no rate, tier alone fires
    assert dr.maybe_alert(settings(tmp_path), rows, NOW, seams=mail) is True
    assert len(sent) == 1 and "tier=aggressive" in sent[0]


def test_maybe_alert_quotes_a_fresh_read_not_the_stale_row(tmp_path):
    """The 124.4-GB ghost: the row that raised the alert can be hours old
    when the mail lands - the text re-reads the volume and quotes the live
    number and tier, keeping the trend's days-to-critical as context."""
    sent = []
    mail = SimpleNamespace(
        read_volumes=lambda: [{"drive": "C:", "free_gb": 248.0}],
        send_mail=lambda s, to, text, topic: sent.append(text) or True)
    rows = [{"ts": NOW.isoformat(), "free_gb": 124.4, "tier": "aggressive",
             "critical_gb": 10.0}]
    assert dr.maybe_alert(settings(tmp_path), rows, NOW, seams=mail) is True
    assert len(sent) == 1
    assert "248.0 GB free" in sent[0] and "tier=ok" in sent[0]
    assert "124.4" not in sent[0]


def test_maybe_alert_takes_the_disk_usage_read_without_a_volume_seam(
        tmp_path, monkeypatch):
    """Mail-only seams carry no read_volumes table - the fresh read falls
    through to the shutil.disk_usage probe (mocked here, never a real
    volume read in tests)."""
    monkeypatch.setattr(dr, "_usage_free_gb", lambda _v: 248.5)
    sent = []
    mail = SimpleNamespace(
        send_mail=lambda s, to, text, topic: sent.append(text) or True)
    rows = [{"ts": NOW.isoformat(), "free_gb": 124.4, "tier": "aggressive",
             "critical_gb": 10.0}]
    assert dr.maybe_alert(settings(tmp_path), rows, NOW, seams=mail) is True
    assert "248.5 GB free" in sent[0] and "tier=ok" in sent[0]


def test_maybe_alert_falls_back_to_the_ledgered_row_when_no_read_answers(
        tmp_path, monkeypatch):
    """A dead probe never blanks the mail: the last row's number and tier
    stand in, marked or not - the cooldown mail still goes out."""
    monkeypatch.setattr(dr, "_usage_free_gb", lambda _v: None)
    sent = []
    mail = SimpleNamespace(
        read_volumes=lambda: (_ for _ in ()).throw(OSError("wmi gone")),
        send_mail=lambda s, to, text, topic: sent.append(text) or True)
    rows = [{"ts": NOW.isoformat(), "free_gb": 12.0, "tier": "aggressive",
             "critical_gb": 10.0}]
    assert dr.maybe_alert(settings(tmp_path), rows, NOW, seams=mail) is True
    assert "12.0 GB free" in sent[0] and "tier=aggressive" in sent[0]


def test_maybe_alert_suggests_the_singular_kind_flag(tmp_path):
    sent = []
    mail = SimpleNamespace(
        read_volumes=lambda: [{"drive": "C:", "free_gb": 8.0}],
        send_mail=lambda s, to, text, topic: sent.append(text) or True)
    rows = [{"ts": NOW.isoformat(), "free_gb": 8.0, "tier": "critical",
             "critical_gb": 10.0}]
    assert dr.maybe_alert(settings(tmp_path), rows, NOW, seams=mail) is True
    assert "`agentflow janitor --kind disk_pressure --dry-run`" in sent[0]
    assert "--kinds" not in sent[0]


# --- the bounded daily walk -----------------------------------------------------------


def _venv_heavy(tmp_path, n=40):
    for i in range(n):
        (tmp_path / ".worktrees" / f"wt{i:03d}" / ".venv").mkdir(parents=True)


def test_top_consumers_overall_deadline_truncates_and_flags(tmp_path):
    _venv_heavy(tmp_path)
    now = [0.0]
    calls = []

    def slow_dir_size(p):                  # every walk "takes" 30 s
        calls.append(Path(p).name)
        now[0] += 30.0
        return {"bytes": GB, "truncated": False}

    sm = seams(tmp_path)
    sm.dir_size = slow_dir_size
    rows = dr.top_consumers(settings(tmp_path), sm, budget_s=100.0,
                            clock=lambda: now[0])
    assert len(calls) <= 4                 # 100 s cap / 30 s each, never ~45 calls
    wt = next(r for r in rows if r["category"] == "worktrees")
    assert wt["truncated"] is True
    assert wt["venv_count"] < 40
    assert any(r["truncated"] for r in rows)


def test_a_raising_scan_backs_off_for_an_hour(tmp_path):
    st = settings(tmp_path)
    sm = seams(tmp_path)
    scans = []

    def boom(s, seams_, **kw):
        scans.append(1)
        raise RuntimeError("walk exploded")

    orig = dr.disk_report_scan.top_consumers
    dr.disk_report_scan.top_consumers = boom
    try:
        assert dr.maybe_sample(st, NOW, seams=sm) is not None
        assert dr.maybe_sample(st, NOW + timedelta(minutes=16), seams=sm) is not None
        assert dr.maybe_sample(st, NOW + timedelta(minutes=32), seams=sm) is not None
        assert len(scans) == 1                         # cooled down, not rescanned
        assert dr.maybe_sample(st, NOW + timedelta(minutes=61), seams=sm) is not None
        assert len(scans) == 2                         # cooldown over: one retry
    finally:
        dr.disk_report_scan.top_consumers = orig
    assert not (tmp_path / "sd" / "janitor" / dr.TOP_FILE).exists()
