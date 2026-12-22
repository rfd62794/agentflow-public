"""balance: capacity-aware dispatch (docs/superpowers/specs/2026-09-23-capacity-sharing.md).

The pick reads peer status documents through the same seams the rest of the
collective code uses - no real gh fetches, no real probes, every seam faked.
"""

from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import balance

NOW = datetime(2026, 9, 23, 12, 0)


def s(tmp_path, **kw):
    base = dict(name="tower-b", workspace=tmp_path / "ws",
                state_dir=tmp_path / "state",
                limits=SimpleNamespace(max_concurrent_agents=2, agent_ram_gb=3.0,
                                       min_free_ram_gb=4.0, solo_hours=""),
                budget={}, collective={"balance": True, "label": "Tower"})
    base.update(kw)
    return SimpleNamespace(**base)


def seams(**kw):
    base = dict(
        scan=lambda ws: [],
        last_runs=lambda: {},
        pid_alive=lambda pid, proc_started=None: False,
        free_ram=lambda: 18.0,
        cpu_pct=lambda: 10.0,
        spend_current=lambda st: {},
        peers_cached=lambda st, now: [],
    )
    base.update(kw)
    return SimpleNamespace(**base)


def directive(repo, name, status="In progress"):
    return SimpleNamespace(repo=repo, path=Path(name), status=status)


def peer_entry(install="personal-laptop", label="Laptop", age_minutes=2, **cap):
    """A peers.cached entry: {install, doc, error, fetched_at}; doc carries a
    capacity block. `doc=None` via cap.pop. Pass capacity=False for none."""
    capacity = {"free_ram_mb": 18432, "agents_running": 0, "agents_max": 2,
                "min_free_ram_mb": 4096, "accepts": ["devin"]}
    if cap.pop("no_capacity", False):
        capacity = None
    else:
        capacity.update(cap)
    doc = {"install": install, "label": label,
           "updated_at": (NOW - timedelta(minutes=age_minutes)).isoformat()}
    if capacity is not None:
        doc["capacity"] = capacity
    return {"install": install, "doc": doc, "error": "",
            "fetched_at": NOW.isoformat()}


# --- the opt-in ----------------------------------------------------------------


def test_enabled_only_when_the_opt_in_is_set(tmp_path):
    assert balance.enabled(s(tmp_path)) is True
    assert balance.enabled(s(tmp_path, collective={})) is False
    assert balance.enabled(s(tmp_path, collective={"balance": False})) is False
    assert balance.enabled(s(tmp_path, collective=None)) is False


# --- local measurement ---------------------------------------------------------


def test_local_capacity_counts_live_pids_and_the_effective_limit(tmp_path):
    st = s(tmp_path)
    dirs = [directive("AgentFlow", "X.md"), directive("AgentFlow", "Y.md"),
            directive("AgentFlow", "Z.md", "Approved")]
    runs = {("agentflow", "x.md"): {"pid": 10}, ("agentflow", "y.md"): {"pid": 11}}
    sm = seams(scan=lambda ws: dirs, last_runs=lambda: runs,
               pid_alive=lambda pid, proc_started=None: pid == 10,  # y's pid is dead
               free_ram=lambda: 18.0)
    cap = balance.local_capacity(st, NOW, sm)
    assert cap == {"agents_running": 1, "agents_max": 2, "free_ram_mb": 18432}


def test_local_capacity_never_fabricates_a_failed_probe(tmp_path):
    st = s(tmp_path)

    def boom():
        raise OSError("no probe")

    cap = balance.local_capacity(st, NOW, seams(free_ram=boom))
    assert cap["free_ram_mb"] is None
    # admission's own posture applies: an unmeasurable RAM probe fails the
    # effective limit closed to one slot, and that is what gets published
    assert cap["agents_max"] == 1


def test_headroom_is_agents_max_minus_running(tmp_path):
    assert balance.headroom({"agents_max": 2, "agents_running": 1}) == 1
    assert balance.headroom({"agents_max": 2, "agents_running": 2}) == 0
    assert balance.headroom({"agents_max": 2}) is None          # unmeasurable
    assert balance.headroom(None) is None
    assert balance.headroom({}) is None


# --- budget headroom -----------------------------------------------------------


def test_budget_headroom_publishes_summary_values_only(tmp_path):
    picture = {"agents": [
        {"agent": "devin", "ceilings": {"max_minutes_per_day": 240,
                                        "max_minutes_per_week": 1200},
         "minutes_today": 60.0, "minutes_week": 400.0},
        {"agent": "claude", "ledgers": {"seven_day": {"pct": 41.0}}}]}
    st = s(tmp_path, budget={"some": "config"})
    out = balance.budget_headroom(st, seams(spend_current=lambda st_: picture))
    # the tightest minute ceiling wins; claude's window rides as a fraction
    assert out == {"devin_minutes_left": 180, "claude_window_pct": 0.41}


def test_budget_headroom_is_empty_without_budget_or_on_an_unreadable_picture(tmp_path):
    assert balance.budget_headroom(s(tmp_path), seams()) == {}     # budget={}
    st = s(tmp_path, budget={"some": "config"})

    def boom(settings):
        raise OSError("no budget state")

    assert balance.budget_headroom(st, seams(spend_current=boom)) == {}
    assert balance.budget_headroom(st, seams(spend_current=lambda st_: {"agents": []})) == {}


# --- busy_until -----------------------------------------------------------------


def test_busy_until_is_the_active_windows_end(tmp_path):
    st = s(tmp_path, limits=SimpleNamespace(solo_hours="09:00-17:00"))
    got = balance.busy_until(st, NOW.replace(hour=10), timedelta(minutes=30))
    assert got == NOW.replace(hour=17, minute=0)


