"""machine_profile_report + `agentflow resources profile`: the profile's
read surface (Machine_Profile_Aggregation_Directive, part E CLI half).

Synthetic profile/session data and a patched load_settings only - no real
clock or machine reads.
"""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from agentflow_loop import machine_profile as mp
from agentflow_loop import machine_profile_report as mpr
from agentflow_loop.cli_commands import resources

UTC = timezone.utc
NOW = datetime(2026, 10, 26, 12, 0, 0, tzinfo=UTC)      # a Monday, hour 12


def grp(app, cat, cpu=1.0, rss=100.0):
    return {"app": app, "cat": cat, "n": 1, "cpu": cpu, "rss_mb": rss}


def row(ts, *groups, chrome=None):
    r = {"v": 1, "ts": ts, "groups": list(groups)}
    if chrome:
        r["chrome"] = chrome
    return r


def sess(app, cat, start, seconds=3600, peak_rss=1000.0, mean_rss=800.0,
         peak_cpu=40.0, mean_cpu=20.0):
    end = start + timedelta(seconds=seconds)
    return {"app": app, "cat": cat,
            "start": start.isoformat(timespec="seconds"),
            "end": end.isoformat(timespec="seconds"),
            "seconds": seconds, "peak_rss_mb": peak_rss,
            "mean_rss_mb": mean_rss, "peak_cpu": peak_cpu,
            "mean_cpu": mean_cpu}


def profile_at_noon():
    """A profile with one browser bucket and one game bucket at hour 12,
    plus one open session."""
    rows = [row((NOW + timedelta(seconds=30 * i)).isoformat(timespec="seconds"),
                grp("chrome.exe", "browser", cpu=5.0 + i, rss=900.0),
                grp("mygame.exe", "game", cpu=40.0 + i, rss=8000.0))
            for i in range(3)]
    return mp.fold(mp.empty(), rows, NOW + timedelta(minutes=2), UTC)


def sessions():
    return [sess("mygame.exe", "game", NOW - timedelta(days=1, hours=2),
                 seconds=5400, peak_rss=9000.0, mean_rss=7000.0,
                 peak_cpu=60.0, mean_cpu=45.0),
            sess("mygame.exe", "game", NOW - timedelta(hours=3),
                 seconds=1800, peak_rss=8500.0, mean_rss=6800.0,
                 peak_cpu=55.0, mean_cpu=42.0),
            sess("code.exe", "ide", NOW - timedelta(days=2))]


# --- the builders ------------------------------------------------------------------


def test_categories_table_has_percentiles_sessions_and_last_seen():
    rep = mpr.build(profile_at_noon(), sessions(), NOW, UTC)
    cats = {r["cat"]: r for r in rep["categories"]}
    assert rep["schema"] == "machine-profile-report/1"
    assert rep["hour_of_week"] == 12
    assert cats["browser"]["cpu_p50"] == 6.0 and cats["browser"]["obs"] == 3
    assert cats["browser"]["rss_p50"] == 900.0
    assert cats["browser"]["sessions"] == 0
    assert cats["ide"]["sessions"] == 1            # the code.exe session
    assert cats["game"]["sessions"] == 2
    assert cats["browser"]["last_seen"]


def test_games_table_is_built_from_sessions_sorted_by_last_seen():
    rep = mpr.build(profile_at_noon(), sessions(), NOW, UTC)
    assert [r["app"] for r in rep["games"]] == ["mygame.exe"]
    g = rep["games"][0]
    assert g["sessions"] == 2 and g["median_s"] == 3600
    assert g["peak_rss_p90"] == 8950.0
    assert g["mean_rss"] == 6900.0               # median of the two means
    assert g["peak_cpu_p90"] == 59.5
    assert g["last_seen"].startswith("2026-10-26")
    # non-game sessions never appear in the games table
    assert all(r["app"] != "code.exe" for r in rep["games"])


def test_chrome_table_labels_tab_proxy_as_proxy():
    chrome = {"browser": 1, "child": 6, "gpu_proc": 1, "windows": 2,
              "tab_proxy": 4, "automation": 0}
    rows = [row((NOW + timedelta(seconds=30 * i)).isoformat(timespec="seconds"),
                grp("chrome.exe", "browser"), chrome=chrome)
            for i in range(3)]
    p = mp.fold(mp.empty(), rows, NOW, UTC)
    rep = mpr.build(p, [], NOW, UTC)
    assert rep["chrome"]["windows"]["p50"] == 2
    assert rep["chrome"]["proxy"]["p50"] == 4
    assert rep["chrome"]["children"]["p50"] == 6
    text = "\n".join(mpr.render_text(rep))
    assert "proxy" in text and "windows" in text


def test_now_context_lists_open_sessions():
    rep = mpr.build(profile_at_noon(), [], NOW, UTC)
    apps = {o["app"] for o in rep["now"]["open"]}
    assert "chrome.exe" in apps and "mygame.exe" in apps
    assert rep["now"]["sample_ts"]


