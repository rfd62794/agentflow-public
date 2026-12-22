"""test_improvement_report.py - the fixed-window before/after report: the
known laptop numbers reproduce (57% -> 76%, CIs do not overlap), overlapping
windows are refused, tiny samples get no verdict, an unjudged-majority
accepted rate is "not comparable yet", merged-PR attribution runs on injected
git/gh output, main-red is not instrumented, the review pile reads real queue
blocks, and nothing writes anywhere."""

import builtins
import json
import subprocess
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import improvement_report as ir
from agentflow_loop import improvement_report_sources as src
from agentflow_loop import scorecard as sc
from directive_queue_mcp import queue_block as qb

BEFORE = ("2026-09-21", "2026-10-05")
AFTER = ("2026-10-06", "2026-10-12")


def _emit(log, *, install, day, outcome, note="", accepted=None):
    """One dispatch attempt's status-log lines, in test_scorecard's DISPATCH shape."""
    log.append(f"{day} 10:00 · dispatcher · Approved → In progress — dispatched "
               f"devin on {install} in C:\\wt; lane=cheap; model=m; type=builder")
    if outcome == "open":
        return
    nxt = {"review": "Review", "blocked": "Blocked", "killed": "killed",
           "requeued": "Queued", "superseded": "Superseded"}[outcome]
    log.append(f"{day} 11:00 · devin-overseer · In progress → {nxt}"
               + (f" — {note}" if note else ""))
    if accepted is True:
        log.append(f"{day} 12:00 · robert-claude · Review → Done")
    elif accepted is False:
        log.append(f"{day} 12:00 · robert-claude · Review → Blocked — sent back")


def _attempts(*, install, day, specs, directive="D.md"):
    """specs: (outcome, note, accepted) triples -> the parsed attempts of one
    directive whose log holds exactly those dispatches."""
    log = []
    for outcome, note, accepted in specs:
        _emit(log, install=install, day=day, outcome=outcome, note=note,
              accepted=accepted)
    return sc.attempts("R", directive, log)


def _laptop_attempts():
    """The directive's hand measurement: 193/336 reached Review Sep 21-Oct 5,
    134/177 Oct 6-12 - 57% -> 76%."""
    runs = _attempts(install="laptop", day="2026-09-25",
                     specs=[("review", "", None)] * 193
                     + [("blocked", "x", None)] * 143)
    runs += _attempts(install="laptop", day="2026-10-08",
                      specs=[("review", "", None)] * 134
                      + [("blocked", "x", None)] * 43)
    return runs


def test_laptop_numbers_reproduce_the_hand_measurement():
    rep = ir.build(_laptop_attempts(), BEFORE, AFTER)
    assert list(rep["groups"]) == ["fleet", "laptop"]
    for name in ("fleet", "laptop"):
        g = rep["groups"][name]
        b, a = g["before"], g["after"]
        assert (b["review_rate"]["k"], b["review_rate"]["n"]) == (193, 336)
        assert (a["review_rate"]["k"], a["review_rate"]["n"]) == (134, 177)
        assert f"{b['review_rate']['rate']:.0%}" == "57%"
        assert f"{a['review_rate']['rate']:.0%}" == "76%"
        assert g["verdict"] == "CIs do not overlap (after higher)"


def test_overlapping_cis_say_overlap_and_too_few_tries_get_no_verdict():
    runs = _attempts(install="tower", day="2026-09-25",
                     specs=[("review", "", None)] * 61 + [("blocked", "x", None)] * 39)
    runs += _attempts(install="tower", day="2026-10-08",
                      specs=[("review", "", None)] * 71 + [("blocked", "x", None)] * 29)
    rep = ir.build(runs, BEFORE, AFTER)
    assert rep["groups"]["tower"]["verdict"] == "CIs overlap"

    few = _attempts(install="towera", day="2026-10-08",
                    specs=[("review", "", None)] * 13 + [("blocked", "x", None)] * 2)
    rep2 = ir.build(few, BEFORE, AFTER)
    assert rep2["groups"]["towera"]["verdict"] == \
        "too few tries (n < 30 in a window) - no verdict"


