"""`agentflow publish` - the gated, audited, fast-forward-only path to rfd62794
(docs/directives/Rfd_Publish_Tool_Directive.md, sections 3-4a and 7).

Temp repos over the real git seam - never a network or SSH remote. The layout
mirrors the Tower's: `origin.git` is the mirror copy (origin), `rfd62794.git`
stands in for rfd62794/AgentFlow and is reached only through `[publish] url`,
and the working `repo` carries an `upstream` remote for drift-check fetches
whose pushurl is the literal `DISABLED` Robert sets by hand on the install
(directive §6.3). A plain `git push upstream` can therefore never work here and
the suite asserts the tool never relies on it: it pushes the configured url.
"""

import json
import subprocess
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import cli, config, pushing, rfd_publish, update

NOW = datetime(2026, 9, 25, 12, 0)


# --- seams and fixtures -------------------------------------------------------


def live_git(repo, *args, env=None):
    """The loop's git seam over real git: (code, combined output)."""
    r = subprocess.run(["git", "-C", str(repo), "-c", "user.name=test",
                        "-c", "user.email=test@example.com", *map(str, args)],
                       capture_output=True, text=True, env=env)
    return r.returncode, (r.stdout + r.stderr).strip()


def must_git(repo, *args):
    code, out = live_git(repo, *args)
    assert code == 0, f"git {' '.join(map(str, args))}: {out}"
    return out.strip()


def push_recorder(calls, live=True):
    """The tool's push seam: records every push, delegates to pushing.push."""
    def push(repo, url, refspec, gh_user=None, env_extra=None):
        calls.append({"url": str(url), "refspec": refspec,
                      "gh_user": gh_user, "env_extra": env_extra})
        if not live:
            return True, "ok"
        return pushing.push(repo, url, refspec, gh_user, env_extra=env_extra)
    return push


def make_repos(tmp_path):
    """origin.git + rfd62794.git bare, work `repo`, rfd-side pusher `other`.

    `repo`'s `upstream` remote fetches rfd62794.git but pushes DISABLED - the
    exact state Robert leaves on the install (directive §6.3).
    """
    origin, rfd = tmp_path / "origin.git", tmp_path / "rfd62794.git"
    repo, other = tmp_path / "repo", tmp_path / "other"
    must_git(tmp_path, "init", "-q", "-b", "main", "--bare", str(origin))
    must_git(tmp_path, "init", "-q", "-b", "main", "--bare", str(rfd))
    must_git(tmp_path, "init", "-q", "-b", "main", str(repo))
    (repo / "README.md").write_text("demo\n", encoding="utf-8")
    must_git(repo, "add", ".")
    must_git(repo, "commit", "-q", "-m", "init")
    must_git(repo, "remote", "add", "origin", str(origin))
    must_git(repo, "push", "-q", "-u", "origin", "main")
    must_git(repo, "push", "-q", str(rfd), "main:main")   # rfd62794 starts at base
    must_git(repo, "remote", "add", "upstream", str(rfd))
    must_git(repo, "remote", "set-url", "--push", "upstream", "DISABLED")
    must_git(repo, "fetch", "-q", "upstream")
    must_git(tmp_path, "clone", "-q", str(rfd), str(other))
    return origin, rfd, repo, other


def s(tmp_path, url, remote="upstream", pulse=None, **publish):
    """A settings namespace: [publish] url/remote plus whatever the test adds."""
    sd = tmp_path / "state"
    cfg = {"url": url, "remote": remote}
    cfg.update(publish)
    return SimpleNamespace(name="test-tower", state_dir=sd,
                           log_file=sd / "agentflow.log", publish=cfg,
                           source=None,
                           pulse=pulse or config.Pulse(tasks=(), auto_update="main"))


def commit_file(repo, name, text, msg):
    (repo / name).write_text(text, encoding="utf-8")
    must_git(repo, "add", ".")
    must_git(repo, "commit", "-q", "-m", msg)


def rfd_commit(other, name="rfd-side.txt", text="from the laptop's merges\n"):
    """A commit that exists on rfd62794's main only, pushed through `other`."""
    commit_file(other, name, text, "rfd-side work")
    must_git(other, "push", "-q", "origin", "main")


def org_commit(repo, name="org-side.txt", text="from the tower's queue\n"):
    commit_file(repo, name, text, "org-side work")
    must_git(repo, "push", "-q", "origin", "main")


