"""TUI_PR_Pane: the PR/diff pane lists open PRs across repos, verifies lazily,
and merges/sends back through merge_ready's own functions - fake seams
throughout, so no test here touches a real gh binary or the network."""

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace

from textual.widgets import Log, OptionList, RichLog

from agentflow_loop import merge_ready, pr_pane, watch
from agentflow_loop.tui_command import CommandLine
from tests_loop.test_watch import _repo, settings  # noqa: F401  (fixture)

SLUG = "o/AgentFlow"
H = "a" * 40


def pr(n, branch=None, draft=False, base="main", head=H):
    return {"number": n, "title": f"PR {n}", "headRefName": branch or f"b{n}",
            "headRefOid": head, "baseRefName": base, "isDraft": draft}


def fake_seams(prs, views=None, verdicts=None, fail=(), diffs=None):
    """merge_ready's seams as an in-memory fake - the same shape
    test_merge_ready.py uses, plus a `verified` recorder proving the suite
    only ran when it should have."""
    calls, verified = [], []

    def gh(*args):
        calls.append(args)
        if args[:2] == ("pr", "list"):
            return json.dumps(prs)
        if args[:2] == ("pr", "view"):
            v = {"files": [], "comments": [], "headRefOid": H,
                 "isDraft": False, "baseRefName": "main"}
            v.update((views or {}).get(int(args[2]), {}))
            return json.dumps(v)
        if args[1] in fail:
            return None
        return ""

    def verify(branch, base):
        verified.append(branch)
        safe = (verdicts or {}).get(branch, True)
        return SimpleNamespace(safe=safe, head=H,
                               line=f"safe-merge: verified {H[:7]} - suite -> 5 passed",
                               reasons=[] if safe else ["2 failed"])

    seams = SimpleNamespace(gh=gh, verify=verify,
                            review_hold=lambda branch, head, view: None,
                            diff=lambda n: (diffs or {}).get(n, ""),
                            directive_status=lambda b: None)
    return seams, calls, verified


def acted(calls, verb):
    return [c for c in calls if c[:2] == ("pr", verb)]


def row(seams, p, *, verified=False, slug=SLUG):
    """A PrRow the pane collected, optionally with its lazy verify already run."""
    r = pr_pane.assess_row(seams, slug, f"ws/{slug.split('/')[-1]}", p)
    if verified and r.verdict == "unverified":
        outcome, rep = pr_pane.verify_row(r)
        r = replace(r, verdict=outcome.action, detail=outcome.detail, rep=rep)
    return r


def make_app(cfg, rows=(), **kw):
    cl = CommandLine(handle=lambda t: "", classify=lambda t: ("status", ""))
    kw.setdefault("pid_alive", lambda *a: False)
    return watch.WatchApp(cfg, command=cl, threaded=False, prs=lambda s: rows,
                          intro=lambda s: "I am test-install.", mail=lambda since: [],
                          refresh_seconds=9999.0, **kw)


async def _type(pilot, text):
    for ch in text:
        await pilot.press("space" if ch == " " else ch)


def feed_text(app):
    return "\n".join(str(line) for line in app.query_one("#feed", RichLog).lines)


# ---- collecting -------------------------------------------------------------------

def test_collect_lists_prs_across_repos_and_never_touches_the_protected(settings, monkeypatch):  # noqa: F811
    monkeypatch.setattr(merge_ready, "PROTECTED", {"ProtectedApp"})
    _repo(settings.workspace, "AgentFlow")
    _repo(settings.workspace, "ProtectedApp")   # a production service
    _repo(settings.workspace, "NoRemote")
    seams, calls, _ = fake_seams([pr(1), pr(2)])
    slugs = {"AgentFlow": SLUG, "ProtectedApp": "o/ProtectedApp"}
    rows = pr_pane.collect_prs(settings, seams_for=lambda r: seams,
                               slug_of=lambda r: slugs.get(r.name))
    assert [r.key for r in rows] == [f"{SLUG}#1", f"{SLUG}#2"]
    listed = {c[c.index("--repo") + 1] for c in calls if c[:2] == ("pr", "list")}
    assert listed == {SLUG}                        # the protected repo was never even asked


def test_a_repo_whose_remote_slug_is_protected_is_never_listed(settings, monkeypatch):  # noqa: F811
    monkeypatch.setattr(merge_ready, "PROTECTED", {"ProtectedLists"})
    _repo(settings.workspace, "InnocentFolder")
    seams, calls, _ = fake_seams([pr(1)])
    rows = pr_pane.collect_prs(settings, seams_for=lambda r: seams,
                               slug_of=lambda r: "o/ProtectedLists")
    assert rows == () and calls == []


