"""Review_Pile_Drain_Directive: the drain surface is read-only except for the
lease file - every source below is a fake, no test touches a repo, a git
process, or the network."""
import contextlib
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import review_drain
from agentflow_loop import beat_report
from agentflow_loop import news

NOW = datetime(2026, 10, 5, 12, 0, 0)
NOW_TS = NOW.timestamp()
REPO = "DemoRepo"


def _log(stamp="2026-10-03 08:00", transition="Approved → Review", extra=()):
    return tuple([f"{stamp} · devin-tower · {transition} — note"] + list(extra))


def row(repo=REPO, name="X_Directive.md", status="Review", queued=True,
        branch="directive/x", base_branch="main", log=(), mtime=NOW_TS - 48 * 3600):
    """A scanned directive row - the shape scanner.scan_workspace returns."""
    return SimpleNamespace(repo=repo, path=Path(name), status=status,
                           has_queue_block=queued, queue_log=tuple(log),
                           branch=branch, base_branch=base_branch,
                           last_modified=mtime)


def _boom(*a, **k):
    raise AssertionError("a queue-write/status seam must never be called")


def seams(directives, claims=None, mergeable="clean", landed=None,
          now_ts=NOW_TS, state=None):
    """Fakes for every source review_drain reads, plus write seams that raise
    if the drain ever reaches for them."""
    saved = []

    def _read_state(path):
        if isinstance(state, Exception):
            raise state
        return state or SimpleNamespace(branch=None, base_branch=None)

    def _mergeable(repo_root, branch, base):
        if isinstance(mergeable, Exception):
            raise mergeable
        return mergeable

    def _landed(repo_root, st, text, repo_name):
        if isinstance(landed, Exception):
            raise landed
        return landed

    return SimpleNamespace(
        scan=lambda root: list(directives),
        read_state=_read_state,
        read_text=lambda path: "directive text",
        mergeable=_mergeable,
        landed=_landed,
        leases_load=lambda sd: dict(claims or {}),
        leases_save=lambda sd, c: saved.append(dict(c)),
        leases_locked=lambda sd: contextlib.nullcontext(),
        now=lambda: now_ts,
        # The directive forbids every one of these; a call is a test failure.
        set_status=_boom, mark_done=_boom, approve=_boom, merge=_boom,
        _saved=saved,
    )


def settings(workspace=Path("/ws"), cap=6, due_n=None):
    return SimpleNamespace(workspace=workspace, state_dir=Path("/state"),
                           protected=frozenset({"ProtectedApp"}),
                           wip={"review_cap": cap, "in_progress_cap": 4,
                                **({"review_due_n": due_n} if due_n else {})})


# --- (1) review_rows ----------------------------------------------------------


def test_rows_are_oldest_first_and_only_review_rows_of_the_repo():
    old = row(name="old.md", log=_log("2026-10-01 08:00"))
    new = row(name="new.md", log=_log("2026-10-04 08:00"))
    other_repo = row(repo="Other", name="other.md")
    queued = row(name="q.md", status="Queued")
    legacy = row(name="legacy.md", queued=False)
    rows = review_drain.review_rows(REPO, Path("/ws"), NOW,
                                    seams([new, old, other_repo, queued, legacy]))
    assert [r["file"] for r in rows] == ["old.md", "new.md"]


def test_row_age_uses_last_review_stamp_and_falls_back_to_mtime():
    stamped = row(name="stamped.md", log=_log("2026-10-04 06:00"))
    unstamped = row(name="unstamped.md", log=(), mtime=NOW_TS - 12 * 3600)
    rows = review_drain.review_rows(REPO, Path("/ws"), NOW,
                                    seams([stamped, unstamped]))
    by_file = {r["file"]: r for r in rows}
    assert by_file["stamped.md"]["age_hours"] == 30.0     # Oct 4 06:00 -> Oct 5 12:00
    assert by_file["unstamped.md"]["age_hours"] == 12.0   # mtime fallback


def test_row_carries_branch_mergeable_and_evidence():
    log = _log(extra=("2026-10-04 10:00 · devin-tower · In progress → Review — "
                      "verify: pass (3 evidence)",))
    d = row(name="x.md", log=log)
    rows = review_drain.review_rows(REPO, Path("/ws"), NOW, seams([d]))
    r = rows[0]
    assert r["branch"] == "directive/x"
    assert r["mergeable"] == "clean"
    assert "verify: pass" in r["evidence"]


def test_mergeable_conflicts_and_unknown_and_no_evidence():
    conflicts = row(name="c.md")
    unknown = row(name="u.md", branch="")
    rows = review_drain.review_rows(REPO, Path("/ws"), NOW,
                                    seams([conflicts, unknown],
                                          mergeable="conflicts"))
    by_file = {r["file"]: r for r in rows}
    assert by_file["c.md"]["mergeable"] == "conflicts"
    assert by_file["u.md"]["mergeable"] == "unknown"      # no branch at all
    assert by_file["c.md"]["evidence"] == "none"


