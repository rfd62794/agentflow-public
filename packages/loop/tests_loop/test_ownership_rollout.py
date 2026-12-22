"""ownership_rollout (Ownership_Lease_Rollout_Directive): the dry-run rollout
evidence and the renewed-forever lease report. The pure helpers take injected
log lines and rows; the doctor/daily-report sides take injected seams - no
test touches a checkout, a hub or the network."""
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import daily_report, leases, ownership_rollout as roll

NOW = datetime(2026, 10, 10, 12, 0)
STAMP = "%Y-%m-%d %H:%M:%S"


def _beat(minute, *plan_lines):
    """One tick beat at <minute>: plan lines then the `tick {...}` marker."""
    at = NOW - timedelta(minutes=minute)
    return [f"{at:%Y-%m-%d %H:%M}:{s:02d} {line}" for s, line in
            enumerate(plan_lines)] + \
        [f"{(at + timedelta(seconds=len(plan_lines))):{STAMP}} tick {{}}"]


def test_rollout_summary():
    # Two beats: three plans and an unsafe verdict in the first, nothing in
    # the second - then the row-risk read from injected status stamps.
    lines = _beat(30, "ownership (stale-in-progress) would release: R/A.md",
                  "ownership (owner-offline) would reassign to robert: R/B.md",
                  "ownership (stale-in-progress): R/C.md unsafe - unpushed commits",
                  "bookkeeping (a) would mark Done: R/D.md") + _beat(5)
    moved = NOW - timedelta(minutes=25)                # 5m after the plan
    out = roll.summarize(lines, status_changes={"R/A.md": [moved]})
    assert out["beats"] == 2 and out["planned"] == 2
    assert out["would_release"] == 1 and out["would_reassign"] == 1
    assert out["unsafe"] == 1
    [risk] = out["false_positive_risk"]
    assert "R/A.md" in risk and "5m after the plan" in risk
    # A move outside the hour - or a move on a would-reassign row - is no risk.
    out = roll.summarize(
        lines, status_changes={"R/A.md": [NOW - timedelta(minutes=30)
                                        + timedelta(hours=2)],
                               "R/B.md": [moved]})
    assert out["false_positive_risk"] == []
    # Only the last `last_beats` beats count.
    many = [line for i in range(25) for line in _beat(100 - i)]
    many += _beat(1, "ownership (stale-in-progress) would release: R/A.md")
    out = roll.summarize(many, last_beats=20)
    assert out["beats"] == 20 and out["planned"] == 1


def test_ready_gate(tmp_path):
    # The doctor line pair: stats while the flag + dry-run pair is on, the
    # ready note only at >=20 beats with zero risk.
    log = tmp_path / "agentflow.log"

    def st(lines, *, dry=True):
        s = SimpleNamespace(workspace=tmp_path / "ws", state_dir=tmp_path / "state",
                            log_file=log,
                            queue={"ownership_sweep": True,
                                   "ownership_sweep_dry_run": dry})
        log.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return s

    lines = [line for i in range(19)
             for line in _beat(120 - i, "ownership (stale-in-progress) "
                                       "would release: R/A.md")]
    out = roll.doctor_checks(st(lines), now=NOW, scan=())
    assert out == [(True, "ownership-sweep: dry-run 19 beats, 19 planned, 0 risk")]
    lines += _beat(1, "ownership (owner-offline) would reassign to robert: R/B.md")
    out = roll.doctor_checks(st(lines), now=NOW, scan=())
    assert (True, "ownership-sweep: dry-run 20 beats, 20 planned, 0 risk") in out
    assert any(ok and "ready-to-enable" in msg for ok, msg in out)
    # One risky plan (the row moved inside the hour) closes the gate again.
    risky = lines + _beat(0, "ownership (stale-in-progress) would release: R/C.md")
    scan = [SimpleNamespace(repo="R",
                            path=Path("C:/ws/R/docs/directives/C.md"),
                            queue_log=(f"{NOW:%Y-%m-%d %H:%M} "
                                       "· devin · Blocked → Queued",))]
    out = roll.doctor_checks(st(risky), now=NOW, scan=scan)
    assert (True, "ownership-sweep: dry-run 20 beats, 20 planned, 1 risk") in out
    assert not any("ready-to-enable" in msg for ok, msg in out)
    # Dry-run off (live) or the flag off: the evidence line stays silent.
    assert roll.doctor_checks(st(lines, dry=False), now=NOW, scan=()) == []


