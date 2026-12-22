"""Step (c)'s widened causes (Blocked_Row_Auto_Triage): every death-classifier
requeue cause and the nightly reboot requeue through the existing delegate
path; a repeat of the same cause escalates (list entry, log line, one mail
per cause per day) instead of requeueing; `preflight:` and Depends-on blocks
requeue once their gate reads clear. Same seam shape as
test_queue_bookkeeping.py - nothing here touches a live queue."""
import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import bookkeeping_escalations, death_classifier, \
    queue_bookkeeping as qb
from directive_queue_mcp import queue_block

NOW = datetime(2026, 10, 23, 18, 0)

#: A preflight block note as service._dispatch writes it
#: ("preflight: needs: " + the missing needs). It names refused commands by
#: construction - the gated classifier deliberately carries no refusal-marker
#: check, or this re-gate could never fire.
PREFLIGHT_NOTE = ("preflight: needs: 'git push' is a refused command, declare "
                  "Exec(git push) under ## Sandbox needs or rewrite the step")

#: A directive text whose queue block declares `| Depends on | Dep.md |`.
DEP_TEXT = """# Demo directive

<!-- queue:start -->
## Queue

| Field | Value |
|---|---|
| Status | Blocked |
| Assigned to | devin |
| Branch | directive/demo |
| Base branch | - |
| Depends on | Dep.md |

<!-- queue:end -->
"""


def settings(tmp_path, protected=frozenset(), **queue):
    return SimpleNamespace(workspace=tmp_path / "ws",
                           state_dir=tmp_path / "state", protected=protected,
                           queue=queue)


def d(repo, name, label, log=(), title=""):
    # The attributes the sweep reads off scanner.DirectiveInfo.
    return SimpleNamespace(repo=repo, title=title,
                           path=Path(f"C:/ws/{repo}/docs/directives/{name}"),
                           queue_label=label, branch="b", base_branch="main",
                           queue_log=tuple(log))


def seams(**over):
    """Every seam step (c) may call, recording into `calls` by default."""
    calls = {"set_status": [], "send_mail": [], "read_text": [],
             "preflight_needs": [], "gates_unmet": []}
    ns = SimpleNamespace(
        set_status=lambda repo, file, status, expected, **kw:
            calls["set_status"].append((repo, file, status, expected, kw))
            or {"status": status},
        send_mail=lambda to, text: calls["send_mail"].append((to, text)),
        read_text=lambda path: calls["read_text"].append(path) or "",
        preflight_needs=lambda text, repo:
            calls["preflight_needs"].append((repo, text)) or ["needs: x"],
        gates_unmet=lambda repo, state, workspace, file:
            calls["gates_unmet"].append((repo, file)) or ["Dep.md is Review"],
        pid_alive=lambda pid, proc_started=None: False,
    )
    for key, fn in over.items():
        setattr(ns, key, fn)
    return ns, calls


def _sweep(tmp_path, rows, sm, *, now=NOW, log=None, protected=frozenset(),
           **queue):
    queue.setdefault("bookkeeping_requeue", True)
    queue.setdefault("bookkeeping_requeue_dry_run", False)
    return qb.sweep(settings(tmp_path, protected, **queue), None, rows, {},
                    now, log=log, seams=sm)


def blocked(cause, actor="agentflow-tick", ts="2026-10-23 03:05"):
    return f"{ts} · {actor} · In progress → Blocked — {cause}"


def requeued(note, ts="2026-10-23 04:00", actor="agentflow-tick",
             tag="; under delegate.requeue"):
    # The production shape: every successful step-(c) requeue is a delegate
    # write, so service.set_status joins the `; under delegate.<rule>`
    # audit tag onto the note's tail - AFTER any "(was: ...)" clause.
    return f"{ts} · {actor} · Blocked → Queued — {note}{tag}"


def _marker_cause(index=0):
    marker = death_classifier.requeue_markers()[index]
    return marker, f"{marker}the run died; the tick requeues it once"


