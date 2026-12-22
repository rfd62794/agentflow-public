"""caps_report: inventory completeness, hold reconstruction, label arithmetic,
and the power/priority rows - pure over injected rows, no live state."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import caps_report, caps_report_live
from agentflow_loop.caps_report import LABELS

REPO_ROOT = Path(__file__).resolve().parents[3]
NOW = datetime(2026, 10, 10, 12, 0)


def _settings(**over):
    limits = SimpleNamespace(
        max_concurrent_agents=3, min_free_ram_gb=4.0, max_cpu_pct=90.0,
        agent_ram_gb=1.5, agent_cpu_pct=25.0, solo_hours=None,
        skip_on_battery=False, budget_reserve_minutes=60,
        max_wakes_per_day=40, max_wake_minutes_per_day=600,
        wake_reserve_minutes=60, wake_burst_minutes=90, wake_cost_minutes=15)
    pulse = SimpleNamespace(overseer_max_beats_per_day=40,
                            overseer_max_beats_per_hour=6,
                            attention_gap_minutes=60)
    audit = SimpleNamespace(repos_per_day=2)
    base = dict(workspace=Path("ws"), state_dir=Path("state"),
                source=None, name="test-install", limits=limits, pulse=pulse,
                audit=audit, backlog_policy_file=None,
                wip={}, budget={}, queue={}, delegate={}, allowance={},
                harness={}, eval={}, review={}, dispatch={},
                specialists={}, propel={}, power={})
    base.update(over)
    return SimpleNamespace(**base)


def _q(repo, file, at, new, note="", old="Queued"):
    return {"repo": repo, "file": file, "at": at,
            "old": old, "new": new, "note": note, "actor": "t"}


def _d(repo, file, at, kind, reason=""):
    return {"repo": repo, "file": file, "at": at, "kind": kind, "reason": reason}


def _cap(name, markers=(), guards=""):
    return caps_report.Cap(name=name, value=1, source="default", scope="repo",
                           kind="concurrency", path="[x]", markers=markers,
                           guards=guards)


# --- inventory completeness -----------------------------------------------------

# Every held/refuse producer in service.py -> the cap name the inventory must
# carry. The grep below asserts each string still exists in the service source;
# the cap assertion proves the inventory names it.
SERVICE_HOLDS = {
    "held for unmet dependencies": "depends_on",
    "held for budget": "work_cap_usd",
    "already runs": "in_progress",
    "overlaps": "file_overlap",
    "cannot run here": "agent_type",
    "better headroom for this pool": "pool_headroom",
    "sandbox needs refused": "sandbox_needs",
    "inbox staging refused": "inbox_staging",
    "outside focus": "focus",
    "Review pile": "review_pile",
    "devin budget paused": "devin_max_runs_per_day",
    "claude budget paused": "claude_reserve",
    "self-work cap": "self_work_share_max",
    "delegate.rate_limit": "approvals_per_hour",
    "est-usd-cap": "est_usd_cap",
    "work_cap_usd": "work_cap_usd",
    "max_child_est_usd": "max_child_est_usd",
    "actor budget": "actor_budget",
}


def test_inventory_complete():
    """Every cap a `held`/`refuse` string the codebase produces is in the
    inventory - a hold the report cannot attribute is a cap it does not know.
    The strings are generated where the gate lives (service.py approves,
    wip.py's per-repo caps, admission.py's resource/budget holds), so the
    corpus is every package source file."""
    corpus = "\n".join(p.read_text(encoding="utf-8", errors="replace")
                       for p in (REPO_ROOT / "packages").rglob("*.py")
                       if "tests" not in p.parts)
    missing_strings = [s for s in SERVICE_HOLDS if s not in corpus]
    assert not missing_strings, f"no source produces: {missing_strings}"
    caps = caps_report.inventory(_settings())
    names = {c.name for c in caps}
    missing_caps = sorted({name for name in SERVICE_HOLDS.values()}
                          - names)
    assert not missing_caps, f"inventory is missing caps: {missing_caps}"
    # attribution: a reason text reaches the cap it belongs to
    samples = {
        "AgentFlow's Review pile is 4 (cap 3); clear Reviews or force it": "review_pile",
        "AgentFlow already runs 3 directive(s) on this install (cap 3)": "in_progress",
        "[budget] work_cap_usd: Foo.md at est. $5 over cap $1": "work_cap_usd",
        "actor budget: devin $0.40 left": "actor_budget",
        "B.md is in Review, not yet merged": "depends_on",
        "agent type researcher cannot run here": "agent_type",
        "outside focus: Tower only": "focus",
        "sandbox needs refused: Exec(...)": "sandbox_needs",
    }
    for reason, expect in samples.items():
        assert caps_report.cap_for_reason(caps, reason) == expect, reason


def test_inventory_fields_and_kinds():
    caps = caps_report.inventory(_settings())
    for cap in caps:
        assert cap.source in ("default", "toml", "power-overlay",
                              "learned/adjuster"), cap.name
        assert cap.scope in ("install", "repo", "agent", "directive"), cap.name
        assert cap.kind in ("rate", "concurrency", "gate", "mode", "band"), cap.name
        assert cap.path, cap.name
    by_name = {c.name: c for c in caps}
    assert by_name["devin_max_runs_per_day"].kind == "rate"
    assert by_name["review_pile"].kind == "concurrency"
    assert by_name["min_minutes_between_dispatch"].kind == "rate"
    # toml provenance: a [wip] key set in config reports `toml`, unset is the
    # smart adjuster's learned value
    st = _settings(wip={"review_cap": 4})
    row = {c.name: c for c in caps_report.inventory(st)}["review_pile"]
    assert (row.value, row.source) == (4, "toml")
    row = by_name["review_pile"]
    assert row.source == "learned/adjuster"


# --- hold reconstruction ----------------------------------------------------------


def test_holds_history():
    """A held-for note, a later dispatch, a Review outcome: the hold carries
    when, what, wait and what happened next."""
    held_at = NOW - timedelta(hours=10)
    dispatched = NOW - timedelta(hours=6)
    queue_log = [
        _q("DemoRepo", "A.md", NOW - timedelta(hours=20), "Approved",
           note="approved", old="Queued"),
        _q("DemoRepo", "B.md", held_at, "Approved",
           note="approved; held for: B.md is in Review, not yet merged"),
        _q("DemoRepo", "B.md", dispatched, "In progress", old="Approved"),
        _q("DemoRepo", "B.md", NOW - timedelta(hours=2), "Review", old="In progress"),
        _q("DemoRepo", "C.md", held_at, "Approved",
           note="approved; held for: X.md is In progress"),
    ]
    dep = _cap("depends_on", markers=(r"not yet merged", r"is In progress"))
    h = caps_report.holds(dep, queue_log, [], days=30, now=NOW)
    assert len(h) == 2
    b = next(x for x in h if x.item == "DemoRepo/B.md")
    assert b.at == held_at and b.released_at == dispatched
    assert b.wait_minutes == 240
    assert b.next_ == "dispatched" and b.outcome == "success"
    c = next(x for x in h if x.item == "DemoRepo/C.md")
    assert c.released_at is None and c.wait_minutes is None
    assert c.next_ == "waiting" and c.outcome == "waiting"


def test_holds_dispatch_ledger_and_window():
    """Dispatch-ledger refused/held rows attribute to the named cap; rows
    outside the window drop; a costs death lands as the outcome."""
    held_at = NOW - timedelta(days=2)
    ledger = [
        _d("DemoRepo", "A.md", held_at, "refused",
           "AgentFlow's Review pile is 4 (cap 3)"),
        _d("DemoRepo", "A.md", NOW - timedelta(days=2, hours=-5), "run"),
        _d("DemoRepo", "A.md", NOW - timedelta(days=1), "death", "died"),
        _d("DemoRepo", "A.md", NOW - timedelta(days=40), "refused",
           "AgentFlow's Review pile is 4 (cap 3)"),
    ]
    queue_log = [
        _q("DemoRepo", "A.md", NOW - timedelta(days=2, hours=-5), "In progress",
           old="Approved"),
        _q("DemoRepo", "A.md", NOW - timedelta(days=1), "Blocked", old="In progress"),
    ]
    pile = _cap("review_pile", markers=(r"Review pile",))
    h = caps_report.holds(pile, queue_log, ledger, days=30, now=NOW)
    assert len(h) == 1                        # the 40d-old refusal is out of window
    assert h[0].outcome == "death"            # Blocked after dispatch


# --- verdicts ----------------------------------------------------------------------


def test_assess_labels():
    cap = _cap("demo")
    held = caps_report.Hold
    t = NOW
    never = caps_report.assess(cap, [], capacity={"at_limit": False,
                                                  "fact": "idle"})
    assert never.label == "never-held"
    protects = caps_report.assess(
        cap, [held("R/A", t, "r", None, None, "waiting", "waiting")],
        capacity={"at_limit": True, "fact": "RAM 1 slot"})
    assert protects.label == "holds-and-protects"
    idle_busy = caps_report.assess(
        cap, [held("R/A", t, "r", t, 5.0, "dispatched", "success")],
        capacity={"at_limit": False, "idle": False, "fact": "busy"})
    assert idle_busy.label == "holds-and-protects"
    too_tight = caps_report.assess(
        cap, [held("R/A", t, "r", None, None, "waiting", "waiting")],
        capacity={"at_limit": False, "idle": True, "fact": "2 free slots"})
    assert too_tight.label == "too-tight"
    no_cause = caps_report.assess(
        cap, [held("R/A", t, "r", t, 5.0, "dispatched", "success")],
        capacity={"at_limit": False, "idle": True})
    assert no_cause.label == "holds-without-cause"
    # shares and median
    rows = [held("R/A", t, "r", t, 10.0, "dispatched", "success"),
            held("R/B", t, "r", t, 20.0, "dispatched", "death"),
            held("R/C", t, "r", None, None, "waiting", "waiting"),
            held("R/D", t, "r", t, 30.0, "dispatched", "success")]
    v = caps_report.assess(cap, rows, capacity={"at_limit": True})
    assert (v.holds, v.success, v.death, v.nothing) == (4, 2, 1, 1)
    assert v.pct_success == 0.5 and v.pct_death == 0.25 and v.pct_nothing == 0.25
    assert v.median_wait_minutes == 20.0
    assert v.label in LABELS


# --- modes and bands ----------------------------------------------------------------


def test_modes_and_bands():
    caps = caps_report.inventory(_settings())
    modes = [c for c in caps if c.kind == "mode"]
    bands = [c for c in caps if c.kind == "band"]
    assert {c.name.split(":")[1] for c in modes} >= {
        "normal", "full", "low", "paused", "gaming", "max", "overseer"}
    assert {c.name.split(":")[1] for c in bands} >= {
        "urgent", "high", "normal", "low"}


def test_mode_hours_and_band_waits():
    """Mode hours fill the window from recorded transitions; band waits are the
    Approved -> In progress medians per band."""
    events = [{"at": NOW - timedelta(days=2), "mode": "low"},
              {"at": NOW - timedelta(days=1), "mode": "normal"}]
    hours = caps_report_live._mode_hours(events, NOW, 30)
    assert round(hours["normal"], 1) == 30 * 24 - 24 - 24 + 24
    assert round(hours["low"], 1) == 24.0
    # bands: one directive Approved 4h before dispatch
    row = SimpleNamespace(repo="R", path=Path("ws/R/docs/directives/A.md"),
                          status="In progress", priority="high", kind="",
                          depends_on=(), queue_log=(), files=(), body="")
    events_q = [_q("R", "A.md", NOW - timedelta(hours=5), "Approved"),
                _q("R", "A.md", NOW - timedelta(hours=1), "In progress",
                   old="Approved")]
    rows = caps_report_live._band_rows([row], events_q, NOW)
    hi = next(r for r in rows if r["band"] == "high")
    assert hi["count"] == 1 and hi["median_wait_hours"] == 4.0


def test_build_and_text(tmp_path):
    """The assembled report renders the three tables end to end."""
    settings = _settings(state_dir=tmp_path / "state")
    seams = SimpleNamespace(
        scan=lambda: [], log_lines=lambda: [], runs=lambda: [],
        costs=lambda: [], levels=lambda: {}, power_record=lambda: {})
    rep = caps_report.build(settings, 30, now=NOW, seams=seams)
    out = caps_report.text(rep)
    assert "## caps" in out and "## power modes" in out
    assert "## priority bands" in out
    assert "review_pile" in out and "max_concurrent_agents" in out
    assert "never-held" in out
    line = caps_report.daily_line(settings, NOW, days=7, seams=seams)
    assert line.startswith("Caps (7d):") and "reviews cleared" in line
