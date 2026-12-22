"""`agentflow health` rendering: the <=40-line screen and stable JSON.

The fixture document is the directive's measurable gate: 1 down peer, 33 Review
rows over a cap of 6, 2 dead runs in 24h (usage-limit and test-red), 3 pending
decisions - `needs you` is the last line and the exit code is 1.
"""

import json
from datetime import datetime
from types import SimpleNamespace

from agentflow_loop import health, health_render
from agentflow_loop.decisions import Decision

NOW = datetime(2026, 10, 11, 12, 0, 0)


def doc():
    """The gate fixture install: down cloud peer, over-cap Review pile, dead
    runs with causes, three decisions waiting."""
    return {
        "installs": {"state": "down", "items": [
            {"name": "laptop", "state": "up",
             "evidence": "this install; 1 live run(s)"},
            {"name": "tower", "state": "unknown",
             "evidence": "no heartbeat data"},
            {"name": "cloud", "state": "down",
             "evidence": "not on tailnet"}]},
        "overseers": {"state": "up", "live": 1, "stalled": 0,
                      "evidence": "children: 1 live (agentflow/x.md pid 9); "
                                  "beat: last 2026-10-11T09:12:00"},
        "budget": {"state": "ok", "devin": 42.0, "claude_window": None},
        "queue": {"state": "ok",
                  "counts": {"Review": 33, "Approved": 0, "Queued": 0,
                             "In progress": 2, "Blocked": 1},
                  "piles": [{"repo": "AgentFlow", "pile": 33, "cap": 6}]},
        "runs": {"state": "ok", "alive": 1, "dead_24h": 2,
                 "causes": [{"cause": "usage-limit", "n": 1},
                            {"cause": "test-red", "n": 1}],
                 "sweep_dead": 0},
        "needs_you": {"state": "ok", "items": [
            {"n": 2, "repo": "AgentFlow", "title": "First", "status": "Blocked",
             "waiting_on": []},
            {"n": 5, "repo": "AgentFlow", "title": "Second", "status": "Review",
             "waiting_on": []},
            {"n": 8, "repo": "AgentFlow", "title": "Third", "status": "Queued",
             "waiting_on": ["Deps_A"]}]},
    }


def settings(tmp_path, **kw):
    base = dict(name="tower", workspace=tmp_path / "ws",
                state_dir=tmp_path / "state", protected=frozenset(),
                collective={}, budget={})
    base.update(kw)
    return SimpleNamespace(**base)


def seams(**kw):
    base = dict(
        now=lambda: NOW, build=lambda: {},
        queue_doc=lambda: {"queue": {"agentflow": {}, "other": {}}},
        peers_state=lambda: {"entries": []}, cloud_peer=lambda: None,
        tailscale_status=lambda: None,
        children_line=lambda: "children: none live",
        beat_line=lambda: "beat: last 2026-10-11T11:00:00",
        live_children=lambda: [], review_piles=lambda: [],
        quota=lambda: {"available": True, "weekly_pct": 42.0},
        spend_picture=lambda: {"agents": []},
        sweep=lambda settings, apply=True, **kw: {},
        death_events=lambda: ([], 0), decisions=lambda: [],
    )
    base.update(kw)
    return SimpleNamespace(**base)


# --- the screen ---------------------------------------------------------------


def test_needs_you_lists_decisions_and_is_the_last_line(tmp_path):
    rows = [Decision(8, "AgentFlow", "a.md", "Reviewable work", "Review"),
            Decision(2, "Other", "b.md", "Stuck run", "Blocked"),
            Decision(5, "AgentFlow", "c.md", "Queued work", "Queued",
                     waiting_on=("Deps_A",))]
    collected = health.collect(settings(tmp_path), seams(decisions=lambda: rows))
    items = collected["needs_you"]["items"]
    assert [i["n"] for i in items] == [2, 5, 8]
    assert items[0]["repo"] == "Other"
    assert items[1]["waiting_on"] == ["Deps_A"]
    text = health_render.render(collected)
    assert text.splitlines()[-1].startswith("needs you:  3")
    assert "(agentflow decisions)" in text.splitlines()[-1]


def test_zero_needs_you_prints_nothing_and_exits_0(tmp_path):
    collected = health.collect(settings(tmp_path), seams())
    assert collected["needs_you"]["items"] == []
    assert health.exit_code(collected) == 0
    assert health_render.render(collected).splitlines()[-1] == "needs you:  nothing"


def test_render_fits_40_lines_and_json_is_stable(tmp_path):
    text = health_render.render(doc())
    lines = text.splitlines()
    assert len(lines) <= 40
    assert lines[-1].startswith("needs you:  3")
    assert "pile AgentFlow 33/6" in text
    assert "usage-limit x1" in text and "test-red x1" in text
    assert health.exit_code(doc()) == 1
    j1 = health_render.render_json(doc())
    assert j1 == health_render.render_json(json.loads(j1))
    assert '"evidence"' not in j1          # ages tick; an unchanged install diffs clean


def test_render_scrubs_a_doc_built_elsewhere():
    """render() must scrub by itself: a doc that never passed through collect
    can carry tokens and home paths in its free-text fields, and the JSON
    projection keeps titles - so it is scrubbed there too."""
    token = "ghp_" + "z9" * 12
    dirty = {
        "installs": {"state": "up", "items": [
            {"name": "p2", "state": "down",
             "evidence": f"peer {token} under /home/realname/x"}]},
        "overseers": {"state": "up", "live": 1, "stalled": 0,
                      "evidence": f"children: {token}; beat: {token}"},
        "needs_you": {"state": "ok", "items": [
            {"n": 1, "repo": "R", "title": f"Ship {token}",
             "status": "Review", "waiting_on": []}]},
    }
    text = health_render.render(dirty)
    assert token not in text and "realname" not in text
    assert "[redacted]" in text and "[user]" in text
    assert token not in health_render.render_json(dirty)   # titles ride the JSON