def test_overlapping_windows_are_refused():
    with pytest.raises(ValueError, match="windows overlap"):
        ir.build([], ("2026-09-21", "2026-10-06"), ("2026-10-01", "2026-10-12"))
    with pytest.raises(ValueError, match="windows overlap"):
        ir.build([], BEFORE, BEFORE)
    # adjacent windows do not overlap
    ir.build([], BEFORE, AFTER)


def test_reversed_window_and_inverted_order_are_refused():
    # a window whose start is after its end
    with pytest.raises(ValueError, match="start after end"):
        ir.build([], ("2026-10-12", "2026-10-05"), AFTER)
    # non-overlapping but the "before" window is the later one
    with pytest.raises(ValueError, match="must precede"):
        ir.build([], AFTER, BEFORE)


@pytest.mark.parametrize("before,after", [
    (("2026-10-05", "2026-09-21"), AFTER),   # reversed before window
    (BEFORE, ("2026-10-12", "2026-10-06")),  # reversed after window
    (AFTER, BEFORE),                         # before/after inverted
])
def test_each_bad_window_shape_raises_value_error(before, after):
    with pytest.raises(ValueError):
        ir.build([], before, after)


def test_refusal_share_and_the_three_death_classes_come_from_the_notes():
    specs = [("blocked", "rejected a tool call that requires confirmation", None),
             ("blocked", "death-classifier: stale claim; requeued", None),
             ("killed", "lease expired", None),
             ("blocked", "stalled: no activity for 2h", None),
             ("blocked", "quota exhausted", None),
             ("review", "", True)]
    runs = _attempts(install="laptop", day="2026-10-08", specs=specs)
    stats = ir.build(runs, BEFORE, AFTER)["groups"]["laptop"]["after"]
    assert stats["refusal_share"]["k"] == 1
    assert stats["refusal_share"]["n"] == 6
    assert stats["deaths"] == {"refused command": 1, "stale claim": 2,
                              "stalled idle": 1, "other": 1}


def _pending_reviews(n, *, install="laptop", day="2026-10-08"):
    """n unjudged reviews: each lives at the END of its own directive's log, so
    no later `-> In progress` flips it to sent-back."""
    runs = []
    for i in range(n):
        runs += _attempts(install=install, day=day,
                          specs=[("review", "", None)], directive=f"U{i}.md")
    return runs


def test_unjudged_majority_is_not_comparable_yet():
    runs = _pending_reviews(7)
    runs += _attempts(install="laptop", day="2026-10-08",
                      specs=[("review", "", True)] * 2 + [("review", "", False)],
                      directive="J.md")
    stats = ir.build(runs, BEFORE, AFTER)["groups"]["laptop"]["after"]
    assert (stats["judged"], stats["review"]) == (3, 10)
    assert stats["accept_rate"] is None
    assert stats["accept_note"] == "not comparable yet"
    assert "not comparable yet" in ir.render(
        ir.build(runs, BEFORE, AFTER))


def test_judged_majority_prints_the_accepted_rate():
    runs = _pending_reviews(2)
    runs += _attempts(install="laptop", day="2026-10-08",
                      specs=[("review", "", True)] * 6 + [("review", "", False)] * 2,
                      directive="J.md")
    stats = ir.build(runs, BEFORE, AFTER)["groups"]["laptop"]["after"]
    assert (stats["judged"], stats["review"], stats["accepted"]) == (8, 10, 6)
    assert (stats["accept_rate"]["k"], stats["accept_rate"]["n"]) == (6, 8)
    assert stats["accept_note"] == ""


