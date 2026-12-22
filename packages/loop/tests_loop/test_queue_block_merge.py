"""Queue-block conflict auto-resolve for `agentflow publish --reconcile`
(docs/directives/Queue_Block_Merge_Driver_Directive.md).

Pure cases drive queue_block_merge.resolve() on string fixtures. The git cases
build a real throwaway repo under tmp_path - origin.git stands in for the org
copy and rfd62794.git for rfd62794/AgentFlow, the same layout as
test_rfd_publish.make_repos - and every git call runs with an empty
global/system config and a fixed author so the suite is machine-independent.
"""

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

from agentflow_core.domain import queue_block as qb
from agentflow_loop import queue_block_merge as qbm
from agentflow_loop import rfd_publish
from tests_loop.test_rfd_publish import audit_lines, push_recorder, s


# --- string fixtures ------------------------------------------------------------

B1 = "2026-10-14 · maker · none → Draft — created"
B2 = "2026-10-15 09:00 · robert-claude-laptop · Draft → Queued"
BASE_LOG = (B1, B2)


def _doc(status=None, log=(), body="# D\n\nBody.\n", rows=(), assigned="devin-any",
         branch="directive/d", base_branch="-"):
    """A directive file: `body` followed by one queue block."""
    field_rows = [
        f"| Status | {status or '-'} |",
        f"| Assigned to | {assigned} |",
        f"| Branch | {branch} |",
        f"| Base branch | {base_branch} |",
        *rows,
    ]
    block = "\n".join([
        qb.START, "## Queue", "", "| Field | Value |", "|---|---|", *field_rows,
        "", "**Status log**", *(f"- {e}" for e in log), qb.END,
    ])
    return body + "\n" + block + "\n"


def _merge(base, ours, theirs):
    return qbm.resolve(base, ours, theirs)


# --- pure resolver: log union ------------------------------------------------------


def test_union_of_status_log_lines_ordered_by_timestamp():
    """Interleaved stamps sort by timestamp; a line both sides appended lands once."""
    shared = "2026-10-15 09:45 · sync · block mirrored"
    ours_l = [*BASE_LOG, shared, "2026-10-15 10:00 · ours · Queued → Approved"]
    theirs_l = [*BASE_LOG, "2026-10-15 09:30 · theirs · Queued → Approved", shared]
    r = _merge(_doc("Queued", BASE_LOG), _doc("Approved", ours_l),
               _doc("Approved", theirs_l))
    assert r.ok, r.reason
    st = qb.parse(r.text)
    assert st.log == (B1, B2, "2026-10-15 09:30 · theirs · Queued → Approved",
                      shared, "2026-10-15 10:00 · ours · Queued → Approved")


def test_later_status_by_log_order_wins():
    """Both sides flipped Status differently: the later log transition's side wins."""
    base_log = [*BASE_LOG, "2026-10-15 09:30 · dispatcher · Approved → In progress"]
    ours = _doc("Review", [*base_log, "2026-10-15 10:00 · devin · In progress → Review"])
    theirs = _doc("Blocked",
                  [*base_log, "2026-10-15 09:55 · laptop · In progress → Blocked — died"])
    r = _merge(_doc("In progress", base_log), ours, theirs)
    assert r.ok, r.reason
    assert qb.parse(r.text).status == "Review"     # ours' transition is last in the union


def test_status_regression_refuses():
    """A side already at Done cannot be pulled back to the other side's Review."""
    base_log = [*BASE_LOG, "2026-10-15 09:30 · dispatcher · Approved → In progress"]
    ours = _doc("Done",
                [*base_log, "2026-10-15 09:50 · robert-claude · In progress → Done — merged"])
    theirs = _doc("Review", [*base_log, "2026-10-15 10:00 · devin · In progress → Review"])
    r = _merge(_doc("In progress", base_log), ours, theirs)
    assert not r.ok and "regress" in r.reason.lower()


