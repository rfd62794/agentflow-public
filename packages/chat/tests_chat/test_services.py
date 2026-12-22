"""AgentFlowServices.status(): today's text plus one line per peer (collective status)."""

from datetime import datetime, timedelta
from types import SimpleNamespace

from agentflow_board import direction as dmod
from agentflow_chat.message import Message
from agentflow_chat.services import AgentFlowServices
from agentflow_loop import peers, tick

# status() compares against the real clock, so each test takes its own reading:
# a module-level NOW drifted into "4 min ago" once the whole suite took a minute
# to reach this test (2026-09-22).
def _now():
    return datetime.now().astimezone()


def settings(tmp_path, **collective):
    return SimpleNamespace(state_dir=tmp_path,
                           collective={"stale_minutes": 30, **collective})


def test_status_appends_one_line_per_peer(monkeypatch, tmp_path):
    now = _now()
    monkeypatch.setattr(tick, "decisions_text", lambda s: "nothing waiting on you")
    tower = {"install": "tower-b", "label": "Tower",
             "updated_at": (now - timedelta(minutes=3)).isoformat(),
             "runs": {"agentflow": [{"file": "Web_Runs_Page_Directive.md", "since": "t"}],
                      "other_count": 0},
             "queue": {"agentflow": {"Review": ["X_Directive.md", "Y_Directive.md"]},
                       "other": {}},
             "budget": []}
    entries = [{"install": "tower-b", "doc": tower, "error": "",
                "fetched_at": now.isoformat()},
               {"install": "gone", "doc": None, "error": "not reachable",
                "fetched_at": now.isoformat()}]
    monkeypatch.setattr(peers, "cached", lambda s, now, seams=None: entries)

    s = settings(tmp_path, peers=[{"install": "tower-b"}, {"install": "gone"}])
    out = AgentFlowServices(s, actor="t").status()
    lines = out.splitlines()
    assert lines[0] == "nothing waiting on you"
    assert lines[1] == "Tower: 1 run (Web_Runs_Page), 2 in Review, budget ok - pulse 3 min ago"
    assert lines[2] == "gone: not reachable"


def test_status_survives_a_raising_peer_read(monkeypatch, tmp_path):
    monkeypatch.setattr(tick, "decisions_text", lambda s: "nothing waiting on you")

    def boom(*a, **k):
        raise RuntimeError("gh is gone")

    monkeypatch.setattr(peers, "cached", boom)
    s = settings(tmp_path, peers=[{"install": "tower"}])
    assert AgentFlowServices(s, actor="t").status() == "nothing waiting on you"


def test_status_without_peers_is_unchanged(monkeypatch, tmp_path):
    monkeypatch.setattr(tick, "decisions_text", lambda s: "nothing waiting on you")
    monkeypatch.setattr(peers, "cached",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("no fetch expected")))
    s = SimpleNamespace(state_dir=tmp_path)          # no collective config at all
    assert AgentFlowServices(s, actor="t").status() == "nothing waiting on you"


def _ws_settings(tmp_path, protected=()):
    ws = tmp_path / "ws"
    ws.mkdir()
    return SimpleNamespace(workspace=ws, protected=frozenset(protected))


def test_direction_asks_the_next_question(tmp_path):
    s = _ws_settings(tmp_path)
    out = AgentFlowServices(s, actor="robert-claude").direction("R", None)
    assert "R" in out and "purpose" in out
    assert "In one sentence, what is this project for?" in out


def test_direction_records_one_answer_under_the_calling_actor(tmp_path):
    s = _ws_settings(tmp_path)
    svc = AgentFlowServices(s, actor="tobor-chat")     # Tobor relaying Robert is human
    out = svc.direction("R", "A test repo.")
    assert out.startswith("purpose: answered") and "tobor-chat" in out
    d = dmod.load(s.workspace / "R")
    assert d.errors == [] and d.purpose == "A test repo." and "tobor-chat" in d.answered
    # the next question is now done_when
    assert "done_when" in svc.direction("R", None)


def test_direction_never_records_for_an_agent_actor(tmp_path):
    s = _ws_settings(tmp_path)
    svc = AgentFlowServices(s, actor="agentflow-tick")  # a scheduled job is not a human
    out = svc.direction("R", "invented")
    assert "only a human actor" in out
    assert dmod.load(s.workspace / "R") is None         # nothing was written