def audit_lines(st_):
    try:
        return [json.loads(line) for line in
                rfd_publish.log_path(st_).read_text(encoding="utf-8").splitlines()
                if line.strip()]
    except OSError:
        return []


def log_lines(st_):
    try:
        return st_.log_file.read_text(encoding="utf-8")
    except OSError:
        return ""


# --- publish main --------------------------------------------------------------


def test_publish_main_fast_forwards_when_rfd62794_is_behind(tmp_path):
    origin, rfd, repo, _ = make_repos(tmp_path)
    org_commit(repo)                                   # org ahead, rfd behind
    st = s(tmp_path, str(rfd))
    calls = []
    out = rfd_publish.publish_main(repo, st, actor="cli", git=live_git,
                                   push=push_recorder(calls))
    head = must_git(repo, "rev-parse", "origin/main")
    assert out["ok"] and out["result"] == "published"
    assert must_git(rfd, "rev-parse", "main") == head
    assert must_git(origin, "rev-parse", "main") == head
    [call] = calls
    assert call["url"] == str(rfd) and call["refspec"] == f"{head}:refs/heads/main"
    [rec] = audit_lines(st)
    assert rec["verb"] == "publish main" and rec["result"] == "published"
    assert rec["ref"] == "refs/heads/main" and rec["new_sha"] == head
    assert rec["actor"] == "cli" and rec["old_sha"] and rec["timestamp"]


def test_publish_main_in_sync_pushes_nothing_but_still_audits(tmp_path):
    _, rfd, repo, _ = make_repos(tmp_path)
    st = s(tmp_path, str(rfd))
    calls = []
    out = rfd_publish.publish_main(repo, st, actor="cli", git=live_git,
                                   push=push_recorder(calls))
    assert out["ok"] and out["result"] == "in-sync"
    assert calls == []
    [rec] = audit_lines(st)
    assert rec["result"] == "in-sync" and rec["verb"] == "publish main"


def test_publish_main_refused_when_rfd62794_has_commits_org_lacks(tmp_path):
    """Negative control: rfd62794 ahead of org main, no --reconcile - refused
    before any git push is attempted, and the audit line points at --reconcile."""
    _, rfd, repo, other = make_repos(tmp_path)
    rfd_commit(other)
    st = s(tmp_path, str(rfd))
    calls = []
    out = rfd_publish.publish_main(repo, st, actor="cli", git=live_git,
                                   push=push_recorder(calls))
    assert not out["ok"] and out["result"] == "refused"
    assert "reconcile" in out["detail"]
    assert calls == []                                  # the refusal predates any push
    assert must_git(rfd, "rev-parse", "main") == must_git(other, "rev-parse", "main")
    [rec] = audit_lines(st)
    assert rec["result"] == "refused" and rec["verb"] == "publish main"


# --- publish branch -------------------------------------------------------------


def test_publish_branch_pushes_that_one_branch(tmp_path):
    _, rfd, repo, _ = make_repos(tmp_path)
    must_git(repo, "checkout", "-q", "-b", "directive/demo")
    commit_file(repo, "work.txt", "branch work\n", "branch work")
    st = s(tmp_path, str(rfd))
    calls = []
    out = rfd_publish.publish_branch(repo, st, "directive/demo", actor="cli",
                                     git=live_git, push=push_recorder(calls))
    assert out["ok"] and out["result"] == "published"
    head = must_git(repo, "rev-parse", "directive/demo")
    assert must_git(rfd, "rev-parse", "directive/demo") == head
    [call] = calls
    assert call["refspec"] == f"{head}:refs/heads/directive/demo"


def test_publish_branch_refused_when_not_fast_forward(tmp_path):
    _, rfd, repo, other = make_repos(tmp_path)
    must_git(repo, "checkout", "-q", "-b", "directive/demo")
    commit_file(repo, "work.txt", "v1\n", "v1")
    st = s(tmp_path, str(rfd))
    calls = []
    push = push_recorder(calls)
    out = rfd_publish.publish_branch(repo, st, "directive/demo", actor="cli",
                                     git=live_git, push=push)
    assert out["ok"]
    # the same branch name moves on rfd62794 past what the local one has
    must_git(other, "fetch", "-q", "origin")
    must_git(other, "checkout", "-q", "-b", "directive/demo", "origin/directive/demo")
    commit_file(other, "other.txt", "elsewhere\n", "rfd branch work")
    must_git(other, "push", "-q", "origin", "directive/demo")
    calls.clear()
    out = rfd_publish.publish_branch(repo, st, "directive/demo", actor="cli",
                                     git=live_git, push=push)
    assert not out["ok"] and out["result"] == "refused"
    assert calls == []
    assert audit_lines(st)[-1]["result"] == "refused"


