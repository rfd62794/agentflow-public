"""The coverage pass: per-repo direction/roadmap/queue coverage, worst gaps first.

Fixtures are real folders under a tmp workspace (`.git` dir, `docs/` files, real
queue blocks) so the real scanner parses them; only the git freshness call and
the board tier lookup are seams.
"""

import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from directive_queue_mcp import queue_block as qb

from agentflow_loop import coverage, decisions as dec

NOW = datetime(2026, 9, 24, 10, 0)
FRESH = "2026-09-20 10:00:00 +0000"     # 4 days before NOW
STALE = "2026-08-10 10:00:00 +0000"     # 45 days before NOW


def settings(tmp_path, protected=frozenset()):
    return SimpleNamespace(workspace=tmp_path / "ws", state_dir=tmp_path / "state",
                           protected=protected, board_file=None)


def repo(tmp_path, name):
    root = tmp_path / "ws" / name
    (root / ".git").mkdir(parents=True, exist_ok=True)
    return root


def docs(root):
    d = root / "docs"
    d.mkdir(exist_ok=True)
    return d


def doc(root, name, text="# doc\n"):
    (docs(root) / name).write_text(text, encoding="utf-8")


def directive(root, name="Work.md", status="Queued"):
    d = docs(root) / "directives"
    d.mkdir(exist_ok=True)
    (d / name).write_text(
        f"# {name}\n\n" + qb.render(qb.QueueState(status=status, assigned_to="devin")) + "\n",
        encoding="utf-8")


def fake_git(stamps):
    """stamps: {repo name: {"docs/DIRECTION.md": "<ci stamp>", ...}}; empty = never committed."""
    def git(repo_path, *args):
        rel = args[-1]
        stamp = (stamps.get(Path(repo_path).name) or {}).get(rel)
        return (0, stamp + "\n") if stamp else (0, "")
    return git


def fake_tiers(tiers, ignored=()):
    return lambda settings: (dict(tiers), frozenset(ignored))


def seams(tmp_path, *, stamps=None, tiers=None, ignored=()):
    return {"git": fake_git(stamps or {}), "tiers": fake_tiers(tiers or {}, ignored)}


def test_healthy_repo_has_no_gaps(tmp_path):
    s = settings(tmp_path)
    r = repo(tmp_path, "Good")
    doc(r, "DIRECTION.md")
    doc(r, "ROADMAP.md")
    directive(r, status="Queued")
    rows = coverage.scan(s, now=NOW, seams=seams(
        tmp_path, stamps={"Good": {"docs/DIRECTION.md": FRESH, "docs/ROADMAP.md": FRESH}},
        tiers={"Good": "active"}))
    [row] = rows
    assert row.gaps == () and not row.neglected and row.open_count == 1
    assert row.direction_age == 4 and row.roadmap_age == 4


def test_missing_direction_flags_the_repo(tmp_path):
    s = settings(tmp_path)
    r = repo(tmp_path, "NoDir")
    doc(r, "ROADMAP.md")
    rows = coverage.scan(s, now=NOW, seams=seams(tmp_path, tiers={"NoDir": "active"}))
    [row] = rows
    assert not row.direction and row.direction_age is None
    assert "no direction" in row.gaps and "queue empty" in row.gaps
    assert row.neglected


def test_stale_direction_is_a_gap(tmp_path):
    s = settings(tmp_path)
    r = repo(tmp_path, "StaleDir")
    doc(r, "DIRECTION.md")
    doc(r, "ROADMAP.md")
    rows = coverage.scan(s, now=NOW, seams=seams(
        tmp_path, stamps={"StaleDir": {"docs/DIRECTION.md": STALE}},
        tiers={"StaleDir": "external"}))
    [row] = rows
    assert row.direction_age == 45 and not row.direction_fresh
    assert "stale direction (45d)" in row.gaps and row.neglected


def test_queue_empty_with_fresh_direction_is_flagged_not_neglected(tmp_path):
    s = settings(tmp_path)
    r = repo(tmp_path, "FreshEmpty")
    doc(r, "DIRECTION.md")
    rows = coverage.scan(s, now=NOW, seams=seams(
        tmp_path, stamps={"FreshEmpty": {"docs/DIRECTION.md": FRESH}},
        tiers={"FreshEmpty": "active"}))
    [row] = rows
    assert "queue empty" in row.gaps and not row.neglected   # direction covers it for the digest


