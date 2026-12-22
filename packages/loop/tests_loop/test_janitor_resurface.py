"""resurface janitor kind: census + classify/act against tmp_path fakes - fake
queue rows, fake git seam answers, fake worktree dirs only, never a real ref
or the real agentflow.toml."""

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import janitor, janitor_resurface as rs

NOW = datetime(2026, 10, 15, 15, 0, 0, tzinfo=timezone.utc)
STAMP = "2026-10-12 09:00"


def settings(tmp_path, resurface_cfg=None, kinds=True):
    ws = tmp_path / "ws"
    ws.mkdir(parents=True, exist_ok=True)
    return SimpleNamespace(
        state_dir=tmp_path / "sd", workspace=ws, protected=frozenset(),
        janitor={"enabled": True, "dry_run": False,
                 "kinds": {"resurface": kinds},
                 "resurface": dict(resurface_cfg or {})})


def row(repo="Repo", file="Foo.md", status="Queued", log=(), branch="",
        assigned_to="devin", head=None):
    entries = log or (f"{STAMP} · robert-claude · Queued → {status}",)
    return SimpleNamespace(
        repo=repo, queue_name=file, queue_label=status,
        explicit_status=status, queue_log=tuple(entries), has_queue_block=True,
        path=Path(f"ws/{repo}/docs/directives/{file}"), branch=branch or None,
        assigned_to=assigned_to, last_modified=NOW.timestamp() - 90000,
        depends_on=[], _state=SimpleNamespace(branch=branch or None,
                                              head_commit=head,
                                              assigned_to=assigned_to))


def git_fake(answers=None, calls=None):
    """A git seam: canned (code,out) answers keyed on the args tuple after the
    repo path; every call lands in calls."""
    answers = answers or {}
    calls = calls if calls is not None else []

    def git(repo, *args):
        calls.append(args)
        return answers.get(args, (1, ""))
    git.calls = calls
    return git


def seams(tmp_path, *, rows=(), records=None, branches=None, worktrees=None,
          states=None, git=None, set_status=None, send_mail=None, prs=None,
          prs_present=True, protected=(), install="tower-b", repos=None):
    calls = {"set_status": [], "mail": []}

    def st(path):
        for d in rows:
            if d.path == path:
                return d._state
        return (states or {}).get(Path(path))

    sm = SimpleNamespace(
        rows=lambda: list(rows),
        read_state=st,
        run_record=lambda r, f: (records or {}).get((r, f)),
        repo_root=lambda repo: tmp_path / "ws" / repo,
        repos=lambda: list(repos) if repos is not None else
        sorted({d.repo for d in rows}),
        branches=branches or (lambda root: []),
        canonical_remote=lambda root, repo: "origin",
        default_branch=lambda root: "main",
        worktrees=worktrees or (lambda: []),
        worktrees_root=lambda: tmp_path / "wts",
        git=git or git_fake(),
        set_status=set_status or (lambda r, f, s, e, note=None, assigned_to=None:
                                  calls["set_status"].append(
                                      (r, f, s, e, note, assigned_to))
                                  or {"status": s}),
        send_mail=send_mail or (lambda s_, to, text, topic:
                                calls["mail"].append((to, text, topic)) or True),
        overseer_actor=lambda s: "devin-overseer",
        install_name=lambda: install,
        is_protected=lambda r: r in protected)
    if prs_present:
        sm.prs = prs or (lambda root: set())
    sm.calls = calls
    return sm


def run_pass(st, sm, now=NOW, dry_run=None):
    return janitor.janitor_pass(st, now, kinds={"resurface"},
                                seams=sm, dry_run=dry_run)


def report(st):
    p = Path(st.state_dir) / "janitor" / "resurface" / "report.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else None


def cls_of(rep, ref):
    return {r["ref"]: (r["class"], r["action"]) for r in rep["rows"]}[ref]


# --- gating -------------------------------------------------------------------


def test_the_kind_is_off_by_default(tmp_path):
    st = settings(tmp_path, kinds=False)
    out = run_pass(st, seams(tmp_path, rows=[row()]))
    assert any("resurface: disabled" in s for s in out["skipped"])
    assert report(st) is None


def test_dry_run_preview_writes_and_sends_nothing(tmp_path):
    st = settings(tmp_path, {"apply": True})
    sm = seams(tmp_path, rows=[row()])
    run_pass(st, sm, dry_run=True)
    assert not (tmp_path / "sd" / "janitor" / "resurface").exists()
    assert sm.calls["set_status"] == [] and sm.calls["mail"] == []


