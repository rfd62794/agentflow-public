"""cloud_cost and its backfill, rollup and cli modules: per-run records for Google Cloud test
runs, list-price costs, the daily rollup with always-on VM attribution, the idle-by-default
projection, the backfill importer and the usage ledger. Pure: no network, no Google."""

import csv
import io
import json
from datetime import UTC, date, datetime

import pytest
from agentflow_loop import cloud_cost as cc
from agentflow_loop import cloud_cost_backfill as cb
from agentflow_loop import cloud_cost_rollup as cr

PRICES = cc.load_prices(cc.DEFAULT_PRICES)
ON_DEMAND = PRICES["e2_standard_8_on_demand_hour"]
DISK_HOUR = 40 * PRICES["pd_balanced_gb_month"] / PRICES["hours_per_month"]


def _utc(text):
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


def _vm(run_id, started, finished, **kw):
    return cc.make_record(run_id=run_id, source="vm", started=started, finished=finished,
                          machine_type="e2-standard-8", provisioning="on_demand",
                          prices=PRICES, **kw)


# ---- prices -------------------------------------------------------------------------------

def test_the_price_table_carries_the_e2_standard_8_rows():
    assert PRICES["e2_standard_8_on_demand_hour"] == 0.268
    assert PRICES["e2_standard_8_spot_hour"] == 0.160848
    assert {"e2_standard_8_on_demand", "e2_standard_8_spot"} <= set(PRICES["sources"])
    assert cc.vm_hourly(PRICES, "E2-STANDARD-8", "spot") == (0.160848, "e2_standard_8_spot_hour")
    assert cc.vm_hourly(PRICES, "n2-standard-8", "on_demand")[0] is None


def test_an_old_price_table_warns_but_does_not_refuse():
    assert cc.price_age_warning(PRICES, date(2026, 12, 13)) == ""
    assert "days old" in cc.price_age_warning(PRICES, date(2027, 6, 1))


# ---- records ------------------------------------------------------------------------------

def test_a_vm_run_bills_its_wall_minutes_at_the_hourly_price_and_maps_to_the_ledger():
    r = _vm("vr-1", "2026-12-12T18:00:00Z", "2026-12-12T18:12:00Z", repo="AgentFlow", pr=7,
            commit="abc1234", outcome="pass", tests_passed=100, tests_failed=0)
    assert r["wall_minutes"] == r["billed_minutes"] == 12.0
    assert r["usd_est"] == pytest.approx(12 / 60 * ON_DEMAND)
    assert "e2_standard_8_on_demand_hour=0.268" in r["price_basis"]
    assert r["day"] == "2026-12-12"                       # 13:00 ET
    # the usage-ledger row fields (docs/USAGE_LEDGER.md)
    assert r["row_id"] == "gcp-run:vr-1" and r["ts"] == "2026-12-12T18:12:00+00:00"
    assert (r["provider"], r["model"], r["lane"], r["job"], r["ref"]) == (
        "gcp", "e2-standard-8", "vm", "AgentFlow", "PR-7")
    assert r["minutes"] == 12.0 and r["cost_usd"] == r["usd_est"]
    assert (r["quality"], r["measure"], r["cost_basis"], r["calls"]) == (
        "estimated", "delta", "unknown", 1)
    assert list(r) == list(cc.FIELDS + cc.LEDGER_FIELDS)


def test_a_spot_vm_run_uses_the_spot_price():
    r = cc.make_record(run_id="s", source="vm", wall_minutes=60, day="2026-12-01",
                       machine_type="e2-standard-8", provisioning="spot", prices=PRICES)
    assert r["usd_est"] == pytest.approx(0.160848)
    assert r["ts"] == "2026-12-01T05:00:00+00:00"         # local midnight of the day


def test_a_cloud_build_run_bills_whole_minutes_and_assumes_the_default_machine():
    r = cc.make_record(run_id="cb", source="cloud_build", started="2026-12-09T15:00:00Z",
                       finished="2026-12-09T15:00:20Z", prices=PRICES, outcome="no_tests")
    assert r["provisioning"] == "cloud_build" and r["billed_minutes"] == 1.0
    assert r["usd_est"] == pytest.approx(0.006)
    assert "default e2-standard-2 assumed" in r["price_basis"]
    other = cc.make_record(run_id="cb2", source="cloud_build", billed_minutes=5,
                           day="2026-12-09", machine_type="e2-highcpu-32", prices=PRICES)
    assert other["usd_est"] is None and other["price_basis"].startswith("unpriced")