def test_missing_roadmap_is_flagged(tmp_path):
    s = settings(tmp_path)
    r = repo(tmp_path, "NoMap")
    doc(r, "DIRECTION.md")
    directive(r)
    rows = coverage.scan(s, now=NOW, seams=seams(
        tmp_path, stamps={"NoMap": {"docs/DIRECTION.md": FRESH}}, tiers={"NoMap": "infra"}))
    [row] = rows
    assert row.gaps == ("no roadmap",) and not row.neglected


def test_parked_tier_empty_queue_is_by_design(tmp_path):
    s = settings(tmp_path)
    repo(tmp_path, "Parked")          # no docs, no directives: empty on purpose
    rows = coverage.scan(s, now=NOW, seams=seams(tmp_path, tiers={"Parked": "parked"}))
    [row] = rows
    assert not row.active and row.gaps == () and not row.neglected


def test_done_and_archived_tiers_are_by_design_too(tmp_path):
    s = settings(tmp_path)
    repo(tmp_path, "DoneRepo")
    repo(tmp_path, "OldRepo")
    rows = coverage.scan(s, now=NOW, seams=seams(
        tmp_path, tiers={"DoneRepo": "done", "OldRepo": "archived"}))
    assert all(not r.active and r.gaps == () for r in rows)


def test_a_folder_parked_in_any_project_is_inactive(tmp_path):
    """Same rule as refill._inactive_repos: a folder listed under an active group
    AND its own parked project is parked - the inactive tier wins."""
    board = tmp_path / "projects.yaml"
    board.write_text("projects:\n"
                     "  - name: Group\n    tier: active\n    repos: [R]\n"
                     "  - name: R\n    tier: parked\n    path: R\n",
                     encoding="utf-8")
    s = settings(tmp_path)
    s.board_file = board
    repo(tmp_path, "R")
    rows = coverage.scan(s, now=NOW, seams={"git": fake_git({})})
    [row] = rows
    assert row.tier == "parked" and row.gaps == () and not row.neglected


def test_ignored_folder_is_never_a_gap(tmp_path):
    s = settings(tmp_path)
    repo(tmp_path, "Scratch")
    rows = coverage.scan(s, now=NOW,
                         seams=seams(tmp_path, tiers={}, ignored=("Scratch",)))
    [row] = rows
    assert row.tier == "ignored" and row.gaps == ()


def test_protected_repo_is_a_row_never_scanned(tmp_path):
    s = settings(tmp_path, protected=frozenset({"ProtectedLists"}))
    r = repo(tmp_path, "ProtectedLists")
    doc(r, "DIRECTION.md")
    calls = []
    def git(repo_path, *args):
        calls.append(Path(repo_path).name)
        return (0, FRESH + "\n")
    rows = coverage.scan(s, now=NOW,
                         seams={"git": git, "tiers": fake_tiers({"ProtectedLists": "external"})})
    [row] = rows
    assert row.tier == "protected" and row.gaps == () and not row.neglected
    assert calls == []                                       # no git read into a protected repo


def test_open_counts_by_status_done_is_not_open(tmp_path):
    s = settings(tmp_path)
    r = repo(tmp_path, "Mixed")
    directive(r, "A.md", "Draft")
    directive(r, "B.md", "Queued")
    directive(r, "C.md", "In progress")
    directive(r, "D.md", "Done")
    directive(r, "E.md", "Superseded")
    rows = coverage.scan(s, now=NOW, seams=seams(tmp_path, tiers={"Mixed": "active"}))
    [row] = rows
    assert row.open == {"Draft": 1, "Queued": 1, "In progress": 1}
    assert "queue empty" not in row.gaps and not row.neglected


def test_last_refill_comes_from_state_dir(tmp_path):
    s = settings(tmp_path)
    repo(tmp_path, "R")
    s.state_dir.mkdir(parents=True)
    (s.state_dir / "refill-seen.json").write_text('{"R": "2026-09-22"}', encoding="utf-8")
    rows = coverage.scan(s, now=NOW, seams=seams(tmp_path, tiers={"R": "active"}))
    assert rows[0].last_refill == "2026-09-22"


def test_scan_writes_nothing_into_any_repo(tmp_path):
    """The invariant: coverage is pure read. Nothing under docs/directives/ - or
    anywhere else in a scanned repo - is created or modified by the pass."""
    s = settings(tmp_path)
    r = repo(tmp_path, "R")
    directive(r, "Open.md", "Queued")
    doc(r, "DIRECTION.md")
    before = {p.relative_to(r): p.read_bytes()
              for p in r.rglob("*") if p.is_file()}
    coverage.scan(s, now=NOW, seams=seams(tmp_path, tiers={"R": "active"}))
    after = {p.relative_to(r): p.read_bytes()
             for p in r.rglob("*") if p.is_file()}
    assert before == after


