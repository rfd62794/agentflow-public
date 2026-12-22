"""decisions.render - the digest text tests that are not about any one caller,
plus the stale-Blocked surface the attention level bolts onto the same cadence."""

import re
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import config, decisions as dec, followups, levels, tick, wip


def test_render_appends_the_followups_line():
    now = datetime(2026, 9, 25, 12, 0)
    items = [followups.Item(3, datetime(2026, 9, 23, 9, 0), "a", "oldest"),
             followups.Item(9, now, "a", "newest")]
    text = dec.render([], followups=items, now=now)
    assert "Follow-ups: 2 open (oldest F3, 2 days) - agentflow followup list" in text
    # one day old reads "1 day", not "1 days"
    one = dec.render([], followups=[items[1]],
                     now=datetime(2026, 9, 26, 12, 0))
    assert "oldest F9, 1 day)" in one


def test_render_omits_the_line_when_no_followups_are_open():
    assert dec.render([], followups=[]) == ""
    assert dec.render([], followups=None) == ""
    d = dec.Decision(1, "DemoRepo", "X_Directive.md", "Ship the thing", "Blocked")
    text = dec.render([d], followups=[])
    assert "Follow-ups:" not in text and "1 stuck" in text


# --- stale Blocked rows in the attention level ---------------------------------
#
# wip.stale_blocked is the queryable shape (unit-tested in test_wip); these tests
# pin the attention-level wiring: one brief line per fresh row, deduped across
# ticks, inside attention's own cadence gate.

NOW = datetime(2026, 9, 25, 10, 0)


def _attention_settings(tmp_path):
    sd = tmp_path / "state"
    return SimpleNamespace(workspace=tmp_path / "ws", state_dir=sd,
                           log_file=sd / "agentflow.log",
                           brief_file=sd / "brief.md",
                           pulse=config.Pulse(levels=("attention",)),
                           wip={}, protected=frozenset())


def _attention_seams():
    return SimpleNamespace(
        deps=lambda settings: SimpleNamespace(directives=lambda: [], unmet=None),
        notifier=lambda settings: SimpleNamespace(notify=lambda *a, **k: "sent"))


def _stale(file="Old_Directive.md", since=None):
    return {"repo": "DemoRepo", "file": file,
            "since": since or NOW - timedelta(days=5), "days": 5.0,
            "note": "needs Robert", "suggestion": "drop needed"}


def test_attention_appends_one_brief_line_per_fresh_stale_row(tmp_path, monkeypatch):
    st_ = _attention_settings(tmp_path)
    rows = [_stale("Older.md", since=NOW - timedelta(days=8)),
            _stale("Newer.md", since=NOW - timedelta(days=4))]
    monkeypatch.setattr(wip, "stale_blocked", lambda *a, **k: list(rows))
    monkeypatch.setitem(vars(tick), "decisions_pass", lambda *a: {"sent": False})
    out = levels.attention(st_, {}, NOW, _attention_seams())
    assert out["stale_blocked"] == ["DemoRepo/Older.md", "DemoRepo/Newer.md"]
    text = st_.brief_file.read_text(encoding="utf-8")
    assert "stale Blocked: DemoRepo/Older.md" in text
    assert "stale Blocked: DemoRepo/Newer.md" in text
    assert "drop needed" in text
    # oldest first, same order wip.stale_blocked hands them over
    assert text.index("Older.md") < text.index("Newer.md")


def test_attention_does_not_reannounce_a_stale_row_it_already_surfaced(tmp_path, monkeypatch):
    st_ = _attention_settings(tmp_path)
    monkeypatch.setattr(wip, "stale_blocked", lambda *a, **k: [_stale()])
    monkeypatch.setitem(vars(tick), "decisions_pass", lambda *a: {"sent": False})
    state = {}
    levels.attention(st_, state, NOW, _attention_seams())
    out = levels.attention(st_, state, NOW + timedelta(minutes=10), _attention_seams())
    assert "stale_blocked" not in out                     # already known, not repeated
    text = st_.brief_file.read_text(encoding="utf-8")
    assert text.count("stale Blocked: DemoRepo/Old_Directive.md") == 1


