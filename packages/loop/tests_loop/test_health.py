"""`agentflow health`: the collected document and its exit code.

Same seams-namespace style as test_overseer_status: every reader is a fake on
the namespace, no test touches a real workspace, process list, ledger file or
the network. The fixture install is a healthy one - one up self, no peers, a
fresh beat, a numeric devin quota, no dead runs, no decisions.
"""

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

from agentflow_loop import health, health_render, peers
from agentflow_loop.decisions import Decision

NOW = datetime(2026, 10, 11, 12, 0, 0)


def settings(tmp_path, **kw):
    base = dict(name="tower", workspace=tmp_path / "ws",
                state_dir=tmp_path / "state", protected=frozenset(),
                collective={}, budget={})
    base.update(kw)
    return SimpleNamespace(**base)


def self_doc(queue=None):
    return {"install": "tower", "label": "tower",
            "runs": {"agentflow": [], "other_count": 0},
            "queue": queue or {"agentflow": {}, "other": {}}}


def seams(**kw):
    base = dict(
        now=lambda: NOW,
        build=lambda: self_doc(),
        queue_doc=lambda: self_doc(),
        peers_state=lambda: {"entries": []},
        cloud_peer=lambda: None,
        tailscale_status=lambda: None,
        children_line=lambda: "children: none live",
        beat_line=lambda: "beat: last 2026-10-11T11:00:00",
        live_children=lambda: [],
        review_piles=lambda: [],
        quota=lambda: {"available": True, "weekly_pct": 42.0},
        spend_picture=lambda: {"agents": [{"agent": "claude", "ledgers":
                                           {"seven_day": {"pct": 63.0}}}]},
        sweep=lambda settings, apply=True, **kw: {"applied": apply,
                                                  "dead_in_progress": [],
                                                  "ghosts": [], "orphans": []},
        death_events=lambda: ([], 0),
        decisions=lambda: [],
    )
    base.update(kw)
    return SimpleNamespace(**base)


def boom(*a, **kw):
    raise OSError("reader down")


def decisions(n_list):
    return [Decision(n, "AgentFlow", f"d{n}.md", f"Directive {n}", "Review")
            for n in n_list]


# --- fail-soft: one broken reader marks its own section unknown -------------


def test_each_section_failure_becomes_unknown_not_ok(tmp_path):
    breakers = {"installs": {"build": boom},
                "overseers": {"children_line": boom},
                "budget": {"quota": boom},
                "queue": {"queue_doc": boom},
                "runs": {"sweep": boom},
                "needs_you": {"decisions": boom}}
    for section, over in breakers.items():
        doc = health.collect(settings(tmp_path), seams(**over))
        assert doc[section]["state"] == "unknown", section
        assert doc[section]["why"].startswith("OSError"), section
        for other, sec in doc.items():
            if other != section:
                assert sec["state"] != "unknown", (section, other)


def test_unreadable_budget_is_unknown_never_zero(tmp_path):
    doc = health.collect(settings(tmp_path),
                         seams(quota=lambda: {"available": False,
                                              "error": "no devin credentials"}))
    sec = doc["budget"]
    assert sec["state"] == "unknown" and sec["devin"] is None
    assert "no devin credentials" in sec["why"]
    line = next(l for l in health_render.render(doc).splitlines()
                if l.startswith("budget"))
    assert "unknown" in line and "0%" not in line


# --- installs ----------------------------------------------------------------


def test_installs_without_liveness_data_are_unknown_not_down(tmp_path):
    st = settings(tmp_path, collective={"peers": [{"install": "towera"},
                                                  {"install": "cleanroom"}]})
    doc = health.collect(st, seams())
    items = {i["name"]: i for i in doc["installs"]["items"]}
    assert items["tower"]["state"] == "up"
    assert items["towera"]["state"] == "unknown"
    assert items["towera"]["evidence"] == "no heartbeat data"
    assert items["cleanroom"]["state"] == "unknown"
    assert doc["installs"]["state"] == "unknown"


# --- overseers ----------------------------------------------------------------


