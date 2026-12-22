"""Oversight over the swarm as data (Claude Desktop): every read returns a dict, caps its
lists, never raises, spends no run; only a human may set the power mode."""

from datetime import datetime
from types import SimpleNamespace

from agentflow_loop import oversight
from agentflow_loop.doctor import Finding
from tests_loop.test_tick import NOW, d, fake_deps, settings


def st(tmp_path):
    s = settings(tmp_path)
    s.state_dir.mkdir(parents=True, exist_ok=True)
    return s


def test_swarm_status_joins_self_and_peers_and_caps_the_list(tmp_path):
    s = st(tmp_path)
    peers = [{"install": f"p{i}", "doc": {"head": "abc"}} for i in range(5)]
    out = oversight.swarm_status(s, 2, build=lambda st_, now: {"install": "t", "head": "h"},
                                 peers_cached=lambda st_, now: peers, now=NOW.astimezone())
    assert out["self"]["head"] == "h" and out["install"] == "t"
    assert [p["install"] for p in out["peers"]["items"]] == ["p0", "p1"] and out["peers"]["more"] == 3


def test_swarm_status_carries_the_hubs_connected_entities(tmp_path):
    """The hub's live presence rows ride the existing aggregation point - not a
    second status surface (mcp-entities spec §4)."""
    s = st(tmp_path)
    rows = [{"entity": "devin-ide", "actor": "devin-ide-laptop", "kind": "worker"},
            {"entity": "devin-obs", "actor": "devin-obs-observer", "kind": "client"}]
    out = oversight.swarm_status(s, build=lambda st_, now: {"install": "t"},
                                 peers_cached=lambda st_, now: [],
                                 connected=lambda: {"items": rows},
                                 now=NOW.astimezone())
    assert [r["entity"] for r in out["connected_entities"]["items"]] == [
        "devin-ide", "devin-obs"]


def test_swarm_status_survives_a_connected_entities_error(tmp_path):
    """A hub that cannot answer narrows connected_entities to
    {"items": [], "error": ...} - it never blanks out self/peers with it."""
    s = st(tmp_path)
    out = oversight.swarm_status(s, build=lambda st_, now: {"install": "t", "head": "h"},
                                 peers_cached=lambda st_, now: [{"install": "tower"}],
                                 connected=lambda: {"items": [],
                                                    "error": "hub unreachable at x"},
                                 now=NOW.astimezone())
    assert out["connected_entities"] == {"items": [], "error": "hub unreachable at x"}
    assert out["self"]["head"] == "h" and out["peers"]["items"][0]["install"] == "tower"


def test_runs_lists_only_live_runs_newest_first_with_liveness(tmp_path):
    recs = {("a", "1.md"): {"repo": "AgentFlow", "file": "1.md", "agent": "devin", "pid": 1,
                            "started": "2026-09-24T08:00:00", "proc_started": 123.0, "log": "l1"},
            ("a", "2.md"): {"repo": "Other", "file": "2.md", "agent": "claude", "pid": 2,
                            "started": "2026-09-24T09:00:00", "log": "l2"},
            ("a", "3.md"): {"repo": "AgentFlow", "file": "3.md", "pid": 3,
                            "started": "2026-09-24T07:00:00"}}
    out = oversight.runs(st(tmp_path), last_runs=lambda: recs,
                         pid_alive=lambda pid, started=None: pid != 3,
                         now=datetime(2026, 9, 24, 9, 30))
    items = out["runs"]["items"]
    assert [r["file"] for r in items] == ["2.md", "1.md"]
    assert items[0]["liveness"] == "unverified" and items[1]["liveness"] == "verified"
    assert items[0]["elapsed_s"] == 1800 and items[1]["log"] == "l1"