# --- --reconcile -----------------------------------------------------------------


def test_reconcile_merges_and_pushes_both_remotes(tmp_path):
    origin, rfd, repo, other = make_repos(tmp_path)
    org_commit(repo)
    rfd_commit(other)                                   # diverged 1/1, different files
    st = s(tmp_path, str(rfd))
    calls = []
    out = rfd_publish.reconcile_main(repo, st, actor="test-pulse", git=live_git,
                                     push=push_recorder(calls))
    assert out["ok"] and out["result"] == "reconciled"
    merge = out["reconciled"]
    parents = must_git(repo, "rev-list", "--parents", "-n", "1", merge).split()
    assert len(parents) == 3                            # merge commit, never a rebase
    assert must_git(origin, "rev-parse", "main") == merge   # org first
    assert must_git(rfd, "rev-parse", "main") == merge      # then rfd62794
    [rec] = audit_lines(st)
    assert rec["result"] == "reconciled" and rec["verb"] == "publish --reconcile"
    assert rec["new_sha"] == merge


def test_reconcile_when_only_rfd62794_is_behind_is_a_plain_publish(tmp_path):
    _, rfd, repo, _ = make_repos(tmp_path)
    org_commit(repo)
    st = s(tmp_path, str(rfd))
    out = rfd_publish.reconcile_main(repo, st, actor="test-pulse", git=live_git,
                                     push=push_recorder([]))
    assert out["ok"] and out["result"] == "published"
    assert must_git(rfd, "rev-parse", "main") == must_git(repo, "rev-parse", "origin/main")


def test_reconcile_when_only_org_is_behind_mirrors_rfd_head(tmp_path):
    """org strictly behind rfd62794 (a PR merged there): the reconcile is a
    plain fast-forward mirror of origin - no merge commit is made and
    nothing pushes back to canonical (mail #687747: the every-2-min empty
    reconcile merges on rfd62794 main were this case, misfiled)."""
    origin, rfd, repo, other = make_repos(tmp_path)
    rfd_commit(other)                                   # rfd ahead, org behind
    st = s(tmp_path, str(rfd))
    calls = []
    out = rfd_publish.reconcile_main(repo, st, actor="test-pulse", git=live_git,
                                     push=push_recorder(calls))
    assert out["ok"] and out["result"] == "mirrored"
    head = must_git(other, "rev-parse", "main")
    assert must_git(origin, "rev-parse", "main") == head    # origin ff'd to rfd head
    assert calls == []                                      # nothing pushed to rfd62794
    [rec] = audit_lines(st)
    assert rec["result"] == "mirrored" and rec["verb"] == "publish --reconcile"
    assert rec["new_sha"] == head


def test_reconcile_refuses_on_a_conflict_and_leaves_both_remotes(tmp_path):
    """Both sides edit the same file: refused outright, no push to either remote,
    the conflict is audited and on_conflict fires (the pulse mails both humans)."""
    origin, rfd, repo, other = make_repos(tmp_path)
    org_commit(repo, "README.md", "org version\n")
    rfd_commit(other, "README.md", "rfd version\n")
    st = s(tmp_path, str(rfd))
    calls, mailed = [], []
    out = rfd_publish.reconcile_main(repo, st, actor="test-pulse", git=live_git,
                                     push=push_recorder(calls),
                                     on_conflict=lambda *a: mailed.append(a))
    assert not out["ok"] and out["result"] == "conflict"
    assert calls == []
    assert must_git(origin, "rev-parse", "main") == must_git(repo, "rev-parse", "origin/main")
    assert must_git(rfd, "rev-parse", "main") == must_git(other, "rev-parse", "main")
    [rec] = audit_lines(st)
    assert rec["result"] == "conflict" and "merge conflict" in rec["detail"]
    [(org, rfd_sha, detail)] = mailed
    assert org == must_git(repo, "rev-parse", "origin/main")
    assert rfd_sha == must_git(repo, "rev-parse", "upstream/main")


# --- --dry-run ---------------------------------------------------------------------