def test_busy_until_covers_a_window_starting_inside_the_horizon(tmp_path):
    """A document a peer may act on for the next stale_minutes must not read
    'free' when solo_hours starts inside that window."""
    st = s(tmp_path, limits=SimpleNamespace(solo_hours="09:00-17:00"))
    got = balance.busy_until(st, NOW.replace(hour=8, minute=45), timedelta(minutes=30))
    assert got == NOW.replace(hour=17, minute=0)
    # a window starting beyond the horizon does not belong in this document
    assert balance.busy_until(st, NOW.replace(hour=7), timedelta(minutes=30)) is None


def test_busy_until_wraps_midnight_and_handles_no_window(tmp_path):
    st = s(tmp_path, limits=SimpleNamespace(solo_hours="22:00-07:00"))
    assert balance.busy_until(st, NOW.replace(hour=23), timedelta(minutes=30)) \
        == NOW.replace(hour=7) + timedelta(days=1)
    assert balance.busy_until(st, NOW.replace(hour=5), timedelta(minutes=30)) \
        == NOW.replace(hour=7)
    assert balance.busy_until(s(tmp_path), NOW, timedelta(minutes=30)) is None


# --- the peer filter ------------------------------------------------------------


def test_peer_verdict_accepts_an_eligible_peer(tmp_path):
    v = balance.peer_verdict(peer_entry(), "devin", NOW, 30)
    assert v["eligible"] and v["reason"] == ""
    assert v["headroom"] == 2 and v["free_ram_mb"] == 18432 and v["label"] == "Laptop"


def test_peer_verdict_rejects_every_disqualifier_with_a_reason(tmp_path):
    # a silent peer: never a target
    v = balance.peer_verdict({"install": "x", "doc": None, "error": "not reachable"},
                             "devin", NOW, 30)
    assert not v["eligible"] and "not reachable" in v["reason"]
    # a stale document
    stale = peer_entry(age_minutes=90)
    v = balance.peer_verdict(stale, "devin", NOW, 30)
    assert not v["eligible"] and "min old" in v["reason"]
    # an unreadable pulse stamp
    bad = peer_entry()
    bad["doc"]["updated_at"] = "not a timestamp"
    v = balance.peer_verdict(bad, "devin", NOW, 30)
    assert not v["eligible"] and "updated_at" in v["reason"]
    # a pre-capacity peer
    v = balance.peer_verdict(peer_entry(no_capacity=True), "devin", NOW, 30)
    assert not v["eligible"] and v["reason"] == "no capacity block"
    # the lane is not accepted
    v = balance.peer_verdict(peer_entry(accepts=["claude"]), "devin", NOW, 30)
    assert not v["eligible"] and "accept" in v["reason"]
    # slots full
    v = balance.peer_verdict(peer_entry(agents_running=2, agents_max=2), "devin", NOW, 30)
    assert not v["eligible"] and "full" in v["reason"]
    # free RAM under the floor the peer published
    v = balance.peer_verdict(peer_entry(free_ram_mb=2000, min_free_ram_mb=4096),
                             "devin", NOW, 30)
    assert not v["eligible"] and "floor" in v["reason"]
    # busy_until covering the dispatch time
    v = balance.peer_verdict(
        peer_entry(busy_until=(NOW + timedelta(hours=2)).isoformat()), "devin", NOW, 30)
    assert not v["eligible"] and "busy until" in v["reason"]


def test_a_busy_until_already_past_does_not_exclude(tmp_path):
    v = balance.peer_verdict(
        peer_entry(busy_until=(NOW - timedelta(hours=1)).isoformat()), "devin", NOW, 30)
    assert v["eligible"]


# --- the pick ------------------------------------------------------------------


def test_choose_picks_the_peer_with_the_most_headroom(tmp_path):
    st = s(tmp_path)
    entries = [peer_entry(agents_running=0, agents_max=2),              # 2 free
               peer_entry(install="other", label="Other",
                          agents_running=1, agents_max=4)]              # 3 free
    sm = seams(peers_cached=lambda st_, now: entries)
    out = balance.choose(st, "devin", NOW, sm)
    assert out["peer"]["install"] == "other" and out["peer"]["headroom"] == 3
    assert out["local"]["agents_max"] == 2
    assert [v["install"] for v in out["peers"]] == ["personal-laptop", "other"]


def test_choose_breaks_a_slot_tie_on_free_ram(tmp_path):
    st = s(tmp_path)
    # same headroom as the local install, far more free RAM: the peer wins
    sm = seams(peers_cached=lambda st_, now: [peer_entry(free_ram_mb=60000)])
    out = balance.choose(st, "devin", NOW, sm)
    assert out["peer"]["install"] == "personal-laptop"


def test_choose_keeps_a_full_tie_local(tmp_path):
    """Headroom and free RAM both equal: the peer must win strictly."""
    st = s(tmp_path)
    sm = seams(peers_cached=lambda st_, now: [peer_entry()])
    out = balance.choose(st, "devin", NOW, sm)
    assert out["peer"] is None


def test_choose_with_no_eligible_peer_is_a_local_dispatch(tmp_path):
    st = s(tmp_path)
    sm = seams(peers_cached=lambda st_, now: [peer_entry(agents_running=2, agents_max=2)])
    out = balance.choose(st, "devin", NOW, sm)
    assert out["peer"] is None
    assert out["peers"][0]["reason"].startswith("full")


def test_choose_with_no_peers_at_all_is_local(tmp_path):
    out = balance.choose(s(tmp_path), "devin", NOW, seams())
    assert out["peer"] is None and out["peers"] == []