def test_decisions_are_rows_with_actionability_and_skip_protected_repos(tmp_path):
    s = st(tmp_path)
    s.protected = frozenset({"Service"})
    deps = fake_deps([d("R", "A.md", "Review"), d("R", "B.md", "Blocked"),
                      d("Service", "C.md", "Blocked")], [])
    out = oversight.decisions(s, deps=deps)
    rows = out["decisions"]["items"]
    assert {r["file"] for r in rows} == {"A.md", "B.md"}
    review = next(r for r in rows if r["file"] == "A.md")
    assert review["actionable"] is False and isinstance(review["waiting_on"], list)
    assert all(isinstance(r["n"], int) for r in rows)


def _notes(tmp_path):
    folder = tmp_path / "docs" / "notes"
    folder.mkdir(parents=True)
    (folder / "2026-09-23-old.md").write_text("# Old\n\nolder text\n", encoding="utf-8")
    (folder / "2026-09-24-new.md").write_text(
        "# New thing\n\n**From:** laptop. " + "x" * 500 + "\nsecond line\n\n## Next\nmore\n",
        encoding="utf-8")
    (folder / "README.txt").write_text("not a note", encoding="utf-8")
    return tmp_path


def test_notes_newest_first_with_title_first_paragraph_and_resource_uri(tmp_path):
    root = _notes(tmp_path)
    items = oversight.notes(root)["notes"]["items"]
    assert [n["file"] for n in items] == ["2026-09-24-new.md", "2026-09-23-old.md"]
    assert items[0]["title"] == "New thing" and items[0]["first_paragraph"].startswith("**From:**")
    assert items[0]["first_paragraph"].endswith("...") and len(items[0]["first_paragraph"]) == 403
    assert items[0]["uri"] == "agentflow://notes/2026-09-24-new.md"
    assert [n["file"] for n in oversight.notes(root, since="2026-09-24")["notes"]["items"]] == \
        ["2026-09-24-new.md"]
    assert oversight.notes(root, limit=1)["notes"]["more"] == 1


def test_a_note_resource_is_one_plain_file_never_a_path_out(tmp_path):
    root = _notes(tmp_path)
    assert oversight.note_text(root, "2026-09-23-old.md").startswith("# Old")
    for bad in ("../../etc/passwd", "..md", "sub/x.md", ""):
        try:
            oversight.note_text(root, bad)
        except ValueError:
            continue
        raise AssertionError(f"{bad!r} was accepted")


def test_power_reads_for_anyone_and_sets_only_for_a_human(tmp_path):
    s = st(tmp_path)
    s.approvers = ("robert",)
    now = NOW.astimezone()
    assert oversight.power(s, now=now)["mode"] == "normal"
    refused = oversight.power(s, "paused", actor="devin", now=now)
    assert "Robert's" in refused["error"]
    assert oversight.power(s, now=now)["mode"] == "normal"                  # unchanged
    assert oversight.power(s, "low", "2h", actor="robert", now=now)["mode"] == "low"
    assert "unknown power mode" in oversight.power(s, "turbo", actor="robert", now=now)["error"]
    assert "bad duration" in oversight.power(s, "low", "soon", actor="robert", now=now)["error"]


def test_power_read_carries_the_records_set_by_and_reason(tmp_path):
    """An auto-detected gaming record reads back with its provenance - the API
    answer to "who put this install in gaming mode"."""
    s = st(tmp_path)
    s.approvers = ("robert",)
    now = NOW.astimezone()
    from agentflow_loop import power as pw
    pw.set_mode(s, "gaming", set_by="auto-detect", reason="gpu 82% >= 70%", now=now)
    out = oversight.power(s, now=now)
    assert out["mode"] == "gaming"
    assert out["record"]["set_by"] == "auto-detect"
    assert out["record"]["reason"] == "gpu 82% >= 70%"
    assert "gaming" in out["status"]


