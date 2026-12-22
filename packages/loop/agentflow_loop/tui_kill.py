"""The runs pane's `k` kill key, split out of tui_workspace.py (the 600-line
architecture ratchet).

A mixin for WatchApp: one ConfirmDialog, then the same autosave, terminate,
audit sequence the sweep runs - agentflow_loop.kill.manual_kill over the
install's real deps. The app supplies `_snap`, `_selected_key`, `_threaded`,
`_kill` (tests inject it), `_console_say` and `refresh_data`.
"""

from __future__ import annotations

from functools import partial


class KillActions:
    # ---- the runs pane's kill key (phase 2: one row, one confirm, the sweep's kill) ----------

    def action_kill_run(self) -> None:
        """`k` on #runs — a live, In progress run gets the one ConfirmDialog; a dead
        run or a directive that already moved on gets an explanation instead."""
        from agentflow_loop.tui_workspace import ConfirmDialog
        row = next((r for r in self._snap.runs if r.key == self._selected_key), None)
        if row is None:
            self._console_say("k", "no run highlighted to kill")
            return
        if row.state == "dead":
            self._console_say("k", f"{row.title}: pid {row.pid or '?'} is already "
                                   "dead - there is nothing to kill")
            return
        if row.directive_status != "In progress":
            status = row.directive_status or "unreadable"
            self._console_say("k", f"{row.title}: the directive is {status}, not "
                                   "In progress - the sweep's own tiers retire a "
                                   "moved-on run")
            return
        message = (f"Kill {row.title}?\n{row.agent} · pid {row.pid}\n"
                   "autosaves the worktree first, ends the process tree, "
                   "marks the directive Blocked")
        self.push_screen(ConfirmDialog(message), partial(self._confirmed_kill, row))

    def action_explain_kill(self) -> None:
        """`k` anywhere else in pane 1 — the kill key lives on the list itself."""
        self._console_say("k", "k kills the highlighted run - focus the runs "
                               "list itself first")

    def _confirmed_kill(self, row, ok: bool) -> None:
        """The dialog's answer: yes runs the kill off the UI thread; no does nothing."""
        if not ok:
            return
        work = lambda: self.call_from_thread(                       # noqa: E731
            self._after_kill, self._do_kill(row))
        if self._threaded:
            self.run_worker(work, thread=True, exclusive=False)
        else:
            self._after_kill(self._do_kill(row))

    def _do_kill(self, row) -> str:
        """The confirmed kill — kill.manual_kill over the install's real deps,
        built the way tick.run builds them (deps.default(settings, None));
        tests inject self._kill instead."""
        repo, _, file = row.key.partition("/")
        try:
            pid = int(row.pid)
        except (TypeError, ValueError):
            pid = 0
        run = {"repo": repo, "file": file, "agent": row.agent, "pid": pid,
               "started": row.started, "log": row.log,
               "proc_started": row.proc_started}
        do = self._kill
        if do is None:
            from agentflow_loop import deps as deps_mod, kill as kill_mod
            deps = deps_mod.default(self.settings, None)
            do = lambda r: kill_mod.manual_kill(self.settings, deps, r)  # noqa: E731
        try:
            return str(do(run))
        except Exception as exc:                                        # noqa: BLE001
            return f"{repo}/{file}: kill failed ({exc})"

    def _after_kill(self, line: str) -> None:
        """The kill's outcome at the top of the feed, then the same refresh ctrl+r
        runs — the row's new state shows this cycle, not up to 5 s from now."""
        self._console_say("k", line)
        self.refresh_data()