def test_app_filter_narrows_every_section():
    rep = mpr.build(profile_at_noon(), sessions(), NOW, UTC,
                    app="mygame.exe")
    assert [r["app"] for r in rep["games"]] == ["mygame.exe"]
    assert [r["cat"] for r in rep["categories"]] == ["game"]
    assert rep["chrome"] is None
    # --app also reaches a non-game app's own session rows
    rep = mpr.build(profile_at_noon(), sessions(), NOW, UTC,
                    app="code.exe")
    assert [r["app"] for r in rep["games"]] == ["code.exe"]


def test_known_apps_covers_buckets_and_sessions():
    apps = mpr.known_apps(profile_at_noon(), sessions())
    assert {"chrome.exe", "mygame.exe", "code.exe"} <= apps
    assert not any(a.startswith("cat:") for a in apps)


def test_render_text_and_json_shapes():
    rep = mpr.build(profile_at_noon(), sessions(), NOW, UTC)
    text = "\n".join(mpr.render_text(rep))
    assert "machine profile" in text and "category" in text
    assert "games" in text and "mygame.exe" in text
    parsed = json.loads(mpr.render_json(rep))
    assert parsed["schema"] == "machine-profile-report/1"
    assert parsed["categories"] and parsed["games"]


# --- the cli ------------------------------------------------------------------------


def _samples(state_dir, *records):
    path = state_dir / "machine-samples.jsonl"
    with path.open("a", encoding="utf-8") as fh:
        for r in records:
            fh.write(json.dumps(r) + "\n")


def _dispatch(tmp_path, monkeypatch, capsys, **flags):
    monkeypatch.setattr(resources, "load_settings",
                        lambda: SimpleNamespace(state_dir=tmp_path))
    args = SimpleNamespace(resources_cmd="profile", app=flags.get("app"),
                           json=flags.get("json", False))
    rc = resources.dispatch(args)
    return rc, capsys.readouterr()


def test_cli_empty_profile_message_and_exit_0(tmp_path, monkeypatch, capsys):
    rc, out = _dispatch(tmp_path, monkeypatch, capsys)
    assert rc == 0
    assert "no machine samples yet - enable [profile] enabled = true" \
        in out.out
    assert "machine-sample --serve" in out.out


def test_cli_profile_tables_on_synthetic_rows(tmp_path, monkeypatch, capsys):
    t = [NOW + timedelta(seconds=30 * i) for i in range(2)]
    _samples(tmp_path,
             row(t[0].isoformat(timespec="seconds"),
                 grp("mygame.exe", "game", cpu=40, rss=8000)),
             row(t[1].isoformat(timespec="seconds"),
                 grp("mygame.exe", "game", cpu=50, rss=8500)))
    rc, out = _dispatch(tmp_path, monkeypatch, capsys)
    assert rc == 0
    assert "mygame.exe" in out.out and "category" in out.out


def test_cli_json_emits_the_schema_object(tmp_path, monkeypatch, capsys):
    _samples(tmp_path,
             row(NOW.isoformat(timespec="seconds"),
                 grp("mygame.exe", "game", cpu=40, rss=8000)))
    rc, out = _dispatch(tmp_path, monkeypatch, capsys, json=True)
    assert rc == 0
    parsed = json.loads(out.out)
    assert parsed["schema"] == "machine-profile-report/1"
    assert "categories" in parsed and "games" in parsed


def test_cli_app_filter_and_unknown_app(tmp_path, monkeypatch, capsys):
    t = [NOW + timedelta(seconds=30 * i) for i in range(2)]
    _samples(tmp_path,
             row(t[0].isoformat(timespec="seconds"),
                 grp("MyGame.EXE", "game", cpu=40, rss=8000)),
             row(t[1].isoformat(timespec="seconds"),
                 grp("mygame.exe", "game", cpu=50, rss=8500)))
    rc, out = _dispatch(tmp_path, monkeypatch, capsys, app="MYGAME.EXE")
    assert rc == 0 and "mygame.exe" in out.out      # case-insensitive match
    rc, out = _dispatch(tmp_path, monkeypatch, capsys, app="nosuch.exe")
    assert rc == 1 and "unknown app" in out.err


def test_cli_report_never_leaks_unwhitelisted_fields(tmp_path, monkeypatch,
                                                    capsys):
    """The whole path - fold, sessions, report - only carries the row
    schema's own fields, so a hostile group entry cannot reach the CLI."""
    canary = "s3cr3t-c4nary"
    hostile = {"app": "chrome.exe", "cat": "browser", "n": 1, "cpu": 3.0,
               "rss_mb": 700.0, "title": canary, "cmdline": canary}
    _samples(tmp_path,
             row(NOW.isoformat(timespec="seconds"), hostile),
             row((NOW + timedelta(seconds=30)).isoformat(timespec="seconds"),
                 hostile))
    rc, out = _dispatch(tmp_path, monkeypatch, capsys, json=True)
    assert rc == 0 and canary not in out.out
