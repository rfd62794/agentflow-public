"""dispatch_gates.explain (Queue_Pickup_Janitor WP1): the read-only dispatch
gates in one function that `_dispatch` and the queue-pickup report both call,
so a gate change moves both at once."""

from pathlib import Path

from directive_queue_mcp import budget_gate, config, dispatch_gates, service, store
from directive_queue_mcp.scanner import parse_directive

from tests_queue.test_repo_guard import _excl_toml
from tests_queue.test_service import add_directive, ws  # noqa: F401 - fixture


def _info(path: Path):
    return parse_directive("DemoRepo", path)


def test_explain_names_every_hold_and_first_only_stops_at_one(ws, monkeypatch):
    repo, _ = ws
    path = add_directive(repo, "Approved", "claude", depends=["Missing_Directive.md"])
    monkeypatch.setattr(budget_gate, "hold", lambda *a, **k: ["claude over its week"])
    monkeypatch.setattr(service, "_wip_in_progress_hold", lambda info: "DemoRepo at cap")
    info, state = _info(path), store.read_state(path)
    every = dispatch_gates.explain(info, state)
    gates = [h.gate for h in every.holds]
    assert gates[:3] == ["depends_on", "budget", "wip_cap"]
    assert all(h.reason and h.fix_hint for h in every.holds)
    first = dispatch_gates.explain(info, state, first_only=True)
    assert [h.gate for h in first.holds] == ["depends_on"]


def test_dispatch_returns_the_first_explained_hold_verbatim(ws, monkeypatch):
    repo, launched = ws
    path = add_directive(repo, "Approved", "claude", depends=["Missing_Directive.md"])
    info, state = _info(path), store.read_state(path)
    expected = dispatch_gates.explain(info, state, first_only=True).holds[0].result
    out = service._dispatch(info, state)
    assert out == expected
    assert out["error"].startswith("held for unmet dependencies")
    assert not launched


def test_dispatch_goes_through_explain(ws, monkeypatch):
    """One choke point: swapping explain's answer changes _dispatch's."""
    repo, launched = ws
    path = add_directive(repo, "Approved", "claude")
    sentinel = dispatch_gates.GateHold("budget", "held for budget: x", "wait",
                                       {"error": "held for budget: x", "status": "Approved"})
    seen = {}

    def fake(info, state, **kw):
        seen.update(kw)
        return dispatch_gates.Explanation([sentinel], state)
    monkeypatch.setattr(dispatch_gates, "explain", fake)
    out = service._dispatch(_info(path), store.read_state(path), force=None)
    assert out == sentinel.result
    assert seen == {"force": None, "first_only": True, "quiet": False, "agent": "claude"}
    assert not launched


def test_force_skips_the_wip_cap_and_overlap_but_not_dependencies(ws, monkeypatch):
    repo, _ = ws
    path = add_directive(repo, "Approved", "claude", depends=["Missing_Directive.md"])
    monkeypatch.setattr(service, "_wip_in_progress_hold", lambda info: "at cap")
    monkeypatch.setattr(service, "_file_overlap_hold",
                        lambda info, state, quiet=False: ["overlaps X.md"])
    info, state = _info(path), store.read_state(path)
    plain = [h.gate for h in dispatch_gates.explain(info, state).holds]
    forced = [h.gate for h in dispatch_gates.explain(info, state, force="r").holds]
    assert "wip_cap" in plain and "file_overlap" in plain
    assert "wip_cap" not in forced and "file_overlap" not in forced
    assert "depends_on" in forced


