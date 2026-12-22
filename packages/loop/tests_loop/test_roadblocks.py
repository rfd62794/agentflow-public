"""Roadblock-first priority (pipeline-v2 spec 4.C): the Depends-on graph, blocks_n /
critical_path / age_days / surfaces, the dispatch_key ordering, cause classification, and
the auto-sweep reusing the EXISTING once-only auto-retry edge. Fixtures follow
test_silver.py's style: real directive files with real queue blocks under a tmp_path
workspace; deps (set_status / commit_time) are fakes."""

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import roadblocks
from directive_queue_mcp import queue_block as qb
from directive_queue_mcp import scanner

NOW = datetime(2026, 9, 28, 12, 0)
BLOCKED_REFUSED = ("2026-09-25 10:30 · agentflow-tick · In progress → Blocked — "
                   "rejected a tool call that requires confirmation")
DISPATCHED = ("2026-09-25 09:00 · dispatcher · Approved → In progress — dispatched "
              "devin on personal-laptop in C:\\wt\\x; lane=strong")


def _repo(ws: Path, name: str) -> Path:
    d = ws / name / "docs" / "directives"
    d.mkdir(parents=True, exist_ok=True)
    (ws / name / ".git").mkdir(exist_ok=True)
    return d


def _directive(d: Path, name: str, status: str, *, log=(), depends_on=()) -> Path:
    text = (f"# {name}\n\n" + qb.render(qb.QueueState(
        status=status, assigned_to="devin",
        branch=f"directive/{Path(name).stem.lower()}",
        depends_on=list(depends_on), log=tuple(log))))
    p = d / name
    p.write_text(text, encoding="utf-8")
    return p


def _graph(ws: Path):
    return roadblocks.build_graph(scanner.scan_workspace(ws))


# 1. blocks_n / critical_path over the real scan -------------------------

def test_blocks_n_and_critical_path(tmp_path):
    d = _repo(tmp_path, "R")
    _directive(d, "A.md", "Blocked")
    _directive(d, "B.md", "Queued", depends_on=["A.md"])
    _directive(d, "C.md", "Queued", depends_on=["A.md"])
    _directive(d, "D.md", "Queued", depends_on=["C.md"])
    g = _graph(tmp_path)
    assert roadblocks.blocks_n(g, ("R", "A.md")) == 3
    assert roadblocks.blocks_n(g, ("R", "C.md")) == 1
    assert roadblocks.blocks_n(g, ("R", "D.md")) == 0
    assert roadblocks.critical_path(g, ("R", "A.md")) == 2   # A -> C -> D
    assert roadblocks.critical_path(g, ("R", "B.md")) == 0


def test_depends_cycle_terminates(tmp_path):
    d = _repo(tmp_path, "R")
    _directive(d, "A.md", "Blocked", depends_on=["B.md"])
    _directive(d, "B.md", "Blocked", depends_on=["A.md"])
    g = _graph(tmp_path)
    assert roadblocks.blocks_n(g, ("R", "A.md")) == 2        # B, and A through the cycle
    assert roadblocks.critical_path(g, ("R", "A.md")) == 1   # the guard stops the loop


# 2. the cross-repo rule is a colon, not a slash -------------------------

def test_dep_node_colon_and_bare():
    assert roadblocks.dep_node("R1", "R2:bar.md") == ("R2", "bar.md")
    assert roadblocks.dep_node("R1", "bar.md") == ("R1", "bar.md")


def test_cross_repo_colon_and_missing_dep(tmp_path):
    r1 = _repo(tmp_path, "R1")
    r2 = _repo(tmp_path, "R2")
    _directive(r1, "foo.md", "Queued", depends_on=["R2:bar.md"])
    _directive(r1, "baz.md", "Queued", depends_on=["Nonexistent.md"])
    _directive(r2, "bar.md", "Blocked")
    g = _graph(tmp_path)
    assert g.dependents[("R2", "bar.md")] == frozenset({("R1", "foo.md")})
    # A dep naming a never-scanned file is a graph node with no info - "not found",
    # never a crash, and never a row of its own in the report.
    assert g.info[("R1", "Nonexistent.md")] is None
    rows = roadblocks.roadblock_report(tmp_path, now=NOW)
    assert all(r["file"] != "Nonexistent.md" for r in rows)
    assert {r["file"] for r in rows} == {"foo.md", "baz.md", "bar.md"}


