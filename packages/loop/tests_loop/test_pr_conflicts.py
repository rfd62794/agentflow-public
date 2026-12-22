"""`agentflow pr-conflicts`: the open-PR conflict map (merge-tree plumbing),
against a real temp repo reproducing the 2026-10-01 mirror-org set -
#11/#12 in silver.py, #14/#11 in test_doctor.py, #14/#12 in silver.py - plus a
branch that conflicts with main itself and one already merged.
"""

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import beat_report, pr_conflicts


def _run(repo: Path, *args) -> str:
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t",
                           "-c", "user.email=t@e", *args],
                          check=True, capture_output=True, text=True).stdout


def _git(repo, *args):
    """The verify._git shape: (code, stdout+stderr)."""
    p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def _commit_on(repo: Path, branch: str, start: str, edits: dict, msg: str) -> None:
    _run(repo, "checkout", "-q", "-b", branch, start)
    for name, content in edits.items():
        (repo / name).write_text(content, encoding="utf-8")
    _run(repo, "add", ".")
    _run(repo, "commit", "-q", "-m", msg)
    _run(repo, "checkout", "-q", "main")


def _fixture_repo(path: Path) -> Path:
    """main: c0 -> c1 (adds m.py) -> c2 (changes x.py). Branch heads:

    - `merged`: at c1, an ancestor of main - already merged in;
    - `vsbase`: from c0, a different x.py - conflicts with main;
    - `b11`: from c0, silver.py line s1 and test_doctor.py line t1;
    - `b12`: from c0, silver.py lines s1 and s10;
    - `b14`: from c0, silver.py line s10 and test_doctor.py line t1.

    b11/b12 overlap at s1; b11/b14 at t1; b12/b14 at s10 - the three pairs.
    All three are clean against main: main only touched m.py and x.py."""
    repo = path
    repo.mkdir(parents=True, exist_ok=True)
    _run(repo, "init", "-q", "-b", "main")
    (repo / "silver.py").write_text(
        "".join(f"s{i}\n" for i in range(1, 11)), encoding="utf-8")
    (repo / "test_doctor.py").write_text("t1\nt2\n", encoding="utf-8")
    (repo / "x.py").write_text("x\n", encoding="utf-8")
    _run(repo, "add", ".")
    _run(repo, "commit", "-q", "-m", "c0")
    (repo / "m.py").write_text("m\n", encoding="utf-8")
    _run(repo, "add", ".")
    _run(repo, "commit", "-q", "-m", "c1")
    _run(repo, "branch", "merged")                    # c1, now behind main
    (repo / "x.py").write_text("x-base\n", encoding="utf-8")
    _run(repo, "add", ".")
    _run(repo, "commit", "-q", "-m", "c2")

    _commit_on(repo, "vsbase", "HEAD~1", {"x.py": "x-branch\n"}, "vsbase")
    _commit_on(repo, "b11", "HEAD~2",
               {"silver.py": "s1-11\n" + "s2\ns3\ns4\ns5\ns6\ns7\ns8\ns9\ns10\n",
                "test_doctor.py": "t1-11\nt2\n"}, "b11")
    _commit_on(repo, "b12", "HEAD~2",
               {"silver.py": "s1-12\n" + "s2\ns3\ns4\ns5\ns6\ns7\ns8\ns9\ns10-12\n"},
               "b12")
    _commit_on(repo, "b14", "HEAD~2",
               {"silver.py": "s1\ns2\ns3\ns4\ns5\ns6\ns7\ns8\ns9\ns10-14\n",
                "test_doctor.py": "t1-14\nt2\n"}, "b14")
    return repo


def _track(repo: Path, *branches) -> None:
    """Last-fetch tracking refs: the CLI and beat line read origin/<branch>."""
    for b in branches:
        _run(repo, "update-ref", f"refs/remotes/origin/{b}", b)


def _refs(*names):
    return [(n, n) for n in names]


# --- the map ---------------------------------------------------------------


