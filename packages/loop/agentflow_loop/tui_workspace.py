"""The workspace layer for `agentflow watch` — panes, screens, palette, keymap.

Split out of watch.py so the app module stays under the 600-line architecture ratchet
(`test_architecture.py::test_no_new_oversized_files`). Everything here is re-exported
from watch.py, so callers keep using `watch.<name>`.

- the four `Pane` containers and the lists/inputs that live inside them
- the modal screens (`HelpScreen`, `ConfirmDialog`) and the key tables they render
- `WatchCommands`, the ctrl+p command-palette provider
- `WorkspaceNav`, the mixin carrying WatchApp's interaction handlers: the pane
  layout, the tab/1-4/`:` jumps, the command line, the `/` filter, row selection,
  and the palette's command list

Nothing in this module reads state or imports watch.py — the mixin reaches the app's
data and render methods through `self` at run time.
"""

from __future__ import annotations

from functools import partial

from textual.app import ComposeResult
from textual.binding import Binding
from textual.command import DiscoveryHit, Hit, Hits, Provider
from textual.containers import Horizontal, Vertical
from textual.css.query import NoMatches
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Log, OptionList, Static

#: Bounds on the per-refresh rebuilds, not on what the data means.
FEED_LIMIT = 200

#: Option id for the one disabled row the runs list shows when there are no runs.
_EMPTY_RUNS = "__empty__"
#: Option id for the disabled row a filtered list shows when nothing matches.
_NO_MATCH = "__nomatch__"

#: The four panes, in tab order (pane 1 is leftmost). Later directives key off these ids.
PANES = ("pane-runs", "pane-pr", "pane-chat", "pane-queue")
#: Where focus lands inside each pane.
PANE_FOCUS = {"pane-runs": "#runs", "pane-pr": "#prs",
              "pane-chat": "#command", "pane-queue": "#decisions"}
PANE_TITLES = {"pane-runs": "RUNS (1)", "pane-pr": "PR / DIFF (2)",
               "pane-chat": "OVERSEER CHAT (3)", "pane-queue": "NEEDS YOU + QUEUE (4)"}
#: The `:` jump names — the reply for an unknown target lists exactly these.
JUMP_NAMES = {"runs": "pane-runs", "pr": "pane-pr", "chat": "pane-chat",
              "queue": "pane-queue"}

#: B4 - keys are sugar, never a second path: each types a command into the command line.
KEYS = {"a": "approve", "d": "done", "r": "requeue", "question_mark": "?"}
#: How the decision row keys read in the footer and the help modal.
KEY_LABELS = {"a": "approve", "d": "done", "r": "requeue", "question_mark": "why"}


def key_command(key: str, n: int) -> str | None:
    """The command a row key types: `a` on row 5 -> `approve 5`; None for any other key."""
    verb = KEYS.get(key)
    return f"{verb} {n}" if verb else None


class CommandInput(Input):
    """The command line: enter submits (WatchApp handles it), up/down walk the history."""

    BINDINGS = [Binding("enter", "submit", "send"),
                Binding("up", "older", "history", key_display="↑↓"),
                Binding("down", "newer", show=False),
                Binding("escape", "leave", show=False)]
    _back = 0

    def action_older(self) -> None:
        self._walk(+1)

    def action_newer(self) -> None:
        self._walk(-1)

    def action_leave(self) -> None:
        self.app.set_focus(None)

    def _walk(self, step: int) -> None:
        command = getattr(self.app, "_command", None)
        if command is None:
            return
        self._back = max(0, min(len(command.history), self._back + step))
        self.value = command.recall(self._back) if self._back else ""
        self.cursor_position = len(self.value)


class FilterInput(Input):
    """The `/` inline filter: typed text narrows the pane's OptionList, escape restores it."""

    BINDINGS = [Binding("escape", "app.close_filter", show=False)]

    def on_mount(self) -> None:
        self.focus()


class WorkersList(OptionList):
    """#workers — the hidden workers' rows; enter (or `o`) opens the event log."""

    BINDINGS = [Binding("enter", "select", "open")]


class RunsList(OptionList):
    """#runs — enter opens the highlighted run's session tail, k asks to kill it.

    `k` lives on the list itself, not the pane: it fires only while the list has
    focus, so pressing it over the session tail (#detail) never opens a kill.
    """

    BINDINGS = [Binding("enter", "select", "open"),
                Binding("k", "app.kill_run", "kill run")]


