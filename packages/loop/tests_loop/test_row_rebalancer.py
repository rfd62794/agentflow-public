"""row_rebalancer - the Queue_Row_Rebalancer_Directive core plus its thin shell.

An Approved row whose last status-log line carries `dispatch deferred to
<install>` waits on that one install forever; when the install stays stale,
unreachable or at zero headroom past [rebalance] after_minutes, the row is
re-assigned to its family's capability pool through the queue's own write path.

Hermetic: rows and the installs map are injected, `now` is a fixed stamp, and
the one real write goes through service.set_status against a tmp workspace
whose repo carries a real queue block (the .git marker discover_repos wants).
"""

from datetime import datetime, timedelta
from types import SimpleNamespace

from agentflow_loop import config, row_rebalancer as rr
from directive_queue_mcp import config as qconfig, queue_block as qb, runner, service, store

NOW = datetime(2026, 10, 15, 20, 0, 0)
CFG = {"after_minutes": 30, "pin": []}


def _row(file="Row_Directive.md", repo="DemoRepo", who="devin-tower",
         install="tower-b", label="Approved", needs="", log=None):
    last = log if log is not None else (
        "2026-10-15 19:00 · robert-claude-laptop · Queued → Approved — "
        f"dispatch deferred to {install}",)
    return SimpleNamespace(repo=repo, file=file, queue_label=label,
                           assigned_to=who, queue_log=tuple(last), needs=needs)


def _stale(minutes=45, headroom=1):
    return {"stale_since": NOW - timedelta(minutes=minutes), "headroom": headroom}


def test_stale_target_moves_to_pool_after_threshold():
    [m] = rr.moves([_row()], {"tower-b": _stale(45)}, NOW, CFG, {})
    assert m.pool == "devin-any" and m.install == "tower-b" and m.minutes == 45
    assert m.note == ("rebalanced: devin-tower -> devin-any, "
                      "tower-b stale for 45 min")


def test_fresh_target_stays():
    # A healthy install and a streak still inside the window both keep the row.
    for entry in ({"stale_since": None, "headroom": 1},
                  {"stale_since": NOW - timedelta(minutes=10), "headroom": 1}):
        assert rr.moves([_row()], {"tower-b": entry}, NOW, CFG, {}) == []


def test_zero_headroom_counts_as_blocked_for_the_window():
    [m] = rr.moves([_row()], {"tower-b": _stale(45, headroom=0)}, NOW, CFG, {})
    assert m.reason == "headroom 0"
    assert "tower-b headroom 0 for 45 min" in m.note


def test_unmeasured_headroom_is_not_zero():
    # None is "cannot measure" - never a 0, and never a badness signal of its
    # own; a bad-now reading with no measured streak fails closed too.
    for entry in ({"stale_since": None, "headroom": None},
                  {"stale_since": None, "headroom": 0}):
        assert rr.moves([_row()], {"tower-b": entry}, NOW, CFG, {}) == []


def test_once_per_row_per_hour():
    installs = {"tower-b": _stale(45)}
    key = "DemoRepo/Row_Directive.md"
    assert rr.moves([_row()], installs, NOW, CFG,
                    {key: NOW - timedelta(minutes=30)}) == []
    [m] = rr.moves([_row()], installs, NOW, CFG,
                   {key: NOW - timedelta(minutes=61)})
    assert m.pool == "devin-any"


def test_pin_exempts_row():
    cfg = {"after_minutes": 30, "pin": ["Row_Directive.md"]}
    assert rr.moves([_row()], {"tower-b": _stale(45)}, NOW, cfg, {}) == []


def test_machine_specific_sandbox_needs_exempt_row():
    for needs in ("- Exec(tailscale status)",
                  "- Read(C:/live-config/agentflow.toml)"):
        assert rr.moves([_row(needs=needs)], {"tower-b": _stale(45)},
                        NOW, CFG, {}) == []
    # needs=None is the caller's "could not read it" - never moved blind.
    assert rr.moves([_row(needs=None)], {"tower-b": _stale(45)},
                    NOW, CFG, {}) == []


def test_never_touches_robert_tobor_in_progress_or_non_deferred_rows():
    rows = [
        _row(who="robert"),
        _row(who="tobor"),
        _row(label="In progress"),
        _row(who="devin-any"),                    # already a pool row
        _row(log=("2026-10-15 19:00 · robert-claude-laptop · Queued → Approved — "
                  "approved for the swarm",)),    # no deferral line
        _row(log=("2026-10-15 19:00 · robert-claude-laptop · Queued → Approved — "
                  "dispatch deferred to personal-laptop",)),  # assignee/install mismatch
    ]
    assert rr.moves(rows, {"tower-b": _stale(45)}, NOW, CFG, {}) == []


