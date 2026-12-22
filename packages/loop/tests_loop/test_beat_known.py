"""beat_known: the beat's three known-answer judgments, each behind its own
[beat] flag with a dry-run default (Beat_Executes_Known_Decisions_Directive)."""

from datetime import datetime, timedelta
from types import SimpleNamespace

from agentflow_loop import beat_known
from agentflow_loop.beat import Judgment

NOW = datetime(2026, 10, 7, 10, 0)

#: queue_block._delegate_requeue_check's verbatim cooldown refusal.
COOLDOWN = ("requeue could not land: requeued already at 2026-10-07 08:45 — "
            "once per directive per hour")
#: beat._apply's verbatim cap note / the marker-spent edge refusal.
CAP_SPENT = "requeue could not land: requeue cap 1 spent"
RETRY_SPENT = ("requeue could not land: Blocked -> Queued is Robert's call; "
               "actor 'agentflow-tick' cannot make it")
NO_SIBLING = "reroute_install could not land: no sibling install to reroute to"


def s(tmp_path, **kw):
    base = dict(workspace=tmp_path / "ws", state_dir=tmp_path / "state")
    base.update(kw)
    return SimpleNamespace(**base)


def cfg(**kw):
    """All three flags on, all three dry-runs off; kw overrides."""
    base = {"known_apply_refusals": True, "known_review_verify": True,
            "known_review_send_back": True,
            "known_apply_refusals_dry_run": False,
            "known_review_verify_dry_run": False,
            "known_review_send_back_dry_run": False}
    base.update(kw)
    return base


def seams(**kw):
    base = dict(log=lambda line: None,
                read_state=lambda repo, file: None,
                record_death=lambda *a, **k: None,
                ledger=lambda: object(),
                verify_request=lambda *a, **k: None,
                send_back=lambda *a, **k: None)
    base.update(kw)
    return SimpleNamespace(**base)


def exploding():
    def boom(*a, **k):
        raise AssertionError("a seam ran that must not run")
    return seams(log=boom, read_state=boom, record_death=boom,
                 ledger=boom, verify_request=boom, send_back=boom)


# --- flags / gating -------------------------------------------------------------


def test_flags_off_returns_the_list_unchanged(tmp_path):
    js = [Judgment("dead_run_blocked", "RepoA/Dead.md", COOLDOWN)]
    for beat_cfg in (None, {"known_apply_refusals": False}):
        st_ = s(tmp_path)
        if beat_cfg is not None:
            st_.beat = beat_cfg
        left, actions = beat_known.apply(st_, js, seams=exploding(), now=NOW)
        assert left == js and actions == []
    assert not (tmp_path / "state" / beat_known.STATE_FILE).exists()


def test_unmapped_kinds_are_never_touched(tmp_path):
    st_ = s(tmp_path, beat=cfg())
    js = [Judgment("new_mail", "42", "unread mail for devin-tower"),
          Judgment("dead_run_unclassified", "RepoA/Dead.md",
                   "no death signature matched the run's log tail"),
          Judgment("dead_run_blocked", "RepoA/D2.md",
                   "a block_human note, not a could-not-land error"),
          Judgment("review_no_evidence", "RepoA/X.md", "some other reason")]
    left, actions = beat_known.apply(st_, js, seams=exploding(), now=NOW)
    assert left == js and actions == []


def test_a_protected_repo_passes_through_untouched(tmp_path, monkeypatch):
    from directive_queue_mcp import config as qconfig
    monkeypatch.setattr(qconfig, "PROTECTED_REPOS",
                        {"ProtectedApp", "ProtectedLists"})
    st_ = s(tmp_path, beat=cfg())
    js = [Judgment("dead_run_blocked", "ProtectedApp/D.md", COOLDOWN),
          Judgment("review_no_evidence", "ProtectedLists/N.md",
                   "no evidence record for head abc123 - never verified"),
          Judgment("review_failed", "ProtectedApp/R.md",
                   "evidence suite: 2 test(s) failed")]
    left, actions = beat_known.apply(st_, js, seams=exploding(), now=NOW)
    assert left == js and actions == []


# --- 3.1 known apply refusals ---------------------------------------------------


