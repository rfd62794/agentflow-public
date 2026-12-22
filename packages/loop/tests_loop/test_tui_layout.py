"""TUI workspace phase 1: four panes side by side; below 100 columns they stack."""

import asyncio

from agentflow_loop import watch
from agentflow_loop.tui_command import CommandLine
from tests_loop.test_watch import _alive, fleet, settings  # noqa: F401  (fixtures)

PANES = ("#pane-runs", "#pane-pr", "#pane-chat", "#pane-queue")
WIDGETS = ("#runs", "#detail", "#prs", "#diff", "#feed", "#command",
           "#decisions", "#queue", "#intro")


def layout_at(cfg, size):
    app = watch.WatchApp(cfg, pid_alive=_alive(111), threaded=False,
                         command=CommandLine(handle=lambda t: "", classify=lambda t: ("status", "")),
                         intro=lambda s: "I am test-install.", mail=lambda since: [],
                         prs=lambda s: ())
    seen = {}

    async def _go():
        async with app.run_test(size=size) as pilot:
            await pilot.pause()
            seen["narrow"] = app.query_one("#zones").has_class("narrow")
            for pane in PANES + WIDGETS:
                region = app.query_one(pane).region
                seen[pane] = (region.width, region.height, region.x, region.y)

    asyncio.run(_go())
    return seen


def test_wide_is_four_panes_side_by_side_with_every_widget_visible(settings, fleet):  # noqa: F811
    got = layout_at(settings, (160, 48))
    assert got["narrow"] is False
    for pane in PANES + WIDGETS:
        assert got[pane][0] > 0 and got[pane][1] > 0, pane
    xs = [got[p][2] for p in PANES]
    assert all(x2 > x1 for x1, x2 in zip(xs, xs[1:]))      # left to right: runs, pr, chat, queue
    assert got["#pane-chat"][0] > got["#pane-runs"][0]     # the centre pane is the widest
    assert got["#detail"][3] > got["#runs"][3]             # the session tail folds under runs
    assert got["#detail"][2] == got["#runs"][2]            # ... sharing pane 1's column
    assert got["#command"][3] > got["#feed"][3]            # the command line sits under the feed
    assert got["#queue"][3] > got["#decisions"][3]         # the tree sits under needs-you
    assert got["#diff"][3] > got["#prs"][3]                # the diff folds under the PR list


def test_narrow_stacks_the_panes_in_the_same_order(settings, fleet):  # noqa: F811
    got = layout_at(settings, (90, 48))
    assert got["narrow"] is True
    for pane in PANES + WIDGETS:
        assert got[pane][0] > 0 and got[pane][1] > 0, pane
    ys = [got[p][3] for p in PANES]
    assert all(y2 > y1 for y1, y2 in zip(ys, ys[1:]))      # top to bottom: runs, pr, chat, queue
    assert got["#pane-pr"][2] == got["#pane-runs"][2]      # one column: same left edge
    assert got["#pane-queue"][2] == got["#pane-chat"][2]
