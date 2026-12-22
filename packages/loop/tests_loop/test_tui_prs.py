"""TUI_PR_Render (tui_prs.py): the PR pane's rendering half - fetch dispatch,
diff-before-repaint, highlight tracking and the compose-race early returns.

A stub host drives the mixin so the threaded path (run_worker/call_from_thread)
and the NoMatches races are deterministic; the wired-app halves of the happy
path live in test_pr_pane.py, and two tests here prove the collect-failure and
empty-list paths land on a real OptionList.
"""

import asyncio
from dataclasses import replace
from types import SimpleNamespace

from textual.css.query import NoMatches
from textual.widgets import OptionList

from agentflow_loop import pr_pane, tui_prs, watch
from agentflow_loop.tui_command import CommandLine
from tests_loop.test_pr_pane import fake_seams, make_app, pr, row
from tests_loop.test_watch import settings  # noqa: F401  (fixture)


class _FakeList:
    """Just enough OptionList for the mixin: the options it holds, the
    highlighted index, and a clear count proving repaint-or-not."""

    def __init__(self) -> None:
        self.options: list = []
        self.highlighted: int | None = None
        self.clears = 0

    def clear_options(self) -> None:
        self.clears += 1
        self.options.clear()

    def add_options(self, options) -> None:
        self.options.extend(options)

    def add_option(self, option) -> None:
        self.options.append(option)


class _FakeLog:
    """Just enough Log for _render_diff: cleared lines and a clear count."""

    def __init__(self) -> None:
        self.lines: list[str] = []
        self.clears = 0

    def clear(self) -> None:
        self.clears += 1
        self.lines.clear()

    def write_lines(self, lines) -> None:
        self.lines.extend(lines)


class _Host(tui_prs.PRRender):
    """PRRender's WatchApp surface as a stub: the _pr_* state WatchApp's
    __init__ supplies, query_one over a widget map (missing -> NoMatches, the
    compose race), and run_worker/call_from_thread that record then run
    inline so the threaded path is observable without real threads."""

    def __init__(self, *, threaded: bool, rows: tuple = (),
                 widgets: dict | None = None, collect=None) -> None:
        self._threaded = threaded
        self.settings = SimpleNamespace(name="test-install")
        self._collect_prs = collect or (lambda s: rows)
        self._pr_rows: dict[str, pr_pane.PrRow] = {}
        self._pr_verdicts: dict[str, pr_pane.PrRow] = {}
        self._rendered_pr_keys: list[str] = []
        self._pr_highlight: str | None = None
        self._widgets = widgets or {}
        self.workers: list[tuple] = []
        self.thread_calls: list[tuple] = []

    def run_worker(self, work, **kw):
        self.workers.append((work, kw))
        return work()

    def call_from_thread(self, fn, *args):
        self.thread_calls.append((fn, args))
        return fn(*args)

    def query_one(self, selector, cls=None):
        widget = self._widgets.get(selector)
        if widget is None:
            raise NoMatches(selector)
        return widget


# ---- the fetch: dispatch and the collect failure -------------------------------

def test_a_threaded_refresh_sends_the_fetch_to_a_worker_and_paints_back_on_the_ui_thread():
    seams, _c, _v = fake_seams([pr(9)])
    rows = (row(seams, pr(9)),)
    widget = _FakeList()
    host = _Host(threaded=True, rows=rows, widgets={"#prs": widget})
    host._refresh_prs()
    (work, kw), = host.workers
    assert work == host._pr_fetch
    assert kw == {"thread": True, "exclusive": True, "group": "prs"}
    (fn, args), = host.thread_calls
    assert fn == host._render_prs and args == (rows,)
    assert "AgentFlow #9" in str(widget.options[0].prompt)


def test_an_unthreaded_refresh_collects_and_paints_inline():
    seams, _c, _v = fake_seams([pr(9)])
    rows = (row(seams, pr(9)),)
    widget = _FakeList()
    host = _Host(threaded=False, rows=rows, widgets={"#prs": widget})
    host._refresh_prs()
    assert host.workers == [] and host.thread_calls == []
    assert list(host._pr_rows) == [rows[0].key]
    assert "AgentFlow #9" in str(widget.options[0].prompt)


def test_a_collect_failure_becomes_an_error_row_not_a_crash():
    def boom(_settings):
        raise RuntimeError("gh exploded")

    widget = _FakeList()
    host = _Host(threaded=False, collect=boom, widgets={"#prs": widget})
    host._refresh_prs()
    (error,) = tuple(host._pr_rows.values())
    assert error.verdict == "error" and "gh exploded" in error.detail
    assert "error" in str(widget.options[0].prompt)


# ---- _render_prs: the compose race, the placeholder, repaint and highlight ------

def test_render_prs_does_nothing_until_the_pane_is_composed():
    host = _Host(threaded=False)                       # no widgets at all
    host._render_prs((row(fake_seams([pr(9)])[0], pr(9)),))
    assert host._pr_rows == {} and host._rendered_pr_keys == []