def test_repos_without_a_github_remote_are_skipped(settings):  # noqa: F811
    _repo(settings.workspace, "LocalOnly")
    rows = pr_pane.collect_prs(settings, slug_of=lambda r: None)
    assert rows == ()


def test_a_failed_pr_list_becomes_an_error_row_not_a_crash(settings):  # noqa: F811
    _repo(settings.workspace, "AgentFlow")
    seams = SimpleNamespace(gh=lambda *a: None, verify=None, diff=None,
                            directive_status=None)
    rows = pr_pane.collect_prs(settings, seams_for=lambda r: seams,
                               slug_of=lambda r: SLUG)
    assert [r.verdict for r in rows] == ["error"]
    assert "gh pr list failed" in rows[0].detail


# ---- the cheap verdict (the sweep's holds, never the suite) -------------------------

def test_rows_carry_the_sweeps_holds_without_running_the_suite():  # noqa: F811
    seams, _calls, verified = fake_seams(
        [pr(1, draft=True), pr(2, base="release"), pr(3), pr(4), pr(5)],
        views={3: {"comments": [{"body": "needs-robert: a visual change"}]},
               4: {"files": [{"path": "packages/loop/pyproject.toml"}]}})
    rows = [row(seams, p) for p in
            (pr(1, draft=True), pr(2, base="release"), pr(3), pr(4), pr(5))]
    assert [r.verdict for r in rows] == ["held", "held", "held", "held", "unverified"]
    assert rows[0].detail == "draft" and "release" in rows[1].detail
    assert "needs-robert" in rows[2].detail and "dependencies" in rows[3].detail
    assert verified == []                              # never on the ambient pass


def test_verify_row_runs_the_suite_once_on_demand():
    seams, _calls, verified = fake_seams([pr(7)])
    r = row(seams, pr(7))
    assert r.verdict == "unverified" and verified == []
    outcome, rep = pr_pane.verify_row(r)
    assert outcome.action == "mergeable" and verified == ["b7"] and rep is not None
    done = replace(r, verdict="mergeable", rep=rep)
    assert pr_pane.verify_row(done) == (None, rep)     # a verdicted row is not re-run


def test_verify_row_reports_not_safe_and_a_moved_head():
    seams, _c, _v = fake_seams([pr(1, branch="bad")], verdicts={"bad": False})
    outcome, _rep = pr_pane.verify_row(row(seams, pr(1, branch="bad")))
    assert outcome.action == "not safe" and "2 failed" in outcome.detail
    seams, _c, _v = fake_seams([pr(1)], views={1: {"headRefOid": "b" * 40}})
    outcome, _rep = pr_pane.verify_row(row(seams, pr(1)))
    assert outcome.action == "not safe" and "head moved" in outcome.detail


def test_merge_verdict_keeps_a_fresh_verdict_but_a_new_hold_wins():
    seams, _c, _v = fake_seams([pr(1)])
    verified_row = row(seams, pr(1), verified=True)
    assert verified_row.verdict == "mergeable"
    fresh = row(seams, pr(1))
    assert pr_pane.merge_verdict(fresh, verified_row) is verified_row
    pushed_seams, _c2, _v2 = fake_seams([pr(1)], views={1: {"headRefOid": "c" * 40}})
    pushed = row(pushed_seams, pr(1, head="c" * 40))
    assert pushed.head == "c" * 40                       # a push shows up in the view
    assert pr_pane.merge_verdict(pushed, verified_row) is pushed
    held = row(seams, pr(1, draft=True))
    assert pr_pane.merge_verdict(held, verified_row) is held
    merged = replace(verified_row, verdict="merged")   # a merged PR is never re-offered
    assert pr_pane.merge_verdict(fresh, merged) is merged
    assert pr_pane.merge_verdict(verified_row, merged) is merged


# ---- labels ------------------------------------------------------------------------

def test_labels_match_the_sweeps_vocabulary():
    seams, _c, _v = fake_seams([pr(1)])
    unverified = row(seams, pr(1))
    assert pr_pane.verdict_text(unverified) == "not verified yet (press enter)"
    merged = row(seams, pr(1), verified=True)
    assert pr_pane.verdict_text(merged) == f"✓ verified {H[:7]}"
    unsafe = replace(merged, verdict="not safe", detail="2 failed")
    assert pr_pane.verdict_text(unsafe) == "NOT SAFE: 2 failed"
    held = row(seams, pr(2, draft=True))
    assert pr_pane.verdict_text(held) == "held: draft"
    assert "AgentFlow #2 PR 2" in pr_pane.pr_label(held)