GIT_LOG = ("aaa111\t2026-10-08\tMerge pull request #1 from rfd62794/directive/d-md-thing\n"
           "bbb222\t2026-10-08\tMerge origin/main into queue writes\n"
           "ccc333\t2026-10-09\tMerge pull request #2 from rfd62794/directive/nope\n")


def test_merged_prs_count_from_injected_git_log(monkeypatch):
    monkeypatch.setattr(src.shutil, "which", lambda name: None)   # gh absent
    runs = _attempts(install="laptop", day="2026-10-08",
                     specs=[("review", "", True)], directive="D_Md_Thing.md")

    def runner(argv):
        assert argv[0] == "git"
        return GIT_LOG

    out = src.merged_prs_per_day(Path("/repo"), AFTER, runner, attempts=runs)
    assert out["source"] == "git log --merges"
    assert out["count"] == 3 and out["days"] == 7
    assert out["by_day"] == {"2026-10-08": 2, "2026-10-09": 1}
    assert out["by_install"]["laptop"]["count"] == 1
    assert out["by_install"]["unattributed"]["count"] == 2


def test_merged_prs_prefers_gh_when_it_answers(monkeypatch):
    monkeypatch.setattr(src.shutil, "which", lambda name: "/usr/bin/gh")
    runs = _attempts(install="tower", day="2026-10-08",
                     specs=[("review", "", True)], directive="D_Md_Thing.md")
    gh_rows = [{"number": 1, "headRefName": "directive/d-md-thing",
                "mergedAt": "2026-10-08T09:00:00Z"},
               {"number": 2, "headRefName": "directive/outside-window",
                "mergedAt": "2026-10-20T09:00:00Z"}]

    def runner(argv):
        assert argv[0] == "gh"
        return json.dumps(gh_rows)

    out = src.merged_prs_per_day(Path("/repo"), AFTER, runner, attempts=runs)
    assert out["source"] == "gh" and out["count"] == 1
    assert out["by_install"]["tower"]["count"] == 1


def test_merge_attribution_strips_the_repo_prefix(monkeypatch):
    """Real dispatch branches are directive/<repo>-<file slug> - the merge
    subject names `agentflow-d-md-thing` while the file slug is `d-md-thing`."""
    monkeypatch.setattr(src.shutil, "which", lambda name: None)
    runs = _attempts(install="laptop", day="2026-10-08",
                     specs=[("review", "", True)], directive="D_Md_Thing.md")
    log = ("fff000\t2026-10-09\tMerge pull request #9 from "
           "rfd62794/directive/agentflow-d-md-thing\n")

    def runner(argv):
        assert argv[0] == "git"
        return log

    out = src.merged_prs_per_day(Path("/repo"), AFTER, runner, attempts=runs)
    assert out["by_install"] == {"laptop": {"count": 1, "per_day": round(1 / 7, 2)}}


def test_gh_rows_that_miss_the_window_fall_back_to_git(monkeypatch):
    """--limit 200 paginates nothing: gh answering with rows but none inside
    the window must not print a silent 0/d - the git log path runs instead."""
    monkeypatch.setattr(src.shutil, "which", lambda name: "/usr/bin/gh")
    gh_rows = [{"number": 1, "headRefName": "directive/recent",
                "mergedAt": "2026-10-20T09:00:00Z"}]
    calls = []

    def runner(argv):
        calls.append(argv[0])
        return json.dumps(gh_rows) if argv[0] == "gh" else GIT_LOG

    out = src.merged_prs_per_day(Path("/repo"), AFTER, runner, attempts=[])
    assert calls == ["gh", "git"]
    assert out["source"] == "git log --merges" and out["count"] == 3