def test_worst_gaps_first_ordering(tmp_path):
    s = settings(tmp_path, protected=frozenset({"Prot"}))
    repo(tmp_path, "Prot")
    repo(tmp_path, "Parked")
    ok = repo(tmp_path, "Ok")
    doc(ok, "DIRECTION.md")
    directive(ok)
    flag = repo(tmp_path, "Flagged")
    doc(flag, "DIRECTION.md")
    repo(tmp_path, "Neglected")
    rows = coverage.scan(s, now=NOW, seams=seams(
        tmp_path,
        stamps={"Ok": {"docs/DIRECTION.md": FRESH}, "Flagged": {"docs/DIRECTION.md": FRESH}},
        tiers={"Ok": "active", "Flagged": "active", "Neglected": "external",
               "Parked": "parked", "Prot": "external"}))
    order = [r.repo for r in rows]
    assert order.index("Neglected") < order.index("Flagged") < order.index("Ok")
    assert order.index("Parked") < order.index("Prot")       # idle before protected, both last


def test_render_table_names_the_gaps(tmp_path):
    s = settings(tmp_path)
    repo(tmp_path, "Bare")
    rows = coverage.scan(s, now=NOW, seams=seams(tmp_path, tiers={"Bare": "active"}))
    text = coverage.render_table(rows)
    assert "Bare" in text and "no direction" in text and "queue empty" in text
    assert "neglected" in text                               # the summary line counts it


def test_snapshot_document_shape(tmp_path):
    s = settings(tmp_path)
    repo(tmp_path, "Bare")
    rows = coverage.scan(s, now=NOW, seams=seams(tmp_path, tiers={"Bare": "active"}))
    doc = coverage.snapshot(rows, install="test", now=NOW)
    assert doc["install"] == "test" and doc["generated_at"].startswith("2026-09-24")
    assert doc["neglected"] == ["Bare"] and doc["flagged"] == ["Bare"]
    [entry] = doc["repos"]
    assert entry["repo"] == "Bare" and entry["tier"] == "active"
    assert entry["direction"] is False and entry["open"] == {}


def test_digest_gaps_names_only_neglected_repos(tmp_path):
    s = settings(tmp_path, protected=frozenset({"Prot"}))
    repo(tmp_path, "Prot")
    repo(tmp_path, "Parked")
    repo(tmp_path, "Neglected")
    fresh = repo(tmp_path, "FreshEmpty")                     # empty queue but fresh direction
    doc(fresh, "DIRECTION.md")
    busy = repo(tmp_path, "Busy")                            # stale direction but queue full
    doc(busy, "DIRECTION.md")
    directive(busy)
    out = coverage.digest_gaps(s, now=NOW, seams=seams(
        tmp_path,
        stamps={"FreshEmpty": {"docs/DIRECTION.md": FRESH}, "Busy": {"docs/DIRECTION.md": STALE}},
        tiers={"Prot": "external", "Parked": "parked", "Neglected": "active",
               "FreshEmpty": "active", "Busy": "active"}))
    assert out == ["Neglected"]


def test_decisions_render_appends_the_coverage_section(tmp_path):
    text = dec.render([], coverage=["Bare", "Void"])
    assert "2 project(s) with an empty queue" in text
    assert "- Bare" in text and "- Void" in text
    assert "nothing is promoted" in text
    assert dec.render([], coverage=None) == ""
    assert dec.render([], coverage=[]) == ""


# --- the snapshot files + scheduled refresh ------------------------------------


def refresh_git(calls, dirty=True):
    """One seam covering scan's `log` freshness reads and the commit's
    status/add/commit; `calls` records every invocation's args."""
    def git(repo_path, *args):
        calls.append(args)
        if args[0] == "status":
            return (0, " M docs/coverage/latest.json\n" if dirty else "")
        return (0, "")                                   # log: no stamp; add/commit: ok
    return git


def test_write_snapshot_writes_once_then_skips(tmp_path):
    s = settings(tmp_path)
    s.name = "mine"
    repo(tmp_path, "Bare")
    rows = coverage.scan(s, now=NOW, seams=seams(tmp_path, tiers={"Bare": "active"}))
    out = tmp_path / "snap"
    assert coverage.write_snapshot(rows, s, now=NOW, out_dir=out) is True
    first_json = (out / "latest.json").read_text(encoding="utf-8")
    first_md = (out / "latest.md").read_text(encoding="utf-8")
    assert json.loads(first_json)["install"] == "mine"
    later = coverage.write_snapshot(rows, s, now=NOW + timedelta(hours=5), out_dir=out)
    assert later is False                                # same map, only the clock moved
    assert (out / "latest.json").read_text(encoding="utf-8") == first_json
    assert (out / "latest.md").read_text(encoding="utf-8") == first_md