# ---- merge and send-back, through merge_ready's functions ----------------------------

def test_merge_row_posts_the_line_then_merges_pinned_to_the_verified_head():
    seams, calls, _v = fake_seams([pr(9)])
    out = pr_pane.merge_row(row(seams, pr(9), verified=True))
    assert out.action == "merged"
    comment, merge = acted(calls, "comment")[0], acted(calls, "merge")[0]
    assert calls.index(comment) < calls.index(merge)
    assert "safe-merge: verified" in comment[comment.index("--body") + 1]
    assert merge[merge.index("--match-head-commit") + 1] == H and "--merge" in merge


def test_merge_row_refuses_where_the_sweep_would_without_a_single_gh_call():
    seams, calls, verified = fake_seams([pr(1, draft=True), pr(2)])
    held = row(seams, pr(1, draft=True))
    unverified = row(seams, pr(2))
    for r in (held, unverified):
        out = pr_pane.merge_row(r)
        assert out.action == "held", (r.verdict, out)
    assert acted(calls, "comment") == [] and acted(calls, "merge") == []
    assert verified == []                              # merging never verifies for you


def test_send_back_posts_one_comment_through_the_same_gh_seam():
    seams, calls, _v = fake_seams([pr(9)])
    out = pr_pane.send_back_row(row(seams, pr(9)), "needs a test")
    assert out.action == "sent back"
    comments = acted(calls, "comment")
    assert len(comments) == 1 and "needs a test" in comments[0][comments[0].index("--body") + 1]
    assert acted(calls, "merge") == []                 # a comment, never a status change


def test_diff_text_reads_the_seams_diff():
    seams, _c, _v = fake_seams([pr(9)], diffs={9: "diff --git a/x b/x\n+hi\n"})
    assert "+hi" in pr_pane.diff_text(row(seams, pr(9)))


# ---- the wired pane ------------------------------------------------------------------

def test_the_pane_lists_rows_and_enter_opens_the_diff_and_verifies(settings):  # noqa: F811
    seams, _calls, verified = fake_seams([pr(7)], diffs={7: "diff --git a/x b/x\n+hi\n"})
    rows = (row(seams, pr(7)),)
    app = make_app(settings, rows)

    async def _go():
        async with app.run_test(size=(160, 48)) as pilot:
            await pilot.pause()
            prs = app.query_one("#prs", OptionList)
            labels = [str(o.prompt) for o in prs.options]
            assert "AgentFlow #7 PR 7" in labels[0]
            assert "not verified yet" in labels[0]
            prs.focus()
            await pilot.press("enter")
            await pilot.pause()
            diff = app.query_one("#diff", Log)
            assert any("+hi" in str(l) for l in diff.lines)
            assert app.focused is diff                     # the diff scrolls under focus
            assert verified == ["b7"]                      # the lazy verify ran once
            labels = [str(o.prompt) for o in prs.options]
            assert "✓ verified" in labels[0]

    asyncio.run(_go())


def test_enter_on_a_held_row_shows_the_diff_but_never_verifies(settings):  # noqa: F811
    seams, _calls, verified = fake_seams([pr(3, draft=True)],
                                       diffs={3: "diff --git a/x b/x\n-draft\n"})
    app = make_app(settings, (row(seams, pr(3, draft=True)),))

    async def _go():
        async with app.run_test(size=(160, 48)) as pilot:
            await pilot.pause()
            app.query_one("#prs", OptionList).focus()
            await pilot.press("enter")
            await pilot.pause()
            diff = app.query_one("#diff", Log)
            assert any("-draft" in str(l) for l in diff.lines)
            assert verified == []                          # a held PR never runs the suite
            labels = [str(o.prompt) for o in app.query_one("#prs", OptionList).options]
            assert "held: draft" in labels[0]

    asyncio.run(_go())


def test_m_merges_a_verified_pr_through_the_gate_after_confirm(settings):  # noqa: F811
    seams, calls, _v = fake_seams([pr(9)])
    app = make_app(settings, (row(seams, pr(9), verified=True),))

    async def _go():
        async with app.run_test(size=(160, 48)) as pilot:
            await pilot.pause()
            app.focus_pane(1)
            await pilot.pause()
            await pilot.press("m")
            await pilot.pause()
            assert isinstance(app.screen, watch.ConfirmDialog)
            message = str(app.screen.query_one("#confirm-message").content)
            assert "#9" in message and "safe-merge: verified" in message
            await pilot.press("y")
            await pilot.pause()
            merge_calls = acted(calls, "merge")
            assert len(merge_calls) == 1
            assert merge_calls[0][merge_calls[0].index("--match-head-commit") + 1] == H
            labels = [str(o.prompt) for o in app.query_one("#prs", OptionList).options]
            assert "merged" in labels[0]
            assert "merged" in feed_text(app)

    asyncio.run(_go())