def test_direction_refuses_a_protected_repo(tmp_path):
    s = _ws_settings(tmp_path, protected=("ProtectedLists",))
    out = AgentFlowServices(s, actor="robert-claude").direction("ProtectedLists", "x")
    assert "protected" in out
    assert not (s.workspace / "ProtectedLists" / "docs" / "DIRECTION.md").exists()


# --- power: the mode verb and the gate the router consults first -----------------


def _power_settings(tmp_path):
    return SimpleNamespace(state_dir=tmp_path, name="laptop")


def test_power_bare_reports_the_mode(tmp_path):
    svc = AgentFlowServices(_power_settings(tmp_path), actor="robert-claude")
    assert svc.power() == "laptop: normal power"


def test_power_set_writes_the_state_and_answers_one_line(tmp_path):
    s = _power_settings(tmp_path)
    svc = AgentFlowServices(s, actor="robert-claude")
    out = svc.power("low", "90m")
    assert out.startswith("laptop -> low power until ") and "(was normal)" in out
    from agentflow_loop import power
    assert power.current(s) == "low"


def test_power_setting_is_robert_only(tmp_path):
    """A non-human actor gets the read-only answer and nothing is written - the
    same HUMAN_ACTORS roster the queue's approve verbs are checked against."""
    s = _power_settings(tmp_path)
    svc = AgentFlowServices(s, actor="agentflow-tick")
    assert svc.power("low") == "laptop: normal power"
    assert not (s.state_dir / "power.json").exists()
    # and tobor-chat counts: it relays Robert's own words
    svc = AgentFlowServices(s, actor="tobor-chat")
    assert "-> low power" in svc.power("low")


def test_power_report_distinguishes_auto_detected_from_manual_gaming(tmp_path):
    """`gaming (auto: <reason>)` when the liveness loop put it there; a plain
    `gaming` when a human did - the difference answers "why did my agents slow
    down" without opening power.json."""
    s = _power_settings(tmp_path)
    from agentflow_loop import power
    svc = AgentFlowServices(s, actor="robert-claude")
    power.set_mode(s, "gaming", set_by="auto-detect",
                   reason="fullscreen (QUNS=3)", now=_now())
    assert svc.power() == "laptop: gaming (auto: fullscreen (QUNS=3)) power"
    power.set_mode(s, "gaming", set_by="robert-claude", now=_now())
    assert svc.power() == "laptop: gaming power"
    # and setting it by hand through the verb stays manual-worded
    assert svc.power("gaming") == "laptop -> gaming power (was gaming)"


def test_power_gate_under_low_refuses_the_work_verbs_only(tmp_path):
    s = _power_settings(tmp_path)
    from agentflow_loop import power
    power.set_mode(s, "low", now=_now())
    svc = AgentFlowServices(s, actor="robert-claude")
    assert svc.power_gate("devin") == "install is in low power mode"
    assert svc.power_gate("approve") == "install is in low power mode"
    assert svc.power_gate("kill") == "install is in low power mode"
    for kind in ("status", "power", "help", "budget", "ask", "queue"):
        assert svc.power_gate(kind) is None


def test_power_gate_under_adaptive_low_refuses_the_work_verbs(tmp_path):
    s = _power_settings(tmp_path)
    from agentflow_loop import power
    s.power = {"adaptive_enter_s": 0, "adaptive_exit_s": 0}
    power.set_mode(s, "adaptive", now=_now())
    power.adaptive_step(s, {}, 3.0, 20.0, _now())
    assert power.effective_mode(s) == "low"
    svc = AgentFlowServices(s, actor="robert-claude")
    assert svc.power_gate("devin") == "install is in low power mode"
    assert svc.power_gate("approve") == "install is in low power mode"
    assert svc.power_gate("status") is None


def test_power_gate_under_paused_narrows_chat_to_status_power_help(tmp_path):
    s = _power_settings(tmp_path)
    from agentflow_loop import power
    power.set_mode(s, "paused", now=_now())
    svc = AgentFlowServices(s, actor="robert-claude")
    for kind in ("status", "power", "help"):
        assert svc.power_gate(kind) is None
    out = svc.power_gate("devin")
    assert out.startswith("paused since ") and '"power normal" to resume' in out
    assert svc.power_gate("ask") == out                        # same line for a question