def test_may_set_power_covers_approvers_humans_and_delegated_setters(tmp_path):
    s = st(tmp_path)
    s.approvers = ("robert",)
    assert oversight.may_set_power(s, "robert") is True                # approver
    assert oversight.may_set_power(s, "robert-claude-laptop") is True  # HUMAN_ACTORS
    assert oversight.may_set_power(s, "devin-overseer") is False       # not delegated yet
    s.power = {"setters": ["devin-overseer"]}
    assert oversight.may_set_power(s, "devin-overseer") is True        # [power] setters
    assert oversight.may_set_power(s, "mallory") is False
    assert oversight._is_delegated_setter(s, "robert") is False
    assert oversight._is_delegated_setter(s, "robert-claude-laptop") is False
    assert oversight._is_delegated_setter(s, "devin-overseer") is True
    assert oversight._is_delegated_setter(s, "mallory") is False


def test_a_delegated_setter_needs_a_reason_and_an_approver_never_does(tmp_path):
    s = st(tmp_path)
    s.approvers = ("robert",)
    s.power = {"setters": ["devin-overseer"]}
    now = NOW.astimezone()
    refused = oversight.power(s, "low", actor="devin-overseer", now=now)
    assert "reason" in refused["error"] and "[power] setters" in refused["error"]
    assert oversight.power(s, now=now)["mode"] == "normal"             # unchanged
    out = oversight.power(s, "low", "2h", actor="devin-overseer",
                          reason="Robert 15:02: low for 2h", now=now)
    assert out["mode"] == "low"
    from agentflow_loop import power as pw
    rec = pw.read(s, now)
    assert rec["set_by"] == "mcp:devin-overseer"
    assert rec["reason"] == "Robert 15:02: low for 2h"
    # an approver is never asked for a reason, [power] setters or not
    assert oversight.power(s, "normal", actor="robert", now=now)["mode"] == "normal"


def test_send_power_request_returns_send_request_errors_as_dicts(tmp_path):
    s = st(tmp_path)
    out = oversight.send_power_request(s, "devin-overseer", "turbo", None,
                                       "Robert said so", actor="robert")
    assert "unknown power mode" in out["error"]
    assert "needs a mode" in oversight.send_power_request(s, "devin-overseer", None, None,
                                                        "x", actor="robert")["error"]


def test_doctor_is_the_json_findings_with_its_exit_code(tmp_path):
    found = [Finding("state_dir.writable", "ok", "state dir: fine", ""),
             Finding("identity.key", "fail", "identity: unreadable (x)", "check it")]
    out = oversight.doctor(st(tmp_path), findings=lambda settings: found)
    assert out["exit_code"] == 2 and out["findings"][1]["fix_hint"] == "check it"


def test_safe_turns_any_failure_into_an_error_dict():
    assert oversight.safe(lambda: 1 / 0) == {"error": "ZeroDivisionError: division by zero"}


def test_the_server_tools_answer_an_error_when_the_install_config_is_missing(monkeypatch):
    from directive_queue_mcp import server
    monkeypatch.setenv("AGENTFLOW_CONFIG", "/nonexistent/agentflow.toml")
    for tool in (server.swarm_status, server.runs, server.decisions, server.doctor):
        assert "could not be loaded" in tool()["error"]
    assert "could not be loaded" in server.power()["error"]


def test_the_notes_tool_and_resource_read_this_repos_notes():
    from directive_queue_mcp import server
    out = server.notes(limit=3)
    assert len(out["notes"]["items"]) == 3
    first = out["notes"]["items"][0]["file"]
    assert server.note_resource(first).lstrip().startswith("#")


def test_runs_leaves_out_days_old_unverified_records():
    from datetime import datetime
    recs = {("a", "old.md"): {"repo": "A", "file": "Old.md", "pid": 7,
                              "started": "2026-09-20T10:00:00"},
            ("a", "new.md"): {"repo": "A", "file": "New.md", "pid": 7,
                              "started": "2026-09-24T20:30:00"}}
    out = oversight.runs(SimpleNamespace(name="laptop"), last_runs=lambda: recs,
                         pid_alive=lambda pid, proc_started=None: True,
                         now=datetime(2026, 9, 24, 21, 0))
    assert [r["file"] for r in out["runs"]["items"]] == ["New.md"]