def test_empty_rows_paint_the_disabled_placeholder_once_a_listed_pr_closes():
    seams, _c, _v = fake_seams([pr(9)])
    widget = _FakeList()
    host = _Host(threaded=False, widgets={"#prs": widget})
    host._render_prs((row(seams, pr(9)),))             # a PR the pane listed
    host._render_prs(())                               # it merged or closed
    (option,) = widget.options
    assert option.id == pr_pane.EMPTY_PRS and option.disabled
    assert str(option.prompt) == "no open PRs"
    assert host._pr_highlight is None


def test_the_first_empty_render_is_a_no_op_against_the_empty_initial_state():
    """tokens == [] equals the initial _rendered_pr_keys == [], so the "no open
    PRs" placeholder only appears after a listed PR set empties - unlike
    _render_runs, whose _EMPTY_RUNS sentinel makes even the first empty render
    repaint. Recorded as the behaviour the code has, not what it suggests."""
    widget = _FakeList()
    host = _Host(threaded=False, widgets={"#prs": widget})
    host._render_prs(())
    assert widget.options == [] and widget.clears == 0


def test_rows_repaint_only_when_a_key_verdict_or_detail_changes():
    seams, _c, _v = fake_seams([pr(9)])
    rows = (row(seams, pr(9)),)
    widget = _FakeList()
    host = _Host(threaded=False, widgets={"#prs": widget})
    host._render_prs(rows)
    first = list(widget.options)
    host._render_prs(rows)                             # the same tick again
    assert widget.clears == 1
    assert widget.options == first                     # no clear()+rebuild
    host._render_prs((replace(rows[0], verdict="mergeable"),))
    assert widget.clears == 2                          # a verdict change repaints


def test_a_cached_verdict_survives_the_refresh_while_the_head_is_unchanged():
    seams, _c, _v = fake_seams([pr(9)])
    verified = row(seams, pr(9), verified=True)
    fresh = row(seams, pr(9))
    host = _Host(threaded=False, widgets={"#prs": _FakeList()})
    host._pr_verdicts[verified.key] = verified
    host._render_prs((fresh,))
    assert host._pr_rows[fresh.key] is verified


def test_the_highlight_follows_its_row_then_falls_back_to_the_first():
    seams, _c, _v = fake_seams([pr(5), pr(9)])
    r5, r9 = row(seams, pr(5)), row(seams, pr(9))
    widget = _FakeList()
    host = _Host(threaded=False, widgets={"#prs": widget})
    host._render_prs((r5, r9))
    assert host._pr_highlight == r5.key and widget.highlighted == 0
    host._pr_highlight = r9.key                        # the reader moved down
    host._render_prs((r9, r5))                         # a refresh reordered the list
    assert host._pr_highlight == r9.key and widget.highlighted == 0
    host._render_prs((r5,))                            # row 9 closed
    assert host._pr_highlight == r5.key and widget.highlighted == 0


# ---- _render_diff ----------------------------------------------------------------

def test_render_diff_writes_the_lines_or_the_empty_placeholder():
    log = _FakeLog()
    host = _Host(threaded=False, widgets={"#diff": log})
    host._render_diff(None, "one\ntwo\n")
    assert log.lines == ["one", "two"] and log.clears == 1
    host._render_diff(None, "")
    assert log.lines == ["(empty diff)"] and log.clears == 2


def test_render_diff_too_waits_for_the_pane_to_be_composed():
    host = _Host(threaded=False)                       # no #diff widget
    host._render_diff(None, "one\ntwo")                # the race: a quiet return


# ---- the same paths on a real OptionList ------------------------------------------

def test_a_collect_failure_lands_in_the_pane_as_an_error_row(settings):  # noqa: F811
    def boom(_settings):
        raise RuntimeError("gh exploded")

    cl = CommandLine(handle=lambda t: "", classify=lambda t: ("status", ""))
    app = watch.WatchApp(settings, command=cl, threaded=False, prs=boom,
                         pid_alive=lambda *a: False,
                         intro=lambda s: "I am test-install.",
                         mail=lambda since: [], refresh_seconds=9999.0)

    async def _go():
        async with app.run_test(size=(160, 48)) as pilot:
            await pilot.pause()
            labels = [str(o.prompt) for o in
                      app.query_one("#prs", OptionList).options]
            assert len(labels) == 1
            assert "error" in labels[0] and "gh exploded" in labels[0]

    asyncio.run(_go())


def test_the_pane_shows_no_open_prs_once_the_last_listed_pr_closes(settings):  # noqa: F811
    seams, _c, _v = fake_seams([pr(9)])
    app = make_app(settings, (row(seams, pr(9)),))

    async def _go():
        async with app.run_test(size=(160, 48)) as pilot:
            await pilot.pause()
            assert len(app.query_one("#prs", OptionList).options) == 1
            app._collect_prs = lambda s: ()            # the next tick lists none
            app.refresh_data()
            await pilot.pause()
            (option,) = app.query_one("#prs", OptionList).options
            assert option.id == pr_pane.EMPTY_PRS and option.disabled
            assert str(option.prompt) == "no open PRs"

    asyncio.run(_go())