# --- the classifier's requeue causes -----------------------------------------


def test_requeue_markers_cover_every_requeue_policy():
    markers = death_classifier.requeue_markers()
    assert markers
    assert all(m.startswith("death-classifier: ") and m.endswith(" ")
               for m in markers)
    expected = {name for name, p in death_classifier.POLICIES.items()
                if p.action == "requeue"}
    assert {m.split(":", 1)[1].strip() for m in markers} == expected


def test_every_classifier_requeue_cause_plans_dry_and_writes_live(tmp_path):
    markers = death_classifier.requeue_markers()

    def rows():
        return [d("R", f"R{i}.md", "Blocked",
                  log=(blocked(f"{m}died; requeues once"),))
                for i, m in enumerate(markers)]

    sm, calls = seams()
    out = _sweep(tmp_path, rows(), sm, bookkeeping_requeue_dry_run=True)
    assert calls["set_status"] == []
    assert len(out["planned"]) == len(markers)
    assert all("bookkeeping (c) would requeue" in line for line in out["planned"])

    sm, calls = seams()
    out = _sweep(tmp_path, rows(), sm)
    assert out["requeued"] == [f"R/R{i}.md" for i in range(len(markers))]
    assert [c[2:4] for c in calls["set_status"]] == \
        [("Queued", "Blocked")] * len(markers)
    assert all(m in c[4]["note"] for c, m in zip(calls["set_status"], markers))


def test_the_nightly_reboot_cause_requeues(tmp_path):
    cause = ("host shutdown/reboot; last activity 2026-10-23T02:59:00, "
             "found gone at 2026-10-23T04:10:00")
    sm, calls = seams()
    out = _sweep(tmp_path, [d("R", "A.md", "Blocked", log=(blocked(cause),))],
                 sm)
    assert calls["set_status"] == [
        ("R", "A.md", "Queued", "Blocked",
         {"note": f"bookkeeping requeue: {cause}"})]
    assert out["requeued"] == ["R/A.md"]


@pytest.mark.parametrize("note", [
    "death-classifier: refused_confirmation - a tool call needing confirmation "
    "ended the run; the directive text or its ## Sandbox needs list must change",
    "death-classifier: cloud_quota - the plan quota is spent; a person or "
    "Claude decides",
    "death-classifier: prepush_hook_death - a pre-push hook ended the run; the "
    "worktree's commits are real - salvaged, not discarded",
    "death-classifier: stale_base_conflict - the recorded base is no longer an "
    "ancestor of the base tip; a human rebases",
])
def test_non_requeue_policy_notes_move_nothing(tmp_path, note):
    sm, calls = seams()
    out = _sweep(tmp_path, [d("R", "A.md", "Blocked", log=(blocked(note),))],
                 sm)
    assert calls["set_status"] == [] and calls["send_mail"] == []
    assert out["requeued"] == [] and out["escalate"] == []


def test_a_refusal_cause_still_moves_nothing(tmp_path):
    sm, calls = seams()
    out = _sweep(tmp_path, [d("R", "A.md", "Blocked",
                              log=(blocked("Refused command: git push "
                                           "--force"),))], sm)
    assert calls["set_status"] == [] and out["requeued"] == []


def test_a_human_written_classifier_block_moves_nothing(tmp_path):
    marker, cause = _marker_cause()
    sm, calls = seams()
    out = _sweep(tmp_path, [d("R", "A.md", "Blocked",
                              log=(blocked(cause,
                                           actor="robert-claude-tower"),))],
                 sm)
    assert calls["set_status"] == [] and out["requeued"] == []


def test_a_protected_repo_moves_nothing(tmp_path):
    marker, cause = _marker_cause()
    sm, calls = seams()
    out = _sweep(tmp_path, [d("Prot", "P.md", "Blocked",
                              log=(blocked(cause),))],
                 sm, protected={"Prot"})
    assert calls["set_status"] == []
    assert out["skipped"] == ["Prot/P.md: protected repo"]