def test_the_2026_10_01_pairs_and_per_ref_status(tmp_path):
    repo = _fixture_repo(tmp_path)
    cmap = pr_conflicts.conflict_map(
        _git, repo,
        _refs("b11", "b12", "b14", "vsbase", "merged"), base="main")
    status = {r.label: (r.status, tuple(r.conflicts)) for r in cmap.refs}
    assert status == {"b11": ("clean", ()),
                      "b12": ("clean", ()),
                      "b14": ("clean", ()),
                      "vsbase": ("conflicting", ("x.py",)),
                      "merged": ("merged", ())}
    pairs = {(p.a, p.b): tuple(p.files) for p in cmap.pairs}
    assert pairs == {("b11", "b12"): ("silver.py",),
                     ("b11", "b14"): ("test_doctor.py",),
                     ("b12", "b14"): ("silver.py",)}


def test_an_unresolvable_ref_is_unresolved_not_an_error(tmp_path):
    repo = _fixture_repo(tmp_path)
    cmap = pr_conflicts.conflict_map(_git, repo, _refs("b11", "nope"), base="main")
    assert [(r.label, r.status) for r in cmap.refs] == \
        [("b11", "clean"), ("nope", "unresolved")]
    assert cmap.pairs == []


def test_a_missing_base_marks_every_resolved_ref_error(tmp_path):
    repo = _fixture_repo(tmp_path)
    cmap = pr_conflicts.conflict_map(_git, repo, _refs("b11"), base="gone")
    assert cmap.refs[0].status == "error"
    assert "gone" in cmap.refs[0].detail


def test_the_compact_line_matches_the_beat_format(tmp_path):
    repo = _fixture_repo(tmp_path)
    cmap = pr_conflicts.conflict_map(
        _git, repo, _refs("b11", "b12", "b14", "vsbase"), base="main")
    assert pr_conflicts.compact(cmap) == \
        ("b11<>b12 silver.py; b11<>b14 test_doctor.py; b12<>b14 silver.py; "
         "vsbase vs main x.py")


# --- the CLI ----------------------------------------------------------------


def _args(**kw):
    base = dict(repo=".", base="main", refs=None, json=False, fetch=False,
                slug=None)
    base.update(kw)
    return SimpleNamespace(**base)


def test_cli_json_shape(tmp_path, capsys):
    repo = _fixture_repo(tmp_path)
    rc = pr_conflicts.main(
        _args(repo=str(repo), refs="b11,b12,b14,vsbase,merged", json=True),
        git=_git)
    body = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert body["base"] == "main"
    assert [r["status"] for r in body["refs"]] == \
        ["clean", "clean", "clean", "conflicting", "merged"]
    assert body["refs"][3]["conflicts"] == ["x.py"]
    assert {(p["a"], p["b"], tuple(p["files"])) for p in body["pairs"]} == {
        ("b11", "b12", ("silver.py",)),
        ("b11", "b14", ("test_doctor.py",)),
        ("b12", "b14", ("silver.py",))}


def test_cli_discovers_open_prs_through_merge_ready(tmp_path, capsys, monkeypatch):
    """With no --refs the refs come from merge_ready.list_prs - the same
    `gh pr list` prs-ensure reads - as origin/<headRefName> labelled #n."""
    repo = _fixture_repo(tmp_path)
    _track(repo, "b11", "b12", "b14")
    monkeypatch.setattr(pr_conflicts.merge_ready, "slug_of", lambda root: "o/r")
    seams = SimpleNamespace(gh=lambda *a: json.dumps([
        {"number": 11, "headRefName": "b11"},
        {"number": 12, "headRefName": "b12"},
        {"number": 14, "headRefName": "b14"}]))
    rc = pr_conflicts.main(_args(repo=str(repo), slug="o/r"), git=_git, seams=seams)
    out = capsys.readouterr().out
    assert rc == 0
    assert "#11 origin/b11: clean" in out
    assert "#11<>#12 silver.py" in out


