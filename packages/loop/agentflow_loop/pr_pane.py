"""Pane 2 of `agentflow watch` - open PRs, the diff view, and the sweep's own gate.

Spec docs/superpowers/specs/2026-09-27-tui-workspace.md §4.2 and its §6 risk
note: "two write paths for merge/kill is the one mistake that matters". So
nothing here calls gh directly - the rows come from merge_ready.list_prs (the
sweep's own `gh pr list` shape), each row's verdict is merge_ready.assess_pr
(the sweep's per-PR gate), and merge/send-back are merge_ready.merge_one /
send_back - the same functions sweep() calls, so the pane and the nightly
sweep can never disagree about what is safe to merge.

The expensive half stays lazy: the ambient refresh computes only the cheap
holds (draft / non-main base / needs-robert: / HOLD_PATHS); verify() - a full
merged-tree suite run - fires when a PR is opened (enter, or `:pr <n>`), never
per tick. Protected repos (merge_ready.PROTECTED, plus the install's own
list) are filtered before they are even listed - they never appear.

`PRNav` is the pane's action-calling half, mixed into WatchApp ahead of
WorkspaceNav: the m/s/x/enter handlers, the confirm-dialog wiring, and the
`:pr <n>` jump. Textual bits it needs (ConfirmDialog, NoteInput) are imported
lazily inside the methods - this module is imported by watch.py, which
tui_workspace.py must never import back.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path

from directive_queue_mcp import scanner

from agentflow_loop import merge_ready

#: Option id of the one disabled row the list shows when there are no PRs.
EMPTY_PRS = "__no_prs__"

#: Verdicts that survive a refresh while the PR's head is unchanged - the
#: expensive suite verdicts and the terminal action outcomes. "held" and
#: "unverified" are recomputed every pass: a fresh hold (a needs-robert:
#: comment posted after the verify) must beat a stale "mergeable".
_KEPT = ("mergeable", "not safe", "merged", "sent back")


@dataclass(frozen=True)
class PrRow:
    """One open PR as a pane row: the list payload, the verdict, and the
    seams/view/report the lazy verify and the actions need."""
    key: str                 # "<slug>#<number>" - the stable OptionList option id
    slug: str                # owner/repo
    repo: str                # the workspace checkout this PR's repo is
    number: int | None
    title: str
    branch: str              # headRefName
    head: str                # the head sha this verdict was computed against
    verdict: str             # assess_pr's action, or "merged"/"sent back" after an action
    detail: str = ""
    pr: dict = field(default_factory=dict, compare=False)
    view: dict = field(default_factory=dict, compare=False)
    rep: object | None = field(default=None, compare=False)
    seams: object | None = field(default=None, compare=False)


def assess_row(seams, slug: str, repo, pr: dict) -> PrRow:
    """A row carrying the cheap verdict: the sweep's holds, never the suite."""
    outcome, view, rep = merge_ready.assess_pr(seams, slug, pr, verify=False)
    return PrRow(key=f"{slug}#{pr.get('number')}", slug=slug, repo=str(repo),
                 number=pr.get("number"), title=pr.get("title") or "",
                 branch=pr.get("headRefName") or "",
                 head=str(view.get("headRefOid") or pr.get("headRefOid") or ""),
                 verdict=outcome.action, detail=outcome.detail,
                 pr=dict(pr), view=dict(view or {}), rep=rep, seams=seams)


def error_row(slug: str, detail: str, seams=None, repo: str = "") -> PrRow:
    """A row for a repo whose PR list could not be read at all."""
    return PrRow(key=f"{slug or 'workspace'}#error", slug=slug, repo=repo,
                 number=None, title="", branch="", head="",
                 verdict="error", detail=detail, seams=seams)


def _seams_with(settings, repo):
    return merge_ready.default_seams(repo, settings)


def collect_prs(settings, *, discover=None, seams_for=None, slug_of=None) -> tuple:
    """Open PRs on every workspace repo with a github remote - one pass for the
    refresh interval's cache. The protected set is filtered on the repo name
    AND the resolved slug, before any gh call: those repos never appear."""
    discover = discover or scanner.discover_repos
    # the sweep's own trusted logins and builder, so a hold-clear: the gate
    # honours drops off the pane too (no settings -> nothing clears)
    seams_for = seams_for or partial(_seams_with, settings)
    slug_of = slug_of or merge_ready.slug_of
    protected = set(getattr(settings, "protected", ())) | set(merge_ready.PROTECTED)
    rows: list[PrRow] = []
    for repo in discover(Path(settings.workspace)):
        if repo.name in protected:
            continue                                   # never even listed
        slug = slug_of(repo)
        if not slug:
            continue                                   # no github remote
        if slug.split("/")[-1] in merge_ready.PROTECTED:
            continue
        seams = seams_for(repo)
        prs = merge_ready.list_prs(seams, slug)
        if prs is None:
            rows.append(error_row(slug, "gh pr list failed (is gh logged in?)",
                                  seams=seams, repo=str(repo)))
            continue
        for pr in sorted(prs, key=lambda p: p.get("number") or 0):
            rows.append(assess_row(seams, slug, repo, pr))
    rows.sort(key=lambda r: (r.slug.lower(), r.number or 0, r.key))
    return tuple(rows)


