"""Step (d) of the queue bookkeeping sweep (Draft_Promotion_Sweep_Directive):
Draft -> Queued promotion behind `[queue] bookkeeping_draft`, dry-run by
default through `bookkeeping_draft_dry_run`. Mechanical filters first -
protected/archived repos, unmet Depends on, unexpanded Refill_* stubs,
explicit hold phrases - then the approve path's lint gate, then promotion
through the queue's own set_status verb with expected_status="Draft". A
promotable-looking row carrying a Robert-only marker is never promoted: it
escalates to a once-per-repo-per-day overseer digest. Every effect is a
seam here; no test touches a checkout, a board or the mail door."""
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import queue_bookkeeping as qb

NOW = datetime(2026, 11, 20, 10, 0)

#: A complete, dispatch-ready directive body: no markers, no gate section.
CLEAN_TEXT = ("# A clean directive\n\nThe work and its verification are "
              "fully specified. " * 4)

#: The template's benign `## Required from User` boilerplate - a run that
#: needs nothing.
BOILERPLATE_REQUIRED = (CLEAN_TEXT +
                        "\n\n## Required from User\n\n"
                        "Approve or reject (`Queued` -> `Approved`); "
                        "the run itself needs nothing else.\n\n"
                        "## Sandbox needs\n\n(none)\n")


def settings(tmp_path, protected=frozenset(), **queue):
    return SimpleNamespace(workspace=tmp_path / "ws", protected=protected,
                           queue=queue, state_dir=tmp_path / "state")


def d(repo, name, label="Draft", deps=()):
    # The attributes the sweep reads off scanner.DirectiveInfo.
    return SimpleNamespace(repo=repo,
                           path=Path(f"C:/ws/{repo}/docs/directives/{name}"),
                           queue_label=label, depends_on=tuple(deps))


def seams(texts=None, **over):
    """Every seam step (d) may call, recording into `calls` by default."""
    texts = texts or {}
    calls = {"set_status": [], "send_mail": [], "lint": [], "read": []}
    ns = SimpleNamespace(
        inactive_repos=lambda: frozenset(),
        deps_unmet=lambda repo, state, workspace, file: [],
        read_text=lambda path:
            calls["read"].append(str(path)) or
            texts.get(Path(path).name, CLEAN_TEXT),
        directive_lint=lambda path:
            calls["lint"].append(str(path)) or SimpleNamespace(errors=[]),
        set_status=lambda repo, file, status, expected, **kw:
            calls["set_status"].append((repo, file, status, expected, kw))
            or {"status": status},
        send_mail=lambda to, text:
            calls["send_mail"].append((to, text)) or {"ok": True},
    )
    for key, fn in over.items():
        setattr(ns, key, fn)
    return ns, calls


def _sweep(tmp_path, rows, sm, *, log=None, protected=frozenset(), now=NOW,
           **queue):
    return qb.sweep(settings(tmp_path, protected=protected, **queue),
                    None, rows, {}, now, log=log, seams=sm)


# --- candidates and promotion --------------------------------------------------


def test_d_a_clean_draft_is_promoted_draft_to_queued(tmp_path):
    sm, calls = seams()
    out = _sweep(tmp_path, [d("R", "A.md")], sm,
                 bookkeeping_draft=True, bookkeeping_draft_dry_run=False)
    repo, file, status, expected, kw = calls["set_status"][0]
    assert (repo, file, status, expected) == ("R", "A.md", "Queued", "Draft")
    assert "bookkeeping (d)" in kw["note"]
    assert out["promoted"] == ["R/A.md"]


def test_d_only_draft_rows_are_candidates(tmp_path):
    sm, calls = seams()
    rows = [d("R", "A.md", "Queued"), d("R", "B.md", "Blocked"),
            d("R", "C.md", "Review"), d("R", "D.md", "In progress")]
    out = _sweep(tmp_path, rows, sm,
                 bookkeeping_draft=True, bookkeeping_draft_dry_run=False)
    assert calls["read"] == [] and calls["set_status"] == []
    assert out["promoted"] == [] and out["held"] == []


def test_d_promotion_stops_at_queued_never_approved(tmp_path):
    sm, calls = seams()
    _sweep(tmp_path, [d("R", "A.md")], sm,
           bookkeeping_draft=True, bookkeeping_draft_dry_run=False)
    assert all(status == "Queued" for _, _, status, _, _ in
               calls["set_status"])