def test_unknown_minutes_are_null_never_zero_and_a_recorded_price_is_kept():
    r = cc.make_record(run_id="x", source="cloud_build", day="2026-12-05", prices=PRICES)
    assert r["usd_est"] is None and "no billed minutes" in r["price_basis"]
    kept = cc.make_record(run_id="y", source="vm", day="2026-12-05", machine_type="t2a-x",
                          provisioning="spot", prices=PRICES, usd_est="0.5")
    assert kept["usd_est"] == 0.5 and "as recorded" in kept["price_basis"]


@pytest.mark.parametrize("kw, msg", [
    ({"source": "gke"}, "source"),
    ({"source": "vm", "provisioning": None}, "provisioning"),
    ({"source": "vm", "provisioning": "spot", "outcome": "green"}, "outcome"),
    ({"source": "vm", "provisioning": "spot", "started": "2026-12-02T10:00Z",
      "finished": "2026-12-02T09:00Z"}, "before"),
    ({"source": "vm", "provisioning": "spot", "day": None}, "no start"),
    ({"source": "vm", "provisioning": "spot", "wall_minutes": -1}, "at least 0"),
])
def test_bad_records_are_refused(kw, msg):
    base = {"run_id": "r", "prices": PRICES, "day": "2026-12-02"}
    with pytest.raises(cc.CostError, match=msg):
        cc.make_record(**{**base, **kw})


def test_records_file_keeps_the_last_line_per_run_and_refuses_the_checkout(tmp_path):
    path = tmp_path / "runs.jsonl"
    first = _vm("a", "2026-12-10T10:00Z", "2026-12-10T10:10Z", outcome="fail")
    again = _vm("a", "2026-12-10T10:00Z", "2026-12-10T10:10Z", outcome="pass")
    cc.append_records(path, [first, _vm("b", "2026-12-10T11:00Z", "2026-12-10T11:05Z")])
    path.write_text(path.read_text() + "not json\n{}\n")
    cc.append_records(path, [again])
    got = cc.read_records(path)
    assert [r["run_id"] for r in got] == ["b", "a"] and got[1]["outcome"] == "pass"
    assert cc.read_records(tmp_path / "missing.jsonl") == []
    with pytest.raises(cc.CostError, match="inside the checkout"):
        cc.append_records(cc.REPO_ROOT / "runs.jsonl", [first])


def test_a_collected_g0_run_becomes_one_record():
    cost = {"run_id": "g0-1", "sha": "f" * 40, "usd_est": 0.018, "builds": [
        {"id": "b0", "machine": "e2-standard-2", "start": "2026-12-09T15:00:00Z",
         "finish": "2026-12-09T15:02:10Z", "billed_min": 3},
        {"id": "b1", "machine": "e2-standard-2", "start": "2026-12-09T15:00:05Z",
         "finish": "2026-12-09T15:01:00Z", "billed_min": 1}]}
    summary = {"units": 40, "pass": 39, "fail": 1, "timeout": 0, "error": 0,
               "records_green": False}
    r = cc.record_from_g0(cost, summary, PRICES, repo="AgentFlow", pr=1412)
    assert r["billed_minutes"] == 4 and r["usd_est"] == pytest.approx(0.024)
    assert r["wall_minutes"] == pytest.approx(130 / 60, abs=0.01)
    assert (r["outcome"], r["tests_passed"], r["tests_failed"]) == ("fail", 39, 1)
    assert r["commit"] == "f" * 40 and r["machine_type"] == "e2-standard-2"
    assert cc.record_from_g0(cost, None, PRICES)["outcome"] == "unknown"
    green = {**summary, "fail": 0, "records_green": True}
    assert cc.record_from_g0(cost, green, PRICES)["outcome"] == "pass"
    assert cc.record_from_g0(cost, {**summary, "units": 0}, PRICES)["outcome"] == "no_tests"


# ---- the backfill importer ----------------------------------------------------------------