def test_m_refuses_held_and_unverified_rows_with_the_reason_not_a_dialog(settings):  # noqa: F811
    seams, calls, _v = fake_seams([pr(1, draft=True), pr(2)])
    rows = (row(seams, pr(1, draft=True)), row(seams, pr(2)))
    app = make_app(settings, rows)

    async def _go():
        async with app.run_test(size=(160, 48)) as pilot:
            await pilot.pause()
            app.focus_pane(1)
            await pilot.pause()
            await pilot.press("m")                       # row 1 is highlighted: a draft
            await pilot.pause()
            assert not isinstance(app.screen, watch.ConfirmDialog)
            assert "cannot merge: held: draft" in feed_text(app)
            prs = app.query_one("#prs", OptionList)
            prs.highlighted = 1                          # the unverified row
            await pilot.press("m")
            await pilot.pause()
            assert not isinstance(app.screen, watch.ConfirmDialog)
            assert "not verified yet" in feed_text(app)
            assert acted(calls, "merge") == [] and acted(calls, "comment") == []

    asyncio.run(_go())


def test_s_posts_the_send_back_comment_behind_a_confirm(settings):  # noqa: F811
    seams, calls, _v = fake_seams([pr(9)])
    app = make_app(settings, (row(seams, pr(9), verified=True),))

    async def _go():
        async with app.run_test(size=(160, 48)) as pilot:
            await pilot.pause()
            app.focus_pane(1)
            await pilot.pause()
            await pilot.press("s")
            await pilot.pause()
            note = app.query_one("#pr-note")
            assert app.focused is note
            await _type(pilot, "needs a test")
            await pilot.press("enter")
            await pilot.pause()
            assert isinstance(app.screen, watch.ConfirmDialog)
            assert "needs a test" in str(
                app.screen.query_one("#confirm-message").content)
            await pilot.press("y")
            await pilot.pause()
            comments = acted(calls, "comment")
            assert len(comments) == 1
            body = comments[0][comments[0].index("--body") + 1]
            assert "send-back: needs a test" in body
            assert acted(calls, "merge") == []
            assert "sent back" in feed_text(app)

    asyncio.run(_go())


def test_x_cancels_a_pending_send_back_note(settings):  # noqa: F811
    seams, calls, _v = fake_seams([pr(9)])
    app = make_app(settings, (row(seams, pr(9)),))

    async def _go():
        async with app.run_test(size=(160, 48)) as pilot:
            await pilot.pause()
            app.focus_pane(1)
            await pilot.pause()
            await pilot.press("s")
            await pilot.pause()
            assert app.query("#pr-note")
            await pilot.press("escape")
            await pilot.pause()
            assert not app.query("#pr-note")
            assert acted(calls, "comment") == []

    asyncio.run(_go())


def test_the_pr_jump_opens_the_named_row(settings):  # noqa: F811
    seams, _calls, verified = fake_seams([pr(5), pr(9)],
                                       diffs={9: "diff --git a/y b/y\n+nine\n"})
    app = make_app(settings, (row(seams, pr(5)), row(seams, pr(9))))

    async def _go():
        async with app.run_test(size=(160, 48)) as pilot:
            await pilot.pause()
            await pilot.press(":")
            await _type(pilot, ":pr 9")
            await pilot.press("enter")
            await pilot.pause()
            assert app._pr_open == f"{SLUG}#9"
            diff = app.query_one("#diff", Log)
            assert any("+nine" in str(l) for l in diff.lines)
            assert verified == ["b9"]

    asyncio.run(_go())


def test_identical_rows_do_not_repaint(settings):  # noqa: F811
    seams, _calls, _v = fake_seams([pr(9)])
    app = make_app(settings, (row(seams, pr(9)),))

    async def _go():
        async with app.run_test(size=(160, 48)) as pilot:
            await pilot.pause()
            prs = app.query_one("#prs", OptionList)
            before = tuple(prs.options)
            app.refresh_data()
            await pilot.pause()
            assert tuple(prs.options) == before            # no clear()+rebuild on a quiet tick

    asyncio.run(_go())