def merge_verdict(fresh: PrRow, cached: PrRow | None) -> PrRow:
    """Keep the expensive verdict across a refresh while the head is unchanged;
    a fresh hold or error always wins over a stale "mergeable"."""
    if (cached is None or cached.head != fresh.head or cached.verdict not in _KEPT
            or fresh.verdict in ("held", "error")):
        return fresh
    return cached


def verify_row(row: PrRow):
    """The lazy verdict: assess_pr with the suite, on demand only.
    (outcome, rep) - outcome is None when the row already knows its verdict."""
    if row.verdict != "unverified" or row.seams is None:
        return None, row.rep
    outcome, _view, rep = merge_ready.assess_pr(row.seams, row.slug, row.pr,
                                              verify=True, view=row.view or None)
    return outcome, rep


def diff_text(row: PrRow) -> str:
    """The PR's diff through the seams' diff - the same call merge_ready makes."""
    seam = getattr(row.seams, "diff", None) if row.seams is not None else None
    if seam is None or row.number is None:
        return "(no diff seam on this row)"
    return seam(row.number) or "(gh pr diff returned nothing - is gh logged in?)"


def merge_row(row: PrRow) -> merge_ready.Outcome:
    """Merge through merge_ready.merge_one - refused, with the reason, wherever
    the sweep would refuse (and --match-head-commit still pins the merge)."""
    if row.verdict != "mergeable" or row.rep is None or row.seams is None:
        return merge_ready.Outcome(row.number or 0, row.title, "held",
                                   f"not mergeable from the pane ({verdict_text(row)})")
    head = str(row.view.get("headRefOid") or row.head)
    return merge_ready.merge_one(row.seams, row.slug, row.pr, row.rep, head=head)


def send_back_row(row: PrRow, note: str = "") -> merge_ready.Outcome:
    """The send-back comment through merge_ready.send_back - a comment only."""
    if row.seams is None or row.number is None:
        return merge_ready.Outcome(row.number or 0, row.title, "error",
                                   "no PR under the highlight")
    return merge_ready.send_back(row.seams, row.slug, row.pr, note)


def verdict_text(row: PrRow) -> str:
    """The row's verdict tail, in merge_ready's Outcome.action vocabulary."""
    if row.verdict == "held":
        return f"held: {row.detail}"
    if row.verdict == "unverified":
        return "not verified yet (press enter)"
    if row.verdict == "mergeable":
        return f"✓ verified {row.head[:7]}"
    if row.verdict == "not safe":
        return f"NOT SAFE: {row.detail}"
    if row.verdict in ("merged", "sent back"):
        return row.verdict
    return f"error: {row.detail}"


def pr_label(row: PrRow) -> str:
    """`Repo #12 the title · verdict` - one OptionList row."""
    repo = row.slug.split("/")[-1] or "workspace"
    number = f"#{row.number} " if row.number is not None else ""
    title = row.title or "(open PRs unreadable)"
    return f"{repo} {number}{title} · {verdict_text(row)}"