def test_cli_requires_refs_when_discovery_has_no_network(tmp_path, capsys):
    """gh failing means no open-PR list: the CLI says so and points at --refs."""
    repo = _fixture_repo(tmp_path)
    seams = SimpleNamespace(gh=lambda *a: None)
    rc = pr_conflicts.main(_args(repo=str(repo), slug="o/r"), git=_git, seams=seams)
    assert rc == 1
    assert "--refs" in capsys.readouterr().out


# --- the beat-report line ----------------------------------------------------


def _settings(tmp_path):
    return SimpleNamespace(state_dir=tmp_path / "state",
                           workspace=tmp_path / "ws", protected=frozenset())


def _cache(tmp_path, prs) -> Path:
    path = tmp_path / "state" / "open-prs.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"prs": prs}), encoding="utf-8")
    return path


def test_conflicts_line_from_the_cached_pr_list(tmp_path):
    repo = _fixture_repo(tmp_path / "ws" / "Mirror")
    _track(repo, "main", "b11", "b12", "b14", "vsbase")
    _cache(tmp_path, [{"repo": "o/Mirror", "number": 11, "branch": "b11"},
                      {"repo": "o/Mirror", "number": 12, "branch": "b12"},
                      {"repo": "o/Mirror", "number": 14, "branch": "b14"},
                      {"repo": "o/Mirror", "number": 9, "branch": "vsbase"}])
    line = beat_report._conflicts_line(_settings(tmp_path), _git)
    assert line == ("conflicts: #11<>#12 silver.py; #11<>#14 test_doctor.py; "
                    "#12<>#14 silver.py; #9 vs main x.py")


def test_conflicts_line_omitted_without_a_cache(tmp_path):
    assert beat_report._conflicts_line(_settings(tmp_path), _git) is None


def test_conflicts_line_omitted_for_repos_with_no_checkout(tmp_path):
    _cache(tmp_path, [{"repo": "o/Elsewhere", "number": 1, "branch": "b"}])
    assert beat_report._conflicts_line(_settings(tmp_path), _git) is None


def test_conflicts_line_none_when_no_open_prs(tmp_path):
    _cache(tmp_path, [])
    assert beat_report._conflicts_line(_settings(tmp_path), _git) == \
        "conflicts: none"


def test_render_appends_the_conflicts_line_only_when_cheap(tmp_path):
    """The line rides the seams namespace; absent or None keeps six lines."""
    sm = SimpleNamespace(
        swarm=lambda: {"self": {}, "peers": {"items": []}},
        mail_new=lambda: [], dead=lambda: [], decisions=lambda: [],
        git=lambda repo, *a: (-1, ""), held=lambda: [],
        conflicts=lambda: "conflicts: #11<>#12 silver.py")
    out = beat_report.render(_settings(tmp_path), sm)
    assert out.splitlines()[-1] == "conflicts: #11<>#12 silver.py"
    sm.conflicts = lambda: None
    assert len(beat_report.render(_settings(tmp_path), sm).splitlines()) == 6


# --- post-merge conflict mail -------------------------------------------------


def _map(*entries):
    """A ConflictMap from (label, status, files) triples - the diff helper's
    input shape without building repos."""
    cmap = pr_conflicts.ConflictMap(base="main")
    for label, status, files in entries:
        cmap.refs.append(pr_conflicts.RefReport(
            label=label, ref=label, status=status, conflicts=list(files)))
    return cmap


def test_newly_conflicted_is_only_the_refs_the_merge_just_broke():
    before = _map(("#11", "clean", ()), ("#12", "clean", ()),
                  ("#14", "conflicting", ("x.py",)), ("gone", "unresolved", ()))
    after = _map(("#12", "conflicting", ("silver.py",)),
                 ("#14", "conflicting", ("x.py",)),
                 ("gone", "unresolved", ()))
    got = pr_conflicts.newly_conflicted(before, after)
    assert [(r.label, r.conflicts) for r in got] == [("#12", ["silver.py"])]


def test_newly_conflicted_mails_again_when_the_file_set_changes():
    before = _map(("#12", "conflicting", ("x.py",)))
    after = _map(("#12", "conflicting", ("x.py", "y.py")))
    assert [r.label for r in pr_conflicts.newly_conflicted(before, after)] == ["#12"]