def test_a_deploy_phase_row_is_never_a_candidate(tmp_path):
    _marker, cause = _marker_cause()
    sm, calls = seams()
    out = _sweep(tmp_path,
                 [d("CB", "Phase180_Deploy.md", "Blocked",
                    title="Phase 180 Directive: Deploy Phases 160-177",
                    log=(blocked(cause),))],
                 sm)
    assert calls["set_status"] == []
    assert out["skipped"] == ["CB/Phase180_Deploy.md: deploy-phase row"]


# --- the repeat guard and its once-a-day escalation ---------------------------


def test_a_repeat_cause_escalates_instead_of_requeueing(tmp_path):
    _marker, cause = _marker_cause()
    log_entries = (
        blocked(cause, ts="2026-10-23 03:05"),
        requeued(f"bookkeeping requeue: {cause}"),
        blocked(cause, ts="2026-10-23 06:10"),
    )
    sm, calls = seams()
    lines = []
    out = _sweep(tmp_path, [d("R", "A.md", "Blocked", log=log_entries)], sm,
                 log=lines.append)
    assert calls["set_status"] == [] and out["requeued"] == []
    assert out["escalate"] == [f"R/A.md ({cause})"]
    assert any("bookkeeping (c) repeat: R/A.md" in line for line in lines)
    assert len(calls["send_mail"]) == 1
    to, text = calls["send_mail"][0]
    assert to.endswith("-overseer") and "R/A.md" in text


def test_an_auto_retry_marker_anywhere_makes_it_a_repeat(tmp_path):
    cause = "uv sync --frozen exited 1: supports. (os error 1142)"
    log_entries = (
        blocked(cause, ts="2026-10-23 03:05"),
        requeued(f"{queue_block.AUTO_RETRY_MARKER} {cause}"),
        blocked(f"{cause}; second death", ts="2026-10-23 06:10"),
    )
    sm, calls = seams()
    out = _sweep(tmp_path, [d("R", "A.md", "Blocked", log=log_entries)], sm)
    assert calls["set_status"] == [] and out["requeued"] == []
    assert len(out["escalate"]) == 1 and len(calls["send_mail"]) == 1


def test_a_delegate_requeue_of_the_same_cause_is_a_repeat(tmp_path):
    _marker, cause = _marker_cause()
    log_entries = (
        blocked(cause, ts="2026-10-23 03:05"),
        requeued(f"delegate requeue: {cause}; under delegate.envelope",
                 actor="devin-overseer (delegated)"),
        blocked(cause, ts="2026-10-23 06:10"),
    )
    sm, calls = seams()
    out = _sweep(tmp_path, [d("R", "A.md", "Blocked", log=log_entries)], sm)
    assert calls["set_status"] == [] and len(out["escalate"]) == 1


def test_a_different_cause_is_not_a_repeat(tmp_path):
    # A prior requeue of a different cause does not spend this one's retry.
    first = "uv sync --frozen exited 1: supports. (os error 1142)"
    _marker, second = _marker_cause()
    log_entries = (
        blocked(first, ts="2026-10-23 03:05"),
        requeued(f"bookkeeping requeue: {first}"),
        blocked(second, ts="2026-10-23 06:10"),
    )
    sm, calls = seams()
    out = _sweep(tmp_path, [d("R", "A.md", "Blocked", log=log_entries)], sm)
    assert out["requeued"] == ["R/A.md"] and out["escalate"] == []


def test_the_repeat_mail_goes_out_once_per_cause_per_day(tmp_path):
    _marker, cause = _marker_cause()
    log_entries = (
        requeued(f"bookkeeping requeue: {cause}", ts="2026-10-23 04:00"),
        blocked(cause, ts="2026-10-23 06:10"),
    )
    sm, calls = seams()
    row = d("R", "A.md", "Blocked", log=log_entries)
    _sweep(tmp_path, [row], sm, now=NOW)
    _sweep(tmp_path, [row], sm, now=NOW + timedelta(hours=2))
    assert len(calls["send_mail"]) == 1                # same day: deduped
    _sweep(tmp_path, [row], sm, now=NOW + timedelta(days=1))
    assert len(calls["send_mail"]) == 2                # next day: mails again


