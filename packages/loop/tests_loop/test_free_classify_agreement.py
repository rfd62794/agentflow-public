"""free_classify_agreement: the offline blocked-classify agreement harness.

Fakes only: tmp_path death dirs, canned jsonl, an injected `ask`. No network,
no real death dir, no real log files, no repo writes.
"""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import config as af_config
from agentflow_loop import free_classify_agreement as fca


def write_jsonl(path: Path, records) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        for rec in records:
            handle.write(json.dumps(rec) + "\n")


def death_dir(tmp_path, *, deaths=(), unknowns=(), runs=(),
              log_text="boom log tail"):
    """A DISPATCH_LOG_DIR-shaped tmp dir: both death files + runs.jsonl +
    one real run log."""
    d = tmp_path / "logs"
    d.mkdir(parents=True, exist_ok=True)
    write_jsonl(d / fca.DEATH_EVENTS, deaths)
    write_jsonl(d / fca.UNKNOWN_SIGNATURES, unknowns)
    write_jsonl(d / fca.RUNS_FILE, runs)
    log = d / "run1.log"
    log.write_text(log_text, encoding="utf-8")
    return d, log


def ok_ask(text):
    return lambda prompt: (True, text, {"model": "m1"})


# ---- load_deaths ------------------------------------------------------------

def test_load_deaths_merges_sorts_caps_and_counts(tmp_path):
    deaths = [{"at": "2026-10-01T01:00:00", "repo": "R", "directive": "A",
               "signature": "daily_quota"},
              {"at": "2026-10-03T01:00:00", "repo": "R", "directive": "B",
               "signature": "refused_confirmation"}]
    unknowns = [{"at": "2026-10-02T01:00:00", "repo": "R", "directive": "C",
                 "diagnosis": "?", "log_tail": "tail-c"}]
    d, log = death_dir(tmp_path, deaths=deaths, unknowns=unknowns)
    write_jsonl(d / fca.RUNS_FILE,
                [{"repo": "R", "file": "A", "log": str(d / "nope.log")},
                 {"repo": "R", "file": "B", "log": str(log)}])
    rows = fca.load_deaths(d, limit=30)
    assert [r["directive"] for r in rows] == ["B", "C", "A"]   # newest first
    assert rows[0]["truth"] == "refused_confirmation"
    assert rows[0]["log_tail"].endswith("boom log tail")       # tail from run log
    assert rows[1]["truth"] == "unknown"                       # unknown_signatures
    assert rows[1]["log_tail"] == "tail-c"                     # tail on record
    assert rows[2]["skip"] == "unreadable"                     # run log missing
    # limit caps; malformed lines skip; missing files read empty.
    assert len(fca.load_deaths(d, limit=1)) == 1
    (d / fca.DEATH_EVENTS).write_text(
        '{"at":"2026-10-04T00:00:00","repo":"R","directive":"Z",'
        '"signature":"daily_quota"}\nNOT JSON\n', encoding="utf-8")
    rows = fca.load_deaths(d)
    assert rows[0]["directive"] == "Z"
    assert fca.load_deaths(tmp_path / "nothing") == []


def test_load_deaths_protected_skip(tmp_path):
    deaths = [{"at": "2026-10-01T01:00:00", "repo": "Prot", "directive": "A",
               "signature": "daily_quota"}]
    d, _ = death_dir(tmp_path, deaths=deaths)
    rows = fca.load_deaths(d, protected={"Prot"})
    assert rows[0]["skip"] == "protected-skipped"
    assert rows[0]["log_tail"] == ""       # the protected log was never read


# ---- ask_label ----------------------------------------------------------------

def test_ask_label_parses_and_fails_honestly():
    assert fca.ask_label("t", ok_ask("daily_quota")) == "daily_quota"
    assert fca.ask_label("t", ok_ask("daily_quota.")) == "daily_quota"
    assert fca.ask_label("t", ok_ask("Daily_Quota\nit hit the cap")) \
        == "daily_quota"
    assert fca.ask_label("t", ok_ask("some prose\nrefused_confirmation")) \
        == "refused_confirmation"
    assert fca.ask_label("t", lambda p: (False, "denied", {})) == "error"
    assert fca.ask_label("t", ok_ask("blargh nonsense words")) == "unparseable"


# ---- compare / render -----------------------------------------------------------

ROWS = [
    {"repo": "R", "directive": "A", "truth": "daily_quota",
     "free_label": "daily_quota", "evidence": "e"},
    {"repo": "R", "directive": "B", "truth": "daily_quota",
     "free_label": "unparseable", "evidence": "e"},
    {"repo": "R", "directive": "C", "truth": "unknown",
     "free_label": "unknown", "evidence": "e"},
    {"repo": "R", "directive": "D", "truth": "unknown",
     "free_label": "error", "evidence": "e"},
    {"repo": "R", "directive": "E", "truth": "x",
     "free_label": "unreadable", "evidence": ""},
]


def test_compare_exact_numbers():
    out = fca.compare(ROWS)
    assert out["scored"] == 4 and out["matches"] == 2
    assert out["rate"] == pytest.approx(50.0)
    assert out["unreadable"] == 1
    assert out["confusion"]["daily_quota"] == {"daily_quota": 1,
                                               "unparseable": 1}
    assert out["confusion"]["unknown"] == {"unknown": 1, "error": 1}
    misses = out["misses"]["daily_quota"]
    assert misses["n"] == 2 and misses["matched"] == 1
    assert misses["wrong"] == [{"directive": "B", "free_label": "unparseable"}]


def test_render_full_and_empty():
    report = {"date": "2026-10-04", "models": ["m1"], "requested": 30,
              "rows": ROWS, **fca.compare(ROWS)}
    text = fca.render(report)
    assert "2/4 = 50.0% - FAIL" in text
    assert "| truth \\ label |" in text
    assert "Small-sample note: only 4" in text
    empty = fca.render({"date": "d", "models": [], "requested": 30,
                        "rows": [], **fca.compare([])})
    assert "0/0 = n/a - FAIL" in empty


# ---- main: at most --limit free calls ---------------------------------------------

def test_main_calls_at_most_limit(tmp_path, monkeypatch):
    d, log = death_dir(tmp_path)
    deaths = [{"at": f"2026-10-{(i % 28) + 1:02d}T00:00:00", "repo": "R",
               "directive": f"D{i}", "signature": "daily_quota"}
              for i in range(40)]
    runs = [{"repo": "R", "file": f"D{i}", "log": str(log)} for i in range(40)]
    write_jsonl(d / fca.DEATH_EVENTS, deaths)
    write_jsonl(d / fca.RUNS_FILE, runs)

    settings = SimpleNamespace(free={"providers": ["fake"]},
                             state_dir=tmp_path)
    monkeypatch.setattr(af_config, "load", lambda: settings)
    from directive_queue_mcp import config as queue_config
    monkeypatch.setattr(queue_config, "DISPATCH_LOG_DIR", d)
    monkeypatch.setattr(queue_config, "PROTECTED_REPOS", frozenset())
    calls = []
    from agentflow_free import client
    monkeypatch.setattr(client, "ask",
                        lambda lane, prompt, *, kind, settings=None,
                        read_secret=None, **kw:
                        calls.append(prompt) or
                        (True, "daily_quota\nevidence", {"model": "m1"}))
    out_md = tmp_path / "out.md"
    monkeypatch.setattr(fca, "REPORT_PATH", out_md)
    assert fca.main(["--limit", "5"]) == 0
    assert len(calls) == 5                # at most --limit free calls
    text = out_md.read_text(encoding="utf-8")
    assert "5/5 = 100.0% - PASS" in text