def test_mergeable_failure_is_unknown_not_unreadable():
    rows = review_drain.review_rows(REPO, Path("/ws"), NOW,
                                    seams([row()], mergeable=RuntimeError("git dead")))
    assert rows[0]["mergeable"] == "unknown"
    assert rows[0]["status"] == "review"


def test_unreadable_row_is_listed_never_dropped():
    rows = review_drain.review_rows(REPO, Path("/ws"), NOW,
                                    seams([row(name="bad.md")],
                                          state=OSError("nope")))
    assert rows[0]["status"] == "unreadable"
    assert rows[0]["mergeable"] == "unreadable"


# --- (2) review_due -------------------------------------------------------------


def test_due_is_oldest_n():
    """review_due takes the oldest-first list review_rows produces and yields
    its first n."""
    rows = [{"file": f"{i}.md", "status": "review", "claimed_by": None,
             "reviewed_at": NOW_TS - (10 - i) * 3600}
            for i in range(10)]                             # 0.md oldest
    due = review_drain.review_due(rows)
    assert [r["file"] for r in due] == ["0.md", "1.md", "2.md"]


def test_due_skips_rows_claimed_by_someone_else_but_keeps_mine():
    rows = [{"file": "a.md", "status": "review", "claimed_by": "devin-laptop"},
            {"file": "b.md", "status": "review", "claimed_by": "me"},
            {"file": "c.md", "status": "review", "claimed_by": None},
            {"file": "d.md", "status": "review", "claimed_by": None}]
    due = review_drain.review_due(rows, 3, actor="me")
    assert [r["file"] for r in due] == ["b.md", "c.md", "d.md"]


def test_due_lines_empty_under_cap_and_at_cap_lists_due_and_proposals():
    s = settings(cap=4)
    ds = [row(name=f"{i}.md") for i in range(3)]          # under cap
    assert review_drain.due_lines(s, seams=seams(ds)) == []
    ds.append(row(name="landed.md"))                      # at cap, one landed
    lines = review_drain.due_lines(s, actor="me",
                                   seams=seams(ds, landed="abc123def456"))
    assert sum(1 for l in lines if l.startswith("review-due:")) == 3
    assert any(l == "propose-done: landed.md (landed at abc123def456)"
               for l in lines)


def test_due_lines_counts_claimed_rows_toward_the_cap():
    """Three visible + one claimed-by-peer = 4 >= cap 4: the due lines still
    appear, and the claimed row is not among them."""
    claims = {"review:DemoRepo/a.md": {"holder": "devin-laptop"}}
    s = settings(cap=4)
    ds = [row(name=f"{c}.md") for c in "abcd"]
    lines = review_drain.due_lines(s, actor="me",
                                   seams=seams(ds, claims=claims))
    due_files = [l for l in lines if l.startswith("review-due:")]
    assert due_files and "a.md" not in "\n".join(due_files)


# --- (4) review claims ----------------------------------------------------------


def test_claim_writes_review_lease_30_min(tmp_path):
    sm = seams([], now_ts=1000.0)
    entry = review_drain.claim(Path("/state"), REPO, "x.md", "me", seams=sm)
    assert entry["kind"] == "review"
    assert entry["key"] == "DemoRepo/x.md"
    assert entry["holder"] == "me"
    assert entry["ttl_s"] == 1800
    assert entry["expires_at"] == 1000.0 + 1800
    assert sm._saved[0]["review:DemoRepo/x.md"]["holder"] == "me"


def test_expired_lease_stops_blocking_the_row():
    """leases.load drops expired claims; a row whose lease aged out is due to
    the next reviewer again."""
    live = {"review:DemoRepo/a.md": {"holder": "devin-laptop"}}
    rows = review_drain.review_rows(REPO, Path("/ws"), NOW,
                                    seams([row(name="a.md")]))
    review_drain.annotate_claims(rows, live)
    assert review_drain.review_due(rows, 3, actor="me") == []
    # the lease expired: load returns it no more
    review_drain.annotate_claims(rows, {})
    assert [r["file"] for r in review_drain.review_due(rows, 3, actor="me")] == ["a.md"]


def test_claimed_row_shows_claimed_by_and_next_reviewer_skips_it(tmp_path):
    s = settings()
    sm = seams([row(name="a.md"), row(name="b.md")])
    review_drain.claim(Path("/state"), REPO, "a.md", "me", seams=sm)
    rows = review_drain.review_rows(REPO, Path("/ws"), NOW, sm)
    review_drain.annotate_claims(rows, sm._saved[0])
    assert rows[0]["claimed_by"] == "me"
    due = review_drain.review_due(rows, 3, actor="devin-laptop")
    assert [r["file"] for r in due] == ["b.md"]