def test_saturated_200_gh_listing_falls_back_to_git(monkeypatch):
    """200 rows back and the oldest still newer than the window start: the
    newest-200 slice never reached the window, so git log answers instead."""
    monkeypatch.setattr(src.shutil, "which", lambda name: "/usr/bin/gh")
    gh_rows = [{"number": n, "headRefName": f"directive/x{n}",
                "mergedAt": "2026-10-11T09:00:00Z"} for n in range(200)]
    gh_rows[0]["mergedAt"] = "2026-10-08T09:00:00Z"  # one row inside AFTER
    calls = []

    def runner(argv):
        calls.append(argv[0])
        return json.dumps(gh_rows) if argv[0] == "gh" else GIT_LOG

    out = src.merged_prs_per_day(Path("/repo"), AFTER, runner, attempts=[])
    assert calls == ["gh", "git"]
    assert out["source"] == "git log --merges"


def test_render_names_the_git_log_source_after_fallback():
    rep = ir.build(_laptop_attempts(), BEFORE, AFTER, extras={
        "merged_prs": {"before": None,
                       "after": {"source": "git log --merges", "count": 3,
                                 "days": 7, "per_day": 0.43,
                                 "by_install": {"laptop": {"count": 3,
                                                           "per_day": 0.43}},
                                 "by_day": {"2026-10-08": 3}}}})
    text = ir.render(rep)
    assert "source: git log --merges" in text
    assert "laptop 0.43/d (3)" in text


def test_main_red_is_not_instrumented(tmp_path):
    (tmp_path / "merge_log.jsonl").write_text(
        json.dumps({"timestamp": "2026-10-08T01:00:00", "result": "merged"}) + "\n",
        encoding="utf-8")
    assert src.main_red_incidents(tmp_path, AFTER) is None
    rep = ir.build([], BEFORE, AFTER,
                   extras={"main_red": {"before": None, "after": None}})
    assert "main-red incidents: not instrumented" in ir.render(rep)


def test_main_red_counts_a_dated_record_when_one_exists(tmp_path):
    (tmp_path / "merge_log.jsonl").write_text(
        json.dumps({"timestamp": "2026-10-08T01:00:00", "result": "stopped",
                    "detail": "2 failed - red on main"}) + "\n",
        encoding="utf-8")
    got = src.main_red_incidents(tmp_path, AFTER)
    assert got["count"] == 1 and got["per_day"] == round(1 / 7, 2)


def _review_directive(repo, name, log):
    st = qb.QueueState("Review", "devin", log=log)
    (repo / "docs" / "directives" / name).write_text(
        "# X\n\n" + qb.render(st) + "\n", encoding="utf-8")


def test_review_pile_median_and_oldest(tmp_path):
    repo = tmp_path / "ws" / "Open"
    (repo / "docs" / "directives").mkdir(parents=True)
    (repo / ".git").mkdir()
    _review_directive(repo, "Old.md",
                      ("2026-10-08 08:00 · devin · In progress → Review — done",))
    _review_directive(repo, "New.md",
                      ("2026-10-11 08:00 · devin · In progress → Review — done",))
    _review_directive(repo, "Waiting.md",
                      ("2026-10-11 08:00 · devin · In progress → Review — wip",))
    now = datetime(2026, 10, 12, 8, 0)
    pile = src.review_pile(tmp_path / "ws", now, ())
    assert pile["Open"]["count"] == 3
    assert pile["Open"]["median_age_h"] == 24.0
    assert pile["Open"]["oldest"] == {"directive": "Old.md", "age_h": 96.0}


def _patched_main(tmp_path, monkeypatch, capsys, args):
    from agentflow_loop.cli_commands import report_improvement as rpi
    runs = _laptop_attempts()
    settings = SimpleNamespace(protected=(), workspace=tmp_path, state_dir=tmp_path)
    monkeypatch.setattr(sc, "collect", lambda ws, protected: runs)
    monkeypatch.setattr(src, "readiness_summary",
                        lambda: {"ready": False, "trajectories": 1,
                                 "eval_health": False, "skill_share": None})
    monkeypatch.setattr(src, "review_pile", lambda ws, now, protected=None: {})
    monkeypatch.setattr(src, "merged_prs_per_day", lambda *a, **k: None)
    monkeypatch.setattr(src, "main_red_incidents", lambda *a, **k: None)
    code = rpi.main(settings, args)
    return code, capsys.readouterr().out