def test_dry_run_writes_nothing_and_audits_nothing(tmp_path):
    """Every verb under --dry-run: the ref, the old..new range and the check's
    verdict are reported; no git writes and no audit-log entry."""
    origin, rfd, repo, other = make_repos(tmp_path)
    org_commit(repo)
    rfd_commit(other)
    must_git(repo, "fetch", "-q", "upstream")           # dry-run never fetches itself
    must_git(repo, "checkout", "-q", "-b", "directive/demo")
    st = s(tmp_path, str(rfd))
    calls = []
    push = push_recorder(calls)
    rfd_tip = must_git(rfd, "rev-parse", "main")

    out = rfd_publish.publish_main(repo, st, dry_run=True, git=live_git, push=push)
    assert out["result"] == "dry-run" and "would refuse" in out["detail"]
    out = rfd_publish.publish_branch(repo, st, "directive/demo", dry_run=True,
                                     git=live_git, push=push)
    assert out["result"] == "dry-run" and "would push" in out["detail"]
    out = rfd_publish.reconcile_main(repo, st, dry_run=True, git=live_git, push=push)
    assert out["result"] == "dry-run" and "would merge" in out["detail"]

    assert calls == []
    assert not rfd_publish.log_path(st).exists()        # audited nothing
    assert must_git(rfd, "rev-parse", "main") == rfd_tip
    assert must_git(repo, "rev-parse", "origin/main") == must_git(repo, "rev-parse", "main")


# --- audit log and doctor ----------------------------------------------------------


def test_every_invocation_appends_one_audit_line_and_doctor_renders_it(tmp_path):
    _, rfd, repo, other = make_repos(tmp_path)
    st = s(tmp_path, str(rfd))
    push = push_recorder([])
    rfd_publish.publish_main(repo, st, actor="cli", git=live_git, push=push)
    rfd_commit(other)
    rfd_publish.publish_main(repo, st, actor="cli", git=live_git, push=push)
    recs = audit_lines(st)
    assert [r["result"] for r in recs] == ["in-sync", "refused"]
    want = {"timestamp", "actor", "verb", "ref", "old_sha", "new_sha",
            "result", "detail"}
    assert all(want <= set(r) for r in recs)
    section = "\n".join(rfd_publish.doctor_lines(st))
    assert "rfd62794 publish" in section and "publish main" in section
    assert "refused" in section


def test_doctor_section_caps_at_the_last_ten(tmp_path):
    st = s(tmp_path, "unused")
    for i in range(12):
        rfd_publish._audit(st, "publish main", "refs/heads/main", "", "",
                           "refused", f"n{i}", actor="cli")
    recs = rfd_publish.recent(st)
    assert len(recs) == 10 and recs[-1]["detail"] == "n11"


# --- the pulse step (section 4a) ---------------------------------------------------


def _update_seams(st, notes=None, calls=None):
    """update.run's seams over live git; everything else is a test double."""
    return SimpleNamespace(
        git=live_git, exists=lambda p: Path(p).exists(),
        uv_sync=lambda repo: (0, "synced"),
        stop_task=lambda name: True, start_task=lambda name: True,
        task_started=lambda name: NOW,
        notify=(notes if notes is not None else []).append,
        push=push_recorder(calls if calls is not None else []),
        devin=lambda exe, *a: (0, "current"), ps=lambda cmd: (0, ""),
        last_runs=lambda: {}, pid_alive=lambda pid: False,
        # The org-primary install this reconcile was built for: origin is the
        # copy of record here (a [repos.canonical_overrides] install). With
        # rfd62794 canonical, the org-side commit on HEAD would be local work
        # beyond queue bookkeeping and update refuses (test_update covers it).
        canonical_remote=lambda repo: "origin")


@pytest.fixture
def no_announce(monkeypatch):
    """_announce_main's fastpath relay: fire-and-forget HTTP to peers - never in tests."""
    from directive_queue_mcp import relay
    monkeypatch.setattr(relay, "announce", lambda *a, **kw: {})


def test_update_run_reconciles_drift_and_lands_it_on_the_checkout(tmp_path, monkeypatch,
                                                                no_announce):
    """§4a: the pulse (update.run inside liveness) merges upstream/main drift into
    org main, pushes both remotes, and the ordinary ff-only merge then lands the
    reconciled main on the live checkout - never an interactive session's job."""
    origin, rfd, repo, other = make_repos(tmp_path)
    org_commit(repo)
    rfd_commit(other)
    monkeypatch.setattr(update, "REPO_ROOT", repo)
    st = s(tmp_path, str(rfd))
    out = update.run(st, {}, NOW, _update_seams(st))
    assert out["updated"] and out["rfd"]["result"] == "reconciled"
    merge = must_git(repo, "rev-parse", "HEAD")
    assert must_git(origin, "rev-parse", "main") == merge
    assert must_git(rfd, "rev-parse", "main") == merge
    assert any(r["result"] == "reconciled" for r in audit_lines(st))


