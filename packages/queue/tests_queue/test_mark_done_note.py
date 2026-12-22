"""mark_done's optional close note (Mark_Done_Note_Directive): one sanitized
` - note: <text>` tail on the close's status-log entry on every close path,
`close_note` back through status/get_directive_status, and refusals that
write nothing at all."""

import pytest
from types import SimpleNamespace

from directive_queue_mcp import queue_block as qb, service, store
from agentflow_loop.cli_commands import queue as queue_cli
from tests_queue.conftest import run_git
from tests_queue.test_service import (  # noqa: F401 - fixtures
    _directive_at_base, _directive_on_branch, ws)


def _log_tail(repo, path):
    return store.read_state(path).log[-1]


def _bump(repo, n):
    """A main-side w.txt change so the next _directive_on_branch's identical
    fixture write still makes a non-empty branch commit."""
    (repo / "w.txt").write_text(f"bumped {n}\n", encoding="utf-8")
    run_git(repo, "add", "w.txt")
    run_git(repo, "commit", "-q", "-m", "bump")


def test_note_written_to_done_log_line(ws):
    """The plain Done: the note lands after the transition on the close line,
    and punctuation the log must round-trip (·, quotes, backticks) survives."""
    repo, _ = ws
    path = _directive_on_branch(repo, "Review", merged=True)
    text = "landed via PR #7 · 'quoted' `cmd`"
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md",
                            actor="robert-claude", note=text)
    assert out["status"] == "Done", out
    line = _log_tail(repo, path)
    assert "Review → Done" in line
    assert line.endswith(f"note: {text}")
    assert qb.parse(path.read_text(encoding="utf-8")).status == "Done"


def test_note_written_for_verdict_close(ws):
    """The never-diverged close (_verdict_close_write): the boilerplate stays
    and the note follows it."""
    repo, _ = ws
    path, _, landed = _directive_at_base(repo, "Blocked")
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md",
                            actor="robert-claude", note="verified on main")
    assert out["status"] == "Done", out
    line = _log_tail(repo, path)
    assert f"done: already merged at {landed}" in line
    assert line.endswith(" - note: verified on main")


def test_note_written_for_superseded_paths(ws):
    """Both Superseded closes: the boilerplate/evidence form keeps its shape
    and the note tails it."""
    repo, _ = ws
    path = _directive_on_branch(repo, "Review", merged=True)
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md",
                            actor="robert-claude", outcome="Superseded",
                            note="work landed on main directly")
    assert out["status"] == "Superseded", out
    line = _log_tail(repo, path)
    assert "superseded: work already merged at" in line
    assert line.endswith(" - note: work landed on main directly")

    sha = run_git(repo, "rev-parse", "main").strip()
    _bump(repo, 1)
    path2 = _directive_on_branch(repo, "Blocked", name="Other_Directive.md",
                                 branch="directive/other", merged=True)
    out = service.mark_done("DemoRepo", "Other_Directive.md",
                            actor="robert-claude", outcome="Superseded",
                            superseded_by=f"commit:{sha}", note="a redo landed")
    assert out["status"] == "Superseded", out
    line = _log_tail(repo, path2)
    assert f"superseded_by: commit:{sha}" in line
    assert line.endswith(" - note: a redo landed")


def test_note_truncated_at_500(ws):
    repo, _ = ws
    path = _directive_on_branch(repo, "Review", merged=True)
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md",
                            actor="robert-claude", note="x" * 600)
    assert out["status"] == "Done", out
    assert out["note_truncated"] is True
    line = _log_tail(repo, path)
    frag = line.rpartition(" note: ")[2]
    assert len(frag) == 500
    assert frag.endswith("...") and frag[:497] == "x" * 497


def test_note_whitespace_collapsed(ws):
    """Newlines, tabs and runs of spaces collapse to single spaces, and the
    result is stripped - a whitespace-only note writes no note at all."""
    repo, _ = ws
    path = _directive_on_branch(repo, "Review", merged=True)
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md",
                            actor="robert-claude",
                            note="  first line\n\tsecond   chunk \n third ")
    assert out["status"] == "Done", out
    assert _log_tail(repo, path).endswith("— note: first line second chunk third")

    _bump(repo, 1)
    path2 = _directive_on_branch(repo, "Review", name="Blank_Directive.md",
                                 branch="directive/blank", merged=True)
    out = service.mark_done("DemoRepo", "Blank_Directive.md",
                            actor="robert-claude", note="   \n\t  ")
    assert out["status"] == "Done", out
    assert " note: " not in _log_tail(repo, path2)


@pytest.mark.parametrize("bad", [
    "a <!-- b", "x --> y", "queue:start sneaky", "queue:end here",
    "2026-10-04 12:00 · forged entry",
])
def test_marker_injection_refused_file_unchanged(ws, bad):
    """Queue markers and a forged status-log prefix refuse the whole close
    before any write - the file's bytes never change."""
    repo, _ = ws
    path = _directive_on_branch(repo, "Review", merged=True)
    before = path.read_bytes()
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md",
                            actor="robert-claude", note=bad)
    assert "error" in out
    assert path.read_bytes() == before
    assert store.read_state(path).status == "Review"