# --- one per classification row ------------------------------------------------


def test_protected_repo_is_kept(tmp_path):
    st = settings(tmp_path)
    sm = seams(tmp_path, rows=[row(repo="Prot")], protected={"Prot"})
    run_pass(st, sm)
    r = report(st)["rows"][0]
    assert r["class"] == "protected" and r["action"] == "keep"


def test_peer_owned_row_is_kept(tmp_path):
    st = settings(tmp_path)
    log = ("2026-10-15 10:00 · devin-laptop · Queued → Approved",)
    sm = seams(tmp_path, rows=[row(status="Approved", log=log)])
    run_pass(st, sm)
    assert report(st)["rows"][0]["class"] == "peer_owned"


def test_unpushed_branch_pushes_once_via_the_git_seam(tmp_path):
    st = settings(tmp_path, {"apply": True})
    calls = []
    git = git_fake({("rev-parse", "--verify", "--quiet",
                     "refs/remotes/origin/directive/x"): (1, ""),
                    ("rev-list", "--count", "directive/x",
                     "--not", "--remotes=origin"): (0, "3"),
                    ("push", "origin", "directive/x"): (0, "")}, calls)
    sm = seams(tmp_path, git=git, repos=["Repo"],
               branches=lambda root: [{"name": "directive/x",
                                       "committed": None, "committer": "D"}])
    run_pass(st, sm)
    pushes = [c for c in calls if c[0] == "push"]
    assert pushes == [("push", "origin", "directive/x")]
    r = cls_of(report(st), "directive/x")
    assert r == ("unpushed_branch", "salvage-push")


def test_unpushed_branch_push_failure_is_recorded_never_retried(tmp_path):
    st = settings(tmp_path, {"apply": True})
    calls = []
    git = git_fake({("rev-parse", "--verify", "--quiet",
                     "refs/remotes/origin/directive/x"): (1, ""),
                    ("rev-list", "--count", "directive/x",
                     "--not", "--remotes=origin"): (0, "3"),
                    ("push", "origin", "directive/x"): (1, "rejected")}, calls)
    sm = seams(tmp_path, git=git, repos=["Repo"],
               branches=lambda root: [{"name": "directive/x",
                                       "committed": None, "committer": "D"}])
    run_pass(st, sm)
    assert [c for c in calls if c[0] == "push"] == [("push", "origin",
                                                   "directive/x")]
    assert cls_of(report(st), "directive/x")[1].startswith("push failed")


def test_unpushed_branch_diverged_is_report_only_never_pushed(tmp_path):
    st = settings(tmp_path, {"apply": True})
    calls = []
    git = git_fake({("rev-parse", "--verify", "--quiet",
                     "refs/remotes/origin/directive/x"): (0, ""),
                    ("rev-parse", "origin/directive/x"): (0, "aaaa"),
                    ("rev-list", "--count",
                     "origin/directive/x..directive/x"): (0, "2"),
                    ("merge-base", "--is-ancestor", "origin/directive/x",
                     "directive/x"): (1, "")}, calls)
    sm = seams(tmp_path, git=git, repos=["Repo"],
               branches=lambda root: [{"name": "directive/x",
                                       "committed": None, "committer": "D"}])
    run_pass(st, sm)
    assert not [c for c in calls if c[0] == "push"]
    assert "not fast-forward" in cls_of(report(st), "directive/x")[1]


def test_status_lost_emits_queue_followup_not_a_row_write(tmp_path):
    st = settings(tmp_path, {"apply": True})
    d = row(status="Review", branch="directive/x", head="oldsha")
    git = git_fake({("rev-parse", "--verify", "--quiet",
                     "refs/remotes/origin/directive/x"): (0, ""),
                    ("rev-parse", "origin/directive/x"): (0, "newsha"),
                    ("merge-base", "--is-ancestor", "oldsha",
                     "origin/directive/x"): (0, "")})
    sm = seams(tmp_path, rows=[d], git=git)
    run_pass(st, sm)
    rep = report(st)
    assert cls_of(rep, "Foo.md") == ("status_lost", "queue_followup")
    assert rep["queue_followup"] and "Foo.md" in rep["queue_followup"][0]
    assert sm.calls["set_status"] == []