def test_update_run_ships_queue_commits_to_rfd62794_through_the_tool(tmp_path, monkeypatch,
                                                                    no_announce):
    """The queue-commit leg routes through publish_main (audited, ff-only), never
    the raw push_remotes loop - even with no push_remotes entries at all."""
    origin, rfd, repo, _ = make_repos(tmp_path)
    path = repo / "docs" / "directives" / "Q.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("# Q\n", encoding="utf-8")
    must_git(repo, "add", ".")
    must_git(repo, "commit", "-q", "-m", "Queue: Q.md none -> Queued (robert-claude)")
    monkeypatch.setattr(update, "REPO_ROOT", repo)
    st = s(tmp_path, str(rfd))
    out = update.run(st, {}, NOW, _update_seams(st))
    head = must_git(repo, "rev-parse", "HEAD")
    assert must_git(origin, "rev-parse", "main") == head
    assert must_git(rfd, "rev-parse", "main") == head
    recs = audit_lines(st)
    assert any(r["verb"] == "publish main" and r["result"] == "published"
               and r["actor"] == "auto-update" for r in recs)


def test_mirror_push_skips_rfd62794_but_mirrors_other_remotes(tmp_path):
    _, rfd, repo, _ = make_repos(tmp_path)
    pulse = config.Pulse(tasks=(), auto_update="main",
                         push_remotes=({"url": str(rfd), "gh_user": None},
                                       {"url": "https://m.example/x.git",
                                        "gh_user": None}))
    st = s(tmp_path, str(rfd), pulse=pulse)
    calls = []
    update._mirror_push(repo, st, SimpleNamespace(push=push_recorder(calls, live=False)))
    assert [c["url"] for c in calls] == ["https://m.example/x.git",
                                       "https://m.example/x.git"]
    assert "mirror push skipped" in log_lines(st)


def test_maybe_reconcile_is_inert_without_a_publish_url(tmp_path):
    _, rfd, repo, _ = make_repos(tmp_path)
    st = s(tmp_path, "")
    st.publish = {}

    def exploding(repo, *a, **k):
        raise AssertionError("git must not run when [publish] url is unset")

    assert rfd_publish.maybe_reconcile(repo, st, {},
                                       SimpleNamespace(git=exploding)) is None


def test_maybe_reconcile_mails_both_installs_on_a_conflict(tmp_path):
    origin, rfd, repo, other = make_repos(tmp_path)
    org_commit(repo, "README.md", "org version\n")
    rfd_commit(other, "README.md", "rfd version\n")
    st = s(tmp_path, str(rfd))
    sent = []
    seams = SimpleNamespace(git=live_git, push=push_recorder([]),
                            mail=lambda to, text, topic="": sent.append(to))
    out = rfd_publish.maybe_reconcile(repo, st, {}, seams, now=NOW)
    assert out["result"] == "conflict"
    assert sorted(sent) == sorted(rfd_publish.CONFLICT_MAIL_TO)


# --- negative controls --------------------------------------------------------------


def test_no_force_flag_and_no_force_refspec_reach_git(tmp_path):
    """Negative control: `--force` is not a flag argparse accepts (SystemExit
    before any git call), and a real publish+reconcile emits no `--force` and no
    `+refspec` through either seam."""
    with pytest.raises(SystemExit):
        cli.main(["publish", "main", "--force"])

    argv_log = []

    def git(repo, *args, env=None):
        argv_log.append(tuple(map(str, args)))
        return live_git(repo, *args, env=env)

    _, rfd, repo, other = make_repos(tmp_path)
    org_commit(repo)
    rfd_commit(other)
    st = s(tmp_path, str(rfd))
    calls = []
    rfd_publish.reconcile_main(repo, st, git=git, push=push_recorder(calls))
    flat = [a for argv in argv_log for a in argv] + [c["refspec"] for c in calls]
    assert flat
    assert not any(a == "--force" or a.startswith("+") or a == "--force-with-lease"
                   for a in flat)