BACKFILL = '''date_et,run_id,pr,sha,builds,machine,start,finish,billed_min,units_passed,units_failed,usd_est,kind,who,source
2026-12-08,vr-aaa,42,0123456789abcdef0123456789abcdef01234567,,"GCE VM verify-vm, e2-standard-8, 6 workers (project demo-project-1)",2026-12-08 19:37 ET,2026-12-08 20:14 ET,36.6,5368,0,,real,verify-host (requested by a),"ledger result id=vr-aaa repo=DemoRepo outcome=safe at=2026-12-09T01:14:08+00:00"
2026-12-08,vr-bbb,43,0123456789ab,,"GCE VM verify-vm, e2-standard-8, 6 workers (project demo-project-1)",2026-12-08 21:00 ET,2026-12-08 21:00 ET,0.0,,,,real,verify-host,"ledger result id=vr-bbb repo=DemoRepo outcome=moved at=x"
2026-12-09,G0 attempt no build,1404,,0,"Cloud Build, demo-pilot (default e2-standard-2)",,,,,,,real,someone,"https://github.com/owner/DemoRepo/pull/1404"
2026-12-09,cloudbuild c1,1412,,1,"Cloud Build, demo-pilot (default e2-standard-2)",,,1,0,0,0.006,real,"Tower session (x), y","https://github.com/owner/DemoRepo/pull/1412 setup exit 2"
2026-12-05,cloudbuild c2,,,1,Cloud Build (project demo-project-1; machine not stated),,01:17 (tz not stated; likely 2026-12-06T01:17Z),,,,,real,laptop,"mail ""c2 OK at 01:17"""
2026-12-10,Other gate (hand run),,,,"GCE VM verify-vm, e2-standard-8 (project demo-project-1)",~19:25 ET,~20:15 ET,,,,,real,laptop,times only for OtherRepo
2026-12-11,Other gate,,30ed2350b42b,,"GCE VM verify-vm, e2-standard-8 (project demo-project-1)",,2026-12-11 01:34 ET (report),,5434,3,,real,laptop,"RED tests=5434 fail=3"
2026-12-11,Other gate,,a9a17d72b4f6,,"GCE VM verify-vm, e2-standard-8 (project demo-project-1)",,2026-12-11 04:01 ET (report),,5437,0,,real,laptop,"GREEN secs=1646 OtherRepo"
2026-12-11,mystery,,,,a laptop,,,,,,,real,x,y
2026-12-06,vr-early,,,,"GCE VM verify-vm, e2-standard-8 (project demo-project-1)",2026-12-06 18:00 ET,2026-12-06 18:10 ET,10.0,1,0,,real,v,"repo=DemoRepo outcome=not_safe"
'''


def _import(**kw):
    rows = list(csv.DictReader(io.StringIO(BACKFILL)))
    return cb.import_backfill(rows, PRICES, vm_provisioning="on_demand",
                              vm_on_since=_utc("2026-12-07T00:30:00"),
                              repo_hints=["OtherRepo"], **kw)


def test_the_backfill_importer_reads_every_kind_of_row():
    records, skipped, warnings = _import()
    by = {r["run_id"]: r for r in records}
    assert len(records) == 8
    assert any("builds=0" in s for s in skipped) and any("cannot tell" in s for s in skipped)
    a = by["vr-aaa"]
    assert (a["source"], a["repo"], a["project"], a["pr"], a["outcome"]) == (
        "vm", "DemoRepo", "demo-project-1", 42, "pass")
    assert a["started_at"] == "2026-12-09T00:37:00+00:00" and a["wall_minutes"] == 36.6
    assert a["usd_est"] == pytest.approx(36.6 / 60 * ON_DEMAND)
    assert a["commit"].startswith("0123456789ab") and a["agent"] == "verify-host"
    assert (by["vr-bbb"]["outcome"], by["vr-bbb"]["usd_est"]) == ("no_tests", 0.0)
    c1 = by["cloudbuild c1"]
    assert (c1["source"], c1["repo"], c1["billed_minutes"], c1["usd_est"], c1["outcome"]) == (
        "cloud_build", "DemoRepo", 1.0, 0.006, "no_tests")
    assert c1["agent"] == "Tower session" and c1["project"] == "demo-pilot"
    c2 = by["cloudbuild c2"]
    assert c2["finished_at"] == "2026-12-06T01:17:00+00:00" and c2["day"] == "2026-12-05"
    assert c2["outcome"] == "pass" and c2["usd_est"] is None
    hand = by["Other gate (hand run)"]
    assert hand["wall_minutes"] == 50.0 and hand["repo"] == "OtherRepo"
    assert hand["note"] == "approximate times" and hand["outcome"] == "unknown"
    assert by["Other gate"]["outcome"] == "fail" and by["Other gate"]["usd_est"] is None
    second = by["Other gate#2"]                          # a repeated run id is kept apart
    assert second["wall_minutes"] == pytest.approx(27.4) and second["outcome"] == "pass"
    assert len(warnings) == 1 and "vr-early" in warnings[0] and "earlier" in warnings[0]