def test_attention_reannounces_a_row_that_blocked_again(tmp_path, monkeypatch):
    """A resolved-then-reblocked row carries a new `since` stamp, so it is a new
    thing Robert has not seen - dedupe keys on the stamp, not just the file."""
    st_ = _attention_settings(tmp_path)
    rows = [_stale(since=NOW - timedelta(days=5))]
    monkeypatch.setattr(wip, "stale_blocked", lambda *a, **k: list(rows))
    monkeypatch.setitem(vars(tick), "decisions_pass", lambda *a: {"sent": False})
    state = {}
    levels.attention(st_, state, NOW, _attention_seams())
    rows[0] = _stale(since=NOW - timedelta(days=1))       # blocked again, fresh stamp
    out = levels.attention(st_, state, NOW + timedelta(minutes=10), _attention_seams())
    assert out["stale_blocked"] == ["DemoRepo/Old_Directive.md"]


def test_attention_stale_rows_never_send_the_digest_themselves(tmp_path, monkeypatch):
    """The surface rides the level's cadence but changes no notification state:
    a stale row alone must not mark attention_sent - same rule coverage has."""
    st_ = _attention_settings(tmp_path)
    monkeypatch.setattr(wip, "stale_blocked", lambda *a, **k: [_stale()])
    monkeypatch.setitem(vars(tick), "decisions_pass", lambda *a: {"sent": False})
    state = {}
    levels.attention(st_, state, NOW, _attention_seams())
    assert "attention_sent" not in state
    assert state["stale_blocked_seen"]


# --- pending()'s priority tiebreak ------------------------------------------------
#
# _RANK still buckets (Blocked, Review, Queued, held-Approved); inside a bucket the
# order is the queue's dispatch_key - band, most-unblocking, age - the same answer
# the tick gives. The dict shape is untouched.


def _pd(repo, file, label, **kw):
    """A scan-shaped directive pending() can sort: the fields its row dict copies
    plus every attribute priority.band()/unblocks_count()/age_seconds() reads."""
    base = dict(path=Path(f"docs/directives/{file}"), queue_label=label, title="",
                depends_on=(), queue_log=(), branch="b",
                priority=None, policy=None, parent=None, tier=None, family=None)
    base.update(kw)
    return SimpleNamespace(repo=repo, **base)


def test_pending_orders_a_status_bucket_by_the_dispatch_key():
    # Two Blocked rows: the Priority override answers first, listed second or not.
    ds = [_pd("R", "Plain.md", "Blocked"), _pd("R", "Hot.md", "Blocked", priority="urgent")]
    assert [r["file"] for r in dec.pending(ds)] == ["Hot.md", "Plain.md"]


def test_pending_keeps_the_rank_bucketing_ahead_of_priority():
    # Status rank still dominates: a normal-band Blocked beats an urgent Review.
    ds = [_pd("R", "Hot.md", "Review", priority="urgent"),
          _pd("R", "Stuck.md", "Blocked")]
    assert [r["status"] for r in dec.pending(ds)] == ["Blocked", "Review"]


def test_pending_orders_by_what_unblocks():
    gated = _pd("R", "Uses.md", "Blocked", depends_on=("Dep.md",))
    dep = _pd("R", "Dep.md", "Blocked")
    rows = dec.pending([gated, _pd("R", "Idle.md", "Blocked"), dep])
    assert [r["file"] for r in rows] == ["Dep.md", "Uses.md", "Idle.md"]


def test_pending_rows_keep_their_dict_shape():
    rows = dec.pending([_pd("R", "X.md", "Review", priority="high")])
    assert set(rows[0]) == {"repo", "file", "title", "status", "branch"}
    assert (rows[0]["repo"], rows[0]["file"], rows[0]["status"]) == ("R", "X.md", "Review")