# 3. surfaces: raw dependent status, three rules -------------------------

def test_surfaces(tmp_path):
    d = _repo(tmp_path, "R")
    _directive(d, "A.md", "Blocked")
    _directive(d, "B.md", "Approved", depends_on=["A.md"])
    _directive(d, "C.md", "Queued")
    _directive(d, "D.md", "Review", depends_on=["C.md"])
    _directive(d, "E.md", "Blocked")
    g = _graph(tmp_path)
    assert roadblocks.surfaces(g, ("R", "A.md")) == ("board", "dispatch")
    assert roadblocks.surfaces(g, ("R", "C.md")) == ("merge",)
    assert roadblocks.surfaces(g, ("R", "E.md")) == ()


def test_surfaces_board_dispatch_merge_together(tmp_path):
    d = _repo(tmp_path, "R")
    _directive(d, "A.md", "Blocked")
    _directive(d, "B.md", "Queued", depends_on=["A.md"])
    _directive(d, "C.md", "Review", depends_on=["A.md"])
    g = _graph(tmp_path)
    assert roadblocks.surfaces(g, ("R", "A.md")) == ("board", "dispatch", "merge")


# 4. dispatch_key: gates-multiple first, oldest-first ties ---------------

def test_dispatch_key_gates_multiple_first():
    gated = roadblocks.RoadblockRow(
        repo="R", file="a.md", status="Blocked", blocks_n=1, critical_path=1,
        age_days=0.1, surfaces=("board", "dispatch"))
    plain = roadblocks.RoadblockRow(
        repo="R", file="b.md", status="Blocked", blocks_n=9, critical_path=9,
        age_days=30.0, surfaces=("board",))
    assert sorted([plain, gated], key=roadblocks.dispatch_key) == [gated, plain]


def test_dispatch_key_ties_oldest_first():
    older = roadblocks.RoadblockRow(repo="R", file="a.md", status="Queued", blocks_n=0,
                                    critical_path=2, age_days=5.0)
    newer = roadblocks.RoadblockRow(repo="R", file="b.md", status="Queued", blocks_n=0,
                                    critical_path=2, age_days=1.0)
    assert sorted([newer, older], key=roadblocks.dispatch_key) == [older, newer]


def test_every_row_band_zero_not_computed(tmp_path):
    d = _repo(tmp_path, "R")
    _directive(d, "A.md", "Blocked")
    _directive(d, "B.md", "Queued", depends_on=["A.md"])
    rows = roadblocks.roadblock_report(tmp_path, now=NOW)
    assert rows
    for row in rows:
        assert row["band"] == 0
        assert row["band_reason"] == roadblocks.BAND_NOT_COMPUTED


# 5. cause_and_next_action ------------------------------------------------

def _blocked_d(note_line: str | None):
    log = [DISPATCHED] + ([note_line] if note_line else [])
    return SimpleNamespace(queue_log=tuple(log), repo="R")


def test_cause_death_signature():
    cause, action = roadblocks.cause_and_next_action(_blocked_d(BLOCKED_REFUSED))
    assert (cause, action) == ("refused_confirmation", "human decision")


def test_cause_scorecard_only():
    d = _blocked_d("2026-09-25 10:30 · robert-claude · Review → Blocked — "
                   "merge conflict against main")
    assert roadblocks.cause_and_next_action(d) == ("conflict", None)