def test_age_drift_alone_is_not_a_snapshot_change(tmp_path):
    """Doc ages tick every day; without them in the change key the daily pass
    would commit pure calendar churn."""
    s = settings(tmp_path)
    s.name = "mine"
    r = repo(tmp_path, "Stale")
    doc(r, "DIRECTION.md")
    sm = seams(tmp_path, stamps={"Stale": {"docs/DIRECTION.md": STALE}},
               tiers={"Stale": "active"})
    rows_day1 = coverage.scan(s, now=NOW, seams=sm)
    rows_day3 = coverage.scan(s, now=NOW + timedelta(days=2), seams=sm)
    assert rows_day3[0].direction_age != rows_day1[0].direction_age   # really aged
    out = tmp_path / "snap"
    coverage.write_snapshot(rows_day1, s, now=NOW, out_dir=out)
    assert coverage.write_snapshot(rows_day3, s, now=NOW + timedelta(days=2),
                                   out_dir=out) is False


def test_refresh_writes_and_commits_a_changed_snapshot(tmp_path):
    s = settings(tmp_path)
    s.name = "mine"
    repo(tmp_path, "Bare")
    af = tmp_path / "af"                                  # the AgentFlow checkout the tick runs in
    calls = []
    out = coverage.refresh(s, now=NOW, repo=af,
                           seams={"git": refresh_git(calls),
                                  "tiers": fake_tiers({"Bare": "active"})})
    assert out == {"changed": True, "committed": True}
    assert json.loads((af / "docs/coverage/latest.json")
                      .read_text(encoding="utf-8"))["install"] == "mine"
    assert (af / "docs/coverage/latest.md").is_file()
    assert ("add", "--", *coverage.SNAPSHOT_FILES) in calls
    assert ("commit", "-q", "-m", "coverage: snapshot refresh (mine)",
            "--", *coverage.SNAPSHOT_FILES) in calls


def test_an_unchanged_map_leaves_the_checkout_clean(tmp_path):
    """The no-churn-day invariant: refresh again - nothing written, nothing committed."""
    s = settings(tmp_path)
    s.name = "mine"
    repo(tmp_path, "Bare")
    af = tmp_path / "af"
    sm = {"tiers": fake_tiers({"Bare": "active"})}
    first = coverage.refresh(s, now=NOW, repo=af, seams={**sm, "git": refresh_git([])})
    assert first["changed"] is True
    calls = []
    out = coverage.refresh(s, now=NOW + timedelta(days=1), repo=af,
                           seams={**sm, "git": refresh_git(calls)})
    assert out == {"changed": False}
    assert not [c for c in calls if c[0] in ("add", "commit")]


def test_refresh_defers_to_a_peers_fresh_snapshot(tmp_path):
    """Two installs share latest.json on main; a peer's fresh map is left alone -
    taking it over every day would trade the doc back and forth forever."""
    s = settings(tmp_path)
    s.name = "mine"
    repo(tmp_path, "Bare")
    af = tmp_path / "af"
    out_dir = af / "docs/coverage"
    out_dir.mkdir(parents=True)
    peer_doc = coverage.snapshot([], install="peer", now=NOW)
    (out_dir / "latest.json").write_text(json.dumps(peer_doc), encoding="utf-8")
    calls = []
    out = coverage.refresh(s, now=NOW + timedelta(hours=6), repo=af,
                           seams={"git": refresh_git(calls),
                                  "tiers": fake_tiers({"Bare": "active"})})
    assert out["changed"] is False and "peer" in out["skipped"]
    assert json.loads((out_dir / "latest.json").read_text(encoding="utf-8")) == peer_doc
    assert not [c for c in calls if c[0] in ("add", "commit")]


def test_refresh_takes_over_a_silent_peers_snapshot(tmp_path):
    s = settings(tmp_path)
    s.name = "mine"
    repo(tmp_path, "Bare")
    af = tmp_path / "af"
    out_dir = af / "docs/coverage"
    out_dir.mkdir(parents=True)
    (out_dir / "latest.json").write_text(
        json.dumps(coverage.snapshot([], install="peer", now=NOW - timedelta(days=2))),
        encoding="utf-8")
    calls = []
    out = coverage.refresh(s, now=NOW, repo=af,
                           seams={"git": refresh_git(calls),
                                  "tiers": fake_tiers({"Bare": "active"})})
    assert out == {"changed": True, "committed": True}
    assert json.loads((out_dir / "latest.json")
                      .read_text(encoding="utf-8"))["install"] == "mine"
