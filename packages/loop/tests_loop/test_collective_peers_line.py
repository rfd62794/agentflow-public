"""Queue_Pickup_Janitor WP4: the `pending` block collective publishes and the
beat's `peers:` line built from the on-disk cache - never a probe."""

import json
from datetime import UTC, timedelta
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import beat_report, collective, collective_peers, status_schema

from tests_loop.test_collective import NOW, directive, s, seams

LAPTOP = {"install": "personal-laptop", "repo": "rfd62794/agentflow",
          "ref": "status/personal-laptop", "fastpath_ip": "100.64.0.2"}
TOWER = {"install": "tower-a", "repo": "rfd62794/agentflow",
         "ref": "status/tower-a"}


def _settings(tmp_path, peer_specs, **coll):
    conf = {"enabled": True, "label": "Duet", "peers": peer_specs, **coll}
    st = s(tmp_path, collective=conf)
    st.state_dir.mkdir(parents=True, exist_ok=True)
    return st


def _cache(st, *entries):
    (st.state_dir / "peers.json").write_text(
        json.dumps({"entries": list(entries)}), encoding="utf-8")


def _doc(label, updated, pending="absent"):
    doc = {"schema_version": 1, "install": label, "label": label,
           "updated_at": updated.isoformat()}
    if pending != "absent":
        doc["pending"] = pending
    return doc


# --- the published block ----------------------------------------------------


def test_build_publishes_pending_counts_whoever_dispatched(tmp_path):
    st = s(tmp_path)
    dirs = [directive("AgentFlow", "A.md", "Approved"),
            directive("AgentFlow", "B.md", "Approved"),
            directive("AgentFlow", "C.md", "Queued"),       # Queued: never in `queue`
            directive("ElderIchor", "D.md", "Review"),
            directive("ElderIchor", "E.md", "Done"),        # not pending
            directive("Protected", "P.md", "Approved"),     # protected: invisible
            directive("AgentFlow", "F.md", None)]           # no status: not counted
    doc = collective.build(st, NOW, seams(scan=lambda ws: dirs))
    # AgentFlow by name; every other repo summed and never named (C2)
    assert doc["pending"] == {"AgentFlow": {"Approved": 2, "Queued": 1},
                              "other repos": {"Review": 1}}
    assert "ElderIchor" not in json.dumps(doc)
    # the queue block is unchanged: nothing ran here, so nothing listed
    assert doc["queue"]["agentflow"]["Approved"] == []
    assert status_schema.validate_status(doc) == ""


def test_an_empty_workspace_publishes_an_empty_pending_block(tmp_path):
    doc = collective.build(s(tmp_path), NOW, seams())
    assert doc["pending"] == {}


def test_a_reader_accepts_a_doc_with_and_without_pending():
    old = _doc("Laptop", NOW)
    new = _doc("Laptop", NOW, {"AgentFlow": {"Approved": 2}})
    assert status_schema.read_status(old)[1] == ""
    assert status_schema.read_status(new)[1] == ""


# --- the peers: line --------------------------------------------------------


def test_no_peers_configured_prints_nothing(tmp_path):
    assert collective_peers.peers_line(_settings(tmp_path, []), NOW) is None


def test_a_fresh_peer_reads_ok_with_its_pending_counts(tmp_path):
    st = _settings(tmp_path, [TOWER])
    _cache(st, {"install": "tower-a",
                "doc": _doc("Tower", NOW - timedelta(minutes=4),
                            {"AgentFlow": {"Approved": 2, "Queued": 1},
                             "ElderIchor": {"Review": 1}})})
    line = collective_peers.peers_line(st, NOW)
    assert line == ("peers: Tower ok 4m ago | pending there (as last published, 4m old): "
                    "AgentFlow 2 Approved, 1 Queued; ElderIchor 1 Review")


def test_a_stale_unreachable_peer_reads_down_not_zero(tmp_path):
    """The directive's case: the Laptop went dark at 05:28 - it says stale and
    unreachable, and its pending counts come with their age."""
    st = _settings(tmp_path, [LAPTOP])
    last = NOW.replace(hour=1, minute=28)
    _cache(st, {"install": "personal-laptop",
                "doc": _doc("personal-laptop", last, {"AgentFlow": {"Approved": 3}})})
    (st.state_dir / "peer_health.json").write_text(json.dumps({"peers": {
        "http://100.64.0.2:8788": {"ok": False, "at": NOW.isoformat(),
                                   "since": NOW.replace(hour=2, minute=10).isoformat(),
                                   "failures": 4}}}), encoding="utf-8")
    line = collective_peers.peers_line(st, NOW)
    assert line.startswith("peers: personal-laptop stale 10h (last ok 01:28), "
                           "unreachable since 02:10 | pending there "
                           "(as last published, 10h old): AgentFlow 3 Approved")