def test_d_dry_run_is_default_and_writes_nothing(tmp_path):
    sm, calls = seams()
    lines = []
    out = _sweep(tmp_path, [d("R", "A.md")], sm, log=lines.append,
                 bookkeeping_draft=True)
    assert calls["set_status"] == [] and calls["send_mail"] == []
    assert out["planned"] == ["bookkeeping (d) would promote: R/A.md"]
    assert any("would promote" in line for line in lines)


def test_d_flag_off_means_zero_calls(tmp_path):
    sm, calls = seams()
    out = _sweep(tmp_path, [d("R", "A.md")], sm)
    assert calls["read"] == [] and calls["set_status"] == []
    assert calls["lint"] == [] and calls["send_mail"] == []
    assert out["promoted"] == [] and out["held"] == []


def test_d_a_refusal_is_recorded_not_worked_around(tmp_path):
    # The verb's own refusals stay refusals: the sweep records and moves on.
    sm, calls = seams(
        set_status=lambda r, f, s, e, **kw:
            calls["set_status"].append((r, f, s, e, kw))
            or {"error": "expected Draft but the block reads Queued"})
    out = _sweep(tmp_path, [d("R", "A.md")], sm,
                 bookkeeping_draft=True, bookkeeping_draft_dry_run=False)
    assert calls["set_status"] and out["promoted"] == []
    assert len(out["refused"]) == 1


# --- the mechanical filters -----------------------------------------------------


def test_d_protected_repo_is_skipped(tmp_path):
    sm, calls = seams()
    out = _sweep(tmp_path, [d("Prot", "P.md")], sm, protected={"Prot"},
                 bookkeeping_draft=True, bookkeeping_draft_dry_run=False)
    assert calls["read"] == [] and calls["set_status"] == []
    assert out["skipped"] == ["Prot/P.md: protected repo"]


def test_d_archived_repo_is_held(tmp_path):
    sm, calls = seams(inactive_repos=lambda: frozenset({"Dead"}))
    out = _sweep(tmp_path, [d("Dead", "A.md"), d("Live", "B.md")], sm,
                 bookkeeping_draft=True, bookkeeping_draft_dry_run=False)
    assert calls["set_status"] == [("Live", "B.md", "Queued", "Draft",
                                    {"note": "bookkeeping (d) draft "
                                             "promotion sweep"})]
    assert out["held"] == ["Dead/A.md: repo is archived/inactive"]


def test_d_unmet_depends_on_is_held(tmp_path):
    sm, calls = seams(
        deps_unmet=lambda repo, state, workspace, file:
            ["Dep.md is Queued"])
    out = _sweep(tmp_path, [d("R", "A.md", deps=("Dep.md",))], sm,
                 bookkeeping_draft=True, bookkeeping_draft_dry_run=False)
    assert calls["set_status"] == [] and calls["lint"] == []
    assert out["held"] == ["R/A.md: depends_on unmet (Dep.md is Queued)"]


def test_d_a_met_depends_on_promotes(tmp_path):
    sm, calls = seams()
    out = _sweep(tmp_path, [d("R", "A.md", deps=("Dep.md",))], sm,
                 bookkeeping_draft=True, bookkeeping_draft_dry_run=False)
    assert calls["set_status"] and out["promoted"] == ["R/A.md"]


def test_d_a_deps_check_that_cannot_run_is_held_never_guessed(tmp_path):
    def boom(repo, state, workspace, file):
        raise RuntimeError("workspace gone")
    sm, calls = seams(deps_unmet=boom)
    out = _sweep(tmp_path, [d("R", "A.md", deps=("Dep.md",))], sm,
                 bookkeeping_draft=True, bookkeeping_draft_dry_run=False)
    assert calls["set_status"] == []
    assert out["held"] == ["R/A.md: depends_on check failed"]


def test_d_an_unexpanded_refill_stub_is_held(tmp_path):
    sm, calls = seams(texts={"Refill_phase3.md": "# Refill stub\n\n"
                             "Expand this stub before queueing.\n"})
    out = _sweep(tmp_path, [d("R", "Refill_phase3.md")], sm,
                 bookkeeping_draft=True, bookkeeping_draft_dry_run=False)
    assert calls["set_status"] == []
    assert len(out["held"]) == 1 and "unexpanded refill stub" in out["held"][0]


