"""ready.view / ready_rows (OSS_Queue_Ready_View_And_Atomic_Claim): the one
"what can I pick up now" answer - Queued/Approved rows with every dispatch
gate open and no live claim, in the dispatcher's order.

The parity test is the contract: for every fixture row, ready or held, the
view agrees with dispatch_gates.explain(quiet=True) - the very gates
`_dispatch` runs. Repos are temp fixtures (tests_queue's repo + bare origin);
nothing here reaches a network.
"""

import json

import pytest

from directive_queue_mcp import (budget_gate, config, dispatch_gates, ready, relay,
                                 service, store)
from directive_queue_mcp import queue_block as qb
from directive_queue_mcp.scanner import parse_directive

from tests_queue.conftest import run_git
from tests_queue.test_repo_guard import _excl_toml
from tests_queue.test_service import ws  # noqa: F401 - fixture


@pytest.fixture
def quiet_relay(monkeypatch):
    """No lease and no peer by default; a lease must only ever be peeked."""
    taken = []
    monkeypatch.setattr(relay, "claims", lambda *a, **kw: {"claims": []})
    monkeypatch.setattr(relay, "peer_views", lambda *a, **kw: ({}, []))
    monkeypatch.setattr(relay, "claim", lambda *a, **kw: taken.append(a) or {"status": 201})
    return taken