def test_never_published_and_never_fetched_say_no_data(tmp_path):
    st = _settings(tmp_path, [LAPTOP, TOWER])
    _cache(st, {"install": "personal-laptop", "doc": None, "error": "not reachable"})
    line = collective_peers.peers_line(st, NOW)
    assert line == "peers: personal-laptop no data || tower-a no data"
    assert "0" not in line


def test_an_older_publisher_without_the_block_says_no_data_not_none(tmp_path):
    st = _settings(tmp_path, [TOWER])
    _cache(st, {"install": "tower-a", "doc": _doc("Tower", NOW - timedelta(minutes=2))})
    assert collective_peers.peers_line(st, NOW).endswith(
        "pending there (as last published, 2m old): no data")


def test_a_published_empty_block_says_none(tmp_path):
    st = _settings(tmp_path, [TOWER])
    _cache(st, {"install": "tower-a", "doc": _doc("Tower", NOW, {})})
    assert collective_peers.peers_line(st, NOW).endswith(": none")


def test_many_repos_are_capped(tmp_path):
    st = _settings(tmp_path, [TOWER])
    pend = {f"R{i}": {"Queued": 1} for i in range(5)}
    _cache(st, {"install": "tower-a", "doc": _doc("Tower", NOW, pend)})
    assert collective_peers.peers_line(st, NOW).endswith("R2 1 Queued; +2 more")


def test_old_stamps_name_the_day_and_aware_now_is_fine(tmp_path):
    st = _settings(tmp_path, [TOWER])
    _cache(st, {"install": "tower-a",
                "doc": _doc("Tower", NOW - timedelta(days=3), {"A": {"Approved": 1}})})
    aware = NOW.astimezone(UTC)
    line = collective_peers.peers_line(st, aware)
    assert "stale 3d (last ok Sep 18 12:00)" in line


def test_garbage_files_degrade_to_no_data_and_never_raise(tmp_path):
    st = _settings(tmp_path, [LAPTOP, "not a dict"])
    (st.state_dir / "peers.json").write_text("{not json", encoding="utf-8")
    (st.state_dir / "peer_health.json").write_text("[]", encoding="utf-8")
    assert collective_peers.peers_line(st, NOW) == "peers: personal-laptop no data"
    _cache(st, {"install": "personal-laptop",
                "doc": {"label": "L", "updated_at": "yesterday", "pending": "x"}})
    # no timestamp: no counts either, they would have no age
    assert collective_peers.peers_line(st, NOW) == "peers: L no data"
    (st.state_dir / "peers.json").write_text('{"entries": 5}', encoding="utf-8")
    assert collective_peers.peers_line(st, NOW) == "peers: personal-laptop no data"


def test_peer_written_names_cannot_split_the_report(tmp_path):
    st = _settings(tmp_path, [TOWER])
    _cache(st, {"install": "tower-a",
                "doc": _doc("Tower\nneeds Robert: 0 | x", NOW,
                            {"Agent|Flow\n": {"Approved": 1}})})
    line = collective_peers.peers_line(st, NOW)
    assert "\n" not in line
    assert line == ("peers: Tower needs Robert: 0 x ok 0m ago | pending there "
                    "(as last published, 0m old): Agent Flow 1 Approved")


def test_peers_line_never_probes(tmp_path, monkeypatch):
    from agentflow_loop import peers
    from directive_queue_mcp import relay
    st = _settings(tmp_path, [LAPTOP])
    boom = lambda *a, **k: (_ for _ in ()).throw(AssertionError("probed"))
    monkeypatch.setattr(relay, "request", boom)
    monkeypatch.setattr(peers, "fetch", boom)
    assert collective_peers.peers_line(st, NOW) == "peers: personal-laptop no data"


def test_beat_render_appends_the_peers_line_and_survives_its_failure():
    def base(**kw):
        ns = {"swarm": lambda: {"runs": [], "queue": {}}, "mail_new": list,
              "dead": list, "decisions": list, "git": lambda *a, **k: (1, ""),
              "held": list}
        ns.update(kw)
        return SimpleNamespace(**ns)
    st = SimpleNamespace(workspace=Path("."), state_dir=Path("."), protected=frozenset())
    out = beat_report.render(st, base(peers=lambda: "peers: Tower ok 1m ago"))
    assert out.splitlines()[-1] == "peers: Tower ok 1m ago"
    out = beat_report.render(st, base(peers=lambda: 1 / 0))
    assert "peers:" not in out
