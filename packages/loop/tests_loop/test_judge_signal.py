"""judge_signal.gather: the diff stat, verify evidence and review findings a
Review was decided on, joined per labelled item. The git seam is always
faked; a missing source is an empty string, never a raise."""

import json

from agentflow_loop import judge_signal as js
from agentflow_loop.evidence import Evidence, write as ev_write
from agentflow_loop.review_step import verdict_path

BASE = "b" * 40
HEAD = "a" * 40
HEAD2 = "c" * 40
QUEUED = "d" * 40

DIRECTIVE = """\
# D

<!-- queue:start -->
## Queue

| Field | Value |
|---|---|
| Status | Review |
| Branch | directive/d |
| Base branch | main |
| Base commit | {base} |
| Head commit | {head} |

**Status log**
- 2026-10-01 09:00 · dispatcher · Approved \u2192 In progress \u2014 dispatched devin on personal-laptop; lane=default; model=swe-2-high
- 2026-10-01 09:30 · devin \u00b7 In progress \u2192 Review \u2014 done
- 2026-10-01 09:45 · robert \u00b7 Review \u2192 Blocked \u2014 stale base, requeue
- 2026-10-01 09:50 · robert \u00b7 Blocked \u2192 Queued \u2014 retry
- 2026-10-01 09:55 · robert \u00b7 Queued \u2192 Approved \u2014 ok
- 2026-10-01 10:00 · dispatcher \u00b7 Approved \u2192 In progress \u2014 dispatched devin on personal-laptop; lane=default; model=swe-2-high
- 2026-10-01 10:30 · devin \u00b7 In progress \u2192 Review \u2014 done
<!-- queue:end -->
"""


def _directive(ws, text=DIRECTIVE.format(base=BASE, head=HEAD)):
    path = ws / "AgentFlow" / "docs" / "directives" / "D.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _evidence(state_dir, *, head, base=BASE, at, scope=("f.py",),
              suite=None, merged_tree="tree1"):
    ev_write(state_dir, Evidence(
        repo="AgentFlow", branch="directive/d", head=head, base=base,
        merged_tree=merged_tree,
        suite=suite or {"passed": 10, "failed": 0, "skipped": 1,
                        "cmd": "uv run pytest -q"},
        lint={"passed": True, "cmd": "lint"},
        scope=list(scope), at=at, by="test"))


def _verdict(reviews, *, sha, verdict="NEEDS_CHANGES"):
    path = verdict_path(reviews, "AgentFlow", "directive/d", sha)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(
        {"verdict": verdict, "merge_eligible": False, "removed_tests": [],
         "findings": [{"file": "f.py", "line": 3, "scenario": "missing test"}]}
    ), encoding="utf-8")


def _item(**over):
    return {"repo": "AgentFlow", "directive": "D.md",
            "started": "2026-10-01 10:00", "ended": "2026-10-01 10:30",
            "label": "accept", **over}


def git_ok(repo_dir, *args):
    return 0, " f.py | 2 +-\n 1 file changed, 1 insertion(+), 1 deletion(-)\n"


def git_dead(repo_dir, *args):
    return 128, "fatal: bad revision\n"


def test_gather_assembles_the_three_sections(tmp_path):
    ws, state_dir, reviews = tmp_path / "ws", tmp_path / "state", tmp_path / "rev"
    _directive(ws)
    _evidence(state_dir, head=HEAD, at="2026-10-01T10:20:00+00:00")
    _verdict(reviews, sha=HEAD)
    sig = js.gather(_item(), workspace=ws, state_dir=state_dir,
                    reviews_dir=reviews, git=git_ok)
    assert not sig.empty and sig.sources == ("diff", "verify", "review")
    assert "f.py" in sig.diff_stat
    assert "suite - 10 passed, 0 failed, 1 skipped" in sig.verify
    assert "merge clean - yes" in sig.verify
    assert f"branch - directive/d" in sig.verify
    assert "NEEDS_CHANGES" in sig.review and "missing test" in sig.review
    assert sig.branch == "directive/d" and sig.head == HEAD


def test_gather_with_no_sources_is_empty(tmp_path):
    (tmp_path / "ws").mkdir()
    sig = js.gather(_item(), workspace=tmp_path / "ws",
                    state_dir=tmp_path / "state",
                    reviews_dir=tmp_path / "rev", git=git_ok)
    assert sig.empty and sig.sources == ()
    assert sig.diff_stat == "" and sig.verify == "" and sig.review == ""