def test_a_corrupt_escalation_store_costs_one_extra_mail_not_an_exception(
        tmp_path):
    _marker, cause = _marker_cause()
    log_entries = (
        requeued(f"bookkeeping requeue: {cause}", ts="2026-10-23 04:00"),
        blocked(cause, ts="2026-10-23 06:10"),
    )
    sm, calls = seams()
    row = d("R", "A.md", "Blocked", log=log_entries)
    _sweep(tmp_path, [row], sm, now=NOW)
    store_path = tmp_path / "state" / bookkeeping_escalations.FILE
    store_path.write_text("not json {", encoding="utf-8")
    _sweep(tmp_path, [row], sm, now=NOW)
    assert len(calls["send_mail"]) == 2            # unreadable = not yet mailed


def test_a_failed_repeat_mail_is_not_recorded(tmp_path):
    _marker, cause = _marker_cause()

    def failing(to, text):
        calls["send_mail"].append((to, text))
        raise RuntimeError("relay down")

    log_entries = (
        requeued(f"bookkeeping requeue: {cause}", ts="2026-10-23 04:00"),
        blocked(cause, ts="2026-10-23 06:10"),
    )
    sm, calls = seams(send_mail=failing)
    row = d("R", "A.md", "Blocked", log=log_entries)
    _sweep(tmp_path, [row], sm, now=NOW)
    _sweep(tmp_path, [row], sm, now=NOW)
    assert len(calls["send_mail"]) == 2            # retried, not deduped


# --- the gated causes: preflight and Depends-on -------------------------------


def test_a_cleared_preflight_block_requeues(tmp_path):
    sm, calls = seams(preflight_needs=lambda text, repo: [])
    out = _sweep(tmp_path, [d("R", "A.md", "Blocked",
                              log=(blocked(PREFLIGHT_NOTE),))], sm)
    repo, file, status, expected, kw = calls["set_status"][0]
    assert (repo, file, status, expected) == ("R", "A.md", "Queued", "Blocked")
    assert kw["note"].startswith(
        "preflight re-checked clear - requeue instead (was: needs:")
    assert out["requeued"] == ["R/A.md"]


def test_a_still_failing_preflight_block_moves_nothing(tmp_path):
    sm, calls = seams(preflight_needs=lambda text, repo: ["still refused"])
    out = _sweep(tmp_path, [d("R", "A.md", "Blocked",
                              log=(blocked(PREFLIGHT_NOTE),))], sm)
    assert calls["set_status"] == [] and out["requeued"] == []


def test_a_preflight_check_that_cannot_run_leaves_the_row(tmp_path):
    def gone(path):
        raise OSError("file vanished")

    sm, calls = seams(read_text=gone)
    out = _sweep(tmp_path, [d("R", "A.md", "Blocked",
                              log=(blocked(PREFLIGHT_NOTE),))], sm)
    assert calls["set_status"] == [] and out["requeued"] == []


def test_a_preflight_note_with_an_empty_need_is_left_alone(tmp_path):
    # "preflight:" with nothing after it yields an empty repeat key, whose
    # word-boundary regex degenerates to matching almost anywhere - any
    # prior requeue in the log would false-positive as a spent retry. The
    # row is left alone instead of being misclassified either way.
    sm, calls = seams(preflight_needs=lambda text, repo: [])
    log_entries = (
        requeued("bookkeeping requeue: uv sync --frozen exited 1"),
        blocked("preflight:", ts="2026-10-23 06:10"),
    )
    out = _sweep(tmp_path, [d("R", "A.md", "Blocked", log=log_entries)], sm)
    assert calls["set_status"] == [] and calls["send_mail"] == []
    assert out["requeued"] == [] and out["escalate"] == []


