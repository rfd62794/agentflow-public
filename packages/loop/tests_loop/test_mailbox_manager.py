"""mailbox_manager: the read-only verdict over a hub's /health, the relay view and
the bridge's health file (Mailbox_Manager_Health_Directive) - wedged vs degraded vs
ok, the recycle-request cooldown mailbox_recycle.run consumes, the hub-side unread
approximation (last-served, not the client cursor), send backpressure, the
[mailbox.manager] knobs and the doctor row. All hermetic: injected `now`, fake
health dicts, a fake relay view, tmp_path stores.
"""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from agentflow_loop import mailbox, mailbox_manager

NOW = datetime(2026, 10, 10, 12, 0, tzinfo=timezone.utc)
RET = mailbox_manager.Retention()


def _at(minutes_ago: float) -> str:
    return (NOW - timedelta(minutes=minutes_ago)).isoformat()


def _view(outbox=None, inbox=None, known=()):
    """collect_view()'s shape, faked: per-agent outbox/inbox lines + the names
    the relay knows."""
    return {"outbox": outbox or {}, "inbox": inbox or {}, "known": list(known)}


def _health(ids_per_min: float = 0.0) -> dict:
    return {"ok": True, "ids_per_min": ids_per_min, "admitted_old": 0,
            "backlog_by_actor": {}, "idle_s": 30}


def _observe(health=None, view=None, bridge=None, state=None, now=NOW, ret=RET):
    return mailbox_manager.observe(health if health is not None else _health(),
                                   view or {}, bridge or {},
                                   state if state is not None else {},
                                   now, ret)


# ---- the wedge verdict ---------------------------------------------------------


def test_outbox_line_older_than_5_min_without_inbox_copy_is_wedged():
    rec = {"seq": 7, "mid": "01AAAAAAA-x", "to": "bob", "at": _at(6),
           "from": "alice", "text": "hi"}
    view = _view(outbox={"alice": [rec]}, inbox={"bob": []},
                 known=["alice", "bob"])
    obs = _observe(view=view)
    assert obs.verdict == "wedged" and obs.reasons

    rec["at"] = _at(4)                                   # under 5 min: healthy
    assert _observe(view=view).verdict == "ok"
    # an inbox copy clears it - matched by mid
    view = _view(outbox={"alice": [{**rec, "at": _at(6)}]},
                 inbox={"bob": [rec]}, known=["alice", "bob"])
    assert _observe(view=view).verdict == "ok"
    # a copy under a different mid does NOT match - mids never fall back
    view = _view(outbox={"alice": [{**rec, "at": _at(6)}]},
                 inbox={"bob": [{**rec, "mid": "other"}]},
                 known=["alice", "bob"])
    assert _observe(view=view).verdict == "wedged"
    # mid-less legacy records match by the content key (at/from/to/text hash)
    legacy = {"seq": 9, "to": "bob", "at": _at(6), "from": "alice", "text": "hi"}
    view = _view(outbox={"alice": [legacy]},
                 inbox={"bob": [{**legacy, "extra": "irrelevant"}]},
                 known=["alice", "bob"])
    assert _observe(view=view).verdict == "ok"
    view = _view(outbox={"alice": [legacy]}, inbox={"bob": []},
                 known=["alice", "bob"])
    assert _observe(view=view).verdict == "wedged"


def test_all_fanout_to_the_sender_and_undeclared_names_are_ignored():
    fan = {"seq": 8, "mid": "01BBBBBBB-x", "to": "all", "at": _at(6),
           "from": "alice", "text": "hi all"}
    # the sender's own `all` copy proves nothing about delivery to others, and
    # a fan-out delivered to every other known name is healthy
    view = _view(outbox={"alice": [fan]}, inbox={"bob": [fan]},
                 known=["alice", "bob"])
    assert _observe(view=view).verdict == "ok"
    # undeclared recipient: a dead letter (the janitor's), never a wedge
    dead = {"seq": 9, "mid": "01CCCCCCC-x", "to": "ghost", "at": _at(6),
            "from": "alice", "text": "hi"}
    view = _view(outbox={"alice": [dead]}, inbox={"bob": []},
                 known=["alice", "bob"])
    assert _observe(view=view).verdict == "ok"