def test_json_mode_prints_one_object_with_the_listed_keys(tmp_path, monkeypatch, capsys):
    args = SimpleNamespace(before="2026-09-21..2026-10-05",
                           after="2026-10-06..2026-10-12",
                           json=True, workspace=None)
    code, out = _patched_main(tmp_path, monkeypatch, capsys, args)
    assert code == 0
    obj = json.loads(out)
    assert set(obj) == {"windows", "groups", "readiness", "review_pile",
                        "merged_prs", "main_red", "caveats"}
    assert obj["caveats"] == list(ir.CAVEATS)
    assert obj["windows"]["before"] == ["2026-09-21", "2026-10-05"]
    assert obj["groups"]["fleet"]["before"]["review_rate"]["k"] == 193


def test_text_output_ends_with_the_four_caveats(tmp_path, monkeypatch, capsys):
    args = SimpleNamespace(before="2026-09-21..2026-10-05",
                           after="2026-10-06..2026-10-12",
                           json=False, workspace=None)
    code, out = _patched_main(tmp_path, monkeypatch, capsys, args)
    assert code == 0
    assert "57% (193/336)" in out and "76% (134/177)" in out
    assert out.strip().splitlines()[-5] == "caveats:"
    assert out.strip().splitlines()[-4:] == \
        [f"  {i}. {c}" for i, c in enumerate(ir.CAVEATS, 1)]


def test_overlapping_windows_exit_2(tmp_path, monkeypatch, capsys):
    args = SimpleNamespace(before="2026-09-21..2026-10-06",
                           after="2026-10-01..2026-10-12",
                           json=False, workspace=None)
    code, out = _patched_main(tmp_path, monkeypatch, capsys, args)
    assert code == 2 and "windows overlap" in out


@pytest.mark.parametrize("before,after", [
    ("2026-10-05..2026-09-21", "2026-10-06..2026-10-12"),
    ("2026-09-21..2026-10-05", "2026-10-12..2026-10-06"),
    ("2026-10-06..2026-10-12", "2026-09-21..2026-10-05"),
])
def test_bad_window_shapes_exit_2(tmp_path, monkeypatch, capsys, before, after):
    args = SimpleNamespace(before=before, after=after, json=False, workspace=None)
    code, out = _patched_main(tmp_path, monkeypatch, capsys, args)
    assert code == 2 and "report improvement:" in out


def test_report_is_read_only(tmp_path, monkeypatch):
    """build/render and every seam run without a single write or subprocess:
    Path.write_text, open-for-write and subprocess.run all fail the test."""
    real_open = builtins.open

    def no_write(file, mode="r", *a, **k):
        assert not any(c in str(mode) for c in "wax+"), f"write: {file} {mode}"
        return real_open(file, mode, *a, **k)

    def refuse(*a, **k):
        raise AssertionError("must not be called")

    monkeypatch.setattr(builtins, "open", no_write)
    monkeypatch.setattr(Path, "write_text", refuse)
    monkeypatch.setattr(subprocess, "run", refuse)

    runs = _laptop_attempts()
    rep = ir.build(runs, BEFORE, AFTER, extras={
        "readiness": {"unavailable": "test"},
        "review_pile": {},
        "merged_prs": {"before": None, "after": None},
        "main_red": {"before": None, "after": None}})
    assert "76%" in ir.render(rep)
    out = src.merged_prs_per_day(Path("/repo"), AFTER, lambda argv: GIT_LOG,
                                 attempts=runs)
    assert out["source"] == "git log --merges"
    assert src.main_red_incidents(tmp_path, AFTER) is None
    assert src.review_pile(tmp_path, datetime.now(), ()) == {}
    assert sum(src.death_class_counts(runs).values()) == 186
