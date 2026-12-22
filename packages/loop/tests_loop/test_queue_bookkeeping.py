"""The queue bookkeeping sweep (Queue_Bookkeeping_Tick_Directive): three
flag-gated, dry-run-defaulted steps - merged rows to Done, finished pushed
branches to Review, transient-death Blocked rows requeued - writing only
through the queue's own verbs. Every git read and every verb is a seam here;
no test touches a checkout or the network."""
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import queue_bookkeeping as qb

NOW = datetime(2026, 10, 6, 10, 0)

#: The 2026-10-06 transient death the step (c) table was built on: the Windows
#: hard-link cap inside a `uv sync --frozen` setup failure.
BLOCK_1142 = ("2026-10-06 08:30 · dispatcher · In progress → Blocked — "
              "uv sync --frozen exited 1: supports. (os error 1142); "
              "started 2026-10-06T08:00:00")


def settings(tmp_path, protected=frozenset(), **queue):
    return SimpleNamespace(workspace=tmp_path / "ws", protected=protected,
                           queue=queue)


def d(repo, name, label, branch="b", log=()):
    # The attributes the sweep reads off scanner.DirectiveInfo.
    return SimpleNamespace(repo=repo,
                           path=Path(f"C:/ws/{repo}/docs/directives/{name}"),
                           queue_label=label, branch=branch, base_branch="main",
                           queue_log=tuple(log))


def seams(**over):
    """Every seam the sweep may call, recording into `calls` by default."""
    calls = {"fetch": [], "evidence": [], "mark_done": [], "set_status": [],
             "ahead": [], "tip_on_main": []}
    ns = SimpleNamespace(
        repo_root=lambda repo: Path(f"C:/ws/{repo}"),
        fetch=lambda root: calls["fetch"].append(str(root)) or None,
        done_target=lambda root, base: base or "main",
        into_ref=lambda root, into: f"origin/{into}",
        ahead=lambda root, branch, base_ref:
            calls["ahead"].append((branch, base_ref)) or 0,
        tip_on_main=lambda root, branch, into:
            calls["tip_on_main"].append((branch, into)) or False,
        evidence=lambda repo, file:
            calls["evidence"].append((repo, file)) or ("unmerged", "", ""),
        mark_done=lambda repo, file:
            calls["mark_done"].append((repo, file)) or {"status": "Done"},
        set_status=lambda repo, file, status, expected, **kw:
            calls["set_status"].append((repo, file, status, expected, kw))
            or {"status": status},
        pid_alive=lambda pid, proc_started=None: False,
    )
    for key, fn in over.items():
        setattr(ns, key, fn)
    return ns, calls


def _sweep(tmp_path, rows, sm, *, last_runs=None, log=None, **queue):
    return qb.sweep(settings(tmp_path, **queue), None, rows,
                    last_runs or {}, NOW, log=log, seams=sm)


# --- (a) merged -> Done -------------------------------------------------------


def test_a_merged_diverged_branch_is_marked_done(tmp_path):
    sm, calls = seams(
        evidence=lambda r, f: ("merged", "abc123", "tip is an ancestor"))
    rows = [d("R", "A.md", "Review"), d("R", "B.md", "In progress")]
    out = _sweep(tmp_path, rows, sm, bookkeeping_done=True,
                 bookkeeping_done_dry_run=False)
    assert calls["mark_done"] == [("R", "A.md")]   # In progress is not a candidate
    assert out["done"] == ["R/A.md"]


def test_a_reports_a_branch_that_never_diverged(tmp_path):
    # The Queue_Dependencies zero-commit close: the branch tip is itself a main
    # commit, so there is no work to mark Done - the row is reported, not closed.
    sm, calls = seams(evidence=lambda r, f: ("merged", "abc123", ""),
                      tip_on_main=lambda root, branch, into: True)
    lines = []
    out = _sweep(tmp_path, [d("R", "A.md", "Review")], sm, log=lines.append,
                 bookkeeping_done=True, bookkeeping_done_dry_run=False)
    assert out["never_diverged"] == ["R/A.md"] and calls["mark_done"] == []
    assert any("never diverged" in line for line in lines)


def test_a_protected_repo_is_skipped_before_the_fetch(tmp_path):
    sm, calls = seams()
    out = _sweep(tmp_path, [d("Prot", "P.md", "Review")], sm, protected={"Prot"},
                 bookkeeping_done=True, bookkeeping_done_dry_run=False)
    assert calls["fetch"] == [] and calls["mark_done"] == []
    assert out["skipped"] == ["Prot/P.md: protected repo"]