def test_a_steady_state_conflict_is_never_newly_conflicted():
    same = _map(("#12", "conflicting", ("x.py",)))
    assert pr_conflicts.newly_conflicted(same, same) == []


_QUEUE_BLOCK = """\
# {stem}

<!-- queue:start -->
## Queue

| Field | Value |
|---|---|
| Status | Review |
| Assigned to | {assignee} |
| Branch | {branch} |
<!-- queue:end -->
"""


def _directive(root: Path, stem: str, *, assignee="devin-laptop",
               branch="directive/agentflow-x-directive") -> None:
    d = root / "docs" / "directives"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{stem}.md").write_text(
        _QUEUE_BLOCK.format(stem=stem, assignee=assignee, branch=branch),
        encoding="utf-8")


def test_owner_of_names_the_assignee_of_the_directive_the_branch_serves(tmp_path):
    repo = tmp_path / "AgentFlow"
    _directive(repo, "X_Directive")
    assert pr_conflicts.owner_of(repo, "directive/agentflow-x-directive") == \
        "devin-laptop"


def test_owner_of_is_none_for_branches_no_directive_claims(tmp_path):
    repo = tmp_path / "AgentFlow"
    _directive(repo, "X_Directive")
    assert pr_conflicts.owner_of(repo, "feature/hand-pushed") is None
    assert pr_conflicts.owner_of(repo, "directive/agentflow-other") is None
    assert pr_conflicts.owner_of(tmp_path / "nodocs", "directive/agentflow-x-directive") \
        is None


def test_the_conflict_mail_names_the_files_and_the_pr_that_landed():
    text = pr_conflicts.conflict_mail_text(12, "directive/agentflow-x-directive",
                                           11, ["silver.py"])
    assert "#12" in text and "silver.py" in text and "#11" in text


def test_sweep_mails_the_owner_of_a_branch_its_merge_just_broke(tmp_path):
    """apply=True, real plumbing: #11 (b11) merges and breaks #12, whose branch
    is a directive branch owned by devin-laptop. #15 merges after and changes
    nothing for #12 - the guard sends no second mail."""
    from agentflow_loop import merge_ready
    repo = _fixture_repo(tmp_path / "AgentFlow")
    _directive(repo, "X_Directive", branch="directive/agentflow-x-directive")
    # Commit the directive on main: owner_of reads it off the worktree, and the
    # fake merges' `checkout main` must not sweep it away as untracked.
    _run(repo, "add", "docs/directives")
    _run(repo, "commit", "-q", "-m", "x directive")
    # #12's open PR is the b12 commit under the directive branch name; #15 only
    # ever touches m.py - its merge cannot change #12's conflicting set.
    _run(repo, "branch", "directive/agentflow-x-directive", "b12")
    _commit_on(repo, "b15", "main", {"m.py": "m-15\n"}, "b15")
    for ref in ("main", "b11", "b15", "directive/agentflow-x-directive"):
        _run(repo, "update-ref", f"refs/remotes/origin/{ref}", ref)

    head_by_pr = {11: "b11", 12: "directive/agentflow-x-directive", 15: "b15"}
    prs = [{"number": n, "title": f"PR {n}", "headRefName": head_by_pr[n],
            "headRefOid": "h", "baseRefName": "main", "isDraft": False}
           for n in (11, 12, 15)]
    sent = []

    def gh(*args):
        if args[:2] == ("pr", "list"):
            return json.dumps(prs)
        if args[:2] == ("pr", "view"):
            return json.dumps({"files": [], "comments": [], "headRefOid": "h",
                               "isDraft": False, "baseRefName": "main"})
        if args[:2] == ("pr", "merge"):
            branch = head_by_pr[int(args[2])]
            _run(repo, "checkout", "-q", "main")
            _run(repo, "merge", "-q", "--no-ff", "-m", f"merge {branch}", branch)
            _run(repo, "update-ref", "refs/remotes/origin/main", "main")
            return ""
        return ""

    def git(repo_, *a):                  # the map's plumbing is real; the fetch
        if a[:1] == ("fetch",):          # is the seam the test owns
            return 0, ""
        return _git(repo_, *a)

    def verify(branch, base):
        safe = branch != "directive/agentflow-x-directive"   # #12 is conflicted
        return SimpleNamespace(safe=safe, head="h",
                               line=f"safe-merge: verified h - {branch}",
                               reasons=[] if safe else ["merge conflicts"])

    seams = SimpleNamespace(gh=gh, git=git, verify=verify,
                            review_hold=lambda branch, head, view: None,
                            mail=lambda to, text: sent.append((to, text)))
    out = merge_ready.sweep(repo, slug="o/AgentFlow", apply=True, seams=seams)
    assert [(o.number, o.action) for o in out] == [
        (11, "merged"), (12, "conflict mail"), (12, "not safe"), (15, "merged")]
    assert len(sent) == 1
    to, text = sent[0]
    assert to == "devin-laptop"
    assert "#12" in text and "silver.py" in text and "#11" in text


