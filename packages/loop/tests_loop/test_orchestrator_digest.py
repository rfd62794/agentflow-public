"""`agentflow orchestrator-digest` (Orchestrator_Digest_Directive): the
cross-device picture - Devices / Ongoing / Remaining / Resolved / Attention
from this install's status document, its peers' entries and the local queue
scan, diffed against <state_dir>/orchestrator-digest.json under --write.

All seams are fakes: no network, no peers, no processes. The only real write
any test allows is the digest's own state file under tmp_path.
"""

import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import orchestrator_digest

NOW = datetime(2026, 10, 17, 12, 0)
STATE = "orchestrator-digest.json"


def settings(tmp_path, **kw):
    base = dict(name="laptop", workspace=tmp_path / "ws",
                state_dir=tmp_path / "state", protected=frozenset(),
                collective={"heartbeat_minutes": 60}, wip={})
    base.update(kw)
    return SimpleNamespace(**base)


def doc(install="laptop", label=None, ago_min=2, **kw):
    """A healthy status document, `ago_min` minutes old."""
    d = {"install": install,
         "label": label if label is not None else install.title(),
         "updated_at": (NOW - timedelta(minutes=ago_min)).isoformat(),
         "head": "a1b2c3d", "behind": 0,
         "power": {"mode": "normal", "until": None},
         "runs": {"agentflow": [], "other_count": 0},
         "queue": {"agentflow": {}, "other": {}},
         "budget": [], "last_error": ""}
    d.update(kw)
    return d


def peer(install, doc_=None, error="", last_seen=None, **kw):
    e = {"install": install, "doc": doc_, "error": error, "detail": "",
         "last_seen": last_seen if last_seen is not None
         else (doc_ or {}).get("updated_at"),
         "tried": [], "fetched_at": NOW.isoformat(), "url": None}
    e.update(kw)
    return e


def row(repo, name, label, *, touched=None, branch=None, blocked_note=None,
        blocked_at=None):
    log = ()
    if blocked_note is not None or blocked_at is not None:
        at = (blocked_at or NOW).strftime("%Y-%m-%d %H:%M")
        note = f" — {blocked_note}" if blocked_note else ""
        log = (f"{at} · dispatcher · In progress → Blocked{note}",)
    return SimpleNamespace(repo=repo, path=Path(name), queue_label=label,
                           queue_name=name, branch=branch,
                           last_modified=(touched or NOW).timestamp(),
                           has_queue_block=True, status=label, queue_log=log)


def wip_seams(rows):
    """The seam namespace wip.stale_blocked / wip.caps read; the review-cap
    path needs explicit caps (settings.wip) or it consults these fakes."""
    return SimpleNamespace(scan=lambda root: rows,
                           directive_files=lambda p: [],
                           read_state=lambda p: None,
                           admission_seams=SimpleNamespace(),
                           install_name=lambda: "",
                           live_runs=lambda: {})