def test_the_importer_spot_assumption_is_explicit():
    records, _, _ = cb.import_backfill(list(csv.DictReader(io.StringIO(BACKFILL))), PRICES,
                                       vm_provisioning="spot")
    vm = next(r for r in records if r["run_id"] == "vr-aaa")
    assert vm["provisioning"] == "spot"
    assert vm["usd_est"] == pytest.approx(36.6 / 60 * PRICES["e2_standard_8_spot_hour"],
                                          abs=1e-6)


# ---- the daily rollup ---------------------------------------------------------------------

def test_day_bounds_follow_daylight_saving():
    start, end = cc.day_bounds("2026-11-01")                # clocks go back: 25 hours
    assert (end - start).total_seconds() == 25 * 3600
    assert start == _utc("2026-11-01T04:00:00")


def test_on_hours_clip_to_the_day_the_window_and_now():
    win = cr.parse_windows(["2026-12-07T00:30:00Z"])
    s, e = cc.day_bounds("2026-12-06")
    assert cr.on_hours(win, s, e, _utc("2026-12-20T00:00:00")) == pytest.approx(4.5)
    s, e = cc.day_bounds("2026-12-12")
    assert cr.on_hours(win, s, e, _utc("2026-12-12T17:00:00")) == pytest.approx(12.0)
    closed = cr.parse_windows(["2026-12-10T05:00Z..2026-12-10T11:00Z"])
    s, e = cc.day_bounds("2026-12-10")
    assert cr.on_hours(closed, s, e, _utc("2026-12-30T00:00:00")) == pytest.approx(6.0)
    with pytest.raises(cc.CostError):
        cr.parse_windows(["2026-12-10T05:00Z..2026-12-10T04:00Z"])
    with pytest.raises(cc.CostError):
        cr.parse_windows(["yesterday"])


def _day(result, day):
    return next(d for d in result["days"] if d["day"] == day)