def test_the_sweep_mails_nothing_when_the_map_is_unavailable(tmp_path):
    """No git repo at repo_root: the post-merge step is silent, never a sweep
    failure - the merge outcomes are exactly what they were before the step."""
    from agentflow_loop import merge_ready
    prs = [{"number": 1, "title": "PR 1", "headRefName": "b1",
            "headRefOid": "h", "baseRefName": "main", "isDraft": False}]
    sent = []
    seams = SimpleNamespace(
        gh=lambda *a: json.dumps(prs) if a[:2] == ("pr", "list") else
        json.dumps({"files": [], "comments": [], "headRefOid": "h",
                    "isDraft": False, "baseRefName": "main"})
        if a[:2] == ("pr", "view") else "",
        verify=lambda b, base: SimpleNamespace(
            safe=True, head="h", line="safe-merge: verified h", reasons=[]),
        review_hold=lambda branch, head, view: None,
        mail=lambda to, text: sent.append((to, text)))
    out = merge_ready.sweep(tmp_path, slug="o/R", apply=True, seams=seams)
    assert [(o.number, o.action) for o in out] == [(1, "merged")]
    assert sent == []


def test_a_broadcast_owner_is_never_mailed(tmp_path):
    """A directive `Assigned to` of `all` (or `*`) resolves to a broadcast
    address, not one mailbox: the notify step records the newly-conflicted PR
    but sends nothing - one broadcast mail per broken PR would blow the
    10-per-hour mail rule."""
    repo = _fixture_repo(tmp_path / "AgentFlow")
    _directive(repo, "X_Directive", assignee="all",
               branch="directive/agentflow-x-directive")
    _run(repo, "add", "docs/directives")
    _run(repo, "commit", "-q", "-m", "x directive")
    _run(repo, "branch", "directive/agentflow-x-directive", "b12")
    for ref in ("main", "directive/agentflow-x-directive"):
        _run(repo, "update-ref", f"refs/remotes/origin/{ref}", ref)
    # Land b11 on main: #12's branch now conflicts with main in silver.py.
    _run(repo, "checkout", "-q", "main")
    _run(repo, "merge", "-q", "--no-ff", "-m", "merge b11", "b11")
    _run(repo, "update-ref", "refs/remotes/origin/main", "main")
    sent = []

    def git(repo_, *a):
        if a[:1] == ("fetch",):
            return 0, ""
        return _git(repo_, *a)

    seams = SimpleNamespace(git=git, mail=lambda to, text: sent.append((to, text)))
    prs = [{"number": 12, "headRefName": "directive/agentflow-x-directive"}]
    outcomes, _ = pr_conflicts.notify_newly_conflicted(
        seams, repo, prs, {"number": 11}, {11}, _map(("#12", "clean", ())))
    assert sent == []
    assert [(o.number, o.action) for o in outcomes] == [(12, "conflict mail")]
    assert "broadcast" in outcomes[0].detail