def test_a_fetch_failure_skips_the_repo_and_logs_one_line(tmp_path):
    sm, calls = seams(fetch=lambda root: "git fetch origin: timed out")
    lines = []
    out = _sweep(tmp_path, [d("R", "A.md", "Review"), d("R", "B.md", "Queued")],
                 sm, log=lines.append, bookkeeping_done=True,
                 bookkeeping_done_dry_run=False)
    assert calls["evidence"] == [] and calls["mark_done"] == []
    assert out["skipped"] == ["R: fetch failed (git fetch origin: timed out)"]
    assert sum("fetch failed" in line for line in lines) == 1


def test_fetch_runs_before_the_evidence_read(tmp_path):
    order = []
    sm, _ = seams(
        fetch=lambda root: order.append("fetch") or None,
        evidence=lambda r, f: order.append("evidence") or ("merged", "x", ""))
    _sweep(tmp_path, [d("R", "A.md", "Review")], sm,
           bookkeeping_done=True, bookkeeping_done_dry_run=False)
    assert order[:2] == ["fetch", "evidence"]


def test_the_branch_tip_is_measured_against_the_rows_remote_base(tmp_path):
    # The verdict's `into` is done_target(base_branch) - never a bare local
    # branch name - and the divergence read measures the tip against it.
    sm, calls = seams(evidence=lambda r, f: ("merged", "x", ""),
                      done_target=lambda root, base: "release-2")
    _sweep(tmp_path, [d("R", "A.md", "Review", branch="directive/a")], sm,
           bookkeeping_done=True, bookkeeping_done_dry_run=False)
    assert calls["tip_on_main"] == [("directive/a", "release-2")]


def test_a_mark_done_refusal_is_logged_counted_and_not_retried(tmp_path):
    sm, calls = seams(
        evidence=lambda r, f: ("merged", "x", ""),
        mark_done=lambda r, f: calls["mark_done"].append((r, f))
        or {"error": "merged-work evidence missing"})
    out = _sweep(tmp_path, [d("R", "A.md", "Blocked")], sm,
                 bookkeeping_done=True, bookkeeping_done_dry_run=False)
    assert calls["mark_done"] == [("R", "A.md")]        # once - never retried in-tick
    assert out["done"] == []
    assert out["refused"] == ["R/A.md: merged-work evidence missing"]


def test_unknown_evidence_moves_nothing(tmp_path):
    sm, calls = seams(evidence=lambda r, f: ("unknown", "", "fetch timed out"))
    out = _sweep(tmp_path, [d("R", "A.md", "Blocked")], sm,
                 bookkeeping_done=True, bookkeeping_done_dry_run=False)
    assert calls["mark_done"] == [] and out["done"] == []
    assert out["errors"] == ["merge evidence unknown for R/A.md: fetch timed out"]


# --- (b) finished branch -> Review -------------------------------------------


@pytest.mark.parametrize("label", ["Queued", "Approved"])
def test_b_a_finished_pushed_branch_with_no_live_run_becomes_review(tmp_path, label):
    sm, calls = seams(ahead=lambda root, branch, base_ref: 3)
    out = _sweep(tmp_path, [d("R", "A.md", label)], sm,
                 bookkeeping_review=True, bookkeeping_review_dry_run=False)
    assert calls["set_status"] == [("R", "A.md", "Review", label, {})]
    assert out["reviewed"] == ["R/A.md"]


def test_b_ahead_is_measured_against_the_remote_base_ref(tmp_path):
    sm, calls = seams(into_ref=lambda root, into: "upstream/main",
                      ahead=lambda root, branch, base_ref:
                          calls["ahead"].append((branch, base_ref)) or 1)
    _sweep(tmp_path, [d("R", "A.md", "Queued")], sm,
           bookkeeping_review=True, bookkeeping_review_dry_run=False)
    assert calls["ahead"] == [("b", "upstream/main")]   # never the bare "main"


def test_b_a_live_run_blocks_the_review_move(tmp_path):
    sm, calls = seams(ahead=lambda *a: 2)
    sm.pid_alive = lambda pid, s=None: pid == 4321
    out = _sweep(tmp_path, [d("R", "A.md", "Queued")], sm,
                 last_runs={("r", "a.md"): {"pid": 4321, "proc_started": 1.0}},
                 bookkeeping_review=True, bookkeeping_review_dry_run=False)
    assert calls["set_status"] == [] and calls["fetch"] == []
    assert out["reviewed"] == []