# --- mirror: canonical -> a named remote (Canonical_Remote_Directive item d) ----------


def _forkcopy(repo, tmp_path):
    """A second bare remote named `forkcopy` - the fork direction
    this install pushes canonical's truth to."""
    bare = tmp_path / "forkcopy.git"
    must_git(tmp_path, "init", "-q", "-b", "main", "--bare", str(bare))
    must_git(repo, "remote", "add", "forkcopy", str(bare))
    return bare


def test_mirror_to_fast_forwards_main_onto_the_mirror(tmp_path):
    """The basic job: canonical's main lands on the mirror, ff-only, audited as
    `mirror to forkcopy` - and the [publish]-scoped gh_user never rides the push."""
    _, rfd, repo, other = make_repos(tmp_path)
    rfd_commit(other)                                   # canonical's main moved
    forkcopy = _forkcopy(repo, tmp_path)
    st = s(tmp_path, str(rfd), gh_user="rfd62794")
    calls = []
    results = rfd_publish.mirror_to(repo, st, "forkcopy", git=live_git,
                                    push=push_recorder(calls))
    head = must_git(repo, "rev-parse", "upstream/main")  # mirror_to fetched canon first
    assert [r["result"] for r in results] == ["published"]
    assert must_git(forkcopy, "rev-parse", "main") == head
    [call] = calls
    assert call["url"] == str(forkcopy)                   # the mirror's URL, not [publish]'s
    assert call["refspec"] == f"{head}:refs/heads/main"
    assert call["gh_user"] is None                       # rfd62794 creds stay in publish's lane
    [rec] = audit_lines(st)
    assert rec["verb"] == "mirror to forkcopy" and rec["result"] == "published"
    assert rec["ref"] == "refs/heads/main" and rec["new_sha"] == head


def test_mirror_to_refuses_when_the_mirror_has_diverged(tmp_path):
    """The mirror carries commits canonical lacks: refused before any push -
    ff-only applies in this direction too, and the detail names the remedy."""
    _, rfd, repo, _ = make_repos(tmp_path)
    forkcopy = _forkcopy(repo, tmp_path)
    commit_file(repo, "mirror-side.txt", "the mirror moved alone\n", "mirror side")
    must_git(repo, "push", "-q", "forkcopy", "main")      # forkcopy ahead of canonical
    st = s(tmp_path, str(rfd))
    calls = []
    results = rfd_publish.mirror_to(repo, st, "forkcopy", git=live_git,
                                    push=push_recorder(calls))
    [r] = results
    assert r["result"] == "refused" and "ahead of canonical" in r["detail"]
    assert "never force" in r["detail"]
    assert calls == []                                   # refused before git ever saw a push
    [rec] = audit_lines(st)
    assert rec["result"] == "refused" and rec["verb"] == "mirror to forkcopy"


def test_mirror_to_takes_branches_from_canonical_not_the_checkout(tmp_path):
    """branches=() means branches ON CANONICAL (`<canon>/<name>`): the local
    checkout never even created directive/demo - the tracking ref is the truth."""
    _, rfd, repo, other = make_repos(tmp_path)
    must_git(other, "checkout", "-q", "-b", "directive/demo")
    commit_file(other, "d.txt", "canon's branch\n", "directive work")
    must_git(other, "push", "-q", "origin", "directive/demo")     # on rfd62794 only
    forkcopy = _forkcopy(repo, tmp_path)
    st = s(tmp_path, str(rfd))
    calls = []
    results = rfd_publish.mirror_to(repo, st, "forkcopy",
                                    branches=("directive/demo",),
                                    git=live_git, push=push_recorder(calls))
    head = must_git(repo, "rev-parse", "upstream/directive/demo")
    assert [r["result"] for r in results] == ["published", "published"]
    assert must_git(forkcopy, "rev-parse", "directive/demo") == head
    assert calls[1]["refspec"] == f"{head}:refs/heads/directive/demo"
    assert live_git(repo, "rev-parse", "refs/heads/directive/demo")[0] != 0


def test_mirror_to_refuses_per_ref_and_keeps_going(tmp_path):
    """A branch canonical does not carry refuses for that ref alone - main
    still publishes. One bad ref never blocks the others."""
    _, rfd, repo, _ = make_repos(tmp_path)
    forkcopy = _forkcopy(repo, tmp_path)
    st = s(tmp_path, str(rfd))
    calls = []
    results = rfd_publish.mirror_to(repo, st, "forkcopy",
                                    branches=("directive/nope",),
                                    git=live_git, push=push_recorder(calls))
    assert [r["result"] for r in results] == ["published", "refused"]
    assert "nothing at upstream/directive/nope" in results[1]["detail"]
    assert len(calls) == 1
    assert [r["result"] for r in audit_lines(st)] == ["published", "refused"]