def add(repo, name, status, assigned="devin", *, depends=None, priority=None,
        log=None, push=True):
    path = repo / "docs" / "directives" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    state = qb.QueueState(status, assigned, depends_on=list(depends or ()),
                          priority=priority, log=tuple(log or ()))
    path.write_text(f"# {name}\n\n" + qb.render(state) + "\n", encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", name)
    if push:
        run_git(repo, "push", "-q", "origin", "main")
    return path


def _explained(repo, name):
    path = repo / "docs" / "directives" / name
    info = parse_directive("DemoRepo", path)
    return dispatch_gates.explain(info, store.read_state(path), quiet=True).holds


def test_the_view_matches_explain_for_every_fixture_row(ws, quiet_relay, monkeypatch):
    repo, _ = ws
    add(repo, "Done_Dep.md", "Done")
    add(repo, "Ready_Queued.md", "Queued")
    add(repo, "Ready_Approved.md", "Approved")
    add(repo, "Ready_With_Met_Dep.md", "Queued", depends=["Done_Dep.md"])
    add(repo, "Held_Missing_Dep.md", "Queued", depends=["Missing_Directive.md"])
    add(repo, "Held_Budget.md", "Approved", assigned="claude")
    add(repo, "Held_Self_Claiming.md", "Queued", assigned="claude-cloud")
    add(repo, "Not_Listed_Draft.md", "Draft")
    add(repo, "Not_Listed_Review.md", "Review")
    real_budget = budget_gate.hold
    monkeypatch.setattr(budget_gate, "hold", lambda root, name, agent:
                        ["claude over its week"] if name == "Held_Budget.md"
                        else real_budget(root, name, agent))
    v = ready.view("DemoRepo")
    ready_names = {r.file for r in v.ready}
    held = {h.file: h for h in v.held}
    assert ready_names | set(held) == {
        "Ready_Queued.md", "Ready_Approved.md", "Ready_With_Met_Dep.md",
        "Held_Missing_Dep.md", "Held_Budget.md", "Held_Self_Claiming.md"}
    assert not ready_names & set(held)
    for name in ready_names | set(held):
        holds = _explained(repo, name)
        if name in ready_names:
            assert holds == [], (name, holds)
        else:
            assert holds and held[name].gate == holds[0].gate, (name, holds)
            assert held[name].reason == holds[0].reason
    assert held["Held_Missing_Dep.md"].gate == "depends_on"
    assert held["Held_Budget.md"].gate == "budget"
    assert held["Held_Self_Claiming.md"].gate == "self_claiming"
    why = {r.file: r.why for r in v.ready}
    assert "Depends on met (Done_Dep.md)" in why["Ready_With_Met_Dep.md"]
    assert "every dispatch gate open" in why["Ready_Queued.md"]


def test_ready_rows_come_in_dispatch_key_order(ws, quiet_relay):
    repo, _ = ws
    add(repo, "B_Low.md", "Queued", priority="low")
    add(repo, "A_Normal.md", "Approved")
    add(repo, "C_Urgent.md", "Queued", priority="urgent")
    assert [r.file for r in ready.ready_rows("DemoRepo")] == \
        ["C_Urgent.md", "A_Normal.md", "B_Low.md"]
    bands = {r.file: r.band for r in ready.ready_rows("DemoRepo")}
    assert bands == {"C_Urgent.md": "urgent", "A_Normal.md": "normal", "B_Low.md": "low"}


def test_a_same_install_lease_holds_the_row_without_taking_one(ws, quiet_relay,
                                                                monkeypatch):
    repo, _ = ws
    add(repo, "Leased.md", "Queued")
    add(repo, "Free.md", "Queued")
    monkeypatch.setattr(relay, "claims", lambda *a, **kw: {"claims": [
        {"kind": "directive", "key": "Leased.md", "holder": "devin-tower"}]})
    v = ready.view("DemoRepo")
    assert [r.file for r in v.ready] == ["Free.md"]
    (held,) = v.held
    assert held.gate == "claimed" and "devin-tower" in held.reason
    assert quiet_relay == [], "the view must peek at leases, never take one"


def test_a_peers_live_run_holds_the_row(ws, quiet_relay, monkeypatch):
    repo, _ = ws
    add(repo, "Peer_Run.md", "Approved")
    doc = {"install": "peer-box", "runs": {"agentflow": [
        {"repo": "DemoRepo", "file": "Peer_Run.md", "pid": 7}], "other_count": 0},
        "recent_events": []}
    monkeypatch.setattr(relay, "peer_views", lambda *a, **kw: ({"peer-box": doc}, []))
    v = ready.view("DemoRepo")
    assert v.ready == []
    assert v.held[0].gate == "claimed" and "live run" in v.held[0].reason


def test_an_interactive_claim_marker_on_the_newest_entry_holds_the_row(ws, quiet_relay):
    repo, _ = ws
    marker = (f"2026-12-12 10:00 · robert-claude-laptop · Queued → Queued — "
              f"{qb.INTERACTIVE_CLAIM_PREFIX} by hand; no dispatch")
    add(repo, "Marked.md", "Queued", log=["2026-12-12 09:00 · devin · none → Queued", marker])
    # An old claim that was later requeued no longer covers the row.
    add(repo, "Requeued.md", "Queued", log=[
        "2026-12-12 09:00 · devin · none → Queued",
        f"2026-12-12 09:30 · robert-claude-laptop · Queued → In progress — "
        f"{qb.INTERACTIVE_CLAIM_PREFIX} x; no dispatch",
        "2026-12-12 11:00 · robert-claude-laptop · In progress → Queued — gave it back"])
    v = ready.view("DemoRepo")
    assert [r.file for r in v.ready] == ["Requeued.md"]
    assert v.held[0].file == "Marked.md" and v.held[0].gate == "claimed"


def test_a_protected_or_excluded_repo_prints_nothing(ws, quiet_relay, tmp_path,
                                                     monkeypatch):
    repo, _ = ws
    add(repo, "Ready.md", "Queued")
    monkeypatch.setattr(config, "PROTECTED_REPOS", frozenset({"DemoRepo"}))
    v = ready.view("DemoRepo")
    assert v.off_limits and v.ready == [] and v.held == []
    assert ready.report_lines(v) == []
    monkeypatch.setattr(config, "PROTECTED_REPOS", frozenset())
    _excl_toml(tmp_path, monkeypatch)
    excluded = ready.view("DemoRepo")
    assert excluded.off_limits and excluded.ready == []


def test_the_view_is_read_only(ws, quiet_relay, monkeypatch):
    """Quiet mode only: no fetch, no push, no lease, no announce, and the
    directive files are byte-identical afterwards."""
    repo, _ = ws
    paths = [add(repo, "One.md", "Queued"),
             add(repo, "Two.md", "Approved", depends=["Missing.md"])]
    before = [p.read_bytes() for p in paths]
    head = run_git(repo, "rev-parse", "HEAD")
    calls = []
    real_git = store.git
    monkeypatch.setattr(store, "git", lambda root, *args, **kw:
                        calls.append(args) or real_git(root, *args, **kw))
    announced = []
    monkeypatch.setattr(relay, "announce", lambda *a, **kw: announced.append(a))
    ready.view("DemoRepo")
    assert not [a for a in calls if a and a[0] in ("fetch", "push", "commit", "pull")]
    assert quiet_relay == [] and announced == []
    assert [p.read_bytes() for p in paths] == before
    assert run_git(repo, "rev-parse", "HEAD") == head


def test_report_lines_and_json_list_ready_and_held(ws, quiet_relay):
    repo, _ = ws
    add(repo, "Ready.md", "Queued")
    add(repo, "Held.md", "Queued", depends=["Missing.md"])
    v = ready.view("DemoRepo")
    lines = ready.report_lines(v)
    assert lines[0] == "1. Ready.md [Queued, devin]"
    assert lines[-1].startswith("1 held")
    doc = json.loads(json.dumps(v.as_json()))
    assert [r["file"] for r in doc["ready"]] == ["Ready.md"]
    assert doc["held"][0]["file"] == "Held.md" and doc["held"][0]["gate"] == "depends_on"


def test_relay_claims_peeks_with_a_get_and_fails_open(monkeypatch):
    seen = []
    monkeypatch.setattr(relay, "read_token", lambda env=None: ("tok", ""))
    monkeypatch.setattr(relay, "self_url", lambda env=None, tailnet_ip=None:
                        "http://127.0.0.1:1")

    def fake_request(url, token, **kw):
        seen.append((url, kw.get("method", "GET"), kw.get("payload")))
        return 200, {"claims": [{"key": "A.md", "holder": "x"}, "junk"]}
    monkeypatch.setattr(relay, "request", fake_request)
    assert relay.claims() == {"claims": [{"key": "A.md", "holder": "x"}]}
    assert seen == [("http://127.0.0.1:1/claims", "GET", None)]

    def down(url, token, **kw):
        raise relay.RelayError("refused")
    monkeypatch.setattr(relay, "request", down)
    assert relay.claims().get("unreachable")
    monkeypatch.setattr(relay, "read_token", lambda env=None: (None, "no token"))
    assert relay.claims().get("unconfigured")


def test_peer_claim_conflict_still_judges_through_the_split_helper(ws, monkeypatch):
    """_peer_claim_conflict now delegates to _peer_view_conflict; the claim
    edge's answer is unchanged."""
    repo, _ = ws
    path = add(repo, "Peer.md", "Queued")
    doc = {"runs": {"agentflow": [{"repo": "DemoRepo", "file": "Peer.md", "pid": 1}]}}
    monkeypatch.setattr(relay, "peer_views", lambda *a, **kw: ({"p": doc}, []))
    info = parse_directive("DemoRepo", path)
    assert "live run" in service._peer_claim_conflict(info)
    assert service._peer_view_conflict(info, {}) is None