def test_renewed_forever(tmp_path):
    # Over-bounds rows flag; a row with progress inside the window and a row
    # inside the bounds do not. Epoch seconds, the claims.json shape.
    now = NOW.timestamp()
    day_ago = now - 26 * 3600
    rows = {
        "entity-row:R/A.md": {"kind": "entity-row", "key": "R/A.md",
                              "holder": "devin-laptop", "ttl_s": 300,
                              "claimed_at": day_ago, "expires_at": now + 300,
                              "last_log_at": None},
        "entity-row:R/B.md": {"kind": "entity-row", "key": "R/B.md",
                              "holder": "devin-laptop", "ttl_s": 300,
                              "claimed_at": day_ago, "expires_at": now + 300,
                              "last_log_at": now - 3600},        # progress 1h ago
        "draft:X.md": {"kind": "draft", "key": "X.md",
                       "holder": "claude-laptop", "ttl_s": 300,
                       "claimed_at": now - 600, "expires_at": now + 300,
                       "renewals": 2},
        "entity-child:R/D.md": {"kind": "entity-child", "key": "R/D.md",
                                "holder": "devin-tower", "ttl_s": 300,
                                "claimed_at": now - 3600, "expires_at": now + 300,
                                "renewals": 60},                  # over renewals
        "entity-row:R/E.md": {"kind": "entity-row", "key": "R/E.md",
                              "holder": "devin-laptop", "ttl_s": 300,
                              "claimed_at": day_ago,
                              "expires_at": now - 1},             # already dead
    }
    lines = roll.renewed_forever(rows, now, max_renewals=48, max_age_hours=24)
    assert len(lines) == 2
    assert any("lease-renewed-forever: devin-laptop holds entity-row:R/A.md"
               in line and "held 26h" in line for line in lines)
    assert any("lease-renewed-forever: devin-tower holds entity-child:R/D.md"
               in line and "renewals" in line for line in lines)


def test_wiring(tmp_path):
    # doctor: the flagged lease is a warn finding with a stable check id
    # (no fastpath.N); the sweep line and the unreadable line classify too.
    # daily report: the same finding lands under its own section.
    from agentflow_loop import doctor
    now = datetime.now()
    st = SimpleNamespace(name="test-install", workspace=tmp_path / "ws",
                         state_dir=tmp_path / "state",
                         brief_file=tmp_path / "state" / "brief.md",
                         source=tmp_path / "agentflow.toml",
                         log_file=tmp_path / "state" / "agentflow.log",
                         report={}, protected=frozenset(), queue={})
    live = now.timestamp()
    assert leases.save(st.state_dir, {
        "entity-row:R/A.md": {"kind": "entity-row", "key": "R/A.md",
                              "holder": "devin-laptop", "ttl_s": 300,
                              "claimed_at": live - 26 * 3600,
                              "expires_at": live + 3600}})
    out = roll.doctor_checks(st, now=now, scan=())
    assert len(out) == 1 and out[0][0] is False
    assert out[0][1].startswith(
        "lease-renewed-forever: devin-laptop holds entity-row:R/A.md")
    assert doctor._classify(out[0][1], 1)[:2] == ("leases.renewed_forever", "warn")
    assert doctor._classify(
        "ownership-sweep: dry-run 3 beats, 2 planned, 0 risk", 1)[0] \
        == "ownership_sweep.dry_run"
    assert doctor._classify(
        "ownership rollout: checks unreadable (boom)", 1)[0] \
        == "ownership_rollout.checks"
    # The report build carries the same line under "## Leases renewed forever".
    seams = SimpleNamespace(
        rows=lambda ws, sm, since=None: [],
        settings=st, eval_records=lambda: [],
        commit=lambda *a: "abc1234", brief=lambda *a: None,
        mail=lambda *a: None,
        load_followups=lambda *a: [], add_followup=lambda *a: None,
        promote_followups=lambda *a: None)
    report = daily_report.build(tmp_path / "ws", now,
                                since_24h=now - timedelta(hours=24),
                                since_7d="2026-10-03", seams=seams)
    assert len(report.leases_renewed_forever) == 1
    assert report.leases_renewed_forever[0].startswith(
        "lease-renewed-forever: devin-laptop holds entity-row:R/A.md")
    text = daily_report.render_markdown(report)
    assert "## Leases renewed forever" in text
    assert "- lease-renewed-forever: devin-laptop holds entity-row:R/A.md" in text
