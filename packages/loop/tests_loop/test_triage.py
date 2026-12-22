"""`agentflow triage` — the one-time inventory of parent-less, stale directives.

Spec §9 of 2026-09-27-work-prioritization.md: a directive whose `Parent` row
does not resolve to a live Order and whose queue log (file mtime when the log
is empty) shows no activity in 14 days is a candidate. --dry-run prints the
inventory and writes nothing; --apply moves each candidate to Blocked through
service.set_status with the human CLI actor.
"""

import os
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import cli, triage
from directive_queue_mcp import config as qconfig, queue_block as qb

NOW = datetime(2026, 9, 29, 12, 0)


def _stamp(days_old: int) -> str:
    return (NOW - timedelta(days=days_old)).strftime("%Y-%m-%d %H:%M")


def _repo(ws: Path, name: str) -> Path:
    repo = ws / name
    (repo / ".git").mkdir(parents=True)
    return repo


def _directive(repo: Path, name: str, *, status="Approved", days_old=20,
               parent=None, kind=None, with_log=True) -> Path:
    """One directive file with a real queue block; its newest log stamp is
    `days_old` before NOW. with_log=False leaves the file's mtime as the only
    activity signal."""
    entries = ()
    if with_log:
        entries = (f"{_stamp(days_old)} · robert-claude · none → {status}",)
    path = repo / "docs" / "directives" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"# {name}\n\n" + qb.render(qb.QueueState(
            status=status, assigned_to="devin", parent=parent, kind=kind,
            log=entries)) + "\n",
        encoding="utf-8")
    return path


def _order(repo: Path, slug: str, *, status="open") -> Path:
    orders = repo / "docs" / "orders"
    orders.mkdir(parents=True, exist_ok=True)
    path = orders / f"{slug}.md"
    path.write_text(f"""# order {slug}

<!-- order:start -->
## Order

| Field | Value |
|---|---|
| Promise | {slug} |
| Acceptance | - |
| Delivery | - |
| Status | {status} |
| Level | - |
| Children | - |
| Opened at | 2026-09-01T09:00:00 |

**Decisions**
<!-- order:end -->
""", encoding="utf-8")
    return path


def _settings(ws: Path, protected=()):
    return SimpleNamespace(workspace=ws, protected=frozenset(protected))


def _args(*, dry_run=False, apply=False):
    return SimpleNamespace(dry_run=dry_run, apply=apply)


def _state(path: Path):
    return qb.parse(path.read_text(encoding="utf-8"))


def test_stale_parentless_directive_is_flagged(tmp_path, capsys):
    ws = tmp_path / "ws"
    ws.mkdir()
    repo = _repo(ws, "Demo")
    _directive(repo, "Old_Work.md", days_old=20, kind="build")
    assert triage.main(_settings(ws), _args(dry_run=True), now=NOW) == 0
    out = capsys.readouterr().out
    assert "Candidates (would move to Blocked):" in out
    assert "Everything else:" in out
    assert f"Demo/Old_Work.md  last activity {_stamp(20)[:10]} (20 days)  kind=build" in out


def test_order_linked_directive_of_same_age_is_not_flagged(tmp_path, capsys):
    ws = tmp_path / "ws"
    ws.mkdir()
    repo = _repo(ws, "Demo")
    _order(repo, "green-board", status="open")
    _directive(repo, "Child.md", days_old=20, parent="green-board")
    assert triage.main(_settings(ws), _args(dry_run=True), now=NOW) == 0
    out = capsys.readouterr().out
    candidates = out.split("Everything else:")[0]
    assert "Child.md" not in candidates
    assert "Demo/Child.md  kind=-" in out.split("Everything else:")[1]


def test_directive_under_a_terminal_order_is_flagged(tmp_path, capsys):
    """shipped is terminal: the order link no longer shields the directive."""
    ws = tmp_path / "ws"
    ws.mkdir()
    repo = _repo(ws, "Demo")
    _order(repo, "done-order", status="shipped")
    _directive(repo, "Child.md", days_old=20, parent="done-order")
    triage.main(_settings(ws), _args(dry_run=True), now=NOW)
    assert "Demo/Child.md" in capsys.readouterr().out.split("Everything else:")[0]


def test_recently_touched_directive_is_not_flagged(tmp_path, capsys):
    ws = tmp_path / "ws"
    ws.mkdir()
    repo = _repo(ws, "Demo")
    _directive(repo, "Fresh.md", days_old=3)
    triage.main(_settings(ws), _args(dry_run=True), now=NOW)
    out = capsys.readouterr().out
    assert "Fresh.md" not in out.split("Everything else:")[0]
    assert "Demo/Fresh.md  kind=-" in out.split("Everything else:")[1]


def test_empty_log_falls_back_to_mtime(tmp_path, capsys):
    ws = tmp_path / "ws"
    ws.mkdir()
    repo = _repo(ws, "Demo")
    path = _directive(repo, "Quiet.md", with_log=False)
    old = (NOW - timedelta(days=30)).timestamp()
    os.utime(path, (old, old))
    triage.main(_settings(ws), _args(dry_run=True), now=NOW)
    assert "Demo/Quiet.md" in capsys.readouterr().out.split("Everything else:")[0]