def seams(rows=None, self_doc=None, peers=None, **kw):
    rows = rows if rows is not None else []
    base = dict(
        self_doc=self_doc if self_doc is not None else (lambda: doc("laptop")),
        peers=peers if peers is not None else (lambda: []),
        queue_rows=lambda: rows,
        wip=wip_seams(rows),
        clock=lambda: NOW,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def read_state(st):
    return json.loads((Path(st.state_dir) / STATE).read_text())


# --- the pinned staleness rule -------------------------------------------------


def test_peer_with_no_status_renders_no_status_and_exits_2(tmp_path, capsys):
    st = settings(tmp_path)
    sm = seams(peers=lambda: [peer("tower", doc_=None,
                                   error="no_status_published")])
    out = orchestrator_digest.digest(st, sm)
    text = "\n".join(out["lines"])
    assert "tower: NO STATUS (last seen never)" in text
    assert any("tower: NO STATUS" in line for line in out["attention"])
    assert orchestrator_digest.main(st, seams=sm) == 2
    capsys.readouterr()


def test_stale_peer_renders_no_status_and_exits_2(tmp_path):
    st = settings(tmp_path)
    # heartbeat_minutes 60 -> stale after 3 beats = 180 min; this doc is 6 h old.
    sm = seams(peers=lambda: [peer("tower", doc_=doc("tower", ago_min=360))])
    out = orchestrator_digest.digest(st, sm)
    text = "\n".join(out["lines"])
    assert "NO STATUS" in text and "healthy" not in text.lower()
    assert any("tower: NO STATUS" in line for line in out["attention"])
    assert orchestrator_digest.main(st, seams=sm) == 2


def test_stale_self_doc_renders_no_status_and_exits_2(tmp_path):
    """The pinned staleness rule applies to this install's own row too."""
    st = settings(tmp_path)
    sm = seams(self_doc=lambda: doc("laptop", ago_min=360))
    out = orchestrator_digest.digest(st, sm)
    text = "\n".join(out["lines"])
    assert "laptop: NO STATUS" in text
    assert any("laptop: NO STATUS" in line for line in out["attention"])
    assert not out["model"]["ongoing"]              # no Ongoing group off stale data
    assert orchestrator_digest.main(st, seams=seams(
        self_doc=lambda: doc("laptop", ago_min=360))) == 2


# --- the healthy picture --------------------------------------------------------


def test_healthy_four_device_fixture_renders_the_sections(tmp_path):
    st = settings(tmp_path, wip={"review_cap": 5, "in_progress_cap": 4})
    rows = [row("AgentFlow", "Live_Directive.md", "In progress",
                branch="directive/live", touched=NOW - timedelta(hours=2)),
            row("AgentFlow", "Approved_One.md", "Approved"),
            row("AgentFlow", "Reviewed_One.md", "Review"),
            row("OtherRepo", "Queued_One.md", "Queued"),
            row("AgentFlow", "Done_Yesterday.md", "Done",
                touched=NOW - timedelta(hours=30))]
    self_ = doc("laptop", label="Laptop", ago_min=0,
                queue={"agentflow": {"In progress": ["Live_Directive.md"],
                                     "Review": ["Reviewed_One.md"]},
                       "other": {"Queued": 1}},
                runs={"agentflow": [{"repo": "AgentFlow",
                                     "file": "Live_Directive.md",
                                     "since": (NOW - timedelta(hours=2)).isoformat(),
                                     "agent": "devin", "lane": "strong"}],
                      "other_count": 1})
    peers = [peer("tower", doc_=doc("tower", ago_min=3)),
             peer("team", doc_=doc("team", ago_min=7)),
             peer("cleanroom", doc_=doc("cleanroom", ago_min=1))]
    out = orchestrator_digest.digest(st, seams(rows, self_doc=lambda: self_,
                                               peers=lambda: peers))
    text = "\n".join(out["lines"])
    for section in ("Devices:", "Ongoing:", "Remaining:", "Resolved:",
                    "Attention:"):
        assert section in text
    for name in ("Laptop", "Tower", "Team", "Cleanroom"):
        assert name in text
    assert "run AgentFlow/Live_Directive.md (devin/strong, 2h ago)" in text
    assert "AgentFlow/Live_Directive.md claimed (directive/live, 2h ago)" in text
    assert "1 Approved (Approved_One.md)" in text
    assert "1 Review (Reviewed_One.md)" in text
    assert "Done_Yesterday.md" not in text          # older than the 24 h first-run window
    assert out["attention"] == []
    assert out["nothing_new"] is False              # first run prints the picture
    assert orchestrator_digest.main(st, seams=seams(
        rows, self_doc=lambda: self_, peers=lambda: peers)) == 0


def test_empty_swarm_self_only_renders(tmp_path):
    st = settings(tmp_path)
    out = orchestrator_digest.digest(st, seams())
    text = "\n".join(out["lines"])
    assert "Devices:" in text and "Laptop" in text
    assert out["attention"] == []
    assert orchestrator_digest.main(st, seams=seams()) == 0


# --- attention items --------------------------------------------------------------


def test_duplicate_in_progress_across_devices_is_flagged(tmp_path):
    st = settings(tmp_path)
    rows = [row("AgentFlow", "Shared.md", "In progress")]
    self_ = doc("laptop", label="Laptop", ago_min=0,
                queue={"agentflow": {"In progress": ["Shared.md"]}, "other": {}})
    peers = [peer("tower", doc_=doc("tower", ago_min=2,
                  queue={"agentflow": {"In progress": ["Shared.md"]},
                         "other": {}}))]
    out = orchestrator_digest.digest(
        st, seams(rows, self_doc=lambda: self_, peers=lambda: peers))
    assert any("Shared.md" in line and "In progress" in line
               for line in out["attention"])
    assert orchestrator_digest.main(st, seams=seams(
        rows, self_doc=lambda: self_, peers=lambda: peers)) == 2


def test_paused_device_with_live_runs_is_flagged(tmp_path):
    st = settings(tmp_path)
    paused = doc("tower", ago_min=2,
                 power={"mode": "paused", "until": "2026-10-17T18:00:00"},
                 runs={"agentflow": [{"repo": "AgentFlow", "file": "X.md",
                                      "since": NOW.isoformat()}],
                       "other_count": 0})
    out = orchestrator_digest.digest(st, seams(peers=lambda: [peer("tower", doc_=paused)]))
    assert any("paused" in line for line in out["attention"])
    assert orchestrator_digest.main(
        st, seams=seams(peers=lambda: [peer("tower", doc_=paused)])) == 2


def test_stale_blocked_and_review_pile_are_flagged(tmp_path):
    st = settings(tmp_path, wip={"blocked_days": 3, "review_cap": 1,
                                 "in_progress_cap": 4})
    rows = [row("AgentFlow", "Old_Blocked.md", "Blocked",
                blocked_note="tests red on main",
                blocked_at=NOW - timedelta(days=7)),
            row("AgentFlow", "Rev1.md", "Review"),
            row("AgentFlow", "Rev2.md", "Review")]
    out = orchestrator_digest.digest(st, seams(rows))
    assert any("Old_Blocked.md" in line and "Blocked" in line
               for line in out["attention"])
    assert any("Review pile" in line and "cap" in line
               for line in out["attention"])
    assert any("tests red on main" in line for line in out["attention"])


# --- fail-soft sources --------------------------------------------------------------


def test_a_raising_source_renders_unknown_and_is_not_quiet(tmp_path):
    st = settings(tmp_path)
    orchestrator_digest.digest(st, seams(), write=True)     # baseline exists
    broken = seams(self_doc=lambda: (_ for _ in ()).throw(
        RuntimeError("build blew up")))
    out = orchestrator_digest.digest(st, broken)
    text = "\n".join(out["lines"])
    assert "self: unknown (RuntimeError: build blew up)" in text
    assert out["nothing_new"] is False
    assert "NOTHING NEW" not in text
    assert orchestrator_digest.main(st, seams=broken) == 2


# --- state file, resolved diff, quiet read -------------------------------------------


def test_write_records_state_and_default_run_does_not(tmp_path):
    st = settings(tmp_path)
    sm = seams([row("AgentFlow", "Done_A.md", "Done")])
    orchestrator_digest.digest(st, sm)                      # peek: no write
    assert not (Path(st.state_dir) / STATE).exists()
    orchestrator_digest.digest(st, sm, write=True)
    state = read_state(st)
    assert state["done"] == ["AgentFlow/Done_A.md"]
    assert "laptop" in state["devices"]
    orchestrator_digest.digest(st, sm)                      # a peek still writes nothing
    assert {p.name for p in Path(st.state_dir).iterdir()} == {STATE}


def test_write_with_a_failed_source_keeps_the_prior_state(tmp_path):
    """A `--write` whose queue scan raised must not save the partial read -
    an empty Done baseline would list every old Done row as Resolved next."""
    st = settings(tmp_path)
    sm = seams([row("AgentFlow", "Done_A.md", "Done")])
    orchestrator_digest.digest(st, sm, write=True)          # baseline Done set
    before = read_state(st)
    broken = seams(queue_rows=lambda: (_ for _ in ()).throw(
        RuntimeError("scan blew up")))
    out = orchestrator_digest.digest(st, broken, write=True)
    assert out["unknown"]                                   # the failure is flagged
    assert read_state(st) == before                         # but the baseline is untouched
    out = orchestrator_digest.digest(st, sm)                # healed: nothing re-resolves
    assert out["model"]["resolved"] == []


def test_since_peek_never_writes_the_state_file(tmp_path):
    st = settings(tmp_path)
    sm = seams([row("AgentFlow", "Done_A.md", "Done")])
    out = orchestrator_digest.digest(st, sm, write=True,
                                   since=NOW - timedelta(hours=1))
    assert [f"{r['repo']}/{r['file']}" for r in out["model"]["resolved"]] \
        == ["AgentFlow/Done_A.md"]
    assert not (Path(st.state_dir) / STATE).exists()        # a peek, even with --write


def test_invalid_since_exits_2_and_writes_nothing(tmp_path, capsys):
    st = settings(tmp_path)
    assert orchestrator_digest.main(st, since="not-a-date", write=True) == 2
    assert "not an ISO timestamp" in capsys.readouterr().out
    assert not (Path(st.state_dir) / STATE).exists()


def test_resolved_shows_only_rows_new_since_the_state_file(tmp_path):
    st = settings(tmp_path, wip={"in_progress_cap": 4})
    sm = seams([row("AgentFlow", "Done_A.md", "Done")])
    orchestrator_digest.digest(st, sm, write=True)          # baseline Done set
    sm2 = seams([row("AgentFlow", "Done_A.md", "Done"),
                 row("AgentFlow", "Done_B.md", "Done")])
    out = orchestrator_digest.digest(st, sm2)
    assert [f"{r['repo']}/{r['file']}" for r in out["model"]["resolved"]] \
        == ["AgentFlow/Done_B.md"]
    assert "Done_B.md" in "\n".join(out["lines"])
    assert "Done_A.md" not in "\n".join(out["lines"])


def test_second_identical_read_is_nothing_new(tmp_path):
    st = settings(tmp_path)
    sm = seams([row("AgentFlow", "Done_A.md", "Done")])
    orchestrator_digest.digest(st, sm, write=True)
    out = orchestrator_digest.digest(st, sm)
    assert out["lines"] == ["NOTHING NEW"]
    assert out["nothing_new"] is True


# --- --json ---------------------------------------------------------------------


def test_json_round_trips(tmp_path, capsys):
    st = settings(tmp_path)
    sm = seams(peers=lambda: [peer("tower", doc_=doc("tower", ago_min=5))])
    assert orchestrator_digest.main(st, json_output=True, seams=sm) == 0
    blob = json.loads(capsys.readouterr().out)
    for key in ("devices", "ongoing", "remaining", "resolved", "attention",
                    "nothing_new", "unknown"):
        assert key in blob
    assert {d["install"] for d in blob["devices"]} == {"laptop", "tower"}