def test_d_a_thin_refill_stub_is_held_even_without_the_marker(tmp_path):
    # Under ~40 words with no stub marker: still the refill pass's skeleton.
    sm, calls = seams(texts={"Refill_x.md": "# Refill\n\nSome work.\n"})
    out = _sweep(tmp_path, [d("R", "Refill_x.md")], sm,
                 bookkeeping_draft=True, bookkeeping_draft_dry_run=False)
    assert calls["set_status"] == [] and "unexpanded" in out["held"][0]


def test_d_an_expanded_refill_directive_promotes(tmp_path):
    # A Refill_* name a human grew into a real directive is a real directive.
    sm, calls = seams()
    out = _sweep(tmp_path, [d("R", "Refill_phase3.md")], sm,
                 bookkeeping_draft=True, bookkeeping_draft_dry_run=False)
    assert calls["set_status"] and out["promoted"] == ["R/Refill_phase3.md"]


def test_d_an_explicit_hold_phrase_is_held(tmp_path):
    text = CLEAN_TEXT + "\n\nApprove one at a time after the sibling merges.\n"
    sm, calls = seams(texts={"A.md": text})
    out = _sweep(tmp_path, [d("R", "A.md")], sm,
                 bookkeeping_draft=True, bookkeeping_draft_dry_run=False)
    assert calls["set_status"] == []
    assert out["held"] == ["R/A.md: hold phrase 'approve one at a time'"]


def test_d_a_hold_phrase_in_the_status_log_is_held(tmp_path):
    text = (CLEAN_TEXT + "\n- 2026-11-13 · overseer · none → Draft — "
            "filed per pilot; stays Draft: Robert hands needed first\n")
    sm, calls = seams(texts={"A.md": text})
    out = _sweep(tmp_path, [d("R", "A.md")], sm,
                 bookkeeping_draft=True, bookkeeping_draft_dry_run=False)
    assert calls["set_status"] == [] and "stays draft" in out["held"][0]


def test_d_an_unreadable_row_is_held_never_guessed(tmp_path):
    def unreadable(path):
        raise OSError("gone")
    sm, calls = seams(read_text=unreadable)
    out = _sweep(tmp_path, [d("R", "A.md")], sm,
                 bookkeeping_draft=True, bookkeeping_draft_dry_run=False)
    assert calls["set_status"] == []
    assert out["held"] == ["R/A.md: unreadable (OSError)"]


# --- the lint gate ----------------------------------------------------------------


def test_d_lint_errors_are_reported_never_promoted(tmp_path):
    sm, calls = seams(
        directive_lint=lambda path:
            calls["lint"].append(str(path)) or
            SimpleNamespace(errors=["no verification section", "no scope"]))
    out = _sweep(tmp_path, [d("R", "A.md")], sm,
                 bookkeeping_draft=True, bookkeeping_draft_dry_run=False)
    assert calls["set_status"] == []
    assert out["held"] == ["R/A.md: lint errors (no verification section; "
                           "no scope)"]


def test_d_lint_warnings_do_not_hold(tmp_path):
    # errors is the error-level list; a clean one promotes.
    sm, calls = seams(
        directive_lint=lambda path:
            SimpleNamespace(errors=[], warnings=["stale base branch"]))
    out = _sweep(tmp_path, [d("R", "A.md")], sm,
                 bookkeeping_draft=True, bookkeeping_draft_dry_run=False)
    assert calls["set_status"] and out["promoted"] == ["R/A.md"]


# --- the per-pass cap --------------------------------------------------------------


def test_d_the_promote_max_cap_bounds_a_pass(tmp_path):
    sm, calls = seams()
    out = _sweep(tmp_path, [d("R", "A.md"), d("R", "B.md"), d("R", "C.md")],
                 sm, bookkeeping_draft=True,
                 bookkeeping_draft_dry_run=False, draft_promote_max=1)
    assert calls["set_status"] == [("R", "A.md", "Queued", "Draft",
                                    {"note": "bookkeeping (d) draft "
                                             "promotion sweep"})]
    assert out["promoted"] == ["R/A.md"]
    assert "promote cap 1" in out["held"][0] and "promote cap 1" in out["held"][1]


def test_d_the_cap_applies_in_dry_run_too(tmp_path):
    sm, calls = seams()
    out = _sweep(tmp_path, [d("R", "A.md"), d("R", "B.md")], sm,
                 bookkeeping_draft=True, draft_promote_max=1)
    assert out["planned"] == ["bookkeeping (d) would promote: R/A.md"]
    assert "promote cap 1" in out["held"][0]