def test_mirror_to_refuses_an_unconfigured_remote_per_ref(tmp_path):
    _, rfd, repo, _ = make_repos(tmp_path)
    st = s(tmp_path, str(rfd))
    calls = []
    results = rfd_publish.mirror_to(repo, st, "nosuchremote",
                                    branches=("directive/x",),
                                    git=live_git, push=push_recorder(calls))
    assert [r["result"] for r in results] == ["refused", "refused"]
    assert all("nosuchremote has no url" in r["detail"] for r in results)
    assert calls == []
    assert len(audit_lines(st)) == 2                     # one line per refused ref


def test_mirror_to_is_a_noop_when_no_canonical_remote_exists(tmp_path):
    """Item (f), this direction: a checkout with no rfd62794 remote at all
    refuses cleanly - there is no canonical truth to mirror."""
    _, rfd, repo, _ = make_repos(tmp_path)
    must_git(repo, "remote", "remove", "upstream")
    must_git(repo, "remote", "set-url", "origin",
             "https://github.com/SomeTeam/repo.git")
    _forkcopy(repo, tmp_path)
    st = s(tmp_path, str(rfd))
    calls = []
    results = rfd_publish.mirror_to(repo, st, "forkcopy", git=live_git,
                                    push=push_recorder(calls))
    [r] = results
    assert r["result"] == "refused" and "no canonical remote" in r["detail"]
    assert calls == []


def test_mirror_to_never_pushes_back_to_canonical(tmp_path):
    """The direction is one-way: naming the canonical remote itself as the
    target refuses - publishing to canonical is publish_main/branch's job."""
    _, rfd, repo, _ = make_repos(tmp_path)
    st = s(tmp_path, str(rfd))
    calls = []
    results = rfd_publish.mirror_to(repo, st, "upstream", git=live_git,
                                    push=push_recorder(calls))
    [r] = results
    assert r["result"] == "refused" and "canonical remote" in r["detail"]
    assert calls == []


def test_mirror_to_dry_run_writes_nothing(tmp_path):
    _, rfd, repo, _ = make_repos(tmp_path)
    _forkcopy(repo, tmp_path)
    st = s(tmp_path, str(rfd))
    calls = []
    results = rfd_publish.mirror_to(repo, st, "forkcopy", dry_run=True,
                                    git=live_git, push=push_recorder(calls))
    [r] = results
    assert r["result"] == "dry-run" and "would push" in r["detail"]
    assert calls == []
    assert not rfd_publish.log_path(st).exists()         # audited nothing


def test_disabled_upstream_pushurl_is_never_relied_on(tmp_path):
    """Negative control: with `upstream`'s pushurl set to the literal DISABLED
    (Robert's §6.3 step - on the real install he edits the remote by hand; this
    test's `upstream` remote carries the same config), a plain `git push
    upstream main` fails to resolve a transport - while the tool still publishes
    through `[publish] url`, proving it never routes through the remote name."""
    _, rfd, repo, _ = make_repos(tmp_path)              # pushurl DISABLED in make_repos
    org_commit(repo)
    code, out = live_git(repo, "push", "upstream", "main")
    assert code != 0                                    # the transport cannot resolve
    st = s(tmp_path, str(rfd))
    result = rfd_publish.publish_main(repo, st, git=live_git, push=push_recorder([]))
    assert result["ok"] and result["result"] == "published"
    assert must_git(rfd, "rev-parse", "main") == must_git(repo, "rev-parse", "origin/main")


def test_no_publish_url_refuses_before_any_git_work(tmp_path):
    _, rfd, repo, _ = make_repos(tmp_path)
    st = s(tmp_path, "")
    st.publish = {}
    calls = []

    def git(repo, *a, **k):
        calls.append(a)
        return live_git(repo, *a, **k)

    out = rfd_publish.publish_main(repo, st, git=git, push=push_recorder([]))
    assert not out["ok"] and "no [publish] url" in out["detail"]
    assert calls == []                                  # refused before any git call
    [rec] = audit_lines(st)
    assert rec["result"] == "error"


# --- the CLI ------------------------------------------------------------------------