def test_pending_orders_held_approved_rows_the_same_way():
    # A held Approved row carries waiting_on but sorts on the same key inside
    # its (last) bucket: the unblocking dep answers before the idle one.
    gated = _pd("R", "Uses.md", "Approved", depends_on=("Dep.md",))
    dep = _pd("R", "Dep.md", "Approved", depends_on=("SomeDep.md",))
    idle = _pd("R", "Idle.md", "Approved", depends_on=("Other.md",))
    rows = dec.pending([idle, dep, gated], unmet=lambda repo, file: ["still gated"])
    # Dep.md unblocks one row (-1 sorts first); Uses/Idle tie and keep input order.
    assert [r["file"] for r in rows] == ["Dep.md", "Idle.md", "Uses.md"]
    assert all("waiting_on" in r for r in rows)


# --- stale interactive claims (Interactive_Claim_Edge) --------------------------
#
# An In progress row an install Claude claimed by hand never gets a run
# record; the digest's only job is to LIST it once its branch goes quiet past
# STALE_CLAIM_HOURS - read-only, never a write to the row.

_CLAIM_LOG = (
    "2026-09-24 09:00 · robert-claude-tower · Queued → In progress — "
    "interactive claim: building by hand; no dispatch",)


def test_pending_lists_a_claimed_row_once_its_branch_goes_quiet():
    claimed = _pd("R", "Claimed.md", "In progress", queue_log=_CLAIM_LOG,
                  branch="work/claimed")
    tip = (NOW - timedelta(hours=50)).timestamp()
    rows = dec.pending([claimed], now=NOW, tip_ts=lambda repo, branch: tip)
    assert rows[0]["status"] == "In progress"
    assert rows[0]["waiting_on"] == (
        "stale interactive claim: work/claimed has had no new commit in 50h",)


def test_pending_says_nothing_while_the_claimed_branch_is_fresh():
    claimed = _pd("R", "Claimed.md", "In progress", queue_log=_CLAIM_LOG,
                  branch="work/claimed")
    tip = (NOW - timedelta(hours=2)).timestamp()
    assert dec.pending([claimed], now=NOW, tip_ts=lambda repo, branch: tip) == []


def test_pending_never_guesses_a_staleness_it_cannot_measure():
    dispatched = _pd("R", "Dispatch.md", "In progress",
                     queue_log=("2026-09-24 09:00 · agentflow-tick · "
                                "Approved → In progress — dispatched",),
                     branch="work/dispatched")
    tip = (NOW - timedelta(hours=100)).timestamp()
    # No marker on the newest In progress entry: a dispatch row, not a claim.
    assert dec.pending([dispatched], now=NOW, tip_ts=lambda repo, branch: tip) == []
    claimed = _pd("R", "Claimed.md", "In progress", queue_log=_CLAIM_LOG,
                  branch="work/claimed")
    # A tip that will not resolve, and no seam at all: both list nothing.
    assert dec.pending([claimed], now=NOW, tip_ts=lambda repo, branch: None) == []
    assert dec.pending([claimed], now=NOW) == []


def test_render_gives_stale_claims_their_own_bucket():
    row = dec.Decision(1, "R", "Claimed.md", "Build the thing", "In progress",
                       waiting_on=("stale interactive claim: work/claimed has "
                                   "had no new commit in 50h",))
    text = dec.render([row])
    assert "1 stale interactive claim(s)" in text and "work/claimed" in text
    assert "waiting on you" not in text


# --- reassign suggestions (Default_Assignee_Devin) -----------------------------
#
# A Queued/Approved row on `robert`/`claude-cloud` stalls silently; the digest
# lists it unnumbered, and the numbered list plus the tick fingerprint stay
# exactly what they were (the fingerprint is built from `items`, not the text).


