"""`agentflow watch` — the TUI workspace: four focusable panes around the chat.

Spec docs/superpowers/specs/2026-09-27-tui-workspace.md (phase 1: skeleton + navigation).
The old two-column HUD (spec 2026-09-23-tui-command-point.md) becomes a Horizontal of four
individually-bordered panes:

- pane 1 `#pane-runs`  RUNS: live dispatches (#runs) over the read-only session tail (#detail)
- pane 2 `#pane-pr`    PR/DIFF: open PRs (#prs) over the selected PR's diff (#diff);
  data and actions live in agentflow_loop.pr_pane, gated by merge_ready
- pane 3 `#pane-chat`  OVERSEER CHAT (widest): the feed (#feed) plus the command line (#command)
- pane 4 `#pane-queue` NEEDS YOU + QUEUE: the decisions list (#decisions) over the queue tree

Navigation is the opencode/Crush/lazygit/k9s set: ctrl+p palette, `:` jump lines
(`:runs`, `:pr <n>`, `:chat`, `:queue`), `/` filters the focused OptionList, tab/shift+tab
cycle the four panes, 1-4 jump straight to one, `?` is context help, ctrl+r refreshes now,
and `k` on the runs list asks before killing the highlighted run (the manual tier of
agentflow_loop.kill - the same autosave, terminate, audit sequence the sweep runs).

Every zone is read through the queue package's own readers (scanner, runner). The
only write path is `k`, and it routes through kill.py's sweep sequence — the app
itself never touches a pid or the queue store. The command line still sends each
line through the chat router as the install's human actor (agentflow_loop.tui_command)
- a line that starts with `:` is intercepted first and moves focus instead (it never
reaches the router).

The pane widgets, screens, palette and the app's interaction handlers live in
agentflow_loop.tui_workspace (split so this file stays under the 600-line architecture
ratchet); everything there is re-exported here, so `watch.<name>` is unchanged.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal
from textual.widgets import Footer, Header, Log, OptionList, RichLog, Static, Tree
from textual.widgets.option_list import Option

from agentflow_board.render import QUEUE_GROUPS
from directive_queue_mcp import runner, scanner

from agentflow_loop import pr_pane, tui_feed, tui_kill, tui_prs, tui_workers
from agentflow_loop.run_alive import run_alive
from agentflow_loop.tui_workers import WorkerEvent, WorkerRow  # noqa: F401
from agentflow_loop.tui_workspace import (  # noqa: F401 - the workspace layer, re-exported
    FEED_LIMIT, HELP_GLOBAL, HELP_KEYS, JUMP_NAMES, KEY_LABELS, KEYS, PANES,
    PANE_FOCUS, PANE_TITLES, ChatPane, CommandInput, ConfirmDialog, DecisionList,
    FilterInput, HelpScreen, Pane, PRList, PRPane, QueuePane, RunsList, RunsPane,
    WatchCommands, WorkersList, WorkspaceNav, _EMPTY_RUNS, _NO_MATCH, key_command,
)

#: The same recycled-pid judgement the web /runs page makes
#: (agentflow_web.data.RUN_STALE_LOG_S): a live pid whose dispatch log has been
#: quiet this long is a recycled pid, not a working run. Duplicated rather than
#: imported — agentflow_web depends on this package, never the reverse.
STALE_LOG_S = 60 * 60

#: Bounds on the per-refresh rebuilds, not on what the data means.
DETAIL_TAIL_CHARS = 6000


@dataclass(frozen=True)
class RunRow:
    key: str            # "repo/file" — stable OptionList option id
    title: str          # the directive's H1
    agent: str
    pid: str
    started: str        # the record's ISO stamp — also the sort key
    elapsed_s: int | None
    state: str          # alive | stale | dead
    note: str           # "dead 9m", "quiet 2h" — the dead-pid age the HUD exists for
    log: str            # dispatch log path, "" when the record lacks one
    lane: str = ""      # the dispatch's lane (claude haiku/sonnet/..., devin cheap/strong)
    directive_status: str = ""     # the directive's queue status — the `k` guard
    proc_started: float | None = None  # the recorded process start — the reused-pid proof


@dataclass(frozen=True)
class QueueGroup:
    status: str
    titles: tuple[str, ...]


@dataclass(frozen=True)
class Snapshot:
    runs: tuple[RunRow, ...]
    queue: tuple[QueueGroup, ...]
    feed: tuple[str, ...]       # rendered lines, newest first
    decisions: tuple = ()       # decisions.Decision rows - the shared numbering (phase B2)
    workers: tuple[WorkerRow, ...] = ()    # the hidden workers (Headless Overseers directive)
    events: tuple[WorkerEvent, ...] = ()   # their event streams, merged newest first


_GLYPH = {"Blocked": "✖", "Review": "◆", "Queued": "▶", "Approved": "⏸"}


def decision_label(d) -> str:
    held = f" - waiting on {', '.join(d.waiting_on)}" if getattr(d, "waiting_on", ()) else ""
    return f"{d.n:>2} {_GLYPH.get(d.status, '·')} {d.status:<8} {d.title}{held}"


def _age(seconds: float | None) -> str:
    """'41m', '1h05m', '2d3h' — compact enough for a HUD row."""
    if seconds is None:
        return "?"
    s = max(0, int(seconds))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    if s < 86400:
        return f"{s // 3600}h{(s % 3600) // 60:02d}m"
    return f"{s // 86400}d{(s % 86400) // 3600}h"


def _started_at(record: dict) -> datetime | None:
    """`started` is naive local time: attach the local zone with .astimezone()."""
    try:
        return datetime.fromisoformat(str(record["started"])).astimezone()
    except (KeyError, TypeError, ValueError):
        return None


def _log_age_s(log: str, now: datetime) -> float | None:
    """Seconds since the run's own dispatch log was last written — the field
    get_directive_status surfaces as log_age_s."""
    if not log:
        return None
    try:
        return max(0.0, now.timestamp() - Path(log).stat().st_mtime)
    except OSError:
        return None


def _run_rows(settings, by_key: dict, now: datetime, last_runs, pid_alive) -> tuple[RunRow, ...]:
    """Latest run record per directive as a HUD row, newest first.

    Reads only — last_runs() is the watchdog's own runs.jsonl reader and
    pid_alive the same probe the watchdog and the web /runs page use; neither
    is re-derived here."""
    try:
        records = last_runs()
    except (OSError, ValueError):
        records = {}
    rows = []
    for record in records.values():
        repo = str(record.get("repo") or "")
        if repo in settings.protected:
            continue
        file = str(record.get("file") or "")
        directive = by_key.get((repo.lower(), file.lower()))
        try:
            alive = run_alive(record, pid_check=pid_alive)
        except (TypeError, ValueError):
            alive = False                       # a malformed run record reads as a dead run
        if not alive and directive is not None and not directive.is_actionable:
            continue                            # finished work is history, not fleet state
        started = _started_at(record)
        elapsed = int((now - started).total_seconds()) if started is not None else None
        log = str(record.get("log") or "")
        log_age = _log_age_s(log, now)
        if alive and (log_age is None or log_age <= STALE_LOG_S):
            state, note = "alive", ""
        elif alive:
            state, note = "stale", f"quiet {_age(log_age)}"
        else:
            state, note = "dead", f"dead {_age(log_age)}"
        # The H1, never the bare stem — except when the directive file itself is
        # gone and the stem is all a recorded run has left.
        title = directive.title if directive is not None else Path(file).stem
        # Same status read kill._status_of makes - the queue label first, then the
        # explicit header. "In progress" or the `k` key has nothing to confirm.
        dstatus = ""
        if directive is not None:
            dstatus = str(directive.queue_label or directive.explicit_status or "").strip()
        try:
            proc_started = float(record.get("proc_started"))
        except (TypeError, ValueError):
            proc_started = None
        rows.append(RunRow(key=f"{repo}/{file}", title=title,
                           agent=str(record.get("agent") or ""),
                           pid=str(record.get("pid") or ""),
                           started=str(record.get("started") or ""),
                           elapsed_s=elapsed, state=state, note=note, log=log,
                           lane=str(record.get("lane") or record.get("model") or ""),
                           directive_status=dstatus, proc_started=proc_started))
    rows.sort(key=lambda r: r.started, reverse=True)
    return tuple(rows)


def _queue_groups(settings, directives) -> tuple[QueueGroup, ...]:
    """scan_workspace-equivalent counts by status, in the board's status order."""
    order = {status: i for i, (status, _label) in enumerate(QUEUE_GROUPS)}
    grouped: dict[str, list[str]] = {}
    for d in directives:
        if not d.has_queue_block or d.repo in settings.protected:
            continue
        grouped.setdefault(d.explicit_status or "?", []).append(d.title)
    return tuple(
        QueueGroup(status=status, titles=tuple(sorted(titles)))
        for status, titles in sorted(
            grouped.items(), key=lambda kv: (order.get(kv[0], len(order)), kv[0]))
    )