def test_the_rollup_shows_busy_and_billed_with_idle_hours_of_an_always_on_vm():
    runs = [_vm("a", "2026-12-08T15:00Z", "2026-12-08T15:30Z", outcome="pass"),
            _vm("b", "2026-12-08T16:00Z", "2026-12-08T16:30Z", outcome="fail"),
            cc.make_record(run_id="cb", source="cloud_build", billed_minutes=10,
                           day="2026-12-08", prices=PRICES)]
    merged = [{"day": "2026-12-08"}, {"day": "2026-12-08"}, {"day": "2026-12-09"}]
    res = cr.rollup(runs, PRICES, windows=cr.parse_windows(["2026-12-07T00:30Z"]),
                    disk_gb=40, through=_utc("2026-12-09T17:00:00"), merged=merged)
    d = _day(res, "2026-12-08")
    busy = 2 * 0.5 * ON_DEMAND + 10 * 0.006
    billed = 24 * (ON_DEMAND + DISK_HOUR) + 10 * 0.006
    assert d["runs"] == 3 and d["wall_minutes"] == 60.0
    assert d["busy_usd"] == pytest.approx(busy, abs=1e-4)
    assert d["billed_usd"] == pytest.approx(billed, abs=1e-4)
    assert d["idle_usd"] == pytest.approx(billed - busy, abs=1e-4)
    assert d["usd_per_run"] == pytest.approx(billed / 3, abs=1e-4)
    assert d["merged_prs"] == 2 and d["usd_per_merged_pr"] == pytest.approx(billed / 2, abs=1e-4)
    assert d["outcomes"] == {"pass": 1, "fail": 1, "unknown": 1}
    # the days with no runs still bill the VM: 4.5 h on the 6th, 7 h of the 9th (to 12:00 ET)
    assert [x["day"] for x in res["days"]] == ["2026-12-06", "2026-12-07", "2026-12-08",
                                               "2026-12-09"]
    assert _day(res, "2026-12-07")["runs"] == 0 and _day(res, "2026-12-07")["usd_per_run"] is None
    assert _day(res, "2026-12-09")["vm_on_hours"] == pytest.approx(12.0)
    # each VM run carries its own cost plus half the day's idle VM; the build only its own
    att = {r["run_id"]: r for r in res["runs"]}
    idle_vm = 24 * (ON_DEMAND + DISK_HOUR) - 2 * 0.5 * ON_DEMAND
    assert att["a"]["attributed_usd"] == pytest.approx(0.5 * ON_DEMAND + idle_vm / 2, abs=1e-5)
    assert att["cb"]["attributed_usd"] == pytest.approx(0.06)
    assert sum(r["attributed_usd"] for r in att.values()) == pytest.approx(d["billed_usd"],
                                                                          abs=1e-3)
    t = res["totals"]
    assert t["runs"] == 3 and t["merged_prs"] == 3
    assert t["billed_usd"] == pytest.approx(sum(x["billed_usd"] for x in res["days"]), abs=1e-3)
    assert not res["warnings"]


def test_without_a_window_billed_is_busy_and_a_run_outside_one_is_warned():
    runs = [_vm("a", "2026-12-08T15:00Z", "2026-12-08T15:30Z")]
    res = cr.rollup(runs, PRICES, through=_utc("2026-12-09T00:00:00"))
    d = _day(res, "2026-12-08")
    assert d["billed_usd"] == d["busy_usd"] and d["idle_usd"] == 0 and d["vm_on_hours"] == 0
    res = cr.rollup(runs, PRICES, windows=cr.parse_windows(["2026-12-09T00:00Z"]),
                    through=_utc("2026-12-09T01:00:00"))
    # the run's own half hour, plus the window's first hour (19:00 to 20:00 ET on the 8th)
    assert _day(res, "2026-12-08")["billed_usd"] == pytest.approx(1.5 * ON_DEMAND, abs=1e-4)
    assert any("outside every VM window" in w for w in res["warnings"])


def test_without_a_window_the_rollup_warns_that_the_vm_and_disk_are_not_counted():
    runs = [_vm("a", "2026-12-08T15:00Z", "2026-12-08T15:30Z")]
    res = cr.rollup(runs, PRICES, disk_gb=100, through=_utc("2026-12-09T00:00:00"))
    assert any(w.startswith("no --vm-on window given") for w in res["warnings"])
    assert _day(res, "2026-12-08")["disk_usd"] == 0
    assert "WARN no --vm-on window given" in cr.render(res)
    build = [cc.make_record(run_id="cb", source="cloud_build", billed_minutes=3,
                            day="2026-12-08", prices=PRICES)]
    assert not cr.rollup(build, PRICES, through=_utc("2026-12-09T00:00:00"))["warnings"]


def test_the_disk_bills_from_the_first_switch_on_while_the_vm_is_stopped():
    # On 05:00Z to 11:00Z on the 10th (00:00 to 06:00 ET), then stopped; through 05:00Z on
    # the 12th (midnight ET): the VM bills 6 h, its disk every hour from 05:00Z on the 10th.
    win = cr.parse_windows(["2026-12-10T05:00Z..2026-12-10T11:00Z"])
    res = cr.rollup([], PRICES, windows=win, disk_gb=40, through=_utc("2026-12-12T05:00:00"))
    assert [d["day"] for d in res["days"]] == ["2026-12-10", "2026-12-11", "2026-12-12"]
    d10, d11 = _day(res, "2026-12-10"), _day(res, "2026-12-11")
    assert d10["vm_on_hours"] == pytest.approx(6.0) and d11["vm_on_hours"] == 0
    assert d10["disk_usd"] == pytest.approx(24 * DISK_HOUR, abs=1e-4)
    assert d11["billed_usd"] == pytest.approx(24 * DISK_HOUR, abs=1e-4)
    assert d10["billed_usd"] == pytest.approx(6 * ON_DEMAND + 24 * DISK_HOUR, abs=1e-4)
    assert res["totals"]["disk_usd"] == pytest.approx(48 * DISK_HOUR, abs=1e-3)