class PRList(OptionList):
    """#prs — enter opens the highlighted PR's diff and runs the lazy verify."""

    BINDINGS = [Binding("enter", "select", "diff + verify")]


class NoteInput(Input):
    """The send-back note (`s` in the PR pane): enter confirms, escape cancels."""

    BINDINGS = [Binding("escape", "app.pr_cancel", show=False)]

    def on_mount(self) -> None:
        self.focus()


class DecisionList(OptionList):
    """The numbered "waiting on you" rows; a/d/r/? type `approve N` etc. and submit it."""

    BINDINGS = [Binding(key, f"row_key('{key}')", KEY_LABELS[key]) for key in KEYS]

    def action_row_key(self, key: str) -> None:
        index = self.highlighted
        rows = getattr(self.app, "_visible_decisions", ())
        if index is None or not (0 <= index < len(rows)):
            return
        line = key_command(key, rows[index].n)
        if line:
            self.app.submit_command(line)


class Pane(Vertical, can_focus=True):
    """One of the four workspace panes — the four stops of the tab cycle."""


class RunsPane(Pane):
    """Pane 1: the runs list over the selected run's session tail."""

    # `k` on the pane (not the list) — the session tail or the frame focused —
    # only explains where the key lives; the real kill binding is on RunsList.
    BINDINGS = [Binding("k", "app.explain_kill", "kill (focus the list)"),
                Binding("slash", "app.filter_rows", "filter", key_display="/")]


class PRPane(Pane):
    """Pane 2: the open-PR list (#prs) over the highlighted PR's diff (#diff).
    The actions live in agentflow_loop.pr_pane.PRNav, mixed into WatchApp."""

    BINDINGS = [Binding("m", "app.pr_merge", "merge"),
                Binding("s", "app.pr_send_back", "send back"),
                Binding("x", "app.pr_cancel", "cancel")]


class ChatPane(Pane):
    """Pane 3: the transcript (#feed) and the command line (#command)."""

    # `/` while the feed is focused gets the "nothing to filter" note; the command
    # line itself swallows the key as text before any binding sees it.
    BINDINGS = [Binding("slash", "app.filter_rows", show=False, key_display="/")]


class QueuePane(Pane):
    """Pane 4: needs-you decisions over the queue tree — same row keys as #decisions."""

    BINDINGS = [Binding(key, f"decision_key('{key}')", KEY_LABELS[key]) for key in KEYS] + \
        [Binding("slash", "app.filter_rows", "filter", key_display="/")]

    def action_decision_key(self, key: str) -> None:
        """The same sugar as a decision row key, for when the queue tree has focus."""
        self.query_one("#decisions", DecisionList).action_row_key(key)


class ConfirmDialog(ModalScreen[bool]):
    """The one yes/no gate — TUI_Runs_Pane and TUI_PR_Pane wire it to kill/merge/send-back.

    push_screen(ConfirmDialog(message), callback) — the callback gets True for yes and
    False for no (or escape). Nothing in this phase calls it yet.
    """

    BINDINGS = [Binding("y", "dismiss(True)", "yes"),
                Binding("n", "dismiss(False)", "no"),
                Binding("escape", "dismiss(False)", show=False)]

    def __init__(self, message: str) -> None:
        super().__init__()
        self._message = message

    def compose(self) -> ComposeResult:
        with Vertical(id="confirm"):
            yield Static(self._message, id="confirm-message")
            with Horizontal(id="confirm-buttons"):
                yield Button("No", id="confirm-no")
                yield Button("Yes", id="confirm-yes", variant="error")

    def on_mount(self) -> None:
        # The safe answer is the default: enter lands on No, yes takes a deliberate y.
        self.query_one("#confirm-no", Button).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "confirm-yes")