def test_family_to_pool_mapping():
    rows = [_row(who="devin-tower"), _row(who="claude-tower"),
            _row(who="aider-tower"), _row(who="tower-d")]
    found = {m.assigned_to: m for m in rr.moves(rows, {"tower-b": _stale(45)},
                                              NOW, CFG, {})}
    assert found["devin-tower"].pool == "devin-any"
    assert found["claude-tower"].pool == "claude-review-any"
    assert found["aider-tower"].pool == "free-any"
    assert "tower-d" not in found       # the pool is not dispatchable


# --- the shell: tick_pass, apply_moves, config ---------------------------------


def _settings(tmp_path, **rebalance):
    return SimpleNamespace(rebalance=rebalance,
                           state_dir=tmp_path / "state",
                           log_file=tmp_path / "state" / "agentflow.log",
                           collective={})


def _stale_peer(now, minutes, running=0, slots=2):
    """A peers.cached entry whose doc is `minutes` old - stale past 3 heartbeats."""
    return {"install": "tower-b",
            "doc": {"updated_at": (now - timedelta(minutes=minutes)).isoformat(),
                    "capacity": {"agents_max": slots, "agents_running": running}}}


def test_dry_run_logs_and_writes_nothing(tmp_path):
    lines, writes = [], []
    settings = _settings(tmp_path, enabled=True, dry_run=True)
    deps = SimpleNamespace(
        directives=lambda: [_row()],
        set_status=lambda *a, **k: writes.append((a, k)))
    out = rr.tick_pass(settings, deps, NOW,
                       peers_entries=[_stale_peer(NOW, 250)],
                       log=lines.append)
    assert out["would_move"] == ["DemoRepo/Row_Directive.md"]
    assert writes == []
    assert any(line.startswith("would rebalance DemoRepo/Row_Directive.md:")
               for line in lines)


def test_disabled_is_inert(tmp_path):
    def boom():
        raise AssertionError("directives() called while disabled")
    settings = _settings(tmp_path)                # no [rebalance] keys: default off
    deps = SimpleNamespace(directives=boom)
    out = rr.tick_pass(settings, deps, NOW, peers_entries=boom)
    assert out == {"moved": [], "would_move": [], "errors": []}
    assert not (tmp_path / "state" / "row_rebalancer.json").exists()