def test_stale_child_log_marks_overseers_stale(tmp_path):
    sm = seams(children_line=lambda: "children: 1 live (agentflow/x.md pid 9 "
                                     "log 1000s stalled)",
               beat_line=lambda: "beat: last 2026-10-11T11:00:00",
               live_children=lambda: [("agentflow/x.md", {"pid": 9}, 1000.0)])
    doc = health.collect(settings(tmp_path), sm)
    assert doc["overseers"]["state"] == "stale"
    assert "children: 1 live" in doc["overseers"]["evidence"]
    assert "beat: last" in doc["overseers"]["evidence"]
    assert health.exit_code(doc) == 1
    # no beat record and no live child is the only `down`
    doc = health.collect(settings(tmp_path),
                         seams(beat_line=lambda: "beat: no record"))
    assert doc["overseers"]["state"] == "down"
    assert health.exit_code(doc) == 1


# --- queue --------------------------------------------------------------------


def test_queue_depths_and_pile_vs_cap_match_overseer_status(tmp_path):
    queue = {"agentflow": {"Review": ["A%d.md" % i for i in range(33)],
                           "In progress": ["B.md", "C.md"]},
             "other": {"Blocked": 1}}
    sm = seams(queue_doc=lambda: self_doc(queue=queue),
               review_piles=lambda: [("AgentFlow", 33, 6)])
    doc = health.collect(settings(tmp_path), sm)
    sec = doc["queue"]
    for label in ("Review", "Approved", "Queued", "In progress", "Blocked"):
        assert sec["counts"][label] == peers._queue_count(queue, label)
    assert sec["piles"] == [{"repo": "AgentFlow", "pile": 33, "cap": 6}]
    line = next(l for l in health_render.render(doc).splitlines()
                if l.startswith("queue"))
    assert "33 Review" in line and "pile AgentFlow 33/6" in line


# --- runs ---------------------------------------------------------------------


def test_runs_dead_causes_counted_most_common_first_24h_only(tmp_path):
    def at(hours_ago):
        return (NOW - timedelta(hours=hours_ago)).isoformat()
    records = [{"at": at(1), "cause": "usage-limit", "repo": "A", "directive": "x"},
               {"at": at(3), "cause": "test-red", "repo": "A", "directive": "y"},
               {"at": at(5), "cause": "usage-limit", "repo": "A", "directive": "z"},
               {"at": at(30), "cause": "old-death", "repo": "A", "directive": "w"}]
    sm = seams(live_children=lambda: [("agentflow/x.md", {"pid": 9}, 5.0)],
               death_events=lambda: (records, 0))
    sec = health.collect(settings(tmp_path), sm)["runs"]
    assert sec["alive"] == 1 and sec["dead_24h"] == 3
    assert [c["cause"] for c in sec["causes"]] == ["usage-limit", "test-red"]
    assert [c["n"] for c in sec["causes"]] == [2, 1]


def test_dead_agents_sweep_is_called_with_apply_false(tmp_path):
    seen = {}

    def fake_sweep(settings, apply=True, **kw):
        seen["apply"] = apply
        seen.update(kw)
        return {"dead_in_progress": [], "ghosts": [], "orphans": []}

    health.collect(settings(tmp_path), seams(sweep=fake_sweep))
    assert seen["apply"] is False
    assert seen["audit"] is False                 # no dead-agents.jsonl line
    assert seen["source"] == "health"


# --- needs_you + the exit code ------------------------------------------------


def test_exit_1_when_needs_you_or_down_stale(tmp_path):
    doc = health.collect(settings(tmp_path), seams(decisions=lambda: decisions([8])))
    assert health.exit_code(doc) == 1
    stale_peer = {"entries": [{"install": "towera", "error": "",
                               "doc": {"updated_at": "2026-10-10T00:00:00"}}]}
    st = settings(tmp_path, collective={"peers": [{"install": "towera"}]})
    doc = health.collect(st, seams(peers_state=lambda: stale_peer))
    assert doc["installs"]["state"] == "down"
    assert health.exit_code(doc) == 1
    doc = health.collect(settings(tmp_path),
                         seams(live_children=lambda: [("a/x.md", {"pid": 1},
                                                       5000.0)]))
    assert health.exit_code(doc) == 1


def test_unknown_installs_or_needs_you_flips_exit_to_1(tmp_path):
    doc = health.collect(settings(tmp_path), seams(build=boom))
    assert health.exit_code(doc) == 1
    doc = health.collect(settings(tmp_path), seams(decisions=boom))
    assert health.exit_code(doc) == 1
    # every section's unknown now flips the code - no blind greens
    doc = health.collect(settings(tmp_path),
                         seams(quota=boom, children_line=boom))
    assert doc["budget"]["state"] == "unknown"
    assert doc["overseers"]["state"] == "unknown"
    assert health.exit_code(doc) == 1


# --- budget is read-only: the saved picture, never a refresh ------------------