MAIL_STATE = "tui-mail.json"
MAIL_KEEP = 50


def collect(settings, *, now: datetime | None = None, scan=None, last_runs=None,
            pid_alive=None, decisions=None) -> Snapshot:
    """Everything the HUD shows, from files the queue and the loop already own.

    scan/last_runs/pid_alive default to the queue package's own readers; tests
    inject fixtures. Nothing here writes.
    """
    now = now or datetime.now().astimezone()
    if now.tzinfo is None:
        now = now.astimezone()
    scan = scan or scanner.scan_workspace
    last_runs = last_runs or runner.last_runs
    pid_alive = pid_alive or runner.pid_alive
    try:
        directives = list(scan(Path(settings.workspace)))
    except OSError:
        directives = []
    by_key = {(d.repo.lower(), (getattr(d, "queue_name", "") or d.path.name).lower()): d
              for d in directives}
    runs = _run_rows(settings, by_key, now, last_runs, pid_alive)
    try:
        workers = tui_workers.worker_rows(settings, now, runs, pid_alive)
        events = tui_workers.worker_events(settings)
    except Exception:                                                    # noqa: BLE001
        workers, events = (), ()
    return Snapshot(runs=runs,
                    queue=_queue_groups(settings, directives),
                    feed=tui_feed.feed_lines(directives, FEED_LIMIT),
                    decisions=tuple((decisions or tui_feed.numbered_decisions)(settings)),
                    workers=workers, events=events)