def test_the_two_disk_defaults_agree():
    from agentflow_loop import cloud_cost_cli as cli
    a = cli.build_parser().parse_args(["rollup", "runs.jsonl"])
    assert a.vm_disk_gb == a.idle_disk_gb == 100.0


def test_a_day_of_unpriced_runs_has_no_cost_per_run():
    runs = [cc.make_record(run_id="x", source="cloud_build", day="2026-12-05", prices=PRICES)]
    d = _day(cr.rollup(runs, PRICES, through=_utc("2026-12-06T00:00:00"),
                       merged=[{"day": "2026-12-05"}]), "2026-12-05")
    assert d["billed_usd"] == 0 and d["usd_per_run"] is None and d["usd_per_merged_pr"] is None


def test_merged_prs_from_a_csv_and_from_gh(tmp_path):
    f = tmp_path / "merged.csv"
    f.write_text("repo,pr,merged_at,day\nA,1,2026-12-08T03:00:00Z,\nA,2,,2026-12-09\n"
                 "A,3,,not-a-day\n")
    assert [m["day"] for m in cb.merged_from_csv(f)] == ["2026-12-07", "2026-12-09"]
    pages = {1: [{"number": 5, "merged_at": "2026-12-09T12:00:00Z",
                  "updated_at": "2026-12-09T12:00:00Z"},
                 {"number": 4, "merged_at": None, "updated_at": "2026-12-08T12:00:00Z"},
                 {"number": 3, "merged_at": "2026-12-01T12:00:00Z",
                  "updated_at": "2026-12-01T12:00:00Z"}]}
    calls = []

    def runner(args):
        calls.append(args)
        if "owner/bad" in args[2]:
            return "not json"
        return json.dumps(pages.get(int(args[2].rsplit("=", 1)[1]), []))

    warn = []
    got = cb.gh_merged_prs(["owner/A", "owner/bad"], _utc("2026-12-05T00:00:00"),
                           _utc("2026-12-13T00:00:00"), runner, warn)
    assert got == [{"repo": "A", "pr": 5, "merged_at": "2026-12-09T12:00:00+00:00",
                    "day": "2026-12-09"}]
    assert len(calls) == 2 and warn and "owner/bad" in warn[0]   # stopped after page 1


def test_gh_merged_prs_warns_when_it_hits_the_page_cap():
    # Every page is full and newer than the window's start: the reader stops at the cap.
    page = [{"number": 9, "merged_at": "2026-12-09T12:00:00Z",
             "updated_at": "2026-12-09T12:00:00Z"}]
    calls, warn = [], []

    def runner(args):
        calls.append(args)
        return json.dumps(page)

    got = cb.gh_merged_prs(["owner/A"], _utc("2026-12-01T00:00:00"),
                           _utc("2026-12-13T00:00:00"), runner, warn)
    assert len(calls) == cb.GH_PAGE_CAP and len(got) == cb.GH_PAGE_CAP
    assert len(warn) == 1 and "page cap" in warn[0] and "owner/A" in warn[0]