def test_non_quick_budget_never_refreshes_or_writes(tmp_path, monkeypatch):
    """Review finding: the budget section (non-quick) writes nothing - the
    spend_picture seam reads budget-status.json and never reaches spend.refresh,
    spend.current, devin_meter.snapshot or agentflow_budget.store.save."""
    from agentflow_budget import store
    from agentflow_loop import devin_meter, spend
    hit = []
    for mod, name in ((spend, "refresh"), (spend, "current"),
                      (devin_meter, "snapshot"), (store, "save")):
        monkeypatch.setattr(mod, name,
                            lambda *a, _n=name, **kw: hit.append(_n) or {})
    st = settings(tmp_path)
    sm = seams(spend_picture=health.default_seams(st).spend_picture)
    doc = health.collect(st, sm)
    assert hit == []
    # no saved picture at all: no number, and the render says why
    assert doc["budget"]["claude_window"] is None
    assert "stale" in doc["budget"]["claude_why"]


def test_build_seams_stub_collectives_budget_readers(tmp_path, monkeypatch):
    """collective.build refreshes spend.current() through its own budget_lines /
    spend_current seams - the same writes - so health's build calls pass stubs."""
    from agentflow_loop import collective
    seen = []
    monkeypatch.setattr(
        collective, "build",
        lambda s, now=None, seams=None: seen.append(seams) or {})
    st = settings(tmp_path)
    sm = health.default_seams(st)
    sm.build()
    sm.queue_doc()
    assert len(seen) == 2
    for cs in seen:
        assert cs.budget_lines(st) == [] and cs.spend_current(st) == {}


def _saved_picture(tmp_path, generated_at):
    from agentflow_loop import spend
    st = settings(tmp_path)
    pic = {"generated_at": generated_at,
           "agents": [{"agent": "claude",
                       "ledgers": {"seven_day": {"pct": 63.0}}}]}
    spend.status_file(st).parent.mkdir(parents=True, exist_ok=True)
    spend.status_file(st).write_text(json.dumps(pic), encoding="utf-8")
    return st


def test_claude_window_comes_from_a_fresh_saved_picture(tmp_path):
    st = _saved_picture(tmp_path, datetime.now().astimezone().isoformat())
    sm = seams(spend_picture=health.default_seams(st).spend_picture)
    doc = health.collect(st, sm)
    assert doc["budget"]["claude_window"] == 63.0


def test_stale_saved_picture_yields_no_claude_window(tmp_path):
    st = _saved_picture(tmp_path, "2020-01-01T00:00:00+00:00")
    sm = seams(spend_picture=health.default_seams(st).spend_picture)
    doc = health.collect(st, sm)
    sec = doc["budget"]
    assert sec["claude_window"] is None and "stale" in sec["claude_why"]


def test_section_why_elides_paths_and_caps_at_120(tmp_path):
    def boom(*a, **kw):
        raise OSError("cannot read C:\\Github\\AgentFlow\\state\\x.json "
                      + "y" * 200)
    doc = health.collect(settings(tmp_path), seams(build=boom))
    why = doc["installs"]["why"]
    assert why.startswith("OSError") and len(why) <= 120
    assert "C:\\Github" not in why and "[path]" in why
    assert why in health_render.render_json(doc)   # scrubbed once, in the doc


def test_why_collapses_newlines_so_a_why_is_one_line(tmp_path):
    """A str(exc) with embedded newlines would break the <=40-line render
    contract - whitespace is collapsed before the path-elide and the cap."""
    def boom(*a, **kw):
        raise OSError("reader failed\n" + "detail line\n" * 30 + "tail")
    doc = health.collect(settings(tmp_path), seams(build=boom))
    why = doc["installs"]["why"]
    assert "\n" not in why and "\r" not in why and len(why) <= 120
    assert len(health_render.render(doc).splitlines()) <= 40


def test_why_elides_unc_and_windows_relative_paths():
    assert health._why(r"no route to \\tower\share\state.json") == \
        "no route to [path]"
    assert health._why(r"unreadable state\locks\x.lock") == "unreadable [path]"
    # forward-slash relatives and urls stay readable - not machine paths
    assert health._why("see pkg/mod.py or https://x.io/a or a/b") == \
        "see pkg/mod.py or https://x.io/a or a/b"