def _stalled_directive(tmp_path, file="Stale.md", text="# Do the thing\n"):
    f = tmp_path / file
    f.write_text(text, encoding="utf-8")
    return f


def test_render_appends_the_unnumbered_reassign_section(tmp_path):
    # An Approved row on claude-cloud carries no pending dict (nothing to
    # approve or retry), so the suggestion is the only thing render prints.
    f = _stalled_directive(tmp_path)
    d = _pd("DemoRepo", "Stale.md", "Approved", assigned_to="claude-cloud", path=f)
    items = dec.number(dec.pending([d]), tmp_path / "n.json")
    text = dec.render(items)
    assert ("DemoRepo/Stale.md: assigned to claude-cloud, nothing dispatches "
            "it - reassign to devin?") in text
    # Unnumbered: the line never carries an `N.` prefix a reply could reach.
    assert not any(line.lstrip().startswith("1.") and "Stale.md" in line
                   for line in text.splitlines())


def test_the_numbered_list_and_fingerprint_input_are_unchanged(tmp_path):
    f = _stalled_directive(tmp_path)
    stalled = _pd("R", "Stale.md", "Queued", assigned_to="robert", path=f)
    plain = _pd("R", "Plain.md", "Queued", assigned_to="devin")
    rows = dec.pending([stalled, plain])
    items = dec.number(rows, tmp_path / "n.json")
    # Both rows still number; the stalled one is a normal pending row too, and
    # the fingerprint input (items' n+status, tick.py) never sees a suggestion.
    assert sorted(d.file for d in items) == ["Plain.md", "Stale.md"]
    assert all(isinstance(d, dec.Decision) for d in items)
    # Rendering the same items as a plain list drops ONLY the section - every
    # line that was there before is byte-identical and in the same order.
    text = dec.render(items)
    assert text.startswith(dec.render(list(items)))
    assert re.search(r"^\d+\. Do the thing \(R\)", text, re.M)
    assert "- R/Stale.md: assigned to robert, nothing dispatches it" in text


def test_a_plain_list_render_shows_no_suggestion_section():
    # Callers that hand render a bare list (every old caller) get no section.
    d = dec.Decision(1, "R", "X.md", "Ship it", "Blocked")
    assert "nothing dispatches" not in dec.render([d])


def test_pending_carries_only_stalled_candidates_as_suggestion_rows(tmp_path):
    f = _stalled_directive(tmp_path)
    stalled = _pd("R", "Stale.md", "Queued", assigned_to="robert", path=f)
    devin_row = _pd("R", "Fine.md", "Queued", assigned_to="devin", path=f)
    blocked = _pd("R", "Blocked.md", "Blocked", assigned_to="robert", path=f)
    rows = dec.pending([stalled, devin_row, blocked])
    assert [s.file for s in rows.suggestion_rows] == ["Stale.md"]


# --- number(write=False): the read-only numbering health uses ------------------
#
# Health needs the same numbers the digest prints, but a status screen must not
# rewrite state: write=False still reads the saved map (a number means the same
# thing it meant this morning) and assigns free numbers - it just never touches
# the file.


def test_number_write_false_touches_nothing(tmp_path):
    rows = dec.pending([_pd("R", "B.md", "Blocked"), _pd("R", "A.md", "Review")])
    f = tmp_path / "n.json"
    unwritten = [(d.repo, d.file, d.n) for d in dec.number(rows, f, write=False)]
    assert not f.exists()                       # absent stays absent
    written = [(d.repo, d.file, d.n) for d in dec.number(rows, f)]
    assert unwritten == written                 # identical numbering
    f.write_text('{"1": "R/A.md"}', encoding="utf-8")
    before = f.read_bytes()
    numbered = dec.number(rows, f, write=False)
    assert f.read_bytes() == before             # existing file byte-identical
    assert {d.file: d.n for d in numbered}["A.md"] == 1   # the saved map is honoured