def test_orphan_worktree_and_wip_dirty_are_report_only(tmp_path):
    st = settings(tmp_path, {"apply": True})
    wt = tmp_path / "wts" / "Repo--ghost"
    wt.mkdir(parents=True)
    old = NOW.timestamp() - 5 * 86400
    os.utime(wt, (old, old))
    git = git_fake({("status", "--porcelain"): (0, " M f.py"),
                    ("rev-parse", "--abbrev-ref", "HEAD"): (0, "directive/g"),
                    ("rev-list", "--count", "main..directive/g"): (0, "4")})
    sm = seams(tmp_path, git=git, rows=[],
               worktrees=lambda: [{"path": str(wt), "name": "Repo--ghost"}])
    run_pass(st, sm)
    r = report(st)["rows"][0]
    # dirty + no live row + branch ahead: orphan wins the first hit
    assert r["class"] == "orphan_worktree" and r["action"] == "report-only"
    assert sm.calls["set_status"] == []
    assert not [c for c in git.calls if c[0] == "push"]


def test_wip_dirty_never_calls_a_write_seam(tmp_path):
    st = settings(tmp_path, {"apply": True})
    wt = tmp_path / "wts" / "Repo--live"
    wt.mkdir(parents=True)
    old = NOW.timestamp() - 10 * 86400
    os.utime(wt, (old, old))
    live = row(file="Live.md", status="In progress")
    git = git_fake({("status", "--porcelain"): (0, " M f.py")})
    calls = []
    sm = seams(tmp_path, git=git, rows=[live],
               worktrees=lambda: [{"path": str(wt), "name": "Repo--live"}])
    run_pass(st, sm)
    assert sm.calls["set_status"] == []
    assert not [c for c in git.calls if c[0] == "push"]


def test_approved_never_dispatched_refreshes(tmp_path):
    st = settings(tmp_path, {"apply": True})
    log = ("2026-10-13 09:00 · devin-ide (delegated) · Queued → Approved",)
    d = row(status="Approved", log=log)
    sm = seams(tmp_path, rows=[d], records={})
    run_pass(st, sm)
    assert cls_of(report(st), "Foo.md") == ("approved_never_dispatched",
                                            "refresh")
    assert sm.calls["set_status"] == [
        ("Repo", "Foo.md", "Approved", "Approved",
         sm.calls["set_status"][0][4], None)]


def test_approved_never_dispatched_repins_a_foreign_host_scope(tmp_path):
    st = settings(tmp_path, {"apply": True})
    log = ("2026-10-13 09:00 · robert-claude · Queued → Approved",)
    d = row(status="Approved", log=log, assigned_to="devin-laptop")
    sm = seams(tmp_path, rows=[d], records={})
    run_pass(st, sm)
    assert sm.calls["set_status"][0][5] == "devin"


def test_approved_never_dispatched_refusal_is_moved_never_retried(tmp_path):
    st = settings(tmp_path, {"apply": True})
    writes = []

    def refused(r, f, s, e, note=None, assigned_to=None):
        writes.append((r, f))
        return {"error": "cannot move Approved -> Approved"}

    log = ("2026-10-13 09:00 · robert-claude · Queued → Approved",)
    sm = seams(tmp_path, rows=[row(status="Approved", log=log)],
               records={}, set_status=refused)
    run_pass(st, sm)
    assert len(writes) == 1
    assert cls_of(report(st), "Foo.md")[1].startswith("moved")


def test_approved_too_young_is_not_a_finding(tmp_path):
    st = settings(tmp_path)
    log = ("2026-10-15 14:00 · robert-claude · Queued → Approved",)
    sm = seams(tmp_path, rows=[row(status="Approved", log=log)], records={})
    run_pass(st, sm)
    assert report(st)["rows"][0]["class"] == "unknown"


def test_review_no_pr_and_absent_prs_seam_skips(tmp_path):
    st = settings(tmp_path)
    d = row(status="Review", branch="directive/x")
    git = git_fake({("rev-parse", "--verify", "--quiet",
                     "refs/remotes/origin/directive/x"): (0, "")})
    sm = seams(tmp_path, rows=[d], git=git, prs=lambda root: {"other/br"})
    run_pass(st, sm)
    assert cls_of(report(st), "Foo.md") == ("review_no_pr", "queue_followup")
    # absent seam: the class is skipped, the row falls through to unknown
    st2 = settings(tmp_path / "b")
    sm2 = seams(tmp_path / "b", rows=[d], git=git, prs_present=False)
    run_pass(st2, sm2)
    assert report(st2)["rows"][0]["class"] == "unknown"