def test_b_an_unpushed_branch_stays_on_the_verbs_refusal(tmp_path):
    # The push check is the verb's own (remote_review_tip): the sweep asks,
    # the verb refuses, the row stays Queued and the refusal is recorded.
    sm, calls = seams(
        ahead=lambda *a: 2,
        set_status=lambda r, f, s, e, **kw:
            calls["set_status"].append((r, f, s, e, kw))
            or {"error": "Review refused: branch b has no commits on the "
                         "remote - push it first"})
    out = _sweep(tmp_path, [d("R", "A.md", "Queued")], sm,
                 bookkeeping_review=True, bookkeeping_review_dry_run=False)
    assert out["reviewed"] == [] and len(out["refused"]) == 1
    assert "push it first" in out["refused"][0]


def test_b_a_branch_with_nothing_ahead_is_not_a_candidate(tmp_path):
    sm, calls = seams(ahead=lambda *a: 0)
    out = _sweep(tmp_path, [d("R", "A.md", "Queued")], sm,
                 bookkeeping_review=True, bookkeeping_review_dry_run=False)
    assert calls["set_status"] == [] and out["reviewed"] == []


# --- (c) transient Blocked -> requeue ----------------------------------------


def test_c_os_error_1142_requeues_with_the_cause_in_the_note(tmp_path):
    sm, calls = seams()
    out = _sweep(tmp_path, [d("R", "A.md", "Blocked", log=(BLOCK_1142,))], sm,
                 bookkeeping_requeue=True, bookkeeping_requeue_dry_run=False)
    repo, file, status, expected, kw = calls["set_status"][0]
    assert (repo, file, status, expected) == ("R", "A.md", "Queued", "Blocked")
    assert "os error 1142" in kw["note"]
    assert out["requeued"] == ["R/A.md"]


def test_c_a_budget_pause_is_transient_too(tmp_path):
    sm, calls = seams()
    log = ("2026-10-06 08:30 · dispatcher · In progress → Blocked — "
           "devin budget paused: daily quota 92% used; started x",)
    out = _sweep(tmp_path, [d("R", "A.md", "Blocked", log=log)], sm,
                 bookkeeping_requeue=True, bookkeeping_requeue_dry_run=False)
    assert calls["set_status"] and out["requeued"] == ["R/A.md"]


def test_c_an_unclassified_cause_moves_nothing(tmp_path):
    sm, calls = seams()
    log = ("2026-10-06 08:30 · dispatcher · In progress → Blocked — "
           "tests still failing on the branch",)
    out = _sweep(tmp_path, [d("R", "A.md", "Blocked", log=log)], sm,
                 bookkeeping_requeue=True, bookkeeping_requeue_dry_run=False)
    assert calls["set_status"] == [] and out["requeued"] == []


def test_c_a_refusal_cause_moves_nothing(tmp_path):
    sm, calls = seams()
    log = ("2026-10-06 08:30 · dispatcher · In progress → Blocked — "
           "Refused command: git push --force",)
    out = _sweep(tmp_path, [d("R", "A.md", "Blocked", log=log)], sm,
                 bookkeeping_requeue=True, bookkeeping_requeue_dry_run=False)
    assert calls["set_status"] == [] and out["requeued"] == []


def test_c_a_human_written_block_moves_nothing(tmp_path):
    sm, calls = seams()
    log = ("2026-10-06 08:30 · robert-claude-laptop · Review → Blocked — "
           "uv sync --frozen exited 1: supports. (os error 1142)",)
    out = _sweep(tmp_path, [d("R", "A.md", "Blocked", log=log)], sm,
                 bookkeeping_requeue=True, bookkeeping_requeue_dry_run=False)
    assert calls["set_status"] == [] and out["requeued"] == []


def test_c_a_later_non_block_entry_moves_nothing(tmp_path):
    # The last status-log entry classifies the row: when it is not the block
    # itself the cause is not on the table and the row stands.
    sm, calls = seams()
    log = (BLOCK_1142,
           "2026-10-06 09:00 · dispatcher · note appended after the block")
    out = _sweep(tmp_path, [d("R", "A.md", "Blocked", log=log)], sm,
                 bookkeeping_requeue=True, bookkeeping_requeue_dry_run=False)
    assert calls["set_status"] == [] and out["requeued"] == []