class PRNav:
    """The PR pane's actions, mixed into WatchApp ahead of WorkspaceNav.

    Every handler works on the PrRows `_render_prs` stored (self._pr_rows) and
    delegates the real work to this module's functions - which all bottom out
    in merge_ready, never in a second gh call path.
    """

    def _highlighted_pr(self) -> PrRow | None:
        """The PR row under the #prs highlight, or None."""
        widget = self.query_one("#prs")
        index = widget.highlighted
        if index is None or not (0 <= index < widget.option_count):
            return None
        return self._pr_rows.get(str(widget.get_option_at_index(index).id))

    def _run_pr_worker(self, job, done) -> None:
        """job() - the gh call - off the UI thread; done(result) back on it."""
        if self._threaded:
            def work():
                self.call_from_thread(done, job())
            self.run_worker(work, thread=True, exclusive=False, group="pr-action")
        else:
            done(job())

    # ---- enter: the diff, then the lazy suite verdict --------------------------------

    def _open_pr(self, key: str) -> None:
        """enter on a PR row (or the `:pr <n>` jump): its diff below, and the
        merged-tree verdict when the row is still unverified."""
        row = self._pr_rows.get(key)
        if row is None or row.number is None:
            return
        self._pr_open = key
        widget = self.query_one("#diff")
        widget.clear()
        widget.write_line(f"fetching the diff for {row.slug}#{row.number} …")
        if self._threaded:
            self.run_worker(lambda: self._pr_work(row), thread=True,
                            exclusive=True, group="pr-open")
        else:
            self._pr_work(row)
        widget.focus()

    def _pr_work(self, row: PrRow) -> None:
        """The pane's expensive half, off the UI thread when threaded: the diff,
        then the suite verdict for a row that does not have one yet."""
        diff = diff_text(row)
        outcome, rep = verify_row(row)
        if self._threaded:
            self.call_from_thread(self._apply_pr_work, row, diff, outcome, rep)
        else:
            self._apply_pr_work(row, diff, outcome, rep)

    def _apply_pr_work(self, row: PrRow, diff: str, outcome, rep) -> None:
        if self._pr_open == row.key:
            self._render_diff(row, diff)
        if outcome is not None:
            self._pr_verdicts[row.key] = replace(row, verdict=outcome.action,
                                                 detail=outcome.detail, rep=rep)
            self._render_prs(tuple(self._pr_rows.values()))

    def _open_pr_number(self, number: int) -> None:
        """`:pr <n>` - highlight that PR's row and open it."""
        row = next((r for r in self._pr_rows.values() if r.number == number), None)
        if row is None:
            return self._console_say(f":pr {number}", "no open PR with that number")
        keys = list(self._pr_rows)
        if row.key in keys:
            self._pr_highlight = row.key
            self.query_one("#prs").highlighted = keys.index(row.key)
        self._open_pr(row.key)

    # ---- m: merge, through the same gate the sweep applies -----------------------------

    def action_pr_merge(self) -> None:
        """`m` - merge through merge_ready.merge_one, behind the confirm dialog.
        Refusals name the verdict exactly as the sweep would."""
        row = self._highlighted_pr()
        if row is None:
            return self._console_say("m", "no PR under the highlight")
        if row.verdict != "mergeable" or row.rep is None:
            return self._console_say(f"m #{row.number}",
                                     f"cannot merge: {verdict_text(row)}")
        from agentflow_loop.tui_workspace import ConfirmDialog
        self.push_screen(
            ConfirmDialog(f"merge {row.slug}#{row.number} - {row.title}\n{row.detail}"),
            partial(self._merge_answered, row.key))

    def _merge_answered(self, key: str, yes) -> None:
        if not yes:
            return
        row = self._pr_rows.get(key)
        if row is None or row.verdict != "mergeable" or row.rep is None:
            return self._console_say("m", "the verdict changed - verify it again")
        self._run_pr_worker(lambda: merge_row(row), partial(self._merge_done, key))

    def _merge_done(self, key: str, outcome) -> None:
        self._console_say(f"merge {key}",
                          outcome.action + (f" - {outcome.detail}" if outcome.detail else ""))
        if outcome.action == "merged" and key in self._pr_rows:
            self._pr_verdicts[key] = replace(self._pr_rows[key], verdict="merged")
            self._render_prs(tuple(self._pr_rows.values()))
        self.refresh_data()

    # ---- s: send back - a comment through the same seams.gh, never a status change -----

    def action_pr_send_back(self) -> None:
        """`s` - a one-line note, then the confirm, then merge_ready.send_back."""
        row = self._highlighted_pr()
        if row is None or row.number is None:
            return self._console_say("s", "no PR under the highlight")
        from agentflow_loop.tui_workspace import NoteInput
        old = self.query("#pr-note")
        if old:
            old.first().remove()
        self._pr_note_row = row.key
        self.query_one("#pane-pr").mount(NoteInput(
            placeholder=f"note for #{row.number} (optional) - enter, then confirm",
            id="pr-note"))

    def _send_back_note(self, note: str) -> None:
        """enter in the note input: the confirm dialog carries the typed note."""
        key, self._pr_note_row = self._pr_note_row, None
        boxes = self.query("#pr-note")
        if boxes:
            boxes.first().remove()
        self.query_one("#prs").focus()
        row = self._pr_rows.get(key or "")
        if row is None:
            return self._console_say("s", "that PR is gone - the list refreshed")
        note = " ".join((note or "").split())
        text = f"send {row.slug}#{row.number} back - {row.title}"
        if note:
            text += f"\nnote: {note}"
        from agentflow_loop.tui_workspace import ConfirmDialog
        self.push_screen(ConfirmDialog(text),
                         partial(self._send_back_answered, row.key, note))

    def _send_back_answered(self, key: str, note: str, yes) -> None:
        if not yes:
            return
        row = self._pr_rows.get(key)
        if row is None:
            return self._console_say("s", "that PR is gone - the list refreshed")
        self._run_pr_worker(lambda: send_back_row(row, note),
                            partial(self._send_back_done, key))

    def _send_back_done(self, key: str, outcome) -> None:
        self._console_say(f"send-back {key}",
                          outcome.action + (f" - {outcome.detail}" if outcome.detail else ""))
        if outcome.action == "sent back" and key in self._pr_rows:
            self._pr_verdicts[key] = replace(self._pr_rows[key], verdict="sent back")
            self._render_prs(tuple(self._pr_rows.values()))
        self.refresh_data()

    def action_pr_cancel(self) -> None:
        """`x` - drop the pending send-back note (dialogs escape on their own)."""
        boxes = self.query("#pr-note")
        if not boxes:
            return self._console_say("x", "no pending PR action")
        boxes.first().remove()
        self._pr_note_row = None
        self.query_one("#prs").focus()