def test_the_command_line_imports_and_rolls_up_without_the_network(tmp_path, capsys):
    src = tmp_path / "backfill.csv"
    src.write_text(BACKFILL)
    runs = tmp_path / "state" / "runs.jsonl"
    assert cc.main(["import-backfill", str(src), "--out", str(runs), "--vm-provisioning",
                    "on_demand", "--vm-on-since", "2026-12-07T00:30:00Z"]) == 0
    out = capsys.readouterr().out
    assert "IMPORTED 8 of 10 rows" in out and "SKIP" in out and "WARN" in out
    merged = tmp_path / "merged.csv"
    merged.write_text("merged_at\n2026-12-08T20:00:00Z\n")
    txt, js = tmp_path / "r.txt", tmp_path / "r.json"
    assert cc.main(["rollup", str(runs), "--vm-on", "2026-12-07T00:30:00Z", "--vm-disk-gb",
                    "40", "--merged-prs", str(merged), "--through", "2026-12-12T12:00:00Z",
                    "--note", "VM window assumed", "--json", "--out", str(txt),
                    "--json-out", str(js)],
                   gh_runner=lambda args: pytest.fail("no network")) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["header"].startswith("Google Cloud test-run cost: LIST-PRICE ESTIMATES")
    assert doc["totals"]["merged_prs"] == 1 and doc["notes"] == ["VM window assumed"]
    assert json.loads(js.read_text()) == doc
    text = txt.read_text()
    assert text.startswith(cr.HEADER) and "not the billing export" in text
    assert "Note: VM window assumed" in text and "\ntotal " in text
    assert cc.main(["rollup", str(tmp_path / "none.jsonl")]) == 2
    assert cc.main(["import-backfill", str(src), "--out", str(cc.REPO_ROOT / "x.jsonl"),
                    "--vm-provisioning", "spot"]) == 2
    assert "inside the checkout" in capsys.readouterr().err


def test_record_and_from_g0_commands_append(tmp_path, capsys):
    out = tmp_path / "runs.jsonl"
    assert cc.main(["record", "--out", str(out), "--run-id", "r1", "--source", "vm",
                    "--started", "2026-12-12T18:00Z", "--finished", "2026-12-12T18:30Z",
                    "--machine-type", "e2-standard-8", "--provisioning", "on_demand",
                    "--outcome", "pass", "--repo", "AgentFlow", "--pr", "9"]) == 0
    run = tmp_path / "g0run"
    run.mkdir()
    (run / "cost.json").write_text(json.dumps({"run_id": "g0-2", "builds": [
        {"machine": "e2-standard-2", "start": "2026-12-12T19:00:00Z",
         "finish": "2026-12-12T19:04:00Z", "billed_min": 4}]}))
    assert cc.main(["from-g0", str(run), "--out", str(out), "--repo", "AgentFlow"]) == 0
    got = cc.read_records(out)
    assert [r["run_id"] for r in got] == ["r1", "g0-2"]
    assert got[0]["usd_est"] == pytest.approx(0.5 * ON_DEMAND)
    assert got[1]["usd_est"] == pytest.approx(0.024) and got[1]["outcome"] == "unknown"
    assert cc.main(["record", "--out", str(out), "--run-id", "r2", "--source", "vm",
                    "--day", "2026-12-12"]) == 2           # a VM run needs its provisioning
    assert "provisioning" in capsys.readouterr().err


# ---- the usage ledger ---------------------------------------------------------------------

def test_a_record_is_a_row_in_the_merged_ledger_format():
    """normalize_row (docs/USAGE_LEDGER.md) keeps every mapped field as cloud_cost wrote it."""
    from agentflow_budget import usage_ledger as ul
    r = _vm("vr-9", "2026-12-12T18:00:00Z", "2026-12-12T18:30:00Z", repo="AgentFlow", pr=9,
            agent="verify-host", outcome="pass")
    row = ul.normalize_row(cc.ledger_row(r))
    assert row is not None
    for key in cc.LEDGER_ROW_FIELDS:
        assert row[key] == r[key], key
    assert row["cost_usd"] == pytest.approx(0.5 * ON_DEMAND) and row["source"] == "vm"
    moment = ul.normalize_moment(cc.ledger_moment(r))
    assert (moment["kind"], moment["lane"], moment["job"], moment["ref"]) == (
        "test_run", "vm", "AgentFlow", "PR-9")
    assert moment["moment_id"] == "test_run:gcp-run:vr-9" and "outcome=pass" in moment["note"]