def test_a_met_depends_on_block_requeues(tmp_path):
    note = "Dependency not merged: Dep.md is still Review on its branch"
    sm, calls = seams(
        read_text=lambda path: DEP_TEXT,
        gates_unmet=lambda repo, state, workspace, file:
            calls["gates_unmet"].append((repo, file)) or [])
    out = _sweep(tmp_path, [d("R", "A.md", "Blocked", log=(blocked(note),))],
                 sm)
    assert calls["gates_unmet"] == [("R", "A.md")]
    assert calls["set_status"][0][4]["note"] == \
        f"depends-on re-checked met - requeue instead (was: {note})"
    assert out["requeued"] == ["R/A.md"]


def test_an_unmet_depends_on_block_moves_nothing(tmp_path):
    # The default gates_unmet fake returns a still-unmet line and records.
    sm, calls = seams(read_text=lambda path: DEP_TEXT)
    out = _sweep(tmp_path, [d("R", "A.md", "Blocked",
                              log=(blocked("Dependency not merged: Dep.md"),))],
                 sm)
    assert calls["gates_unmet"] == [("R", "A.md")]
    assert calls["set_status"] == [] and out["requeued"] == []


def test_a_dep_note_with_no_declared_depends_on_cannot_be_checked(tmp_path):
    # Deps named in prose only: state.depends_on is empty, so gates.unmet has
    # nothing real to evaluate - the row is left alone rather than vacuously
    # requeued on a gate it never declared.
    text = DEP_TEXT.replace("| Depends on | Dep.md |\n", "")
    sm, calls = seams(read_text=lambda path: text)
    out = _sweep(tmp_path, [d("R", "A.md", "Blocked",
                              log=(blocked("Both declared dependencies absent "
                                           "from worktree"),))],
                 sm)
    assert calls["gates_unmet"] == [] and calls["set_status"] == []
    assert out["requeued"] == []


def test_a_gated_repeat_escalates_instead_of_requeueing(tmp_path):
    sm, calls = seams(preflight_needs=lambda text, repo: [])
    need = PREFLIGHT_NOTE[len("preflight:"):].strip()
    log_entries = (
        blocked(PREFLIGHT_NOTE, ts="2026-10-23 03:05"),
        requeued(f"preflight re-checked clear - requeue instead (was: {need})"),
        blocked(PREFLIGHT_NOTE, ts="2026-10-23 06:10"),
    )
    out = _sweep(tmp_path, [d("R", "A.md", "Blocked", log=log_entries)], sm)
    assert calls["set_status"] == [] and out["requeued"] == []
    assert len(out["escalate"]) == 1 and len(calls["send_mail"]) == 1


def test_a_still_gated_preflight_repeat_escalates_too(tmp_path):
    # The gate is still unmet so no requeue is owed - but the log shows this
    # same cause already rode its one requeue and died again on the still-
    # unmet gate. "The same repeat guard applies": it escalates like any
    # repeat instead of sitting Blocked in silence until the gate clears.
    sm, calls = seams(preflight_needs=lambda text, repo: ["still refused"])
    need = PREFLIGHT_NOTE[len("preflight:"):].strip()
    log_entries = (
        blocked(PREFLIGHT_NOTE, ts="2026-10-23 03:05"),
        requeued(f"preflight re-checked clear - requeue instead (was: {need})"),
        blocked(PREFLIGHT_NOTE, ts="2026-10-23 06:10"),
    )
    out = _sweep(tmp_path, [d("R", "A.md", "Blocked", log=log_entries)], sm)
    assert calls["set_status"] == [] and out["requeued"] == []
    assert out["escalate"] == [f"R/A.md ({PREFLIGHT_NOTE})"]
    assert len(calls["send_mail"]) == 1