def test_paused_router_still_routes_status_and_power(tmp_path, monkeypatch):
    """End to end through router.handle: the gate answers devin and calls nothing."""
    from agentflow_chat import router
    s = _power_settings(tmp_path)
    from agentflow_loop import power
    power.set_mode(s, "paused", now=_now())
    monkeypatch.setattr(tick, "decisions_text", lambda st: "nothing waiting on you")
    svc = AgentFlowServices(s, actor="robert-claude")
    m = lambda text: Message("telegram", "42", "robert", text)
    assert router.handle(m("status"), svc).text == "nothing waiting on you"
    assert router.handle(m("power"), svc).text.startswith("laptop: paused power")
    assert router.handle(m("devin: R: x"), svc).text.startswith("paused since")
    assert router.handle(m("power normal"), svc).text == "laptop -> normal (was paused)"
    assert power.current(s) == "normal"                        # Robert resumed it


# --- focus: the board verb the watch command line shares ------------------------


def _focus_settings(tmp_path):
    board = tmp_path / "projects.yaml"
    board.write_text("projects:\n  - {name: Alpha, tier: active, repo: me/Alpha}\n",
                     encoding="utf-8")
    return SimpleNamespace(state_dir=tmp_path, name="laptop", board_file=board,
                           board_focus_local=())


def test_focus_verb_reports_and_sets_a_level(tmp_path):
    s = _focus_settings(tmp_path)
    svc = AgentFlowServices(s, actor="robert-claude")
    assert svc.focus(None) == "no focus set (level off)"
    assert svc.focus("Alpha") == "focus: Alpha (repos: Alpha)"
    assert svc.focus(None) == "focus repos: Alpha (level soft)"
    out = svc.focus("Alpha level hard for 90m")
    assert out.startswith("focus: Alpha") and "level hard" in out and "until" in out
    from agentflow_loop import focus_state
    rec = focus_state.read(s)
    assert rec["level"] == "hard" and rec["set_by"] == "robert-claude" and "until" in rec


def test_focus_verb_rejects_a_bad_duration_and_keeps_the_board(tmp_path):
    s = _focus_settings(tmp_path)
    svc = AgentFlowServices(s, actor="robert-claude")
    assert svc.focus("Alpha level hyper for soon").startswith("bad duration")
    assert svc.focus("Alpha for 90m").startswith("a `for` duration needs a level")
    assert svc.focus("Alpha sideways").startswith("not understood")
    assert svc.focus("Alpha level laser").startswith("no focus level")
    from agentflow_board import model
    assert model.Board.load(s.board_file).focus is None   # a refused verb sets nothing
    assert not (s.state_dir / "focus.json").exists()


def test_focus_level_soft_drops_the_record(tmp_path):
    s = _focus_settings(tmp_path)
    svc = AgentFlowServices(s, actor="robert-claude")
    svc.focus("Alpha level hyper")
    assert "level soft" in svc.focus("Alpha level soft")
    from agentflow_loop import focus_state
    assert focus_state.current(s) == "soft"              # still focused, ordering-only


def test_focus_off_clears_focus_and_level(tmp_path):
    s = _focus_settings(tmp_path)
    svc = AgentFlowServices(s, actor="robert-claude")
    svc.focus("Alpha level hard")
    assert svc.focus("off") == "focus cleared"
    from agentflow_loop import focus_state
    assert focus_state.current(s) == "off"
    assert not (s.state_dir / "focus.json").exists()


def test_focus_verb_routes_through_the_router(tmp_path):
    """`agentflow watch`'s command line goes through router.classify/handle."""
    from agentflow_chat import router
    s = _focus_settings(tmp_path)
    svc = AgentFlowServices(s, actor="robert-claude")
    out = router.handle(Message("tui", "robert", "robert",
                                "/focus Alpha level hyper for 2h"), svc)
    assert "level hyper" in out.text and "until" in out.text
    from agentflow_loop import focus_state
    assert focus_state.current(s) == "hyper"


# --- relay: `@install <command>` over the fast path ---------------------------------