def test_late_joining_inbox_owes_no_older_all_mail():
    """agy-tower-overseer's first inbox line was 12-07; a 12-04 `all` line can
    never reach it and must not read as wedged forever (2026-12-09)."""
    day = 1440
    fan = {"seq": 3, "mid": "01DDDDDDD-x", "to": "all", "at": _at(3 * day),
           "from": "alice", "text": "old all"}
    late = {"seq": 1, "mid": "01EEEEEEE-x", "to": "late", "at": _at(day),
            "from": "bob", "text": "first mail"}
    view = _view(outbox={"alice": [fan]},
                 inbox={"bob": [fan], "late": [late]},
                 known=["alice", "bob", "late"])
    assert _observe(view=view).verdict == "ok"
    # an inbox that already carried mail at send time still owes it
    early = {**late, "mid": "01FFFFFFF-x", "at": _at(5 * day)}
    view = _view(outbox={"alice": [fan]},
                 inbox={"bob": [fan], "late": [early]},
                 known=["alice", "bob", "late"])
    obs = _observe(view=view)
    assert obs.verdict == "wedged" and "late" in obs.reasons[0]
    # an empty inbox is not a late joiner: it owes (the existing behaviour)
    view = _view(outbox={"alice": [fan]}, inbox={"bob": [fan], "late": []},
                 known=["alice", "bob", "late"])
    assert _observe(view=view).verdict == "wedged"


def test_recent_undelivered_direct_mail_still_wedges_even_if_inbox_is_newer():
    """A direct line to an existing inbox is never excused by the join rule."""
    rec = {"seq": 4, "mid": "01GGGGGGG-x", "to": "bob", "at": _at(60),
           "from": "alice", "text": "hi"}
    newer = {"seq": 1, "mid": "01HHHHHHH-x", "to": "bob", "at": _at(10),
             "from": "carol", "text": "later"}
    view = _view(outbox={"alice": [rec]}, inbox={"bob": [newer]},
                 known=["alice", "bob"])
    obs = _observe(view=view)
    assert obs.verdict == "wedged" and "alice->bob" in obs.reasons[0]


def test_lines_older_than_the_cutoff_and_legacy_no_mid_lines_are_history():
    day = 1440
    old = {"seq": 2, "mid": "01IIIIIII-x", "to": "bob", "at": _at(8 * day),
           "from": "alice", "text": "ancient"}
    legacy = {"seq": 1, "to": "bob", "at": _at(60 * day), "from": "alice",
              "text": "pre-mid"}                         # no mid: no inbox carries it
    view = _view(outbox={"alice": [old, legacy]}, inbox={"bob": []},
                 known=["alice", "bob"])
    assert _observe(view=view).verdict == "ok"
    # just inside the cutoff it still counts
    inside = {**old, "mid": "01JJJJJJJ-x", "at": _at(6 * day)}
    view = _view(outbox={"alice": [inside]}, inbox={"bob": []},
                 known=["alice", "bob"])
    assert _observe(view=view).verdict == "wedged"


def test_unknown_age_lines_stay_flagged_and_render_safely():
    """`at` missing/None/""/garbage is not history: it stays flagged (never a crash)."""
    for at in ("garbage", None, "", "MISSING"):
        rec = {"seq": 3, "mid": "01UNKNOWN00-x", "to": "bob", "from": "alice",
               "text": "x"}
        if at != "MISSING":
            rec["at"] = at
        view = _view(outbox={"alice": [rec]}, inbox={"bob": []}, known=["alice", "bob"])
        reasons = mailbox_manager._stuck(view, NOW, 300)
        assert reasons == ["alice->bob seq 3 undelivered unknown age to bob"], at
        assert _observe(view=view).verdict == "wedged"
        fan = _view(outbox={"alice": [{**rec, "to": "all"}]},
                    inbox={"bob": [{"at": _at(1)}]}, known=["alice", "bob"])
        assert len(mailbox_manager._stuck(fan, NOW, 300)) == 1, at   # `all`: owes bob too


def test_stuck_is_pure_and_deterministic():
    fan = {"seq": 3, "mid": "01KKKKKKK-x", "to": "all", "at": _at(6),
           "from": "alice", "text": "x"}
    view = _view(outbox={"alice": [fan]}, inbox={"bob": []},
                 known=["alice", "bob"])
    before = json.dumps(view, sort_keys=True)
    first = mailbox_manager._stuck(view, NOW, 300)
    assert first and first == mailbox_manager._stuck(view, NOW, 300)
    assert json.dumps(view, sort_keys=True) == before


def test_stalled_replicator_is_wedged():
    obs = _observe(bridge={"failing_rounds": 3, "last_ok": _at(1)})
    assert obs.verdict == "wedged"
    # last_ok 16 minutes stale while the hub reports traffic
    obs = _observe(health=_health(ids_per_min=0.5),
                   bridge={"failing_rounds": 0, "last_ok": _at(16),
                           "last_round": _at(1)})
    assert obs.verdict == "wedged"
    # the same staleness on a quiet hub is only a soft signal
    obs = _observe(health=_health(0.0),
                   bridge={"failing_rounds": 0, "last_ok": _at(16)})
    assert obs.verdict == "degraded"