def test_a_still_gated_depends_on_repeat_escalates_too(tmp_path):
    # Same guard on the depends-on arm: gates_unmet still reports unmet, and
    # the prior gated requeue in the log makes this death a spent retry.
    note = "Dependency not merged: Dep.md is still Review on its branch"
    sm, calls = seams(read_text=lambda path: DEP_TEXT)
    log_entries = (
        blocked(note, ts="2026-10-23 03:05"),
        requeued(f"depends-on re-checked met - requeue instead (was: {note})"),
        blocked(note, ts="2026-10-23 06:10"),
    )
    out = _sweep(tmp_path, [d("R", "A.md", "Blocked", log=log_entries)], sm)
    assert calls["gates_unmet"] == [("R", "A.md")]
    assert calls["set_status"] == [] and out["requeued"] == []
    assert out["escalate"] == [f"R/A.md ({note})"]
    assert len(calls["send_mail"]) == 1


# --- review fixes: the delegate check, the dry-run escalation, the repeat key -


def _delegate_check(note, log_entries, now="2026-10-23 18:00"):
    """The real queue_block._delegate_requeue_check, called the way
    check_transition calls it for a delegate Blocked -> Queued write."""
    queue_block._delegate_requeue_check(now, note, tuple(log_entries),
                                        "devin", None)


def test_the_gated_preflight_note_passes_the_real_delegate_check(tmp_path):
    # The blocked note names a refused command, so the delegate check
    # demands a differing note that says "instead" - the produced note must
    # carry both, or the requeue is refused and the row never leaves
    # Blocked (the review's blocker finding).
    sm, calls = seams(preflight_needs=lambda text, repo: [])
    _sweep(tmp_path, [d("R", "A.md", "Blocked",
                        log=(blocked(PREFLIGHT_NOTE),))], sm)
    note = calls["set_status"][0][4]["note"]
    _delegate_check(note, (blocked(PREFLIGHT_NOTE, ts="2026-10-23 06:10"),))


def test_the_gated_depends_on_note_passes_the_delegate_check_when_refused(
        tmp_path):
    # A depends-on block can itself name a refused command; the same
    # "instead" contract then applies to its requeue note.
    note = ("Dependency not merged: Dep.md's run ended on a refused command "
            "and is still Review")
    sm, calls = seams(
        read_text=lambda path: DEP_TEXT,
        gates_unmet=lambda repo, state, workspace, file: [])
    _sweep(tmp_path, [d("R", "A.md", "Blocked", log=(blocked(note),))], sm)
    produced = calls["set_status"][0][4]["note"]
    assert "instead" in produced.lower()
    _delegate_check(produced, (blocked(note, ts="2026-10-23 06:10"),))


def test_a_repeat_under_dry_run_mails_nothing_and_writes_no_store(tmp_path):
    # Dry-run covers the escalation's effects too: send_once (real mail +
    # bookkeeping-escalations.json) must not run while
    # bookkeeping_requeue_dry_run is true.
    _marker, cause = _marker_cause()
    log_entries = (
        requeued(f"bookkeeping requeue: {cause}", ts="2026-10-23 04:00"),
        blocked(cause, ts="2026-10-23 06:10"),
    )
    sm, calls = seams()
    lines = []
    out = _sweep(tmp_path, [d("R", "A.md", "Blocked", log=log_entries)], sm,
                 bookkeeping_requeue_dry_run=True, log=lines.append)
    assert calls["send_mail"] == [] and calls["set_status"] == []
    assert out["escalate"] == [f"R/A.md ({cause})"]
    assert any("would mail overseer" in line for line in out["planned"])
    assert not (tmp_path / "state"
                / bookkeeping_escalations.FILE).exists()