#: The key map `?` shows for each pane — the target keymap, with the not-yet-built
#: verbs marked (pane content lands in TUI_Runs_Pane / TUI_PR_Pane / TUI_Overseer_Chat).
HELP_KEYS = {
    "pane-runs": [("enter", "open the highlighted run's session tail"),
                  ("o", "open the highlighted worker's event log"),
                  ("k", "kill the highlighted run — asks first, autosaves first"),
                  ("/", "filter the run rows"),
                  ("↑↓", "move the highlight")],
    "pane-pr": [("enter", "open the diff; run the lazy suite verdict"),
                ("m", "merge — merge_ready's own gate, behind a confirm"),
                ("s", "send back — a comment, never a status change"),
                ("x", "cancel the pending send-back note"),
                (":pr <n>", "jump to a PR number")],
    "pane-chat": [("enter", "send the line to the chat router"),
                  ("↑↓", "walk the command history"),
                  ("escape", "leave the command line"),
                  ("ask+ <text>", "ask with the escalate model")],
    "pane-queue": [("a", "approve the highlighted decision"),
                   ("d", "mark the highlighted decision done"),
                   ("r", "requeue the highlighted decision"),
                   ("?", "why — on a decision row this types '? N'"),
                   ("enter/space", "expand a queue group (the tree)")],
}
HELP_GLOBAL = [("ctrl+p", "command palette"), (":", "command line — :runs :pr <n> :chat :queue"),
               ("/", "filter the focused list"), ("tab / shift+tab", "cycle the four panes"),
               ("1-4", "jump to a pane"), ("ctrl+r", "refresh now"), ("q", "quit")]


class HelpScreen(ModalScreen[None]):
    """`?` — the focused pane's keys plus the global ones."""

    BINDINGS = [Binding("escape", "dismiss", show=False),
                Binding("question_mark", "dismiss", show=False),
                Binding("q", "dismiss", show=False)]

    def __init__(self, pane: str | None) -> None:
        super().__init__()
        self._pane = pane

    def compose(self) -> ComposeResult:
        lines = []
        if self._pane is None:
            lines.append("keys — focus a pane for its own")
        else:
            lines.append(f"keys — {PANE_TITLES.get(self._pane, self._pane)}")
            lines += [f"  {key:<16} {what}" for key, what in HELP_KEYS.get(self._pane, [])]
        lines.append("")
        lines += [f"  {key:<16} {what}" for key, what in HELP_GLOBAL]
        with Vertical(id="help"):
            yield Static("\n".join(lines), id="help-body")


class WatchCommands(Provider):
    """The `ctrl+p` palette: pane jumps, refresh, quit, the decision verbs, the filter."""

    async def search(self, query: str) -> Hits:
        matcher = self.matcher(query)
        for name, command, help_text in self.app._palette_commands():
            score = matcher.match(name)
            if score:
                yield Hit(score, matcher.highlight(name), command, help=help_text)

    async def discover(self) -> Hits:
        for name, command, help_text in self.app._palette_commands():
            yield DiscoveryHit(name, command, help=help_text)