def test_to_ledger_writes_rows_and_moments_once(tmp_path, capsys):
    from agentflow_budget import usage_ledger as ul
    from agentflow_loop import usage_ledger_io as uio
    runs, state = tmp_path / "runs.jsonl", tmp_path / "state"
    assert cc.main(["record", "--out", str(runs), "--run-id", "r1", "--source", "vm",
                    "--started", "2026-12-12T18:00Z", "--finished", "2026-12-12T18:30Z",
                    "--machine-type", "e2-standard-8", "--provisioning", "spot",
                    "--repo", "AgentFlow", "--outcome", "pass",
                    "--ledger-state-dir", str(state), "--install", "cloud"]) == 0
    assert "LEDGER rows appended=1" in capsys.readouterr().out
    cc.append_records(runs, [cc.make_record(run_id="b1", source="cloud_build",
                                            finished="2026-12-12T19:00:00Z",
                                            billed_minutes=3, prices=PRICES)])
    assert cc.main(["to-ledger", str(runs), "--state-dir", str(state)]) == 0
    assert "rows appended=1 unchanged=1" in capsys.readouterr().out   # r1 already there
    rows = ul.latest_by_id(uio.read_rows(state))
    assert sorted(r["row_id"] for r in rows) == ["gcp-run:b1", "gcp-run:r1"]
    assert {r["row_id"]: r["install"] for r in rows} == {"gcp-run:b1": "", "gcp-run:r1": "cloud"}
    groups = ul.rollup(rows, by=("lane",))
    assert {g["lane"] for g in groups} == {"vm", "cloud_build"}
    assert len(uio.read_moments(state)) == 2
    assert cc.main(["to-ledger", str(runs), "--state-dir", str(state)]) == 0
    assert "appended=0" in capsys.readouterr().out and len(uio.read_moments(state)) == 2
    assert cc.main(["to-ledger", str(runs), "--state-dir", str(cc.REPO_ROOT / "st")]) == 2


def test_the_agentflow_verb_runs_the_same_commands(tmp_path, capsys):
    from agentflow_loop import cli
    runs = tmp_path / "runs.jsonl"
    assert cli.main(["cloud-cost", "record", "--out", str(runs), "--run-id", "x",
                     "--source", "cloud_build", "--day", "2026-12-12",
                     "--billed-minutes", "2"]) == 0
    assert "RECORDED x" in capsys.readouterr().out and cc.read_records(runs)


# ---- idle by default ----------------------------------------------------------------------

def test_idle_by_default_counts_runs_plus_an_idle_tail_and_the_disk_all_day():
    spot = PRICES["e2_standard_8_spot_hour"]
    disk_day = 100 * PRICES["pd_balanced_gb_month"] / PRICES["hours_per_month"] * 24
    recs = [_vm("a", "2026-12-12T15:00:00Z", "2026-12-12T15:30:00Z"),     # 30 + 20 min
            _vm("b", "2026-12-12T15:40:00Z", "2026-12-12T16:00:00Z"),     # overlaps a's tail
            cc.make_record(run_id="c", source="vm", day="2026-12-11", wall_minutes=40,
                           machine_type="e2-standard-8", provisioning="on_demand",
                           prices=PRICES),                                 # no times
            cc.make_record(run_id="d", source="cloud_build", finished="2026-12-11T15:00:00Z",
                           billed_minutes=10, prices=PRICES)]
    p = cr.idle_by_default(recs, PRICES, through=_utc("2026-12-12T23:00:00"), days=3)
    d10, d11, d12 = p["days"]
    assert d10["day"] == "2026-12-10" and d10["vm_on_hours"] == 0
    assert d10["total_usd"] == pytest.approx(disk_day, abs=1e-4)
    assert d11["vm_on_hours"] == pytest.approx(1.0)                   # 40 + 20 min
    assert d11["cloud_build_usd"] == pytest.approx(0.06)
    assert d12["vm_on_hours"] == pytest.approx(80 / 60, abs=0.01)     # 15:00 .. 16:20
    assert d12["vm_usd"] == pytest.approx(80 / 60 * spot, abs=1e-3)
    assert p["usd_per_day"] == pytest.approx(p["total_usd"] / 3, abs=1e-4)
    assert "Idle-by-default daily cost" in cr.render_idle_by_default(p)


def test_the_rollup_command_adds_the_projection(tmp_path, capsys):
    runs = tmp_path / "runs.jsonl"
    cc.append_records(runs, [_vm("a", "2026-12-12T15:00:00Z", "2026-12-12T15:30:00Z")])
    assert cc.main(["rollup", str(runs), "--through", "2026-12-12T23:00:00Z",
                    "--idle-by-default", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["idle_by_default"]["basis"]["vm_provisioning"] == "spot"
    assert len(doc["idle_by_default"]["days"]) == 3
