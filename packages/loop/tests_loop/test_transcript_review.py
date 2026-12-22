"""The weekly transcript-review job's command: the stratified sample, the
redacted bundle, and the NO_CANDIDATES / judge_egress contract the specialists
job's skip_if and the transcript-egress rule depend on."""

import json

from datetime import datetime, timedelta
from types import SimpleNamespace

from agentflow_loop import scorecard
from agentflow_loop import transcript_review as tr

NOW = datetime(2026, 10, 10, 10, 0)          # a Saturday


def item(i, cause="refused", days_ago=1, repo="AgentFlow", outcome="blocked"):
    return {"repo": repo, "directive": f"d{i}.md", "agent": "devin",
            "install": "personal-laptop",
            "started": (NOW - timedelta(days=days_ago)).strftime("%Y-%m-%d %H:%M"),
            "outcome": outcome, "cause": cause, "note": "a tool call was rejected",
            "directive_head": f"# d{i}", "log_tail": f"transcript {i}"}


def test_sample(monkeypatch):
    from directive_queue_mcp import config as qconfig
    monkeypatch.setattr(qconfig, "PROTECTED_REPOS", ("ProtectedLists",))
    pool = ([item(i) for i in range(8)]
            + [item(100 + i, cause="stalled") for i in range(2)]
            + [item(200, repo="ProtectedLists"),      # protected: never sampled
               item(201, days_ago=30),                 # outside the 7-day window
               item(202, outcome="review")])           # not a failure
    picked = tr.sample(pool, NOW, k=5, days=7)
    assert len(picked) == 5                                     # bounded by k
    assert {p["cause"] for p in picked} == {"refused", "stalled"}   # stratified
    assert all(p["repo"] != "ProtectedLists" for p in picked)
    # deterministic for a given seed and week: same call, same answer
    assert tr.sample(pool, NOW, k=5, days=7) == picked
    assert (tr.sample(pool, NOW, k=5, days=7, seed="pin")
            == tr.sample(pool, NOW, k=5, days=7, seed="pin"))
    assert len(tr.sample(pool, NOW, k=3, days=7)) == 3
    # a pool no bigger than k comes back whole
    assert tr.sample(pool[:3], NOW, k=5, days=7) == pool[:3]


def test_bundle_redacted():
    token = "ghp_abcdefghij0123456789ABCDEF"
    it = item(1)
    it["directive_head"] = f"# d1\ntoken={token}"
    it["log_tail"] = f"normal output\nAPI_KEY={token}\nmore"
    out = tr.bundle([it], secrets_file=None)
    assert token not in out
    assert "[redacted]" in out
    assert "transcript-review: 1 sampled failure (causes: refused 1)" in out
    assert "AgentFlow/d1.md" in out and "a tool call was rejected" in out


def test_skip_and_egress(tmp_path, capsys, monkeypatch):
    from agentflow_loop import eval_run
    from directive_queue_mcp import config as qconfig
    monkeypatch.setattr(qconfig, "PROTECTED_REPOS", ())
    monkeypatch.setattr(scorecard, "collect", lambda ws, protected: [])
    args = SimpleNamespace(days=7, k=5, seed=None, workspace=None)
    # without the opt-in the command refuses before touching anything
    monkeypatch.setattr(eval_run, "_settings",
                        lambda: SimpleNamespace(state_dir=tmp_path, free={}))
    assert tr.main(args, now=NOW) == 2
    assert "judge_egress" in capsys.readouterr().out
    # opted in but an empty week: exactly NO_CANDIDATES - the job's skip_if
    monkeypatch.setattr(eval_run, "_settings",
                        lambda: SimpleNamespace(state_dir=tmp_path,
                                                free={"judge_egress": True}))
    assert tr.main(args, now=NOW) == 0
    assert capsys.readouterr().out.strip() == "NO_CANDIDATES"
    # a real candidate prints its bundle block
    ws = tmp_path / "ws"
    (ws / "AgentFlow" / "docs" / "directives").mkdir(parents=True)
    (ws / "AgentFlow" / "docs" / "directives" / "a.md").write_text("# a")
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    log = log_dir / "run0.log"
    log.write_text("transcript a", encoding="utf-8")
    (log_dir / "runs.jsonl").write_text(
        json.dumps({"repo": "AgentFlow", "file": "a.md",
                    "started": "2026-10-09T10:00:00", "log": str(log)}) + "\n",
        encoding="utf-8")
    monkeypatch.setattr(qconfig, "DISPATCH_LOG_DIR", log_dir)
    monkeypatch.setattr(scorecard, "collect", lambda ws, protected: [
        scorecard.Attempt(repo="AgentFlow", directive="a.md", agent="devin",
                          install="personal-laptop", model="m", agent_type="-",
                          started="2026-10-09 10:00", outcome="blocked",
                          cause="refused", note="a tool call was rejected")])
    args2 = SimpleNamespace(days=7, k=5, seed=None, workspace=str(ws))
    assert tr.main(args2, now=NOW) == 0
    out = capsys.readouterr().out
    assert "transcript-review: 1 sampled failure" in out
    assert "AgentFlow/a.md" in out and "transcript a" in out