def test_illegal_edge_in_unioned_log_refuses():
    """A unioned log line naming an edge the map does not carry (Approved → Done)."""
    base_log = [*BASE_LOG, "2026-10-15 09:10 · robert-claude-laptop · Queued → Approved"]
    ours = _doc("Done",
                [*base_log, "2026-10-15 10:00 · x · Approved → Done — typed by hand"])
    theirs = _doc("In progress",
                  [*base_log, "2026-10-15 09:30 · dispatcher · Approved → In progress"])
    r = _merge(_doc("Approved", base_log), ours, theirs)
    assert not r.ok and "transition" in r.reason.lower()


# --- pure resolver: outside text, markers, fields ----------------------------------


def test_conflict_outside_the_block_refuses():
    """Both sides changed the directive body differently - a real conflict stays."""
    log = [*BASE_LOG, "2026-10-15 10:00 · a · Queued → Approved"]
    r = _merge(_doc("Queued", BASE_LOG, body="# D\n\nBase body.\n"),
               _doc("Approved", log, body="# D\n\nOrg body.\n"),
               _doc("Approved", log, body="# D\n\nRfd body.\n"))
    assert not r.ok and "outside" in r.reason.lower()


def test_missing_or_duplicate_markers_refuse():
    base = _doc("Queued", BASE_LOG)
    good = _doc("Approved", [*BASE_LOG, "2026-10-15 10:00 · a · Queued → Approved"])
    missing_end = good.replace(qb.END + "\n", "")
    assert not _merge(base, missing_end, good).ok
    duplicated = good + "\n" + _doc("Approved", BASE_LOG).split("\n", 1)[-1]
    assert not _merge(base, duplicated, good).ok


def test_unparseable_block_refuses():
    """One start and one end marker but inverted - no block the grammar can read."""
    base = _doc("Queued", BASE_LOG)
    good = _doc("Approved", [*BASE_LOG, "2026-10-15 10:00 · a · Queued → Approved"])
    broken = "# D\n\nBody.\n\n" + qb.END + "\n\n## Queue\n\n" + qb.START + "\n"
    r = _merge(base, broken, good)
    assert not r.ok and "parse" in r.reason.lower()


def test_same_field_changed_differently_refuses():
    """A field the side rule does not cover, changed on both sides differently."""
    log = [*BASE_LOG, "2026-10-15 10:00 · a · Queued → Approved"]
    base = _doc("Queued", BASE_LOG, rows=["| Priority | normal |"])
    ours = _doc("Approved", log, rows=["| Priority | urgent |"])
    theirs = _doc("Approved", log, rows=["| Priority | low |"])
    r = _merge(base, ours, theirs)
    assert not r.ok and "priority" in r.reason.lower()


def test_one_sided_field_change_wins():
    """Assigned to changed on theirs alone: that wins even when ours holds Status."""
    base_log = [*BASE_LOG, "2026-10-15 09:30 · dispatcher · Approved → In progress"]
    ours = _doc("Review", [*base_log, "2026-10-15 10:00 · devin · In progress → Review"],
                branch="directive/ours")
    theirs = _doc("Blocked",
                  [*base_log, "2026-10-15 09:55 · laptop · In progress → Blocked — died"],
                  assigned="claude", branch="directive/theirs")
    r = _merge(_doc("In progress", base_log, branch="directive/base"), ours, theirs)
    assert r.ok, r.reason
    st = qb.parse(r.text)
    assert st.assigned_to == "claude"           # only theirs touched it - theirs wins
    assert st.branch == "directive/ours"        # both moved it - the chosen side's


# --- real git: throwaway repo under tmp_path ------------------------------------------