def test_dry_run_writes_nothing_and_groups_by_repo_then_kind(tmp_path, capsys):
    ws = tmp_path / "ws"
    ws.mkdir()
    zebra = _repo(ws, "Zebra")
    alpha = _repo(ws, "Alpha")
    stale_a = _directive(alpha, "Old_A.md", days_old=25, kind="spec")
    stale_z = _directive(zebra, "Old_Z.md", days_old=19)
    fresh = _directive(zebra, "Fresh_Z.md", days_old=2, kind="build")
    before = {p: p.read_text(encoding="utf-8") for p in (stale_a, stale_z, fresh)}
    assert triage.main(_settings(ws), _args(dry_run=True), now=NOW) == 0
    out = capsys.readouterr().out
    # Candidates first (repo order Alpha before Zebra), then the rest.
    assert out.index("Alpha/Old_A.md") < out.index("Zebra/Old_Z.md") \
        < out.index("Everything else:") < out.index("Zebra/Fresh_Z.md")
    assert "Zebra/Fresh_Z.md  kind=build" in out
    assert "last activity" not in out.split("Everything else:")[1]
    for p, text in before.items():
        assert p.read_text(encoding="utf-8") == text


def test_apply_blocks_only_flagged_rows_with_the_exact_note(tmp_path, monkeypatch, capsys):
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setattr(qconfig, "WORKSPACE_ROOT", ws)
    repo = _repo(ws, "Demo")
    stale = _directive(repo, "Stale.md", status="In progress", days_old=20)
    _order(repo, "live-order", status="open")
    linked = _directive(repo, "Linked.md", status="Approved", days_old=20,
                        parent="live-order")
    fresh = _directive(repo, "Fresh.md", status="Approved", days_old=3)
    assert triage.main(_settings(ws), _args(apply=True), now=NOW) == 0
    out = capsys.readouterr().out
    assert "Demo/Stale.md" in out
    assert "Linked.md" not in out and "Fresh.md" not in out
    state = _state(stale)
    assert state.status == "Blocked"
    assert state.log[-1].endswith("triage: no Order parent, no activity in 20 days")
    assert _state(linked).status == "Approved"
    assert _state(fresh).status == "Approved"


def test_apply_reports_a_candidate_with_no_blocked_edge(tmp_path, monkeypatch, capsys):
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setattr(qconfig, "WORKSPACE_ROOT", ws)
    repo = _repo(ws, "Demo")
    done = _directive(repo, "Finished.md", status="Done", days_old=30)
    blocked = _directive(repo, "Stuck.md", status="Blocked", days_old=30)
    before = {p: p.read_text(encoding="utf-8") for p in (done, blocked)}
    assert triage.main(_settings(ws), _args(apply=True), now=NOW) == 0
    out = capsys.readouterr().out
    assert "Demo/Finished.md: cannot triage - Done has no Blocked edge" in out
    assert "Demo/Stuck.md: cannot triage - Blocked has no Blocked edge" in out
    for p, text in before.items():
        assert p.read_text(encoding="utf-8") == text


def test_apply_is_refused_for_queued_or_draft_candidates(tmp_path, monkeypatch, capsys):
    """Queued and Draft have no Blocked edge either - listed, never forced."""
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setattr(qconfig, "WORKSPACE_ROOT", ws)
    repo = _repo(ws, "Demo")
    queued = _directive(repo, "Waiting.md", status="Queued", days_old=30)
    assert triage.main(_settings(ws), _args(apply=True), now=NOW) == 0
    assert "Demo/Waiting.md: cannot triage - Queued has no Blocked edge" \
        in capsys.readouterr().out
    assert _state(queued).status == "Queued"


def test_triage_requires_exactly_one_flag():
    with pytest.raises(SystemExit):
        cli.main(["triage"])
    with pytest.raises(SystemExit):
        cli.main(["triage", "--dry-run", "--apply"])


def test_protected_repos_never_appear(tmp_path, monkeypatch, capsys):
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setattr(qconfig, "WORKSPACE_ROOT", ws)
    prot = _repo(ws, "ProtectedLists")
    hidden = _directive(prot, "Secret.md", days_old=40)
    open_repo = _repo(ws, "Demo")
    _directive(open_repo, "Stale.md", days_old=40)
    assert triage.main(_settings(ws, protected={"ProtectedLists"}),
                       _args(dry_run=True), now=NOW) == 0
    out = capsys.readouterr().out
    assert "ProtectedLists" not in out and "Secret.md" not in out
    assert "Demo/Stale.md" in out
    # --apply never writes there either.
    assert triage.main(_settings(ws, protected={"ProtectedLists"}),
                       _args(apply=True), now=NOW) == 0
    assert _state(hidden).status == "Approved"