def test_peer_error_evidence_runs_through_why(tmp_path):
    """installs[].evidence prints on-screen - a peer error can carry paths,
    newlines and arbitrary length, so it gets the same scrub as section why."""
    err = "dial C:\\Git\\x failed\n" + "y" * 200
    peers_state = {"entries": [{"install": "p2", "error": err}]}
    st = settings(tmp_path, collective={"peers": [{"install": "p2"}]})
    doc = health.collect(st, seams(peers_state=lambda: peers_state))
    ev = next(i["evidence"] for i in doc["installs"]["items"]
              if i["name"] == "p2")
    assert "C:\\Git" not in ev and "[path]" in ev
    assert "\n" not in ev and len(ev) <= 120


def test_module_docstring_admits_the_sanctioned_writes():
    """The old docstring admitted two sanctioned writes (the sweep audit line
    and decisions.number's numbering map). Both are gone - health is read-only.
    Pin the honest version."""
    doc = health.__doc__ or ""
    assert "sanctioned" not in doc
    assert "read-only" in doc.lower() and "audit=False" in doc
    assert "write=False" in doc


# --- --quick and the no-control-seams rule ------------------------------------


def test_quick_makes_zero_network_calls(tmp_path):
    calls = []

    def net(name):
        def f(*a, **kw):
            calls.append(name)
            raise AssertionError(f"{name} touched the network")
        return f

    doc = health.collect(settings(tmp_path),
                         seams(quota=net("quota"), spend_picture=net("spend")),
                         quick=True)
    assert doc["budget"]["state"] == "skipped"
    assert calls == []


def test_health_never_calls_a_control_seam(tmp_path):
    allowed = vars(seams())

    class Guard:
        def __getattr__(self, name):
            if name in ("approve", "merge", "requeue", "kill", "up",
                        "mark_done", "dispatch", "restart", "reap", "power"):
                raise AssertionError(f"control seam {name} touched")
            if name in allowed:
                return allowed[name]
            raise AttributeError(name)

    doc = health.collect(settings(tmp_path), Guard())
    assert doc["installs"]["state"] == "up"
    assert health.exit_code(doc) == 0


# --- collect is read-only -------------------------------------------------------


def test_collect_leaves_state_dir_untouched(tmp_path, monkeypatch):
    """Real default_seams with the leaf readers faked: every file under
    state_dir (name, size, mtime) is identical after collect - no
    decisions.json rewrite, no dead-agents.jsonl audit line."""
    from agentflow_loop import dead_agents
    from agentflow_loop.pulse_steps import decisions as pulse_decisions
    st = settings(tmp_path,
                  decisions_file=tmp_path / "state" / "decisions.json")
    st.state_dir.mkdir(parents=True)
    (st.state_dir / "seed.json").write_text("{}", encoding="utf-8")
    sm = health.default_seams(st)
    sm.now = lambda: NOW
    sm.build = sm.queue_doc = lambda: self_doc()
    sm.hardware_lines = lambda: []
    sm.peers_state = lambda: {"entries": []}
    sm.cloud_peer = sm.tailscale_status = lambda: None
    sm.children_line = lambda: "children: none live"
    sm.beat_line = lambda: "beat: last 2026-10-11T11:00:00"
    sm.live_children = lambda: []
    sm.review_piles = lambda: []
    sm.quota = lambda: {"weekly_pct": 42.0}
    sm.spend_picture = lambda: {}
    sm.death_events = lambda: ([], 0)
    # The real sweep and the real numbered-decisions path still run; only the
    # readers beneath them are faked, so nothing outside tmp_path is touched.
    monkeypatch.setattr(dead_agents, "_default_seams", lambda *a, **k: SimpleNamespace(
        run_records=lambda: [], directive=lambda repo, file: None,
        pid_alive=lambda pid, started=None: False,
        record_alive=lambda rec: False, evaluate=lambda recs: [],
        kill_one=lambda dec: ("", None),
        leases_path=lambda: st.state_dir / "agent-leases.json",
        leases_stale=lambda p: {"pending": 0, "leases": 0},
        leases_prune=lambda p: {"dropped_pending": 0, "dropped_leases": 0},
        log=lambda line: None))
    directive = SimpleNamespace(
        repo="R", path=tmp_path / "ws" / "docs" / "directives" / "X.md",
        queue_label="Review", title="Some work", depends_on=(), queue_log=(),
        branch="b", priority=None, policy=None, parent=None, tier=None,
        family=None)
    monkeypatch.setattr(
        pulse_decisions, "default_deps",
        lambda s: SimpleNamespace(directives=lambda: [directive], unmet=None,
                                  branch_tip_ts=None))
    snap = lambda: {p.relative_to(st.state_dir).as_posix():
                    (p.stat().st_size, p.stat().st_mtime_ns)
                    for p in st.state_dir.rglob("*") if p.is_file()}
    before = snap()
    doc = health.collect(st, sm)
    assert doc["needs_you"]["items"] and doc["runs"]["state"] == "ok"
    assert snap() == before