def test_unresolvable_sha_gives_empty_diff_stat_without_raising(tmp_path):
    ws, state_dir, reviews = tmp_path / "ws", tmp_path / "state", tmp_path / "rev"
    _directive(ws)
    _evidence(state_dir, head=HEAD, at="2026-10-01T10:20:00+00:00", scope=[])
    sig = js.gather(_item(), workspace=ws, state_dir=state_dir,
                    reviews_dir=reviews, git=git_dead)
    assert sig.diff_stat == ""          # git cannot answer: never a guess
    assert "verify" in sig.sources      # the evidence record itself still counts


def test_a_non_hex_sha_never_reaches_the_git_seam(tmp_path):
    """base/head are queue-block text - only a pure hex sha may become a git
    argument; a dash-leading or dotted value must never reach the seam."""
    ws, state_dir, reviews = tmp_path / "ws", tmp_path / "state", tmp_path / "rev"
    _directive(ws, DIRECTIVE.format(base="--output=x", head=HEAD))
    seen = []
    def git_spy(repo_dir, *args):
        seen.append(args)
        return 0, " f.py | 1 +\n"
    sig = js.gather(_item(), workspace=ws, state_dir=state_dir,
                    reviews_dir=reviews, git=git_spy)
    assert seen == []                # no call at all for a non-hex sha
    assert sig.diff_stat == ""       # unresolvable, never a guess
    assert sig.head == HEAD          # a valid head still resolves


def test_scope_list_is_the_fallback_when_git_cannot_answer(tmp_path):
    ws, state_dir, reviews = tmp_path / "ws", tmp_path / "state", tmp_path / "rev"
    _directive(ws)
    _evidence(state_dir, head=HEAD, at="2026-10-01T10:20:00+00:00",
              scope=["a.py", "b.py"])
    sig = js.gather(_item(), workspace=ws, state_dir=state_dir,
                    reviews_dir=reviews, git=git_dead)
    assert sig.diff_stat == "a.py\nb.py"


def test_nearest_evidence_before_the_attempts_end_wins(tmp_path):
    ws, state_dir, reviews = tmp_path / "ws", tmp_path / "state", tmp_path / "rev"
    _directive(ws)
    _evidence(state_dir, head=HEAD, at="2026-10-01T10:20:00+00:00",
              suite={"passed": 10, "failed": 0, "skipped": 0, "cmd": "c"})
    _evidence(state_dir, head=HEAD2, at="2026-10-01T10:50:00+00:00",
              suite={"passed": 99, "failed": 0, "skipped": 0, "cmd": "c"})
    sig = js.gather(_item(), workspace=ws, state_dir=state_dir,
                    reviews_dir=reviews, git=git_ok)
    assert sig.head == HEAD             # the 10:50 record is after the 10:30 end
    assert "10 passed" in sig.verify and "99 passed" not in sig.verify


def test_head_commit_only_for_the_latest_attempt(tmp_path):
    ws, state_dir, reviews = tmp_path / "ws", tmp_path / "state", tmp_path / "rev"
    _directive(ws)
    # the latest attempt (10:00) falls back to head_commit when no evidence
    sig = js.gather(_item(started="2026-10-01 10:00",
                          ended="2026-10-01 10:30"),
                    workspace=ws, state_dir=state_dir,
                    reviews_dir=reviews, git=git_ok)
    assert sig.head == HEAD and "diff" in sig.sources
    # an earlier sent-back attempt (09:00) must not use the reused branch's tip
    sig = js.gather(_item(started="2026-10-01 09:00",
                          ended="2026-10-01 09:30"),
                    workspace=ws, state_dir=state_dir,
                    reviews_dir=reviews, git=git_ok)
    assert sig.head == "" and sig.diff_stat == ""


def test_review_markdown_note_is_the_fallback(tmp_path):
    ws, state_dir, reviews = tmp_path / "ws", tmp_path / "state", tmp_path / "rev"
    _directive(ws)
    reviews.mkdir()
    (reviews / "AgentFlow--D.md").write_text("# Review note\nlooks fine\n",
                                           encoding="utf-8")
    sig = js.gather(_item(), workspace=ws, state_dir=state_dir,
                    reviews_dir=reviews, git=git_ok)
    assert "looks fine" in sig.review and "review" in sig.sources


def test_attach_signals_sets_signal_and_directive_text(tmp_path):
    ws, state_dir, reviews = tmp_path / "ws", tmp_path / "state", tmp_path / "rev"
    _directive(ws)
    items = [_item(), {"repo": "Protected", "directive": "X.md",
                       "started": "s", "ended": "e", "label": "accept",
                       "skip": "protected-skipped"}]
    js.attach_signals(items, workspace=ws, state_dir=state_dir,
                      reviews_dir=reviews, git=git_ok)
    assert "signal" in items[0] and items[0]["directive_text"].startswith("# D")
    assert "signal" not in items[1]      # a skipped item is never opened