def test_a_known_apply_refusal_is_recorded_and_dropped(tmp_path):
    st_ = s(tmp_path, beat=cfg())
    seen = []
    sm = seams(record_death=lambda *a: seen.append(a))
    js = [Judgment("dead_run_blocked", "RepoA/Dead.md", COOLDOWN)]
    left, actions = beat_known.apply(st_, js, seams=sm, now=NOW)
    assert left == []
    [act] = actions
    assert act["ref"] == "RepoA/Dead.md" and act["action"] == "noted"
    [(repo, file, sig, pol, extra)] = seen
    assert (repo, file) == ("RepoA", "Dead.md")
    assert sig.name == "beat_known_requeue_cooldown"
    assert "requeue cooldown" in pol.note_template
    assert "requeued already at" in extra["apply_error"]


def test_each_known_refusal_matches(tmp_path):
    st_ = s(tmp_path, beat=cfg())
    seen = []
    sm = seams(record_death=lambda *a: seen.append(a))
    js = [Judgment("dead_run_blocked", f"RepoA/D{i}.md", reason)
          for i, reason in enumerate((COOLDOWN, CAP_SPENT, RETRY_SPENT,
                                      NO_SIBLING))]
    left, actions = beat_known.apply(st_, js, seams=sm, now=NOW)
    assert left == [] and len(actions) == 4 and len(seen) == 4


def test_a_block_human_judgment_is_never_consumed(tmp_path):
    st_ = s(tmp_path, beat=cfg())
    js = [Judgment("dead_run_blocked", "RepoA/Dead.md",
                   "death-classifier: refused_confirmation - a tool call "
                   "needing confirmation ended the run"),
          Judgment("dead_run_blocked", "RepoA/Dead2.md",
                   "death-classifier: sandbox_denied_merge - the sandbox "
                   "refused a git merge"),
          Judgment("dead_run_blocked", "RepoA/Dead3.md",
                   "death-classifier: stale_base_conflict - a human rebases")]
    left, _ = beat_known.apply(st_, js, seams=exploding(), now=NOW)
    assert left == js


def test_an_unknown_apply_error_passes_through(tmp_path):
    st_ = s(tmp_path, beat=cfg())
    j = Judgment("dead_run_blocked", "RepoA/Dead.md",
                 "requeue could not land: the relay ate the request")
    left, _ = beat_known.apply(st_, [j], seams=exploding(), now=NOW)
    assert left == [j]


def test_apply_refusal_dry_run_logs_and_writes_nothing(tmp_path):
    st_ = s(tmp_path, beat=cfg(known_apply_refusals_dry_run=True))
    logs, writes = [], []
    sm = seams(log=logs.append, record_death=lambda *a: writes.append(a))
    j = Judgment("dead_run_blocked", "RepoA/Dead.md", COOLDOWN)
    left, actions = beat_known.apply(st_, [j], seams=sm, now=NOW)
    assert left == [j] and actions == [] and writes == []
    assert logs == [f"beat known would record apply refusal: {j.ref} ({j.reason})"]
    assert not (tmp_path / "state" / beat_known.STATE_FILE).exists()


# --- 3.2 review_no_evidence -> the verify lane -----------------------------------


def _review_row(**kw):
    base = dict(branch="directive/never", head_commit="b" * 40,
                base_branch="main", status="Review")
    base.update(kw)
    return SimpleNamespace(**base)


def test_review_no_evidence_requests_verify_once_per_hour(tmp_path):
    st_ = s(tmp_path, beat=cfg())
    calls = []
    sm = seams(read_state=lambda repo, file: _review_row(),
               ledger=lambda: "LEDGER",
               verify_request=lambda *a, **k:
               calls.append((a, k)) or SimpleNamespace(id="vr-9"))
    j = Judgment("review_no_evidence", "RepoA/Never.md",
                 f"no evidence record for head {'b' * 12} - never verified")
    left, actions = beat_known.apply(st_, [j], seams=sm, now=NOW)
    assert left == []
    [(args, kw)] = calls
    assert args[:3] == ("LEDGER", "RepoA", f"directive/never@{'b' * 40}")
    assert actions[0]["verify_id"] == "vr-9"
    # the same <branch>@<sha> is not requested twice within the hour
    left, _ = beat_known.apply(st_, [j], seams=sm, now=NOW + timedelta(minutes=20))
    assert left == [j] and len(calls) == 1
    # and an hour later it asks again
    left, _ = beat_known.apply(st_, [j], seams=sm,
                               now=NOW + timedelta(hours=1, seconds=1))
    assert left == [] and len(calls) == 2


