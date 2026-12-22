"""The PR/diff pane's rendering half, split out of watch.py (the 600-line ratchet).

A mixin for WatchApp: it fetches the open PRs off the UI thread, repaints the
#prs list only when rows change, and shows a PR's diff in #diff. Data and
actions live in agentflow_loop.pr_pane; WatchApp supplies `settings`,
`_threaded`, `_collect_prs` and the `_pr_*` state in its __init__.
"""

from __future__ import annotations

from textual.css.query import NoMatches
from textual.widgets import Log, OptionList
from textual.widgets.option_list import Option

from agentflow_loop import pr_pane


class PRRender:
    def _refresh_prs(self) -> None:
        """The gh calls behind the PR list, off the UI thread when threaded;
        one fetch per refresh tick, repainted only when rows change."""
        if self._threaded:
            self.run_worker(self._pr_fetch, thread=True, exclusive=True, group="prs")
        else:
            self._pr_fetch()

    def _pr_fetch(self) -> None:
        try:
            rows = tuple(self._collect_prs(self.settings))
        except Exception as exc:                                         # noqa: BLE001
            rows = (pr_pane.error_row("", f"collect failed: {exc}"),)
        if self._threaded:
            self.call_from_thread(self._render_prs, rows)
        else:
            self._render_prs(rows)

    def _render_prs(self, rows: tuple) -> None:
        """Rebuild the PR options only when membership or a verdict changed —
        the same diff-before-repaint rule _render_runs follows. A verified
        verdict survives the refresh while the PR's head is unchanged."""
        try:
            widget = self.query_one("#prs", OptionList)
        except NoMatches:
            return       # a refresh raced compose; the next tick repaints
        merged = [pr_pane.merge_verdict(r, self._pr_verdicts.get(r.key)) for r in rows]
        self._pr_rows = {r.key: r for r in merged}
        tokens = [f"{r.key} {r.verdict} {r.detail}" for r in merged]
        if tokens != self._rendered_pr_keys:
            self._rendered_pr_keys = tokens
            widget.clear_options()
            if merged:
                widget.add_options(Option(pr_pane.pr_label(r), id=r.key) for r in merged)
            else:
                widget.add_option(Option("no open PRs", id=pr_pane.EMPTY_PRS,
                                         disabled=True))
        keys = [r.key for r in merged]
        if self._pr_highlight not in keys:
            self._pr_highlight = keys[0] if keys else None
        if self._pr_highlight is not None and self._pr_highlight in keys:
            index = keys.index(self._pr_highlight)
            if widget.highlighted != index:
                widget.highlighted = index

    def _render_diff(self, row, diff: str) -> None:
        try:
            widget = self.query_one("#diff", Log)
        except NoMatches:
            return       # same compose race as _render_prs
        widget.clear()
        widget.write_lines(diff.splitlines() or ["(empty diff)"])