def test_cause_neither_match_returns_raw_note():
    d = _blocked_d("2026-09-25 10:30 · robert-claude · In progress → Blocked — "
                   "needs Robert to decide scope")
    assert roadblocks.cause_and_next_action(d) == (None, "needs Robert to decide scope")


def test_cause_never_blocked_is_none():
    assert roadblocks.cause_and_next_action(_blocked_d(None)) == (None, None)


# 6. load_cause_fixes ------------------------------------------------------

def test_load_cause_fixes_round_trip(tmp_path):
    p = tmp_path / "fixes.toml"
    p.write_text('[[fix]]\ncause = "prepush_hook_death"\nmerged = "abc1234"\n'
                 'note = "hook timeout raised"\n', encoding="utf-8")
    assert roadblocks.load_cause_fixes(p) == [
        {"cause": "prepush_hook_death", "merged": "abc1234", "note": "hook timeout raised"}]


def test_load_cause_fixes_missing_malformed_incomplete(tmp_path):
    assert roadblocks.load_cause_fixes(tmp_path / "nope.toml") == []
    bad = tmp_path / "bad.toml"
    bad.write_text("not [valid toml", encoding="utf-8")
    assert roadblocks.load_cause_fixes(bad) == []
    incomplete = tmp_path / "incomplete.toml"
    incomplete.write_text('[[fix]]\ncause = "conflict"\n', encoding="utf-8")
    assert roadblocks.load_cause_fixes(incomplete) == []


# 7-9. the sweep -------------------------------------------------------------

def _fixes(tmp_path, cause="refused_confirmation", merged="abc1234def"):
    p = tmp_path / "cause_fixes.toml"
    p.write_text(f'[[fix]]\ncause = "{cause}"\nmerged = "{merged}"\n', encoding="utf-8")
    return p


def _fake_deps(calls, commit_time):
    def set_status(repo, file, status, expected, *, note=None, **kw):
        calls.append((repo, file, status, expected, note))
        return {}
    return SimpleNamespace(commit_time=commit_time, set_status=set_status)


def test_sweep_requeues_a_matching_blocked_row(tmp_path):
    d = _repo(tmp_path, "R")
    _directive(d, "X.md", "Blocked", log=[DISPATCHED, BLOCKED_REFUSED])
    calls = []
    deps = _fake_deps(calls, lambda repo, sha: datetime(2026, 9, 26))
    settings = SimpleNamespace(workspace=tmp_path)
    result = roadblocks.run_cause_fix_sweep(
        settings, deps, now=NOW, cause_fixes_path=_fixes(tmp_path))
    assert result["requeued"] == ["R/X.md"]
    assert result["needs_human"] == [] and result["errors"] == []
    # Exactly the two existing edges: Blocked -> Queued, then Queued -> Approved,
    # both carrying the auto-retry marker.
    assert len(calls) == 2
    assert calls[0][:4] == ("R", "X.md", "Queued", "Blocked")
    assert calls[1][:4] == ("R", "X.md", "Approved", "Queued")
    for call in calls:
        assert call[4].startswith(qb.AUTO_RETRY_MARKER)


def test_auto_retry_edge_once_only_via_real_check_transition():
    note = f"{qb.AUTO_RETRY_MARKER} refused_confirmation fixed on main by abc1234"
    qb.check_transition("Blocked", "Queued", qb.AUTO_RETRY_ACTOR, note=note, log=())
    with pytest.raises(qb.TransitionError):
        qb.check_transition(
            "Blocked", "Queued", qb.AUTO_RETRY_ACTOR, note=note,
            log=(f"2026-09-24 10:35 · {qb.AUTO_RETRY_ACTOR} · Blocked → Queued — "
                 f"{qb.AUTO_RETRY_MARKER} transient death",))