def test_needs_human_for_an_aged_robert_row(tmp_path):
    st = settings(tmp_path)
    log = ("2026-09-20 09:00 · robert-claude · Queued → Approved",)
    sm = seams(tmp_path, rows=[row(status="Queued", assigned_to="robert",
                                 log=log)], records={})
    run_pass(st, sm)
    cls, action = cls_of(report(st), "Foo.md")
    assert cls == "needs_human" and action == "report-only"


def test_cap_limits_actions(tmp_path):
    st = settings(tmp_path, {"apply": True, "max_actions_per_pass": 1})
    calls = []
    git = git_fake({("rev-parse", "--verify", "--quiet",
                     "refs/remotes/origin/directive/a"): (1, ""),
                    ("rev-parse", "--verify", "--quiet",
                     "refs/remotes/origin/directive/b"): (1, ""),
                    ("rev-list", "--count", "directive/a",
                     "--not", "--remotes=origin"): (0, "1"),
                    ("rev-list", "--count", "directive/b",
                     "--not", "--remotes=origin"): (0, "1"),
                    ("push", "origin", "directive/a"): (0, ""),
                    ("push", "origin", "directive/b"): (0, "")}, calls)
    sm = seams(tmp_path, git=git, repos=["Repo"], branches=lambda root: [
        {"name": "directive/a", "committed": None, "committer": "D"},
        {"name": "directive/b", "committed": None, "committer": "D"}])
    run_pass(st, sm)
    assert len([c for c in calls if c[0] == "push"]) == 1
    rep = report(st)
    actions = {r["ref"]: r["action"] for r in rep["rows"]}
    assert "max_actions_per_pass" in actions["directive/b"]


def test_janitor_py_stays_under_the_600_line_ratchet():
    src = Path(janitor.__file__).read_text(encoding="utf-8")
    assert len(src.splitlines()) <= 600


def test_doctor_reads_the_saved_report(tmp_path):
    st = settings(tmp_path)
    sm = seams(tmp_path, rows=[row()])
    run_pass(st, sm)
    rows = rs.doctor_checks(st, now=NOW)
    assert rows and rows[0][0] is True
    assert rows[0][1].startswith("resurface:")


def test_doctor_without_a_report_is_ok(tmp_path):
    rows = rs.doctor_checks(settings(tmp_path))
    assert rows == [(True, "resurface: no report yet - run "
                         "`agentflow janitor --kind resurface`")]


def test_report_md_sample(tmp_path):
    """The saved report.md shape - the §9 sample the directive's report asks
    for, generated from tmp_path fixtures only."""
    from agentflow_loop import janitor_resurface_report as rep
    data = {"ts": NOW.isoformat(timespec="seconds"), "apply": False,
            "dry_run": False, "actions": 0,
            "rows": [{"class": "unpushed_branch", "repo": "Repo",
                      "ref": "directive/x", "path": "", "age": 30.0,
                      "evidence": "directive/x is 3 commit(s) ahead of "
                      "origin - work exists only on this disk",
                      "action": "would salvage-push"},
                     {"class": "status_lost", "repo": "Repo",
                      "ref": "Foo.md", "path": "", "age": 54.0,
                      "evidence": "recorded head commit is an ancestor of "
                      "the remote branch tip - work landed newer than the "
                      "row knows", "action": "queue_followup"}],
            "queue_followup": ["Repo/Foo.md: status_lost - work landed "
                               "newer than the row knows"],
            "counts": {"unpushed_branch": 1, "status_lost": 1}}
    text = rep.render_markdown(data)
    print("\n" + text)
    assert "| status_lost | Repo/Foo.md" in text
    assert "queue_followup" in text


def test_janitor_resurface_config_loads_via_config_load(tmp_path):
    from agentflow_loop import config
    ws = tmp_path / "ws"
    ws.mkdir()
    p = tmp_path / "agentflow.toml"
    p.write_text(
        "[install]\nname = \"test\"\nworkspace = \""
        + ws.as_posix() + "\"\nstate_dir = \"" + (tmp_path / "sd").as_posix()
        + "\"\n[approvers]\nhumans = [\"robert\"]\n"
        + "[accounts.claude]\nauth_method = \"claude.ai\"\norg_id = \"o\"\n"
        + "[accounts.devin]\nteam_id = \"t\"\n"
        + "[janitor.resurface]\napply = false\nwip_age_days = 5\n"
        + "approved_age_hours = 48\nhuman_age_days = 10\n"
        + "mail_cooldown_min = 120\nmax_actions_per_pass = 4\n",
        encoding="utf-8")
    s = config.load(p)
    assert s.janitor["resurface"]["wip_age_days"] == 5
    assert s.janitor["resurface"]["approved_age_hours"] == 48