# --- the CLI body -----------------------------------------------------------------


def test_run_lists_oldest_first_and_claim_prints_branch_and_evidence(capsys):
    log = _log(extra=("2026-10-04 10:00 · t · In progress -> Review — "
                      "spent: 40m",))
    ds = [row(name="a.md", log=log), row(name="b.md")]
    sm = seams(ds)
    assert review_drain.run(settings(), seams=sm) == 0
    out = capsys.readouterr().out
    assert "a.md" in out and "spent: 40m" in out
    assert review_drain.run(settings(), claim_file="a.md", actor="me",
                            seams=sm) == 0
    out = capsys.readouterr().out
    assert "claimed: DemoRepo/a.md" in out
    assert "branch: directive/x" in out
    assert "spent: 40m" in out
    assert sm._saved[0]["review:DemoRepo/a.md"]["kind"] == "review"


def test_run_without_claim_never_writes(capsys):
    """Read-only except the lease file: a plain listing touches nothing."""
    sm = seams([row()])
    review_drain.run(settings(), seams=sm)
    capsys.readouterr()
    assert sm._saved == []


def test_run_claim_unknown_file_fails(capsys):
    assert review_drain.run(settings(), claim_file="nope.md",
                            seams=seams([row()])) == 1
    assert "no Review row" in capsys.readouterr().out


# --- the beat-report + news wiring -------------------------------------------------


def _report_seams(review_due=None, **kw):
    base = SimpleNamespace(
        swarm=lambda: {"self": {}, "peers": {"items": []}},
        mail_new=lambda: [], dead=lambda: [], decisions=lambda: [],
        git=lambda *a, **k: (0, "0\t0"),
        held=lambda: [], dispatch_skipped=lambda: None)
    if review_due is not None:
        base.review_due = review_due
    return base


def test_beat_report_appends_due_lines_only_when_over_cap():
    s = settings()
    quiet = beat_report.render(s, _report_seams())
    assert len(quiet.splitlines()) == 6                     # no seam -> the six
    loud = beat_report.render(
        s, _report_seams(review_due=lambda: ["review-due: a.md (1.0d old, clean)"]))
    lines = loud.splitlines()
    assert lines[-1] == "review-due: a.md (1.0d old, clean)"


def test_news_shows_due_lines_once_per_change_per_session(tmp_path):
    seen_dir = tmp_path / "state"
    s = "sess-1"
    git = lambda repo, *a, **k: ""                        # empty snapshot, quiet
    due = ["review-due: a.md (1.0d old, clean)"]
    first = news.for_session(Path("/repo"), seen_dir, s, git=git,
                             review_due=lambda: due)
    assert "review-due: a.md (1.0d old, clean)" in first
    again = news.for_session(Path("/repo"), seen_dir, s, git=git,
                             review_due=lambda: due)
    assert "review-due: a.md (1.0d old, clean)" not in again   # once per session
    other = news.for_session(Path("/repo"), seen_dir, "sess-2", git=git,
                             review_due=lambda: due)
    assert "review-due: a.md (1.0d old, clean)" in other       # but a new session hears it


def test_production_landed_fetches_each_remote_once_per_run(monkeypatch, tmp_path):
    """2026-11-06 stall: _landed fetched the remote per Review row (~60x one repo).
    The fetch warms local refs only - its result was always discarded - so the
    dedupe must not change what verdict sees."""
    from directive_queue_mcp import already_on_main, config, store

    fetches, verdicts = [], []
    monkeypatch.setattr(config, "canonical_remote_name", lambda root, repo: "origin")
    monkeypatch.setattr(store, "done_target", lambda root, base: base or "main")
    monkeypatch.setattr(store, "canonical_main_ref",
                        lambda root, canon, into: fetches.append((root, canon, into)))
    monkeypatch.setattr(already_on_main, "verdict",
                        lambda root, state, into, canon, text: verdicts.append(into)
                        or SimpleNamespace(kind="unknown", sha=None))

    seams = review_drain.default_seams()
    state = SimpleNamespace(base_branch=None)
    assert seams.landed(tmp_path, state, "t", "Demo") is None
    assert seams.landed(tmp_path, state, "t", "Demo") is None
    assert fetches == [(tmp_path, "origin", "main")]  # second row reused the fetch
    assert verdicts == ["main", "main"]               # verdict still ran per row
    assert seams.landed(tmp_path, SimpleNamespace(base_branch="release"), "t", "Demo") is None
    assert len(fetches) == 2                          # a different target ref refetches