def test_sweep_already_retried_goes_to_needs_human(tmp_path):
    d = _repo(tmp_path, "R")
    _directive(d, "X.md", "Blocked", log=[
        DISPATCHED,
        "2026-09-24 10:30 · agentflow-tick · In progress → Blocked — "
        "rejected a tool call that requires confirmation",
        f"2026-09-24 10:35 · {qb.AUTO_RETRY_ACTOR} · Blocked → Queued — "
        f"{qb.AUTO_RETRY_MARKER} transient death",
        f"2026-09-24 10:36 · {qb.AUTO_RETRY_ACTOR} · Queued → Approved — "
        f"{qb.AUTO_RETRY_MARKER} transient death",
        "2026-09-25 09:30 · dispatcher · Approved → In progress — dispatched "
        "devin on personal-laptop in C:\\wt\\y; lane=strong",
        BLOCKED_REFUSED,
    ])
    calls = []
    deps = _fake_deps(calls, lambda repo, sha: datetime(2026, 9, 26))
    settings = SimpleNamespace(workspace=tmp_path)
    result = roadblocks.run_cause_fix_sweep(
        settings, deps, now=NOW, cause_fixes_path=_fixes(tmp_path))
    assert result["requeued"] == []
    assert result["needs_human"] == [
        "R/X.md: already used its auto-retry for refused_confirmation"]
    assert calls == []


def test_sweep_noop_when_nothing_matches(tmp_path):
    d = _repo(tmp_path, "R")
    _directive(d, "X.md", "Blocked", log=[DISPATCHED, BLOCKED_REFUSED])
    settings = SimpleNamespace(workspace=tmp_path)
    # A fix for a different cause: nothing to do.
    calls = []
    result = roadblocks.run_cause_fix_sweep(
        settings, _fake_deps(calls, lambda repo, sha: datetime(2026, 9, 26)),
        now=NOW, cause_fixes_path=_fixes(tmp_path, cause="conflict"))
    assert result == {"requeued": [], "needs_human": [], "errors": []}
    assert calls == []
    # No commit_time seam at all: a git problem never blocks - the row is skipped.
    result = roadblocks.run_cause_fix_sweep(
        settings, _fake_deps(calls, None), now=NOW,
        cause_fixes_path=_fixes(tmp_path))
    assert result == {"requeued": [], "needs_human": [], "errors": []}
    assert calls == []
    # The fix landed BEFORE the block: this death predates the fix, not cured by it.
    result = roadblocks.run_cause_fix_sweep(
        settings, _fake_deps(calls, lambda repo, sha: datetime(2026, 9, 24)),
        now=NOW, cause_fixes_path=_fixes(tmp_path))
    assert result == {"requeued": [], "needs_human": [], "errors": []}
    assert calls == []
    # No fixes file at all.
    result = roadblocks.run_cause_fix_sweep(
        settings, _fake_deps(calls, lambda repo, sha: datetime(2026, 9, 26)),
        now=NOW, cause_fixes_path=tmp_path / "absent.toml")
    assert result == {"requeued": [], "needs_human": [], "errors": []}
    assert calls == []


# report ordering end to end -----------------------------------------------

def test_report_orders_gates_multiple_first(tmp_path):
    d = _repo(tmp_path, "R")
    _directive(d, "A.md", "Blocked", log=[DISPATCHED, BLOCKED_REFUSED])
    _directive(d, "B.md", "Queued", depends_on=["A.md"])
    _directive(d, "C.md", "Review", depends_on=["A.md"])
    _directive(d, "Z.md", "Queued", log=["2026-09-20 09:00 · agentflow-tick · "
                                       "Draft → Queued"])
    rows = roadblocks.roadblock_report(tmp_path, now=NOW)
    assert rows[0]["file"] == "A.md"            # gates board+dispatch+merge -> "* "
    assert rows[0]["gates_multiple"] is True
    assert rows[0]["cause_class"] == "refused_confirmation"
    assert rows[0]["next_action"] == "human decision"
    by_file = {r["file"]: r for r in rows}
    assert by_file["Z.md"]["status"] == "Queued"
    assert by_file["Z.md"]["age_days"] > by_file["A.md"]["age_days"]