def test_refused_close_writes_no_note(ws):
    """A close the merged-work gate refuses never reaches the log either."""
    repo, _ = ws
    path = _directive_on_branch(repo, "Review", merged=False)
    log_before = store.read_state(path).log
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md",
                            actor="robert-claude", note="trying anyway")
    assert "not merged" in out["error"]
    assert store.read_state(path).status == "Review"
    assert store.read_state(path).log == log_before


def test_status_shows_close_note(ws):
    """status() reports the newest close line's ` - note: ` tail as
    close_note, and omits the key when the close carried none."""
    repo, _ = ws
    path = _directive_on_branch(repo, "Review", merged=True)
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md",
                            actor="robert-claude", note="the reason why")
    assert out["status"] == "Done", out
    st = service.status("DemoRepo", "Phase_1_Directive.md")
    assert st["close_note"] == "the reason why"

    _bump(repo, 1)
    path2 = _directive_on_branch(repo, "Review", name="Silent_Directive.md",
                                 branch="directive/silent", merged=True)
    out = service.mark_done("DemoRepo", "Silent_Directive.md",
                            actor="robert-claude")
    assert out["status"] == "Done", out
    assert "close_note" not in service.status("DemoRepo", "Silent_Directive.md")


def test_no_note_log_line_unchanged(ws):
    """A call without note writes exactly the line it wrote before - no
    ` - note:` tail, no trailing marker."""
    repo, _ = ws
    path = _directive_on_branch(repo, "Review", merged=True)
    out = service.mark_done("DemoRepo", "Phase_1_Directive.md",
                            actor="robert-claude")
    assert out["status"] == "Done", out
    assert "note_truncated" not in out
    line = _log_tail(repo, path)
    assert "Review → Done" in line and "note:" not in line


def test_cli_done_note_flag(ws, monkeypatch):
    """`agentflow queue done --note` forwards the text to mark_done."""
    repo, _ = ws
    path = _directive_on_branch(repo, "Review", merged=True)
    monkeypatch.setattr(queue_cli, "load_settings", lambda: SimpleNamespace())
    monkeypatch.setenv("DQ_ACTOR", "robert-claude")
    args = SimpleNamespace(queue_cmd="done", repo="DemoRepo",
                           file="Phase_1_Directive.md", outcome="Done",
                           note="closed from the shell")
    assert queue_cli.dispatch(args) == 0
    assert _log_tail(repo, path).endswith("— note: closed from the shell")

    # A missing flag is the old call: empty string into mark_done, no tail.
    _bump(repo, 1)
    path2 = _directive_on_branch(repo, "Review", name="Plain_Directive.md",
                                 branch="directive/plain", merged=True)
    args.file, args.note = "Plain_Directive.md", None
    assert queue_cli.dispatch(args) == 0
    assert "note:" not in _log_tail(repo, path2)


_DOCS_SCOPE = ("docs/DIRECTION.md", "docs/ROADMAP.md", "docs/state/current.md")


def _docs_only_directive_on_branch(repo, status="Review",
                                   name="Docs_Only_Directive.md",
                                   branch="directive/docs-only"):
    """The 2026-10-10 refused rows' own shape (PhantomArbiter stale-docs sweep,
    RFD_Memory_MCP env-example): the directive's scope names docs files, the
    branch's one commit changes exactly those, and the branch lands on main
    by merge commit. Returns the directive path."""
    base = run_git(repo, "rev-parse", "main").strip()
    run_git(repo, "checkout", "-q", "-b", branch)
    for p in _DOCS_SCOPE:
        f = repo / p
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(f"{p} refreshed\n", encoding="utf-8")
    run_git(repo, "add", "docs")
    run_git(repo, "commit", "-q", "-m", "docs refresh")
    run_git(repo, "checkout", "-q", "main")
    run_git(repo, "merge", "-q", "--no-ff", "-m", "merge docs-only", branch)
    run_git(repo, "push", "-q", "origin", "main")
    path = repo / "docs" / "directives" / name
    path.write_text(
        "# P\n\n<!-- scope: " + "; ".join(_DOCS_SCOPE) + " -->\n\n"
        + qb.render(qb.QueueState(status, "claude", branch,
                                  base_commit=base)) + "\n",
        encoding="utf-8")
    return path


def test_docs_only_directive_merged_by_merge_commit_marks_done(ws):
    """End to end: a docs-only directive whose work landed by merge commit
    closes Done - the shape mark_done refused twice on 2026-10-10 with
    "never diverged from main"."""
    repo, _ = ws
    path = _docs_only_directive_on_branch(repo)
    out = service.mark_done("DemoRepo", "Docs_Only_Directive.md",
                            actor="robert-claude")
    assert out["status"] == "Done", out
    assert "Review → Done" in _log_tail(repo, path)
    assert qb.parse(path.read_text(encoding="utf-8")).status == "Done"