def test_a_transient_marker_inside_a_prior_was_clause_is_not_a_repeat(
        tmp_path):
    # A gated requeue's "(was: ...)" quotes another block's text; a transient
    # marker appearing only there is a different cause, not a spent retry.
    # The fixture carries the production `; under delegate.requeue` tail
    # (the requeued() helper): the tag used to keep the was-clause regex's
    # $ from ever matching, so the quoted text leaked into the haystack and
    # false-positived as a spent retry - the row escalated instead of
    # getting its legitimate first requeue.
    cause = "uv sync --frozen exited 1: supports. (os error 1142)"
    log_entries = (
        requeued("preflight re-checked clear - requeue instead "
                 "(was: needs: 'make sync' failed with os error 1142)"),
        blocked(cause, ts="2026-10-23 06:10"),
    )
    sm, calls = seams()
    out = _sweep(tmp_path, [d("R", "A.md", "Blocked", log=log_entries)], sm)
    assert out["requeued"] == ["R/A.md"] and out["escalate"] == []
    assert calls["send_mail"] == []


def test_escalation_without_state_dir_mails_every_tick_and_says_so(tmp_path):
    # No state_dir -> no dedupe store: the mail repeats each tick, and the
    # log line says why instead of failing silently.
    st = SimpleNamespace(workspace=tmp_path / "ws", protected=frozenset(),
                         queue={})
    sm, calls = seams()
    lines = []
    bookkeeping_escalations.send_once(st, sm, "R", "A.md", "cause", "key",
                                      NOW, lines.append)
    bookkeeping_escalations.send_once(st, sm, "R", "A.md", "cause", "key",
                                      NOW, lines.append)
    assert len(calls["send_mail"]) == 2                    # no dedupe
    assert sum("not deduped" in line for line in lines) == 2


def test_the_escalation_store_drops_entries_older_than_the_retention(
        tmp_path):
    # The dedupe map is bounded: entries older than RETAIN_DAYS (or with an
    # unparseable day) are dropped on load, so the file cannot grow forever
    # - and a pruned file is what the next successful send writes back.
    fresh = NOW.date()                     # the caller's clock, as send_once ages by it
    old = fresh - timedelta(days=bookkeeping_escalations.RETAIN_DAYS + 1)
    store_path = tmp_path / "state" / bookkeeping_escalations.FILE
    store_path.parent.mkdir(parents=True)
    store_path.write_text(json.dumps({
        "R/Old.md@oldkey": old.isoformat(),
        "R/Fresh.md@freshkey": fresh.isoformat(),
        "R/Bad.md@badkey": "not-a-date",
    }), encoding="utf-8")
    sm, calls = seams()
    bookkeeping_escalations.send_once(settings(tmp_path), sm, "R", "A.md",
                                      "cause", "key", NOW, lambda line: None)
    sent = json.loads(store_path.read_text(encoding="utf-8"))
    assert "R/Old.md@oldkey" not in sent and "R/Bad.md@badkey" not in sent
    assert sent["R/Fresh.md@freshkey"] == fresh.isoformat()
    assert sent["R/A.md@key"] == NOW.date().isoformat()
    assert len(calls["send_mail"]) == 1


def test_store_pruning_follows_the_callers_clock_not_the_wall_clock(tmp_path):
    """A `now` far from the wall clock still dedupes: the store's
    RETAIN_DAYS pruning ages entries against the same clock send_once
    compares with (it used to age them against datetime.now(), so this
    test's fixed 2026-10-23 clock started double-mailing once real time
    passed 2026-11-22)."""
    _marker, cause = _marker_cause()
    log_entries = (
        requeued(f"bookkeeping requeue: {cause}", ts="2026-10-23 04:00"),
        blocked(cause, ts="2026-10-23 06:10"),
    )
    sm, calls = seams()
    row = d("R", "A.md", "Blocked", log=log_entries)
    past = NOW - timedelta(days=bookkeeping_escalations.RETAIN_DAYS * 10)
    _sweep(tmp_path, [row], sm, now=past)
    _sweep(tmp_path, [row], sm, now=past + timedelta(hours=1))
    assert len(calls["send_mail"]) == 1