class WatchApp(pr_pane.PRNav, tui_prs.PRRender, tui_kill.KillActions,
               WorkspaceNav, App):
    """Four panes plus the keymap; zones refresh every ~5s; `:` types a command."""

    CSS = """
    #zones { height: 1fr; }
    .pane { border: solid $primary; height: 1fr; }
    .pane:focus-within { border: solid $accent; }
    #pane-runs, #pane-pr, #pane-queue { width: 1fr; }
    #pane-chat { width: 2fr; }
    #zones.narrow { layout: vertical; }
    #zones.narrow .pane { width: 1fr; height: 1fr; }
    #workers { height: auto; max-height: 7; border: solid $primary; }
    #runs, #decisions, #queue, #feed, #detail, #prs, #diff { height: 1fr; border: none; }
    #detail, #queue, #diff { border-top: solid $primary; }
    #command { dock: bottom; }
    #filter, #pr-note { dock: bottom; }
    #intro { height: auto; padding: 0 1; color: $text-muted; }
    HelpScreen, ConfirmDialog { align: center middle; }
    #help, #confirm {
        width: 64; max-width: 90%; height: auto; max-height: 80%;
        border: solid $primary; background: $surface; padding: 1 2;
    }
    #confirm-buttons { height: auto; align-horizontal: right; }
    #confirm-buttons Button { margin-left: 2; }
    """

    BINDINGS = [Binding("q", "quit", "quit"),
                Binding(":", "command", "command / jump"),
                Binding("question_mark", "help", "help"),
                Binding("ctrl+r", "refresh_now", "refresh"),
                Binding("o", "open_log", "worker log"),
                Binding("1", "pane(1)", show=False), Binding("2", "pane(2)", show=False),
                Binding("3", "pane(3)", show=False), Binding("4", "pane(4)", show=False)]

    COMMANDS = App.COMMANDS | {WatchCommands}

    def __init__(self, settings, *, scan=None, last_runs=None, pid_alive=None,
                 refresh_seconds: float = 5.0, command=None, threaded: bool = True,
                 decisions=None, mail=None, intro=None, prs=None, kill=None) -> None:
        super().__init__()
        self._decisions = decisions
        self._mail_read = mail          # (since) -> messages; None = read the install's mailbox
        self._intro = intro or tui_feed.intro_line
        self._mail: list[str] = []      # mail lines, newest first
        self._command = command
        self._kill = kill               # (run record) -> outcome line; None = kill.manual_kill
        self._threaded = threaded
        self._console: list[str] = []          # command-line exchanges, newest first
        self.settings = settings
        self._scan = scan
        self._last_runs = last_runs
        self._pid_alive = pid_alive
        self._collect_prs = prs or pr_pane.collect_prs  # settings -> PrRow tuple
        self._refresh_seconds = refresh_seconds
        self._selected_key: str | None = None
        self._rendered_run_keys: list[str] = []
        self._worker_key: str | None = None           # the highlighted hidden worker
        self._detail: tuple[str, str | None] = ("run", None)   # what DETAIL is tailing
        self._visible_decisions: list = []
        self._pr_rows: dict[str, pr_pane.PrRow] = {}    # the pane's rows, by key
        self._pr_verdicts: dict[str, pr_pane.PrRow] = {}  # expensive verdicts, by key
        self._rendered_pr_keys: list[str] = []
        self._pr_highlight: str | None = None
        self._pr_open: str | None = None               # the key whose diff is shown
        self._pr_note_row: str | None = None           # the key a #pr-note input serves
        self._filter_target: str | None = None   # "runs" | "decisions" while a / filter lives
        self._filter_text = ""
        self._jump_pr_number: int | None = None  # set by `:pr <n>`, consumed in focus_pane
        self._snap = Snapshot(runs=(), queue=(), feed=())
        self.title = "AgentFlow"
        self.sub_title = str(getattr(settings, "name", ""))

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        yield Static("", id="intro")
        with Horizontal(id="zones"):
            with RunsPane(id="pane-runs"):
                yield WorkersList(id="workers")
                yield RunsList(id="runs")
                yield Log(id="detail", max_lines=500)
            with PRPane(id="pane-pr"):
                yield PRList(id="prs")
                yield Log(id="diff", max_lines=2000)
            with ChatPane(id="pane-chat"):
                yield RichLog(id="feed", max_lines=500)
                yield CommandInput(placeholder=": a command, as on Telegram - approve 3, status, ? 8, "
                                               "power low --for 2h", id="command")
            with QueuePane(id="pane-queue"):
                yield DecisionList(id="decisions")
                yield Tree("queue", id="queue")
        yield Footer()

    def on_mount(self) -> None:
        for pane_id, title in PANE_TITLES.items():
            self.query_one(f"#{pane_id}", Pane).border_title = title
        self.query_one("#pane-queue", Pane).border_subtitle = \
            "a approve · d done · r requeue · ? why"
        queue = self.query_one("#queue", Tree)
        queue.border_title = "QUEUE"
        queue.show_root = False
        queue.root.expand()
        self.query_one("#workers", OptionList).border_title = "HIDDEN WORKERS  o log"
        self.query_one("#detail", Log).border_title = "SESSION (selected run, read-only)"
        self.query_one("#pane-pr", Pane).border_subtitle = \
            "enter diff+verify · m merge · s send back · x cancel"
        self.query_one("#diff", Log).border_title = "DIFF (read-only)"
        if self._command is None:
            from agentflow_loop import tui_command
            self._command = tui_command.for_install(self.settings)
        self.refresh_data()
        self.set_interval(self._refresh_seconds, self.refresh_data)
        # The intro and the mailbox are slower reads: their own, slower timers, off the UI thread.
        self._slow_refresh()
        self.set_interval(max(30.0, self._refresh_seconds * 6), self._slow_refresh)
        # Pane 1's list owns the keys first (q, and the row keys in B2); the command
        # line is `:` away - a docked Input would otherwise take focus first and
        # swallow every key.
        self.query_one("#runs", OptionList).focus()
        self._fit(self.size.width)

    # ---- the header and the mail (phase B3) --------------------------------------------------

    def _slow_refresh(self) -> None:
        if self._threaded:
            self.run_worker(self._slow_work, thread=True, exclusive=True, group="slow")
        else:
            self._slow_work()

    def _slow_work(self) -> None:
        text = self._intro(self.settings)
        lines = self._new_mail()
        apply = lambda: self._apply_slow(text, lines)                    # noqa: E731
        if self._threaded:
            self.call_from_thread(apply)
        else:
            apply()

    def _apply_slow(self, intro_text: str, mail_lines: list[str]) -> None:
        self.query_one("#intro", Static).update(intro_text)
        if mail_lines:
            self._mail[:0] = mail_lines
            del self._mail[MAIL_KEEP:]
            self._render_feed()

    def _new_mail(self) -> list[str]:
        """Mail to the human actor since the TUI's own cursor, as feed lines, newest first.
        Each message appears once; an unreachable hub is one quiet line, not an error."""
        import json
        from directive_queue_mcp import mailbox_client
        path = Path(self.settings.state_dir) / MAIL_STATE
        try:
            since = mailbox_client.cursor_pair(
                json.loads(path.read_text(encoding="utf-8")).get("since"))
        except (OSError, ValueError, AttributeError):
            since = (0, "")
        try:
            read = self._mail_read or tui_feed.mail_reader(self.settings)
            if read is None:
                return []
            msgs = read(since)
        except Exception as exc:                                         # noqa: BLE001
            return [f"mail: not read ({exc})"] if not self._mail else []
        since = mailbox_client.migrate_cursor(since, msgs)
        msgs = [m for m in msgs if mailbox_client.is_new(m, since)]
        if not msgs:
            return []
        seq, key = mailbox_client.advance_cursor(since, msgs)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"since": {"seq": seq, "key": key}}), encoding="utf-8")
        out = []
        for m in sorted(msgs, key=mailbox_client.sort_key, reverse=True):
            at = str(m.get("at") or "")[11:16]
            out.append(f"{at} mail {m.get('from')}: {str(m.get('text') or '')[:300]}")
        return out

    # ---- refresh and render -------------------------------------------------------------------

    def refresh_data(self) -> None:
        self._snap = collect(self.settings, scan=self._scan, last_runs=self._last_runs,
                             pid_alive=self._pid_alive, decisions=self._decisions)
        self._render_workers(self._snap.workers)
        self._render_runs(self._snap.runs)
        self._render_decisions(self._snap.decisions)
        self._render_queue(self._snap.queue)
        self._render_feed()
        self._render_detail()
        self._refresh_prs()

    def _render_workers(self, workers: tuple[WorkerRow, ...]) -> None:
        widget = self.query_one("#workers", OptionList)
        keys = [w.key for w in workers]
        widget.clear_options()
        if workers:
            widget.add_options(Option(self._worker_label(w), id=w.key) for w in workers)
        else:
            widget.add_option(Option("no hidden workers", id="__none__", disabled=True))
        if self._worker_key not in keys:
            self._worker_key = workers[0].key if workers else None
        if self._worker_key is not None:
            index = keys.index(self._worker_key)
            if widget.highlighted != index:
                widget.highlighted = index

    @staticmethod
    def _worker_label(row: WorkerRow) -> str:
        glyph = "●" if row.alive else "◌"
        age = _age(row.age_s) if row.age_s is not None else "-"
        return f"{glyph} {row.title}  {age}"

    @staticmethod
    def _run_label(row: RunRow) -> str:
        # "claude-laptop · haiku" (Claude_Model_Lanes §3.5) — the lane a run is
        # on is part of what a watching human needs to see.
        tag = row.agent + (f" · {row.lane}" if row.lane else "")
        if row.state == "alive":
            return f"● {row.title}  {_age(row.elapsed_s)}  {tag}"
        return f"◌ {row.title}  {row.note}  {tag}"

    def _render_runs(self, runs: tuple[RunRow, ...]) -> None:
        widget = self.query_one("#runs", OptionList)
        needle = self._filter_text.lower() if self._filter_target == "runs" else ""
        visible = tuple(r for r in runs
                        if not needle or needle in self._run_label(r).lower())
        if visible:
            keys = [r.key for r in visible]
        else:
            keys = [_NO_MATCH if runs else _EMPTY_RUNS]
        if keys != self._rendered_run_keys:
            self._rendered_run_keys = keys
            widget.clear_options()
            if visible:
                widget.add_options(Option(self._run_label(r), id=r.key) for r in visible)
            elif runs:
                widget.add_option(Option(f"no runs match '{self._filter_text}'",
                                         id=_NO_MATCH, disabled=True))
            else:
                widget.add_option(Option("no dispatch runs recorded",
                                         id=_EMPTY_RUNS, disabled=True))
        if self._selected_key not in keys or self._selected_key == _EMPTY_RUNS:
            self._selected_key = visible[0].key if visible else None
        if self._selected_key is not None and self._selected_key in keys:
            index = keys.index(self._selected_key)
            if widget.highlighted != index:
                widget.highlighted = index

    def _render_decisions(self, rows: tuple) -> None:
        widget = self.query_one("#decisions", DecisionList)
        needle = self._filter_text.lower() if self._filter_target == "decisions" else ""
        visible = [d for d in rows
                   if not needle or needle in decision_label(d).lower()]
        self._visible_decisions = visible
        keep = widget.highlighted
        widget.clear_options()
        if not rows:
            widget.add_option(Option("nothing waiting on you", id="__none__", disabled=True))
            return
        if not visible:
            widget.add_option(Option(f"no decisions match '{self._filter_text}'",
                                     id=_NO_MATCH, disabled=True))
            return
        widget.add_options(Option(decision_label(d), id=f"d{d.n}") for d in visible)
        if keep is not None and keep < len(visible):
            widget.highlighted = keep

    def _render_queue(self, groups: tuple[QueueGroup, ...]) -> None:
        tree = self.query_one("#queue", Tree)
        tree.clear()
        tree.root.expand()
        if not groups:
            tree.root.add_leaf("nothing on the queue")
            return
        for group in groups:
            node = tree.root.add(f"{len(group.titles)} {group.status}")
            for title in group.titles:
                node.add_leaf(title)
            if group.status not in ("Done", "Superseded"):
                node.expand()

    def _render_feed(self) -> None:
        widget = self.query_one("#feed", RichLog)
        widget.clear()
        head = self._console + (["─" * 20] if self._console else [])
        head += self._mail + (["─" * 20] if self._mail else [])
        for line in head:
            widget.write(line)
        # The hidden workers' stream, in their colors - Devin's driver green,
        # the Claude controller orange, alerts red.
        for event in self._snap.events:
            style = ("bold red" if event.level in ("alert", "error")
                     else tui_workers.WORKER_STYLES.get(event.worker, "bold"))
            widget.write(Text(f"{event.ts} {event.worker}: {event.text}", style=style))
        for line in self._snap.feed or ("no status transitions yet",):
            widget.write(line)

    def _render_detail(self) -> None:
        widget = self.query_one("#detail", Log)
        # The rewrite re-tails the log every refresh: at the bottom the new tail
        # lands in view; a reader scrolled up in the history keeps their place
        # instead of being dragged back down every cycle.
        hold = None if widget.is_vertical_scroll_end else widget.scroll_offset.y
        follow = hold is None
        widget.clear()
        kind, key = self._detail
        if kind == "worker":
            widget.write_lines(tui_workers.detail_lines(self._snap.workers, key, _age))
            return
        row = next((r for r in self._snap.runs if r.key == key), None)
        if row is None:
            widget.write_line("select a run to tail its dispatch log",
                              scroll_end=follow)
            return
        widget.write_line(f"{row.title}  ({row.agent}"
                          f"{' · ' + row.lane if row.lane else ''} pid {row.pid})",
                          scroll_end=follow)
        if not row.log:
            widget.write_line("no dispatch log recorded for this run",
                              scroll_end=follow)
            return
        widget.write_line(row.log, scroll_end=follow)
        tail = runner.log_tail(Path(row.log), DETAIL_TAIL_CHARS)
        widget.write_lines(tail.splitlines() or ["(the dispatch log is empty)"],
                           scroll_end=follow)
        if hold is not None:
            widget.scroll_to(y=hold, animate=False)


def main(settings) -> int:
    """`agentflow watch` — run the workspace until q."""
    WatchApp(settings).run()
    return 0