def test_c_the_cooldown_refusal_is_recorded_not_worked_around(tmp_path):
    # The second requeue inside _delegate_requeue_check's hour is the verb's
    # own refusal; the sweep records it and leaves the row Blocked.
    sm, calls = seams(
        set_status=lambda r, f, s, e, **kw:
            calls["set_status"].append((r, f, s, e, kw))
            or {"error": "requeued already at 2026-10-06 08:45 — once per "
                         "directive per hour"})
    out = _sweep(tmp_path, [d("R", "A.md", "Blocked", log=(BLOCK_1142,))], sm,
                 bookkeeping_requeue=True, bookkeeping_requeue_dry_run=False)
    assert calls["set_status"] == [("R", "A.md", "Queued", "Blocked",
        {"note": "bookkeeping requeue: uv sync --frozen exited 1: supports. "
                 "(os error 1142)"})]
    assert out["requeued"] == [] and len(out["refused"]) == 1


# --- flags, dry-runs, shared fetch --------------------------------------------


@pytest.mark.parametrize("flag,marker", [
    (qb.DONE_FLAG, "bookkeeping (a) would mark Done"),
    (qb.REVIEW_FLAG, "bookkeeping (b) would set Review"),
    (qb.REQUEUE_FLAG, "bookkeeping (c) would requeue"),
])
def test_each_steps_dry_run_logs_and_writes_nothing(tmp_path, flag, marker):
    # The flag on with its <flag>_dry_run sibling unset: dry-run defaults true,
    # the step returns its plan in `planned`, and no verb is ever called.
    sm, calls = seams(evidence=lambda r, f: ("merged", "x", ""), ahead=lambda *a: 2)
    lines = []
    rows = [d("R", "A.md", "Review"), d("R", "B.md", "Queued"),
            d("R", "C.md", "Blocked", log=(BLOCK_1142,))]
    out = _sweep(tmp_path, rows, sm, log=lines.append, **{flag: True})
    assert calls["mark_done"] == [] and calls["set_status"] == []
    assert out["planned"] and all(marker in line for line in out["planned"])
    assert any(marker in line for line in lines)
    assert out["done"] == [] and out["reviewed"] == [] and out["requeued"] == []


def test_flags_off_mean_zero_calls(tmp_path):
    sm, calls = seams(evidence=lambda r, f: ("merged", "x", ""), ahead=lambda *a: 2)
    rows = [d("R", "A.md", "Review"), d("R", "B.md", "Queued"),
            d("R", "C.md", "Blocked", log=(BLOCK_1142,))]
    out = _sweep(tmp_path, rows, sm)          # no [queue] flags at all
    assert all(calls[key] == [] for key in calls)
    assert out == {"done": [], "reviewed": [], "requeued": [],
                   "escalate": [], "never_diverged": [], "planned": [],
                   "skipped": [], "refused": [], "promoted": [], "held": [],
                   "errors": []}


def test_each_flag_gates_only_its_own_step(tmp_path):
    # bookkeeping_requeue alone: qualifying (a) and (b) rows exist yet neither
    # their git reads nor their verbs run - and the fetch never happens either.
    sm, calls = seams(evidence=lambda r, f: ("merged", "x", ""), ahead=lambda *a: 2)
    rows = [d("R", "A.md", "Review"), d("R", "B.md", "Queued"),
            d("R", "C.md", "Blocked", log=(BLOCK_1142,))]
    out = _sweep(tmp_path, rows, sm, bookkeeping_requeue=True,
                 bookkeeping_requeue_dry_run=False)
    assert calls["evidence"] == [] and calls["ahead"] == []
    assert calls["mark_done"] == [] and calls["fetch"] == []
    assert calls["set_status"] == [("R", "C.md", "Queued", "Blocked",
                                    {"note": "bookkeeping requeue: uv sync "
                                             "--frozen exited 1: supports. "
                                             "(os error 1142)"})]
    assert out["requeued"] == ["R/C.md"]


def test_the_fetch_is_once_per_repo_per_tick(tmp_path):
    sm, calls = seams(evidence=lambda r, f: ("merged", "x", ""), ahead=lambda *a: 1)
    rows = [d("R", "A.md", "Review"), d("R", "B.md", "Queued")]
    _sweep(tmp_path, rows, sm,
           bookkeeping_done=True, bookkeeping_done_dry_run=False,
           bookkeeping_review=True, bookkeeping_review_dry_run=False)
    assert calls["fetch"] == [str(Path("C:/ws/R"))]      # both steps share the one fetch