def test_apply_uses_status_write_with_note(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    repo = ws / "DemoRepo"
    directives = repo / "docs" / "directives"
    directives.mkdir(parents=True)
    (repo / ".git").mkdir()                       # discover_repos' real-repo marker
    path = directives / "Row_Directive.md"
    state = qb.QueueState("Approved", "devin-tower", log=(
        "2026-10-15 19:00 · robert-claude-laptop · Queued → Approved — "
        "dispatch deferred to tower-b",))
    path.write_text("# Row\n\n" + qb.render(state) + "\n", encoding="utf-8")
    monkeypatch.setattr(qconfig, "WORKSPACE_ROOT", ws)
    monkeypatch.setattr(qconfig, "commit_status_enabled", lambda env=None: False)
    monkeypatch.setattr(runner, "last_runs", lambda: {})
    move = rr.Move("DemoRepo", "Row_Directive.md", "devin-tower",
                   "devin-any", "tower-b", "stale", 45)
    writer = lambda repo_, file, status, expected, **kw: service.set_status(
        repo_, file, status, expected, actor="agentflow-tick", **kw)
    moved, errors = rr.apply_moves([move], writer)
    assert errors == []
    assert moved == ["DemoRepo/Row_Directive.md"]
    after = store.read_state(path)
    assert after.status == "Approved" and after.assigned_to == "devin-any"
    assert ("rebalanced: devin-tower -> devin-any, tower-b stale for 45 min"
            in after.log[-1])


def test_config_accepts_rebalance_section(tmp_path):
    (tmp_path / "ws").mkdir()
    path = tmp_path / "agentflow.toml"
    path.write_text("""
[install]
name = "test"
workspace = "{ws}"
state_dir = "{sd}"
[approvers]
humans = ["robert"]
[accounts.claude]
auth_method = "claude.ai"
org_id = "org-1"
[accounts.devin]
team_id = "team-1"
[rebalance]
enabled = false
dry_run = true
after_minutes = 45
pin = ["Keep_Directive.md"]
""".format(ws=(tmp_path / "ws").as_posix(), sd=(tmp_path / "state").as_posix()),
                    encoding="utf-8")
    s = config.load(path)
    assert s.rebalance["enabled"] is False
    assert s.rebalance["dry_run"] is True
    assert s.rebalance["after_minutes"] == 45
    assert s.rebalance["pin"] == ["Keep_Directive.md"]


# --- review blockers (PR #903) ---------------------------------------------------


def _seed_ledger(tmp_path, minutes=45):
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    (state / "row_rebalancer.json").write_text(
        '{"bad_since": {"tower-b": "%s"}}' % (NOW - timedelta(minutes=minutes)).isoformat(),
        encoding="utf-8")


def _dry(tmp_path, peers_entries, name="", **rebalance):
    settings = _settings(tmp_path, enabled=True, dry_run=True, **rebalance)
    settings.name = name
    deps = SimpleNamespace(directives=lambda: [_row()])
    return rr.tick_pass(settings, deps, NOW, peers_entries=peers_entries,
                        log=lambda line: None)["would_move"]


def test_local_install_is_never_stale(tmp_path, monkeypatch):
    # The row defers to THIS install: not a peer, so no doc - that must not
    # read as stale, even with a stale-looking peer entry of the same name.
    monkeypatch.setattr(rr, "_local_headroom", lambda settings, now: 1)
    _seed_ledger(tmp_path)                    # an old stale streak must not apply
    assert _dry(tmp_path, [], name="tower-b") == []
    assert _dry(tmp_path, [_stale_peer(NOW, 250)], name="Tower-B") == []


def test_local_install_full_uses_its_own_capacity(tmp_path, monkeypatch):
    monkeypatch.setattr(rr, "_local_headroom", lambda settings, now: 0)
    _seed_ledger(tmp_path)
    assert _dry(tmp_path, [], name="tower-b") == ["DemoRepo/Row_Directive.md"]


def test_non_peer_target_is_not_blocked(tmp_path):
    # Not this install and not a configured peer: unknown, never stale, even
    # with a leftover bad-since stamp in the ledger.
    _seed_ledger(tmp_path)
    assert _dry(tmp_path, [], name="personal-laptop") == []


def test_peer_fetch_failure_is_not_stale(tmp_path):
    failed = {"install": "tower-b", "doc": None, "error": "not reachable"}
    _seed_ledger(tmp_path)
    assert _dry(tmp_path, [failed], name="personal-laptop") == []
    # A genuinely stale published doc still moves.
    assert _dry(tmp_path, [_stale_peer(NOW, 250)],
                name="personal-laptop") == ["DemoRepo/Row_Directive.md"]


def test_invalid_after_minutes_keeps_the_pin_and_default():
    pinned = ["Row_Directive.md"]
    for bad in ("abc", -5, 0, None, float("nan")):
        cfg = {"after_minutes": bad, "pin": pinned}
        assert rr.moves([_row()], {"tower-b": _stale(45)}, NOW, cfg, {}) == [], bad
        # Unpinned: the default 30 applies - never "move immediately".
        cfg = {"after_minutes": bad, "pin": []}
        assert rr.moves([_row()], {"tower-b": _stale(10)}, NOW, cfg, {}) == [], bad
        [m] = rr.moves([_row()], {"tower-b": _stale(45)}, NOW, cfg, {})
        assert m.minutes == 45, bad


def test_unreadable_pin_fails_closed():
    cfg = {"after_minutes": 30, "pin": 5}
    assert rr.moves([_row()], {"tower-b": _stale(45)}, NOW, cfg, {}) == []


def test_cfg_requires_real_bools():
    def cfg(**raw):
        return rr._cfg(SimpleNamespace(rebalance=raw))
    for loose in ("false", "true", 0, 1, None, "yes"):
        assert cfg(enabled=loose)["enabled"] is False
    assert cfg(enabled=True)["enabled"] is True
    assert cfg(enabled=False)["enabled"] is False
    for loose in ("false", 0, None, "no", 1):
        assert cfg(dry_run=loose)["dry_run"] is True
    assert cfg(dry_run=False)["dry_run"] is False
    assert cfg(dry_run=True)["dry_run"] is True
    assert cfg()["enabled"] is False and cfg()["dry_run"] is True