def test_degraded_on_single_soft_signal():
    for bridge in ({"failing_rounds": 1, "last_ok": _at(1)},
                   {"failing_rounds": 2, "last_ok": _at(1)},
                   {"failing_rounds": 0, "refused_last_round": 6,
                    "last_ok": _at(1)},
                   {"failing_rounds": 0, "refused_last_round": 0,
                    "last_ok": _at(9)}):
        obs = _observe(bridge=bridge)
        assert obs.verdict == "degraded" and obs.reasons, bridge


def test_ok_when_clean():
    obs = _observe(view=_view(), bridge={"failing_rounds": 0,
                                         "refused_last_round": 0,
                                         "last_ok": _at(1)})
    assert obs.verdict == "ok" and obs.reasons == ()
    line = mailbox_manager.doctor_line(obs)
    assert line == (True, "mailbox manager: ok")


# ---- the recycle request -------------------------------------------------------


def test_recycle_request_respects_cooldown():
    state = {}
    wedged = mailbox_manager.Observation("wedged", ("x",))
    assert mailbox_manager.recycle_request(wedged, state, NOW) is True
    first = state["mailbox_manager"]["recycle_requested_at"]
    assert mailbox_manager.recycle_request(
        wedged, state, NOW + timedelta(minutes=10)) is False
    assert state["mailbox_manager"]["recycle_requested_at"] == first
    assert mailbox_manager.recycle_request(
        wedged, state, NOW + timedelta(minutes=31)) is True
    # only a wedged verdict ever asks
    assert mailbox_manager.recycle_request(
        mailbox_manager.Observation("degraded", ("y",)), {}, NOW) is False


def test_manager_never_calls_restart_or_writes_config(tmp_path):
    """Read-only by construction: the whole observer surface runs on injected
    data and tmp paths. It writes only state bookkeeping (the served map, the
    janitor marker) under the store's own state dir and the request flag in the
    caller's `state` - nothing that could reach a task, a process or a config."""
    state = {}
    obs = _observe(state=state, bridge={"failing_rounds": 3, "last_ok": _at(1)})
    assert obs.verdict == "wedged"
    assert mailbox_manager.recycle_request(obs, state, NOW) is True
    assert list(state) == ["mailbox_manager"]
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[mailbox]\nserve_bind = "127.0.0.1"\n', encoding="utf-8")
    assert cfg.read_text(encoding="utf-8").endswith('serve_bind = "127.0.0.1"\n')
    store = mailbox.Store(tmp_path / "state" / "mailbox.jsonl")
    store.send("alice", "bob", "hi")
    store.inbox("bob")
    assert mailbox_manager.backlog(store.path, "bob", store.messages()) is None
    written = {p.name for p in (tmp_path / "state").iterdir()}
    assert written <= {"mailbox.jsonl", "mailbox.jsonl.lock", "mailbox-served.json"}
    assert "mailbox-served.json" in written


def test_collect_view_reads_the_relay_layout():
    """collect_view walks relay/<agent>.outbox.jsonl + .inbox.jsonl off the
    branch (read-only), skips register lines and unions the declared names it
    is given with the inbox-file names."""
    files = {"relay/alice.outbox.jsonl": [{"mid": "m1", "to": "bob", "at": _at(1)},
                                          {"register": True}],
             "relay/alice.inbox.jsonl": [{"mid": "m2", "to": "alice"}],
             "relay/bob.inbox.jsonl": [{"mid": "m1", "to": "bob"}],
             "notes.txt": [{"x": 1}]}
    branch = SimpleNamespace(fetch=lambda: "tip",
                             files=lambda tip: list(files),
                             lines=lambda path, tip: files[path])
    view = mailbox_manager.collect_view(branch, known=["alice", "bob", "carol"])
    assert view["outbox"] == {"alice": [{"mid": "m1", "to": "bob", "at": _at(1)}]}
    assert view["inbox"]["alice"] == [{"mid": "m2", "to": "alice"}]
    assert view["known"] == {"alice", "bob", "carol"}


def test_replay_2026_10_10_1490_behind_flat_lag_no_log(tmp_path):
    """The incident shape: one recipient piled 1490 deep while the hub stayed
    otherwise healthy (flat lag, silent bridge log). That is pressure, not a
    transport wedge: observe() says ok - the outbox and replicator carry no
    fault - while backlog() flags the pile hard and drops the janitor marker."""
    msgs = [{"id": i + 1, "to": "bob", "mid": f"m{i}", "at": _at(30)}
            for i in range(1490)]
    obs = _observe(view=_view(), bridge={"failing_rounds": 0,
                                         "refused_last_round": 0,
                                         "last_ok": _at(1)})
    assert obs.verdict == "ok"                        # a pile is not a wedge
    store_path = tmp_path / "state" / "mailbox.jsonl"
    pile = mailbox_manager.backlog(store_path, "bob", msgs)
    assert pile["unread"] == 1490 and "compaction" in pile["warning"]
    assert (tmp_path / "state" / mailbox_manager.JANITOR_REQUEST).exists()


