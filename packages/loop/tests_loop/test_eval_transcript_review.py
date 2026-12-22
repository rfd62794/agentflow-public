"""Weekly transcript review: the failure pool, the deterministic sample, the
idempotent packet write, and the sentinel a specialists job's skip_if reads."""

import json

from datetime import datetime, timedelta
from types import SimpleNamespace

from agentflow_loop import eval_transcript_review as tr
from agentflow_loop import scorecard


def attempt(repo="AgentFlow", directive="D.md", outcome="blocked",
            cause="refused", started="2026-10-08 10:00", agent="devin",
            install="personal-laptop"):
    a = scorecard.Attempt(repo=repo, directive=directive, agent=agent,
                          install=install, model="m", agent_type="-",
                          started=started, outcome=outcome, cause=cause,
                          note="a tool call was rejected")
    return a


def logs(tmp_path, entries):
    """A runs.jsonl + the log files it names. entries: [(file, started, text)]."""
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    records = []
    for i, (file, started, text) in enumerate(entries):
        log = log_dir / f"run{i}.log"
        log.write_text(text, encoding="utf-8")
        records.append({"repo": "AgentFlow", "file": file, "started": started,
                        "log": str(log)})
    (log_dir / "runs.jsonl").write_text(
        "\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    return log_dir


def test_pool_keeps_recent_failures_with_readable_logs(tmp_path):
    now = datetime.now()
    d3, d2 = now - timedelta(days=3), now - timedelta(days=2)
    d3s, d2s = d3.strftime("%Y-%m-%d %H:%M"), d2.strftime("%Y-%m-%d %H:%M")
    d3i, d2i = d3.isoformat(timespec="seconds"), d2.isoformat(timespec="seconds")
    log_dir = logs(tmp_path, [
        ("a.md", d3i, "transcript a"),
        ("b.md", d2i, "transcript b")])
    since = now - timedelta(days=7)
    attempts = [
        attempt(directive="a.md", started=d3s),
        attempt(directive="b.md", started=d2s, outcome="killed"),
        attempt(directive="c.md", started=d2s),                    # no run record
        attempt(directive="a.md", started="2026-09-01 10:00"),     # too old
        attempt(directive="a.md", started=(d2 + timedelta(hours=2)).strftime("%Y-%m-%d %H:%M"),
                outcome="review"),                               # not a failure
    ]
    out = tr.pool(attempts, since=since, log_dir=log_dir)
    assert [r["directive"] for r in out] == ["b.md", "a.md"]   # newest first
    assert out[0]["log"].endswith("run1.log")


def test_pool_never_samples_a_protected_repo(tmp_path):
    log_dir = logs(tmp_path, [("x.md", "2026-10-09T10:00:00", "t")])
    since = datetime.now() - timedelta(days=7)
    out = tr.pool([attempt(repo="ProtectedLists", directive="x.md",
                           started="2026-10-09 10:00")],
                  since=since, log_dir=log_dir,
                  protected=frozenset({"ProtectedLists"}))
    assert out == []


def test_sample_is_deterministic_per_week():
    candidates = [{"directive": f"d{i}.md"} for i in range(10)]
    a = tr.sample(candidates, 5, "2026-W41")
    b = tr.sample(candidates, 5, "2026-W41")
    assert a == b and len(a) == 5
    # fewer candidates than n: all of them, in order
    assert tr.sample(candidates[:3], 5, "2026-W41") == candidates[:3]


def test_packet_text_lists_items_and_questions():
    text = tr.packet_text("2026-W41",
                          [{"repo": "AgentFlow", "directive": "D.md",
                            "agent": "devin", "install": "laptop",
                            "started": "2026-10-08 10:00",
                            "outcome": "blocked", "cause": "refused",
                            "note": "a tool call was rejected",
                            "log": "C:/logs/run0.log"}],
                          pool_size=7)
    assert "# Transcript review 2026-W41" in text
    assert "1 of 7 failed attempts" in text
    assert "C:/logs/run0.log" in text and "Findings" in text
    assert "never writes the queue" in text


def test_main_writes_once_then_serves_the_sentinel(tmp_path, capsys,
                                                  monkeypatch):
    from agentflow_loop import eval_run
    from directive_queue_mcp import config as qconfig
    recent = datetime.now() - timedelta(days=2)
    log_dir = logs(tmp_path, [("a.md", recent.isoformat(timespec="seconds"),
                              "transcript")])
    monkeypatch.setattr(eval_run, "_settings",
                        lambda: SimpleNamespace(state_dir=tmp_path, free={}))
    monkeypatch.setattr(qconfig, "DISPATCH_LOG_DIR", log_dir)
    monkeypatch.setattr(qconfig, "PROTECTED_REPOS", ())
    monkeypatch.setattr(scorecard, "collect",
                        lambda ws, protected: [
                            attempt(directive="a.md",
                                    started=recent.strftime("%Y-%m-%d %H:%M"))])
    out_dir = tmp_path / "packets"
    args = SimpleNamespace(week="2026-W41", out=str(out_dir), n=None,
                           workspace=None, force=False)
    assert tr.main(args) == 0
    packet = out_dir / "2026-W41.md"
    assert packet.exists() and "a.md" in packet.read_text(encoding="utf-8")
    assert "1 of 1 failures sampled" in capsys.readouterr().out
    # second call: the sentinel a specialists job's skip_if matches
    assert tr.main(args) == 0
    assert "already written" in capsys.readouterr().out
    # --force rewrites
    args.force = True
    assert tr.main(args) == 0
    assert "failures sampled" in capsys.readouterr().out