# --- unknown means exit 1, and the blind oks are honest -------------------------


def test_exit_1_when_overseers_unknown(tmp_path):
    doc = health.collect(settings(tmp_path), seams(children_line=boom))
    assert doc["overseers"]["state"] == "unknown"
    assert health.exit_code(doc) == 1


def test_exit_1_when_runs_unknown(tmp_path):
    doc = health.collect(settings(tmp_path), seams(sweep=boom))
    assert doc["runs"]["state"] == "unknown"
    assert health.exit_code(doc) == 1


def test_exit_1_when_queue_unknown(tmp_path):
    doc = health.collect(settings(tmp_path), seams(queue_doc=boom))
    assert doc["queue"]["state"] == "unknown"
    assert health.exit_code(doc) == 1


def test_exit_1_when_budget_unknown(tmp_path):
    """A budget that cannot be read is exactly when overspend goes unseen -
    'look at this', not a quiet green. `skipped` (--quick) still exits 0."""
    doc = health.collect(settings(tmp_path), seams(quota=boom))
    assert doc["budget"]["state"] == "unknown"
    assert health.exit_code(doc) == 1


def test_budget_skipped_quick_exits_0(tmp_path):
    doc = health.collect(settings(tmp_path), seams(), quick=True)
    assert doc["budget"]["state"] == "skipped"
    assert health.exit_code(doc) == 0


def test_queue_doc_none_is_unknown(tmp_path):
    """(queue_doc() or {}).get('queue') used to read an empty doc as a healthy
    all-zero queue - a blind ok. No 'queue' key means unknown, and exits 1."""
    doc = health.collect(settings(tmp_path), seams(queue_doc=lambda: None))
    assert doc["queue"]["state"] == "unknown" and doc["queue"]["why"]
    assert health.exit_code(doc) == 1
    doc = health.collect(settings(tmp_path),
                         seams(queue_doc=lambda: {"label": "tower"}))
    assert doc["queue"]["state"] == "unknown"


def test_runs_sweep_errors_is_unknown(tmp_path):
    """A sweep report carrying errors (or no dict at all) used to render as
    ok - the sweep half-failed and the screen still showed green."""
    bad = lambda settings, apply=True, **kw: {"errors": ["run records unreadable: locked"]}
    doc = health.collect(settings(tmp_path), seams(sweep=bad))
    assert doc["runs"]["state"] == "unknown" and "locked" in doc["runs"]["why"]
    assert health.exit_code(doc) == 1
    doc = health.collect(settings(tmp_path),
                         seams(sweep=lambda s, apply=True, **kw: None))
    assert doc["runs"]["state"] == "unknown"


# --- scrub: no token or home path leaves in evidence, titles or the renders ----


def test_overseer_evidence_decision_title_and_peer_evidence_are_scrubbed(tmp_path):
    """A log line or a directive title can carry a token or a C:\\Users\\<name>
    path - evidence and titles are scrubbed at collect time and again at
    render, so neither the doc, the screen nor the JSON carries them."""
    sk = "sk-" + "a1" * 12                      # sk- + 24 chars
    ghp = "ghp_" + "b2" * 12                    # ghp_ + 24 chars
    bearer = "Authorization: Bearer " + "c3" * 10
    home = r"C:\Users\realname\x"
    st = settings(tmp_path, collective={"peers": [{"install": "p2"}]})
    sm = seams(children_line=lambda: f"children: 1 live (key {sk} at {home})",
               beat_line=lambda: f"beat: last run used {ghp}",
               peers_state=lambda: {"entries": [{"install": "p2",
                                                 "error": f"dial: {bearer} under {home}"}]},
               decisions=lambda: [Decision(1, "R", "d.md",
                                           f"Deploy {sk} from {home}", "Review")])
    doc = health.collect(st, sm)
    blob = "\n".join((json.dumps(doc), health_render.render(doc),
                      health_render.render_json(doc)))
    for leaked in (sk, ghp, "c3" * 10, "realname"):
        assert leaked not in blob, leaked
    assert "[redacted]" in blob and "[user]" in blob