class WorkspaceNav:
    """WatchApp's interaction layer, mixed in ahead of App.

    Everything a key press, a `:` line, the `/` filter or the palette drives —
    plus the pane layout they navigate. The app's data (`_snap`, `_console`,
    `_filter_text`, `_visible_decisions`, `_jump_pr_number`) is initialised in
    WatchApp.__init__; the app's render methods (`_render_runs` and friends)
    stay on WatchApp. `super()` still lands on App through WatchApp's MRO.
    """

    # ---- the layout (phase B4) --------------------------------------------------------------

    NARROW = 100          # below this many columns the four panes stack instead of splitting

    def on_resize(self, event) -> None:
        self._fit(event.size.width)

    def _fit(self, width: int) -> None:
        """Four panes side by side (chat 2 : the rest 1) at normal widths; below NARROW they
        stack vertically in the same left-to-right order so every pane keeps a usable width."""
        self.query_one("#zones").set_class(width < self.NARROW, "narrow")

    # ---- pane focus: the four-stop tab cycle and the 1-4 / `:` jumps ------------------------

    def _pane_index(self) -> int | None:
        """Which pane owns the focused widget (0-3), or None when focus is outside them."""
        focused = self.screen.focused
        if focused is None:
            return None
        for node in focused.ancestors_with_self:
            if getattr(node, "id", "") in PANES:
                return PANES.index(node.id)
        return None

    def focus_pane(self, index: int) -> None:
        """The one door every pane jump takes: tab, 1-4, `:runs`, the palette."""
        self.query_one(PANE_FOCUS[PANES[index]]).focus()
        if PANES[index] == "pane-pr" and self._jump_pr_number is not None:
            number, self._jump_pr_number = self._jump_pr_number, None
            self._open_pr_number(number)

    def action_pane(self, n) -> None:
        self.focus_pane(int(n) - 1)

    def action_focus_next(self) -> None:
        if self.screen.is_modal:                        # a modal keeps its own focus chain
            return super().action_focus_next()
        self.focus_pane(((self._pane_index() or 0) + 1) % len(PANES))

    def action_focus_previous(self) -> None:
        if self.screen.is_modal:
            return super().action_focus_previous()
        self.focus_pane(((self._pane_index() or 0) - 1) % len(PANES))

    # ---- the command line (phase B1) and the `:` jumps --------------------------------------

    def action_command(self) -> None:
        self.query_one("#command", CommandInput).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if getattr(event.input, "id", "") == "pr-note":
            self._send_back_note(event.value)          # the send-back's note line
            return
        if getattr(event.input, "id", "") == "filter":
            self._close_filter(clear=False)            # enter keeps the narrowed rows
            return
        if getattr(event.input, "id", "") != "command":
            return                                     # e.g. the palette's own input
        line = event.value
        box = self.query_one("#command", CommandInput)
        box.value = ""
        box._back = 0
        self.submit_command(line)

    def on_input_changed(self, event: Input.Changed) -> None:
        if getattr(event.input, "id", "") == "filter":
            self._filter_text = event.value
            self._render_filtered()

    def submit_command(self, line: str) -> None:
        """One way in for typed lines and row keys alike (B4: keys are sugar) - except a
        line starting with `:`: that is a pane jump and never reaches the router."""
        if not line.strip():
            return
        if line.lstrip().startswith(":"):
            self._jump(line.strip())
            return
        if self._threaded:
            self.run_worker(lambda: self.call_from_thread(self._show, self._command.submit(line)),
                            thread=True, exclusive=False)
        else:
            self._show(self._command.submit(line))

    def _jump(self, line: str) -> None:
        """`:runs` / `:pr <n>` / `:chat` / `:queue` — the lazygit/k9s colon line."""
        target, _, arg = line[1:].partition(" ")
        target, arg = target.strip().lower(), arg.strip()
        if target == "pr":
            try:
                self._jump_pr_number = int(arg) if arg else None
            except ValueError:
                self._console_say(line, f"'{arg}' is not a number - the jumps are "
                                      ":runs :pr <n> :chat :queue")
                return
        elif target in ("runs", "chat", "queue") and not arg:
            self._jump_pr_number = None
        else:
            self._console_say(line, "no pane for that jump - the four are "
                                    ":runs :pr <n> :chat :queue")
            return
        self.focus_pane(PANES.index(JUMP_NAMES[target]))

    def _console_say(self, line: str, reply: str) -> None:
        """A one-line app answer at the top of the chat pane — refusals are never silent."""
        self._console[:0] = [f"· {line}"] + [f"  {ln}" for ln in reply.splitlines()]
        del self._console[FEED_LIMIT:]
        self._render_feed()

    def _show(self, outcome) -> None:
        """A command's exchange goes to the top of the feed, then the zones refresh at once
        (B5) - the approve you just typed shows its effect without waiting 5 s."""
        mark = "›" if outcome.sent else "·"
        lines = [f"{mark} {outcome.line}"] + [f"  {ln}" for ln in (outcome.reply or "").splitlines()]
        self._console[:0] = lines
        del self._console[FEED_LIMIT:]
        self.refresh_data()

    # ---- the keymap actions the panes advertise ----------------------------------------------

    def action_refresh_now(self) -> None:
        """ctrl+r — the same calls on_mount schedules on the interval, run now."""
        self.refresh_data()
        self._slow_refresh()

    def action_pending(self, what: str) -> None:
        """A key the later pane directives will wire (merge/send-back) — say so."""
        self._console_say(what, "not yet built — see TUI_PR_Pane")

    def action_help(self) -> None:
        index = self._pane_index()
        self.push_screen(HelpScreen(PANES[index] if index is not None else None))

    # ---- the `/` filter (runs and needs-you; not the queue tree) ------------------------------

    def action_filter_rows(self) -> None:
        """`/` — open the inline filter on the focused pane's OptionList."""
        focused = self.screen.focused
        fid = getattr(focused, "id", "")
        index = self._pane_index()
        if fid == "queue":
            self._console_say("/", "the queue tree doesn't filter - / works on runs and needs-you")
        elif index == 0:
            self._open_filter("runs")
        elif index == 3:
            self._open_filter("decisions")
        else:
            self._console_say("/", "nothing to filter here - / works on runs and needs-you")

    def _open_filter(self, target: str) -> None:
        if self._filter_target is not None and self._filter_target != target:
            self._filter_text = ""                    # the old pane's rows come back
            self._render_filtered()
        self._filter_target = target
        old = self.query("#filter")
        pane = self.query_one(f"#pane-{self._pane_for(target)}")
        if old:
            box = old.first()
            if box.parent is pane:
                box.focus()                        # same pane - just reopen the input
                return
            box.remove()
        box = FilterInput(placeholder="/ filter the rows - escape clears", id="filter",
                          value=self._filter_text)
        pane.mount(box)                            # FilterInput focuses itself on mount

    @staticmethod
    def _pane_for(target: str) -> str:
        return "runs" if target == "runs" else "queue"

    def _render_filtered(self) -> None:
        if self._filter_target == "decisions":
            self._render_decisions(self._snap.decisions)
        else:
            self._render_runs(self._snap.runs)

    def action_close_filter(self) -> None:
        self._close_filter(clear=True)

    def _close_filter(self, clear: bool) -> None:
        """escape clears and restores every row; enter keeps the narrowed rows."""
        target = self._filter_target
        boxes = self.query("#filter")
        if boxes:
            boxes.first().remove()
        if clear:
            self._filter_text = ""
            self._filter_target = None
        if target == "decisions":
            self._render_decisions(self._snap.decisions)
            self.query_one("#decisions", OptionList).focus()
        elif target == "runs":
            self._render_runs(self._snap.runs)
            self.query_one("#runs", OptionList).focus()

    # ---- the option list (runs) ---------------------------------------------------------------

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        """enter on a run opens its session tail; enter on a worker its event log;
        enter on a PR opens its diff."""
        if event.option_list.id == "workers" and event.option.id not in (None, "__none__",
                                                                       _NO_MATCH):
            self._worker_key = str(event.option.id)
            self.action_open_log()
            return
        if event.option_list.id == "prs":
            self._open_pr(str(event.option.id))
            return
        if event.option_list.id == "runs" and event.option.id not in (None, _EMPTY_RUNS,
                                                                    _NO_MATCH):
            self._selected_key = str(event.option.id)
            self._detail = ("run", self._selected_key)
            self._render_detail()
            self.query_one("#detail", Log).focus()

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if event.option_list.id == "workers":
            if event.option is not None and event.option.id not in (None, "__none__",
                                                                    _NO_MATCH):
                self._worker_key = str(event.option.id)
                return
        if event.option_list.id == "prs":
            if event.option is not None and event.option.id is not None:
                self._pr_highlight = str(event.option.id)
                return
        if event.option_list.id != "runs":
            return                      # the decisions pane's highlight is not a run selection
        option = event.option
        if option is not None and option.id not in (None, _EMPTY_RUNS, _NO_MATCH):
            self._selected_key = str(option.id)
            self._detail = ("run", self._selected_key)
            self._render_detail()

    def action_open_log(self) -> None:
        """`o`: open the highlighted worker's event log in DETAIL - no window opens."""
        if self._worker_key is None:
            return
        self._detail = ("worker", self._worker_key)
        self._render_detail()
        self.query_one("#detail", Log).focus()

    # ---- the command palette (ctrl+p) ----------------------------------------------------------

    def _palette_commands(self) -> list[tuple[str, object, str]]:
        """(name, callback, help) — the WatchCommands provider searches this list."""
        commands = [
            ("runs — focus pane 1 (RUNS)", partial(self.focus_pane, 0), ":runs"),
            ("pr — focus pane 2 (PR/Diff)", partial(self.focus_pane, 1), ":pr <n>"),
            ("chat — focus pane 3 (overseer chat)", partial(self.focus_pane, 2), ":chat"),
            ("queue — focus pane 4 (needs-you + queue)", partial(self.focus_pane, 3), ":queue"),
            ("filter — / narrows the focused list", self.action_filter_rows,
             "runs and needs-you rows"),
            ("refresh — reload every zone now", self.action_refresh_now, "ctrl+r"),
            ("help — the focused pane's keys", self.action_help, "?"),
            ("quit — close the workspace", self.exit, "q"),
        ]
        decisions = self._visible_decisions
        try:
            highlighted = self.query_one("#decisions", DecisionList).highlighted
        except NoMatches:
            highlighted = None
        if highlighted is not None and 0 <= highlighted < len(decisions):
            n = decisions[highlighted].n
            for verb in ("approve", "done", "requeue", "?"):
                commands.append((f"{verb} {n} — the highlighted needs-you row",
                                 partial(self.submit_command, f"{verb} {n}"),
                                 "same as typing it"))
        return commands