def test_cli_publish_main_and_branch(tmp_path, capsys):
    _, rfd, repo, _ = make_repos(tmp_path)
    org_commit(repo)
    st = s(tmp_path, str(rfd))
    args = SimpleNamespace(ref="main", name=None, reconcile=False, dry_run=False)
    rc = rfd_publish.cli(st, args, repo=repo, git=live_git, push=push_recorder([]))
    assert rc == 0
    out = capsys.readouterr().out
    assert "ok:" in out
    head = must_git(repo, "rev-parse", "main")
    args = SimpleNamespace(ref="branch", name="main", reconcile=False, dry_run=True)
    # a real branch this time
    must_git(repo, "checkout", "-q", "-b", "demo", head)
    args.name = "demo"
    rc = rfd_publish.cli(st, args, repo=repo, git=live_git, push=push_recorder([]))
    assert rc == 0 and "dry-run:" in capsys.readouterr().out


def test_cli_usage_errors(tmp_path):
    st = s(tmp_path, "unused")
    bad = [SimpleNamespace(ref="bogus", name=None, reconcile=False, dry_run=False),
           SimpleNamespace(ref="branch", name=None, reconcile=False, dry_run=False),
           SimpleNamespace(ref="branch", name="x", reconcile=True, dry_run=False)]
    for args in bad:
        assert rfd_publish.cli(st, args) == 2


# --- canonical == the publish remote: a mirror is never merged or published into it ----


def _mirror_seams(st, notes=None):
    return _update_seams(st, notes)


def test_a_diverged_org_mirror_is_never_merged_into_canonical(tmp_path):
    """2026-12-03: origin carried 32 commits canonical lacked. With rfd62794
    canonical, the pulse reconcile must touch neither remote for that."""
    origin, rfd, repo, other = make_repos(tmp_path)
    org_commit(repo)                      # a commit only the fork carries
    rfd_commit(other)                     # canonical moved on too
    org_before, rfd_before = must_git(origin, "rev-parse", "main"),         must_git(rfd, "rev-parse", "main")
    st = s(tmp_path, str(rfd))
    out = rfd_publish.maybe_reconcile(repo, st, {}, _mirror_seams(st), canonical="upstream")
    assert out["mirror_ahead"] == 1 and "never merged or published" in out["skipped"]
    assert must_git(origin, "rev-parse", "main") == org_before
    assert must_git(rfd, "rev-parse", "main") == rfd_before


def test_a_mirror_ahead_of_canonical_is_not_published_into_it(tmp_path):
    origin, rfd, repo, other = make_repos(tmp_path)
    org_commit(repo)                      # mirror strictly ahead: the old "plain publish"
    rfd_before = must_git(rfd, "rev-parse", "main")
    st = s(tmp_path, str(rfd))
    out = rfd_publish.maybe_reconcile(repo, st, {}, _mirror_seams(st), canonical="upstream")
    assert out["mirror_ahead"] == 1
    assert must_git(rfd, "rev-parse", "main") == rfd_before


def test_a_mirror_behind_canonical_still_catches_up_by_fast_forward(tmp_path):
    origin, rfd, repo, other = make_repos(tmp_path)
    rfd_commit(other)
    st = s(tmp_path, str(rfd))
    out = rfd_publish.maybe_reconcile(repo, st, {}, _mirror_seams(st), canonical="upstream")
    assert out["result"] == "mirrored"
    assert must_git(origin, "rev-parse", "main") == must_git(rfd, "rev-parse", "main")


def test_update_reports_a_mirror_ahead_of_canonical_once(tmp_path, monkeypatch, no_announce):
    origin, rfd, repo, other = make_repos(tmp_path)
    must_git(tmp_path, "clone", "-q", str(origin), str(tmp_path / "mirrorwork"))
    org_commit(tmp_path / "mirrorwork")           # mirror-only work; repo's HEAD stays at base
    must_git(repo, "fetch", "-q", "origin")
    rfd_commit(other)
    must_git(repo, "fetch", "-q", "upstream")
    monkeypatch.setattr(update, "REPO_ROOT", repo)
    st = s(tmp_path, str(rfd))
    notes, state = [], {}
    sm = _update_seams(st, notes)
    sm.canonical_remote = lambda r: "upstream"
    update.run(st, state, NOW, sm)
    update.run(st, state, NOW, sm)
    assert len([n for n in notes if "fork has commits" in n]) == 1

