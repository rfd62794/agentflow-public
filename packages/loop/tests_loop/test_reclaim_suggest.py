"""`agentflow reclaim suggest` report building - pure numbers in, report dict
out; no machine is touched (Reclaim Memory directive)."""

import json

from agentflow_loop import reclaim_suggest as sug


def _row(pid, ppid, name, cmdline=None, mb=100.0, created=1000.0):
    return {"pid": pid, "ppid": ppid, "name": name,
            "cmdline": name if cmdline is None else cmdline,
            "rss_mb": mb, "created": created}


FLOORS = {"verify full": 6.0, "verify scoped": 2.0, "admission": 4.0}


def _rows():
    return [
        _row(1, 0, "claude.exe", mb=3000),         # leave, biggest
        _row(2, 0, "spotify.exe", mb=1000),        # closeable
        _row(3, 0, "chrome.exe", mb=800),          # ask
        _row(4, 0, "tiny.exe", mb=10),             # under min_mb
    ]


def _report(min_mb=50, free_gb=2.0):
    return sug.build_report(_rows(), free_gb=free_gb, floors=dict(FLOORS),
                            self_pids=set(), min_mb=min_mb)


def test_build_report_sorts_groups_and_filters_min_mb():
    report = _report()
    assert [g["label"] for g in report["groups"]] == \
        ["claude.exe", "Spotify", "Google Chrome"]
    assert report["closeable_mb"] == 1000.0 and report["ask_mb"] == 800.0
    assert report["free_gb"] == 2.0 and report["min_mb"] == 50.0


def test_floor_rows_project_free_ram_against_each_floor():
    report = _report()
    floors = {f["label"]: f for f in report["floors"]}
    assert list(floors) == ["verify full", "verify scoped", "admission"]
    full = floors["verify full"]
    # closeable 1000 MB -> ~2.98 GB projected; +ask 1800 MB -> ~3.76 GB
    assert full["closeable_gb"] == round(2.0 + 1000 / 1024, 2)
    assert full["with_ask_gb"] == round(2.0 + 1800 / 1024, 2)
    assert full["closeable"] == "short by 3.0 GB"
    assert full["with_ask"] == "short by 2.2 GB"
    scoped = floors["verify scoped"]
    assert scoped["closeable"] == "meets" and scoped["with_ask"] == "meets"
    assert floors["admission"]["with_ask"] == "short by 0.2 GB"


def test_min_mb_filter_drops_small_groups_from_the_totals_too():
    report = _report(min_mb=900)
    assert [g["label"] for g in report["groups"]] == ["claude.exe", "Spotify"]
    assert report["ask_mb"] == 0.0 and report["closeable_mb"] == 1000.0


def test_render_text_prints_groups_then_floors():
    report = _report()
    lines = sug.render_text(report)
    body = lines[1:1 + len(report["groups"])]
    assert all(line.split()[0] in ("leave", "ask", "closeable")
               for line in body)
    assert "claude.exe" in body[0] and "never closed" in body[0]
    tail = lines[1 + len(report["groups"]):]
    assert len(tail) == 3 and "verify full" in tail[0]


def test_json_round_trips():
    report = _report()
    assert json.loads(sug.render_json(report)) == report