def _seams(tmp_path):
    """The repo's git seam, machine-independent: empty global/system gitconfig,
    a fixed author via -c (covers commit-tree too), and an env merge that keeps
    the plumbing env qbm builds (GIT_INDEX_FILE / object redirection)."""
    cfg = tmp_path / "empty.gitconfig"
    cfg.write_text("", encoding="utf-8")
    base_env = {"GIT_CONFIG_GLOBAL": str(cfg), "GIT_CONFIG_SYSTEM": str(cfg)}

    def live_git(repo, *args, env=None):
        e = {**os.environ, **base_env, **(env or {})}
        r = subprocess.run(["git", "-C", str(repo), "-c", "user.name=test",
                            "-c", "user.email=test@example.com", *map(str, args)],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", env=e)
        return r.returncode, (r.stdout + r.stderr).strip()

    def must_git(repo, *args):
        code, out = live_git(repo, *args)
        assert code == 0, f"git {' '.join(map(str, args))}: {out}"
        return out.strip()

    return live_git, must_git


def _make_repos(tmp_path, must_git, directive_text):
    """origin.git + rfd62794.git bare, work `repo`, rfd-side pusher `other`; the
    directive file sits in the shared base commit both remotes start from."""
    origin, rfd = tmp_path / "origin.git", tmp_path / "rfd62794.git"
    repo, other = tmp_path / "repo", tmp_path / "other"
    must_git(tmp_path, "init", "-q", "-b", "main", "--bare", str(origin))
    must_git(tmp_path, "init", "-q", "-b", "main", "--bare", str(rfd))
    must_git(tmp_path, "init", "-q", "-b", "main", str(repo))
    (repo / "README.md").write_text("demo\n", encoding="utf-8")
    d = repo / "docs" / "directives" / "D.md"
    d.parent.mkdir(parents=True)
    d.write_text(directive_text, encoding="utf-8")
    must_git(repo, "add", ".")
    must_git(repo, "commit", "-q", "-m", "init")
    must_git(repo, "remote", "add", "origin", str(origin))
    must_git(repo, "push", "-q", "-u", "origin", "main")
    must_git(repo, "push", "-q", str(rfd), "main:main")
    must_git(repo, "remote", "add", "upstream", str(rfd))
    must_git(repo, "remote", "set-url", "--push", "upstream", "DISABLED")
    must_git(repo, "fetch", "-q", "upstream")
    must_git(tmp_path, "clone", "-q", str(rfd), str(other))
    return origin, rfd, repo, other


def _diverge(repo, other, must_git, ours_text, theirs_text, name="D.md",
             ours_body=None, theirs_body=None):
    """Each side writes its own version of the directive, commits, pushes home;
    `repo` then fetches upstream so upstream/main names the rfd side."""
    d_repo = repo / "docs" / "directives" / name
    d_repo.write_text(ours_text, encoding="utf-8")
    must_git(repo, "add", ".")
    must_git(repo, "commit", "-q", "-m", "org side")
    must_git(repo, "push", "-q", "origin", "main")
    d_other = other / "docs" / "directives" / name
    d_other.write_text(theirs_text, encoding="utf-8")
    must_git(other, "add", ".")
    must_git(other, "commit", "-q", "-m", "rfd side")
    must_git(other, "push", "-q", "origin", "main")
    must_git(repo, "fetch", "-q", "upstream")


_BASE_LOG = [*BASE_LOG, "2026-10-15 09:30 · dispatcher · Approved → In progress"]
_OURS_LINE = "2026-10-15 10:00 · devin · In progress → Review"
_THEIRS_LINE = "2026-10-15 09:55 · laptop · In progress → Blocked — died"


def _queue_diverged(tmp_path):
    """The textbook recurring case: both sides flipped Status and logged a line."""
    live_git, must_git = _seams(tmp_path)
    ours = _doc("Review", [*_BASE_LOG, _OURS_LINE])
    theirs = _doc("Blocked", [*_BASE_LOG, _THEIRS_LINE])
    made = _make_repos(tmp_path, must_git, _doc("In progress", _BASE_LOG))
    origin, rfd, repo, other = made
    _diverge(repo, other, must_git, ours, theirs)
    return live_git, must_git, origin, rfd, repo, other


def test_real_repo_two_sided_queue_edit_resolves(tmp_path):
    live_git, must_git, _, _, repo, _ = _queue_diverged(tmp_path)
    org = must_git(repo, "rev-parse", "origin/main")
    rfd = must_git(repo, "rev-parse", "upstream/main")
    code, _ = live_git(repo, "merge-tree", "--write-tree", org, rfd)
    assert code != 0                              # a real conflict, by git's lights
    got = qbm.try_resolve_conflicts(repo, org, rfd, live_git)
    assert got is not None and list(got.files) == ["docs/directives/D.md"]
    st = qb.parse(must_git(repo, "show", f"{got.tree}:docs/directives/D.md"))
    assert st is not None and st.status == "Review"
    assert _OURS_LINE in st.log and _THEIRS_LINE in st.log


def test_real_repo_body_and_block_edit_both_sides_refuses(tmp_path):
    """A real content conflict stays a conflict even when the block resolves."""
    live_git, must_git = _seams(tmp_path)
    ours = _doc("Review", [*_BASE_LOG, _OURS_LINE], body="# D\n\nOrg body.\n")
    theirs = _doc("Blocked", [*_BASE_LOG, _THEIRS_LINE], body="# D\n\nRfd body.\n")
    origin, rfd, repo, other = _make_repos(tmp_path, must_git,
                                         _doc("In progress", _BASE_LOG))
    _diverge(repo, other, must_git, ours, theirs)
    org = must_git(repo, "rev-parse", "origin/main")
    rfd_sha = must_git(repo, "rev-parse", "upstream/main")
    assert qbm.try_resolve_conflicts(repo, org, rfd_sha, live_git) is None


# --- reconcile_main wiring -------------------------------------------------------------


def test_reconcile_main_flag_off_is_unchanged(tmp_path):
    """Default false: the same queue-block conflict still stops, audits, mails."""
    live_git, must_git, origin, rfd, repo, other = _queue_diverged(tmp_path)
    st = s(tmp_path, str(rfd))
    calls, mailed = [], []
    out = rfd_publish.reconcile_main(repo, st, actor="test-pulse", git=live_git,
                                     push=push_recorder(calls),
                                     on_conflict=lambda *a: mailed.append(a))
    assert not out["ok"] and out["result"] == "conflict"
    assert calls == [] and mailed
    assert must_git(origin, "rev-parse", "main") == must_git(repo, "rev-parse", "origin/main")
    assert must_git(rfd, "rev-parse", "main") == must_git(other, "rev-parse", "main")


def test_reconcile_main_flag_on_resolves_and_pushes_to_both_fake_remotes(tmp_path):
    live_git, must_git, origin, rfd, repo, other = _queue_diverged(tmp_path)
    st = s(tmp_path, str(rfd), auto_resolve_queue_block=True)
    calls, mailed = [], []
    out = rfd_publish.reconcile_main(repo, st, actor="test-pulse", git=live_git,
                                     push=push_recorder(calls),
                                     on_conflict=lambda *a: mailed.append(a))
    assert out["ok"] and out["result"] == "reconciled", out
    merge = out["reconciled"]
    assert must_git(origin, "rev-parse", "main") == merge
    assert must_git(rfd, "rev-parse", "main") == merge
    assert mailed == []                            # nothing real conflicted - no mail
    st_ = qb.parse(must_git(repo, "show", f"{merge}:docs/directives/D.md"))
    assert _OURS_LINE in st_.log and _THEIRS_LINE in st_.log
    msg = must_git(repo, "log", "-1", "--format=%B", merge)
    assert "auto-resolved queue block in docs/directives/D.md" in msg
    [rec] = audit_lines(st)
    assert rec["result"] == "reconciled"
    assert "auto-resolved queue block in docs/directives/D.md" in rec["detail"]


def test_dry_run_writes_nothing_to_the_real_object_store(tmp_path):
    live_git, must_git, _, rfd, repo, _ = _queue_diverged(tmp_path)
    st = s(tmp_path, str(rfd), auto_resolve_queue_block=True)
    objects = repo / ".git" / "objects"
    before = {p.relative_to(objects) for p in objects.rglob("*") if p.is_file()}
    out = rfd_publish.reconcile_main(repo, st, dry_run=True, git=live_git,
                                     push=push_recorder([]))
    after = {p.relative_to(objects) for p in objects.rglob("*") if p.is_file()}
    assert out["result"] == "dry-run" and "would auto-resolve" in out["detail"]
    assert "docs/directives/D.md" in out["detail"]
    assert after == before                          # scratch objects dir took the writes
    assert audit_lines(st) == []                    # and a dry run audits nothing