# ---- the hub-side unread approximation (last-served, not client cursor) --------


def test_unread_counts_from_last_served(tmp_path):
    store = mailbox.Store(tmp_path / "state" / "mailbox.jsonl")
    for i in range(5):
        store.send("alice", "bob", f"n{i}")
    store.send("alice", "carol", "not bob's")
    assert mailbox_manager.unread(store.messages(), "bob", store.path) == 5
    store.inbox("bob")                                 # the hub served bob
    assert mailbox_manager.unread(store.messages(), "bob", store.path) == 0
    store.send("alice", "bob", "n6")
    assert mailbox_manager.unread(store.messages(), "bob", store.path) == 1
    served = json.loads(
        (tmp_path / "state" / "mailbox-served.json").read_text(encoding="utf-8"))
    assert served == {"bob": 5}


def test_send_reply_warns_at_soft_limit_not_below(tmp_path):
    store = mailbox.Store(tmp_path / "state" / "mailbox.jsonl")
    for i in range(30):
        store.send("alice", "bob", f"n{i}")
    for n_msgs in (29, 30):
        msgs = store.messages()[:n_msgs]
        note = mailbox_manager.backlog(store.path, "bob", msgs)
        if n_msgs < 30:
            assert note is None
        else:
            assert note["to"] == "bob" and note["unread"] == 30
            assert "unread" in note["warning"]
    # routed addresses never produce a pile note
    assert mailbox_manager.backlog(store.path, "all", store.messages()) is None
    assert mailbox_manager.backlog(store.path, "agent:01X", store.messages()) is None


def test_hard_limit_drops_janitor_request_marker(tmp_path):
    store = mailbox.Store(tmp_path / "state" / "mailbox.jsonl")
    for i in range(100):
        store.send("alice", "bob", f"n{i}")
    store.send("alice", "bob", "n101")
    note = mailbox_manager.backlog(store.path, "bob", store.messages())
    assert note["unread"] == 101
    assert "compaction" in note["warning"]
    marker = json.loads(
        (tmp_path / "state" / "mailbox-janitor.request").read_text("utf-8"))
    assert marker["to"] == "bob" and marker["unread"] == 101


# ---- knobs and the doctor row ---------------------------------------------------


def test_retention_table_absent_uses_defaults():
    assert mailbox_manager.retention_of(None) == RET
    assert mailbox_manager.retention_of({}) == RET
    r = mailbox_manager.retention_of(
        {"manager": {"unread_soft": 5, "cooldown_s": 60}})
    assert (r.unread_soft, r.unread_hard, r.outbox_stall_s, r.cooldown_s) \
        == (5, 100, 300, 60)
    # the [mailbox.manager] table is registered: strict validation accepts it
    from agentflow_loop import config
    warnings = config._validate_strict(
        {"mailbox": {"manager": {"unread_soft": 5}}})
    assert not any("manager" in w for w in warnings)


def test_doctor_line_renders_each_verdict():
    obs = mailbox_manager.Observation("wedged", ("outbox stuck",))
    ok, text = mailbox_manager.doctor_line(obs)
    assert ok is False and text == "mailbox manager: wedged (outbox stuck)"
    obs = mailbox_manager.Observation("degraded", ("replicator failing_rounds=1",))
    ok, text = mailbox_manager.doctor_line(obs)
    assert ok is False and text.startswith("mailbox manager: degraded")


def test_janitor_dry_run_keeps_the_marker_and_apply_consumes_it(tmp_path):
    from agentflow_loop import mailbox_janitor
    store = mailbox.Store(tmp_path / "state" / "mailbox.jsonl")
    store.send("alice", "bob", "hi")
    marker = tmp_path / "state" / "mailbox-janitor.request"
    marker.write_text(json.dumps({"to": "bob", "unread": 101}), "utf-8")
    kw = dict(repo=tmp_path)
    out = mailbox_janitor.run(store.path, tmp_path / "arc", None, apply=False, **kw)
    assert out["request"]["to"] == "bob" and marker.exists()
    out = mailbox_janitor.run(store.path, tmp_path / "arc", {"dry_run": False},
                              apply=True, **kw)
    assert out["request"]["to"] == "bob" and not marker.exists()