def _relay_settings(tmp_path, **collective):
    return SimpleNamespace(state_dir=tmp_path,
                           collective={"stale_minutes": 30, **collective})


def test_relay_carries_the_channel_and_actor_unchanged(tmp_path, monkeypatch):
    """The peer's router must see the calling channel's actor, not this install's."""
    from directive_queue_mcp import relay as fastpath
    seen = {}

    def fake(install, command, *, channel, actor, **kw):
        seen.update(install=install, command=command, channel=channel, actor=actor)
        return {"reply": "tower says quiet", "who": "tower-b"}

    monkeypatch.setattr(fastpath, "relay", fake)
    svc = AgentFlowServices(_relay_settings(tmp_path), actor="robert-slack")
    m = Message("slack", "C1", "robert", "@tower status")
    assert svc.relay("tower", "status", m) == "tower says quiet"
    assert seen == {"install": "tower", "command": "status",
                    "channel": "slack", "actor": "robert-slack"}


def test_relay_returns_the_peers_refusal_verbatim(tmp_path, monkeypatch):
    from directive_queue_mcp import relay as fastpath
    monkeypatch.setattr(fastpath, "relay",
                        lambda *a, **k: {"error": "approve refused: Queued -> Approved is Robert's call"})
    svc = AgentFlowServices(_relay_settings(tmp_path), actor="devin")
    m = Message("mcp", "relay", "devin", "x")
    out = svc.relay("tower", "approve AgentFlow X.md", m)
    assert out == "approve refused: Queued -> Approved is Robert's call"


def test_relay_falls_back_to_the_git_plane_for_a_status_question(tmp_path, monkeypatch):
    """An unreachable peer answers `status` from its last published document -
    degraded, not silent - and leaves exactly one log line."""
    from directive_queue_mcp import relay as fastpath
    monkeypatch.setattr(fastpath, "relay",
                        lambda *a, **k: {"error": "tower-b unreachable: timed out",
                                         "unreachable": True})
    monkeypatch.setattr(fastpath, "peer_spec",
                        lambda install, env=None: {"install": "tower-b"})
    now = _now()
    doc = {"install": "tower-b", "label": "Tower",
           "updated_at": (now - timedelta(minutes=3)).isoformat(),
           "runs": {"agentflow": [{"file": "X_Directive.md", "since": "t"}], "other_count": 0},
           "queue": {"agentflow": {}, "other": {}}, "budget": []}
    monkeypatch.setattr(peers, "cached",
                        lambda s, n, seams=None: [{"install": "tower-b", "doc": doc}])
    s = _relay_settings(tmp_path, peers=[{"install": "tower-b"}])
    svc = AgentFlowServices(s, actor="robert-slack")
    out = svc.relay("tower", "status", Message("slack", "C1", "robert", "x"))
    assert "unreachable" in out and "Tower" in out and "1 run" in out
    log = (s.state_dir / "chat.log").read_text(encoding="utf-8")
    assert len([ln for ln in log.splitlines() if "relay tower" in ln]) == 1


def test_relay_unreachable_non_status_returns_the_error_without_a_fallback(tmp_path, monkeypatch):
    """`queue`, `approve` etc. have no git-plane equivalent - answering from a stale
    document would pretend the command ran."""
    from directive_queue_mcp import relay as fastpath
    monkeypatch.setattr(fastpath, "relay",
                        lambda *a, **k: {"error": "tower-b unreachable: refused",
                                         "unreachable": True})
    svc = AgentFlowServices(_relay_settings(tmp_path), actor="robert-slack")
    out = svc.relay("tower", "queue AgentFlow", Message("slack", "C1", "robert", "x"))
    assert out == "tower-b unreachable: refused"


def test_relay_a_raising_client_is_unreachable_not_a_crash(tmp_path, monkeypatch):
    from directive_queue_mcp import relay as fastpath

    def boom(*a, **k):
        raise OSError("socket exploded")

    monkeypatch.setattr(fastpath, "relay", boom)
    svc = AgentFlowServices(_relay_settings(tmp_path), actor="robert-slack")
    out = svc.relay("tower", "queue AgentFlow", Message("slack", "C1", "robert", "x"))
    assert "socket exploded" in out
