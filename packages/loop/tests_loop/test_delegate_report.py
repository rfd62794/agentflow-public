"""test_delegate_report.py - grants/since/weekly are pure over injected data;
section()/info_line() get a real tmp workspace and config file, never the live
install. The doctor wiring runs checks() with the same stubbed machine seams
test_doctor.py's autouse fixture uses."""

from datetime import date, datetime, timedelta
from types import SimpleNamespace

from agentflow_core.domain.queue_block import DELEGATE_ACTORS
from agentflow_loop import daily_report, delegate_report, doctor

NOW = datetime(2026, 10, 10, 12, 0)


def log(at, actor, old, new, note=None):
    """One queue-log entry the way queue_block.apply renders it."""
    entry = f"- {at} · {actor} · {old} → {new}"
    return entry + (f" — {note}" if note else "")


def ago(days, fmt="%Y-%m-%d %H:%M"):
    return (datetime.now() - timedelta(days=days)).strftime(fmt)


# --- the pure readers -----------------------------------------------------------

def test_weekly_counts():
    entries = [
        ("RepoA", log("2026-10-09 09:00", "devin-overseer (delegated)",
                      "Queued", "Approved", "go")),
        ("RepoA", log("2026-10-08 10:00", "devin-overseer (delegated)",
                      "Review", "Done", "merged in PR #1")),
        ("RepoB", log("2026-10-07 11:00", "claude-cleanroom-overseer (delegated)",
                      "Blocked", "Done")),
        ("RepoB", log("2026-10-06 12:00", "devin-overseer (delegated)",
                      "Blocked", "Queued", "dead run")),
        # outside the trailing 7 days, and an unstamped human write: neither counts
        ("RepoA", log("2026-10-01 09:00", "devin-overseer (delegated)",
                      "Queued", "Approved")),
        ("RepoA", log("2026-10-09 09:30", "robert-claude-laptop",
                      "Queued", "Approved")),
        # unparseable lines never reach a count
        ("RepoA", "not a log line"),
    ]
    week = delegate_report.weekly(entries, NOW)
    assert week["approvals"] == 1 and week["dones"] == 2 and week["requeues"] == 1
    assert week["by_actor"] == {"devin-overseer": 3, "claude-cleanroom-overseer": 1}
    assert week["by_repo"] == {"RepoA": 2, "RepoB": 2}


def test_since_from_ring():
    # the transition sits inside the ring: the oldest "on" names the bound
    ring = [(date(2026, 9, 20), False), (date(2026, 10, 1), True),
            (date(2026, 10, 8), True)]
    assert delegate_report.since(ring) == date(2026, 10, 1)
    # the grant predates the ring's reach: the oldest entry already had it on
    assert delegate_report.since([(date(2026, 9, 1), True),
                                  (date(2026, 10, 1), True)]) is None
    # nothing in the ring shows it on, and an empty ring: both honest unknowns
    assert delegate_report.since([(date(2026, 9, 1), False)]) is None
    assert delegate_report.since([]) is None
    # an unparseable entry (held=None) anchors the ring but can never vouch
    assert delegate_report.since([(date(2026, 9, 1), None),
                                  (date(2026, 10, 1), True)]) == date(2026, 10, 1)


def test_grants_names_the_delegates_only_while_the_grant_is_on():
    assert delegate_report.grants({}) == []
    assert delegate_report.grants({"delegate": False}) == []
    # the built-in set is every overseer kind (claude, devin, agy; Robert
    # 2026-12-01) - read from the code's own constant so it cannot go stale
    assert delegate_report.grants({"delegate": True}) == sorted(DELEGATE_ACTORS)
    assert "devin-overseer" in DELEGATE_ACTORS and "claude-overseer" in DELEGATE_ACTORS
    # a configured extra name is added; one already built in is not doubled
    assert delegate_report.grants(
        {"delegate": True, "delegates": ["claude-extra-overseer"]}) == \
        sorted(DELEGATE_ACTORS | {"claude-extra-overseer"})
    assert delegate_report.grants(
        {"delegate": True, "delegates": ["claude-cleanroom-overseer"]}) == \
        sorted(DELEGATE_ACTORS)