def test_quiet_mode_writes_no_exclusion_record_and_no_overlap_log(ws, tmp_path,
                                                                   monkeypatch, capsys):
    repo, _ = ws
    path = add_directive(repo, "Approved", "claude")
    _excl_toml(tmp_path, monkeypatch)
    quiet_seen = []
    monkeypatch.setattr(service, "_file_overlap_hold",
                        lambda info, state, quiet=False: quiet_seen.append(quiet))
    info, state = _info(path), store.read_state(path)
    out = dispatch_gates.explain(info, state)
    assert [h.gate for h in out.holds][:1] == ["repo_excluded"]
    assert "EXCLUDED" not in capsys.readouterr().err
    assert not (tmp_path / "st" / "repo_exclusion.jsonl").exists()
    assert quiet_seen == [True]
    # The dispatcher's mode keeps the loud refusal and its audit line.
    loud = dispatch_gates.explain(info, state, first_only=True, quiet=False)
    assert loud.holds[0].result == {"error": loud.holds[0].reason, "status": None}
    assert (tmp_path / "st" / "repo_exclusion.jsonl").exists()


def test_protected_repo_holds_everyone_but_robert(ws, monkeypatch):
    repo, _ = ws
    path = add_directive(repo, "Approved", "claude")
    monkeypatch.setattr(config, "PROTECTED_REPOS", frozenset({"DemoRepo"}))
    info, state = _info(path), store.read_state(path)
    assert dispatch_gates.explain(info, state).holds[0].gate == "protected"


def test_quiet_mode_reads_dependencies_offline(ws, monkeypatch):
    """The report never fetches: Depends on is read through offline_seams; the
    dispatcher keeps default_seams."""
    from directive_queue_mcp import gates
    repo, _ = ws
    path = add_directive(repo, "Approved", "claude", depends=["Missing_Directive.md"])
    used = []
    real_off, real_def = gates.offline_seams, gates.default_seams
    monkeypatch.setattr(gates, "offline_seams", lambda: used.append("offline") or real_off())
    monkeypatch.setattr(gates, "default_seams", lambda: used.append("default") or real_def())
    info, state = _info(path), store.read_state(path)
    dispatch_gates.explain(info, state)
    assert used == ["offline"]
    dispatch_gates.explain(info, state, first_only=True, quiet=False)
    assert used == ["offline", "default"]


def test_quiet_overlap_hold_writes_no_log_line(ws, monkeypatch):
    """_file_overlap_hold's 'overlap hold expired' line is the dispatcher's;
    in quiet mode the log callback is a no-op."""
    import sys
    import types
    repo, _ = ws
    path = add_directive(repo, "Approved", "claude")
    from types import SimpleNamespace
    monkeypatch.setattr(service, "admission", SimpleNamespace(_load_settings=object))
    fake = types.ModuleType("agentflow_loop.overlap_hold")

    calls = []

    def hold(*a, log, **k):
        calls.append(1)
        log("overlap hold expired: Phase_1_Directive.md")
    fake.hold = hold
    monkeypatch.setitem(sys.modules, "agentflow_loop.overlap_hold", fake)
    import agentflow_loop
    monkeypatch.setattr(agentflow_loop, "overlap_hold", fake, raising=False)
    appended = []
    monkeypatch.setattr(store, "append_log", lambda *a, **k: appended.append(a))
    info, state = _info(path), store.read_state(path)
    service._file_overlap_hold(info, state, quiet=True)
    assert calls == [1] and appended == []
    service._file_overlap_hold(info, state)
    assert len(appended) == 1


def test_explain_judges_the_effective_agent_not_the_row_assignee(ws, monkeypatch):
    """A lane-routed dispatch (lane_kind) gates on the lane's agent, as _dispatch
    did before WP1: host scope, self-claiming and budget see that agent."""
    repo, _ = ws
    path = add_directive(repo, "Approved", "claude")
    charged = []
    monkeypatch.setattr(budget_gate, "hold",
                        lambda root, queue, who: charged.append(who) or [])
    monkeypatch.setattr(service, "_host_scope_error",
                        lambda who: f"{who} must be approved from that install"
                        if who == "claude" else None)
    info, state = _info(path), store.read_state(path)
    own = dispatch_gates.explain(info, state)
    assert "host_scope" in [h.gate for h in own.holds]
    routed = dispatch_gates.explain(info, state, agent="opencode")
    assert "host_scope" not in [h.gate for h in routed.holds]
    assert charged[-1] == "opencode"