def test_review_no_evidence_without_branch_or_head_passes_through(tmp_path):
    st_ = s(tmp_path, beat=cfg())
    calls = []
    sm = seams(read_state=lambda repo, file: _review_row(head_commit=None),
               verify_request=lambda *a, **k: calls.append(a))
    j = Judgment("review_no_evidence", "RepoA/Old.md",
                 "in Review with no recorded Head commit")
    left, _ = beat_known.apply(st_, [j], seams=sm, now=NOW)
    assert left == [j] and calls == []


def test_review_verify_without_a_ledger_passes_through(tmp_path):
    st_ = s(tmp_path, beat=cfg())
    sm = seams(read_state=lambda repo, file: _review_row(),
               ledger=lambda: None)
    j = Judgment("review_no_evidence", "RepoA/Never.md",
                 f"no evidence record for head {'b' * 12} - never verified")
    left, _ = beat_known.apply(st_, [j], seams=sm, now=NOW)
    assert left == [j]


def test_review_verify_dry_run_logs_and_writes_nothing(tmp_path):
    st_ = s(tmp_path, beat=cfg(known_review_verify_dry_run=True))
    logs, calls = [], []
    sm = seams(log=logs.append,
               read_state=lambda repo, file: _review_row(),
               verify_request=lambda *a, **k: calls.append(a))
    j = Judgment("review_no_evidence", "RepoA/Never.md",
                 f"no evidence record for head {'b' * 12} - never verified")
    left, _ = beat_known.apply(st_, [j], seams=sm, now=NOW)
    assert left == [j] and calls == []
    assert logs == [f"beat known would request verify: {j.ref} ({j.reason})"]


# --- 3.3 review_failed -> the tick's own send-back --------------------------------


def test_review_failed_sends_back_once_per_hour(tmp_path):
    st_ = s(tmp_path, beat=cfg())
    states = iter([SimpleNamespace(status="Review"),
                   SimpleNamespace(status="Queued")])
    calls = []
    sm = seams(read_state=lambda repo, file: next(states),
               send_back=lambda *a: calls.append(a))
    j = Judgment("review_failed", "RepoA/Red.md", "evidence suite: 2 test(s) failed")
    left, actions = beat_known.apply(st_, [j], seams=sm, now=NOW)
    assert left == [] and actions[0]["status"] == "Queued"
    [(repo, file, verdict)] = calls
    assert (repo, file) == ("RepoA", "Red.md")
    assert verdict["verdict"] == "NEEDS_CHANGES"
    assert verdict["findings"][0]["scenario"] == j.reason
    # within the hour a second send-back for the same row is skipped
    left, _ = beat_known.apply(st_, [j], seams=sm, now=NOW + timedelta(minutes=20))
    assert left == [j] and len(calls) == 1


def test_review_failed_refused_send_back_keeps_the_judgment(tmp_path):
    """The marker already in the log: Review -> Blocked lands, Queued refuses -
    the row stays Blocked and the second failure still reaches a model."""
    st_ = s(tmp_path, beat=cfg())
    states = iter([SimpleNamespace(status="Review"),
                   SimpleNamespace(status="Blocked")])
    calls = []
    sm = seams(read_state=lambda repo, file: next(states),
               send_back=lambda *a: calls.append(a))
    j = Judgment("review_failed", "RepoA/Red.md", "evidence suite: 1 test(s) failed")
    left, _ = beat_known.apply(st_, [j], seams=sm, now=NOW)
    assert left == [j] and len(calls) == 1


def test_review_failed_on_a_moved_row_passes_through(tmp_path):
    """The row left Review before the beat acted: nothing to send back."""
    st_ = s(tmp_path, beat=cfg())
    calls = []
    sm = seams(read_state=lambda repo, file: SimpleNamespace(status="In progress"),
               send_back=lambda *a: calls.append(a))
    j = Judgment("review_failed", "RepoA/Red.md", "evidence suite: 1 test(s) failed")
    left, _ = beat_known.apply(st_, [j], seams=sm, now=NOW)
    assert left == [j] and calls == []


def test_review_send_back_dry_run_logs_and_writes_nothing(tmp_path):
    st_ = s(tmp_path, beat=cfg(known_review_send_back_dry_run=True))
    logs, calls = [], []
    sm = seams(log=logs.append,
               read_state=lambda repo, file: SimpleNamespace(status="Review"),
               send_back=lambda *a: calls.append(a))
    j = Judgment("review_failed", "RepoA/Red.md", "evidence suite: 2 test(s) failed")
    left, _ = beat_known.apply(st_, [j], seams=sm, now=NOW)
    assert left == [j] and calls == []
    assert logs == [f"beat known would send back: {j.ref} ({j.reason})"]