def test_ring_of_reads_the_live_file_and_the_backups(tmp_path):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text("[queue]\ndelegate = true\n", encoding="utf-8")
    bak = tmp_path / "agentflow.toml.bak"
    bak.write_text("[queue]\ndelegate = false\n", encoding="utf-8")
    ring = delegate_report.ring_of(cfg)
    assert [held for _day, held in ring] == [True, False]
    # a corrupt file anchors the ring without vouching either way
    bak.write_bytes(b"\xff\xfe not toml")
    assert [held for _day, held in delegate_report.ring_of(cfg)] == [True, None]


# --- wiring: the daily report's section and doctor's row -------------------------

def _workspace(tmp_path):
    """A one-repo workspace whose directive carries recent delegated stamps."""
    ws = tmp_path / "ws"
    repo = ws / "RepoA"
    (repo / ".git").mkdir(parents=True)
    directives = repo / "docs" / "directives"
    directives.mkdir(parents=True)
    (directives / "X_Directive.md").write_text(f"""# X

<!-- queue:start -->
## Queue

| Field | Value |
|---|---|
| Status | Done |

**Status log**
{log(ago(1), "devin-overseer (delegated)", "Queued", "Approved", "go")}
{log(ago(2), "devin-overseer (delegated)", "Review", "Done", "merged in PR #1")}
{log(ago(30), "devin-overseer (delegated)", "Queued", "Approved", "old")}
{log(ago(1), "robert-claude-laptop", "Blocked", "Queued", "sent back")}
<!-- queue:end -->
""", encoding="utf-8")
    return ws


def test_wiring(tmp_path, monkeypatch):
    """The daily report's '## Delegate authority' section and doctor's info row
    read the same [queue] table and the same stamped queue-log lines."""
    ws = _workspace(tmp_path)
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text("[queue]\ndelegate = true\n", encoding="utf-8")
    st = SimpleNamespace(name="test-install", workspace=ws, source=cfg,
                         state_dir=tmp_path / "state", queue={"delegate": True},
                         report={}, protected=frozenset())
    # the daily report's section, through build() + render_markdown()
    now = datetime.now()
    seams = SimpleNamespace(rows=lambda *_a, **_k: [], settings=st)
    report = daily_report.build(ws, now, since_24h=now - timedelta(hours=24),
                                since_7d=(now - timedelta(days=7)).date().isoformat(),
                                seams=seams)
    section = daily_report.render_markdown(report).split("## Delegate authority", 1)[1]
    assert f"on since unknown - delegates: {', '.join(sorted(DELEGATE_ACTORS))}" in section
    assert "7d: 1 approvals, 1 dones, 0 requeues" in section
    assert "by actor: devin-overseer 2" in section
    assert "by repo: RepoA 2" in section
    # doctor's row, through checks(): on, names the delegates, sums approvals
    from agentflow_loop import defender_check
    monkeypatch.setattr(doctor.accounts, "check_all", lambda *a, **k: [])
    for name, fake in {
            "running_python_processes": lambda: [],
            "running_processes": lambda: [],
            "_schtasks_csv": lambda: None,
            "_pulse_task_info": lambda name: None,
            "_enum_windows": lambda: [],
            "_process_rows": lambda: [],
            "_ps_task_priorities": lambda: "",
            "live_checkout_checks": lambda settings, **kw: [],
            "commit_signing_check": lambda *a, **kw: (True, "commit signing: x")}.items():
        monkeypatch.setattr(doctor, name, fake)
    monkeypatch.setattr(defender_check, "lines", lambda settings, seams=None: [])
    rows = doctor.checks(st, which=lambda c: None, env={})
    assert any(ok and msg.startswith(f"delegates: on - {', '.join(sorted(DELEGATE_ACTORS))};")
               and "1 delegated approval(s) this week" in msg
               for ok, msg in rows)


def test_the_section_and_the_row_go_quiet_when_the_grant_is_off(tmp_path):
    ws = _workspace(tmp_path)
    st = SimpleNamespace(name="test-install", workspace=ws,
                         source=tmp_path / "missing.toml", queue={},
                         state_dir=tmp_path / "state")
    gaps = []
    assert delegate_report.section(st, NOW, SimpleNamespace(), gaps) == \
        ("off - [queue] delegate is not true",)
    assert gaps == []
    assert delegate_report.info_line(st) is None