def test_d_no_cap_means_uncapped(tmp_path):
    sm, calls = seams()
    _sweep(tmp_path, [d("R", n) for n in ("A.md", "B.md", "C.md")],
           sm, bookkeeping_draft=True, bookkeeping_draft_dry_run=False)
    assert len(calls["set_status"]) == 3


# --- escalate, don't guess ----------------------------------------------------------


def test_d_an_awaiting_robert_row_escalates_never_promotes(tmp_path):
    sm, calls = seams(texts={"A.md": CLEAN_TEXT +
                             "\n\nAwaiting Robert's go on the API key.\n"})
    out = _sweep(tmp_path, [d("R", "A.md")], sm,
                 bookkeeping_draft=True, bookkeeping_draft_dry_run=False)
    assert calls["set_status"] == [] and calls["send_mail"]
    assert out["escalate"] == ["R/A.md (awaiting robert)"]


def test_d_a_non_trivial_required_from_user_escalates(tmp_path):
    text = (CLEAN_TEXT + "\n\n## Required from User\n\n"
            "- Robert hands needed first (the tower key)\n\n"
            "## Sandbox needs\n\n(none)\n")
    sm, calls = seams(texts={"A.md": text})
    out = _sweep(tmp_path, [d("R", "A.md")], sm,
                 bookkeeping_draft=True, bookkeeping_draft_dry_run=False)
    assert calls["set_status"] == [] and calls["send_mail"]
    assert "Required from User" in out["escalate"][0]


def test_d_boilerplate_required_from_user_promotes(tmp_path):
    sm, calls = seams(texts={"A.md": BOILERPLATE_REQUIRED})
    out = _sweep(tmp_path, [d("R", "A.md")], sm,
                 bookkeeping_draft=True, bookkeeping_draft_dry_run=False)
    assert calls["send_mail"] == []
    assert out["promoted"] == ["R/A.md"]


def test_d_dry_run_plans_the_digest_without_mailing(tmp_path):
    sm, calls = seams(texts={"A.md": CLEAN_TEXT + "\n\nAwaiting Robert.\n"})
    out = _sweep(tmp_path, [d("R", "A.md")], sm,
                 bookkeeping_draft=True)
    assert calls["send_mail"] == []
    assert any("would mail overseer" in line for line in out["planned"])


def test_d_the_digest_mails_once_per_repo_per_day(tmp_path):
    sm, calls = seams(texts={"A.md": CLEAN_TEXT + "\n\nAwaiting Robert.\n",
                             "B.md": CLEAN_TEXT + "\n\nNeeds Robert.\n"})
    kw = dict(bookkeeping_draft=True, bookkeeping_draft_dry_run=False)
    _sweep(tmp_path, [d("R", "A.md"), d("R", "B.md")], sm, **kw)
    _sweep(tmp_path, [d("R", "A.md"), d("R", "B.md")], sm, **kw)
    assert len(calls["send_mail"]) == 1          # the day dedupes the second pass
    _sweep(tmp_path, [d("R", "A.md"), d("R", "B.md")], sm,
           now=NOW + timedelta(days=1), **kw)
    assert len(calls["send_mail"]) == 2          # the next day mails again


def test_d_the_digest_is_per_repo(tmp_path):
    text = CLEAN_TEXT + "\n\nAwaiting Robert.\n"
    sm, calls = seams(texts={"A.md": text, "B.md": text})
    kw = dict(bookkeeping_draft=True, bookkeeping_draft_dry_run=False)
    _sweep(tmp_path, [d("R", "A.md"), d("S", "B.md")], sm, **kw)
    assert len(calls["send_mail"]) == 2          # one digest per repo


# --- the per-repo summary -------------------------------------------------------------


def test_d_per_repo_counts_are_logged(tmp_path):
    sm, calls = seams(
        texts={"B.md": CLEAN_TEXT + "\n\nAwaiting Robert.\n"},
        deps_unmet=lambda repo, state, workspace, file: ["Dep.md is Queued"])
    lines = []
    _sweep(tmp_path, [d("R", "A.md"), d("R", "B.md"), d("R", "C.md",
                                                      deps=("Dep.md",))],
           sm, log=lines.append, bookkeeping_draft=True,
           bookkeeping_draft_dry_run=False)
    assert any(line == "bookkeeping (d) R: promoted=1 held=1 escalate=1"
               for line in lines)
