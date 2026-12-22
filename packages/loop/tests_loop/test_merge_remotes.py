"""merge_remotes / merge_mirror / declared-suite: the fork-safe merge gate.

Remote parsing and PR resolution unit tests run on plain callables; the
merge-path tests reuse test_safe_merge's seam fixture so resolution runs the
same fake gh/git the rest of the gate does.
"""

import json
from types import SimpleNamespace

from agentflow_loop import (merge_remote_url, merge_remotes, safe_merge,
                            verify_suite)
from tests_loop.test_safe_merge import (H, evidence, merge_log, seams,
                                        settings, view)

SLUG = "o/Repo"
H2 = "c" * 40


def _git(remote_urls):
    def git(repo, *a):
        if a[:2] == ("remote", "-v"):
            return 0, "".join(f"{n}\t{u} (fetch)\n"
                              for n, u in remote_urls.items())
        return 0, ""
    return git


def _remotes(urls):
    return merge_remotes.github_remotes("repo", _git(urls))


def _gh(views, api_ok=True):
    def gh(*args):
        if args[:2] == ("pr", "view"):
            slug = args[args.index("--repo") + 1]
            v = views.get((slug, int(args[2])))
            return json.dumps(v) if v else None
        if args[:1] == ("api",):
            return "{}" if api_ok else None
        return ""
    return gh


def _view(n=8, head=H, branch="b8", title="real"):
    return {"number": n, "title": title, "headRefName": branch,
            "headRefOid": head, "baseRefName": "main", "state": "OPEN",
            "url": f"https://github.com/x/y/pull/{n}"}


# --- url + ssh-config parsing ------------------------------------------------

def test_slug_from_url_parses_the_usual_forms():
    f = merge_remote_url.slug_from_url
    assert f("https://github.com/o/r")[0] == "o/r"
    assert f("https://github.com/o/r.git")[0] == "o/r"
    assert f("git@github.com:o/r.git")[0] == "o/r"
    assert f("ssh://git@github.com/o/r")[0] == "o/r"
    assert f("not a url")[0] is None
    assert f("git@gitlab.com:o/r")[0] is None


def test_ssh_alias_resolves_through_the_config(tmp_path):
    cfg = tmp_path / "config"
    cfg.write_text("Host github.com-personal\n  HostName github.com\n"
                   "Host other\n  HostName gitlab.com\n", encoding="utf-8")
    f = merge_remote_url.slug_from_url
    assert f("git@github.com-personal:rfd62794/Agents.git", cfg)[0] \
        == "rfd62794/Agents"
    assert f("git@other:o/r", cfg)[0] is None
    assert f("git@unknown-alias:o/r", cfg)[0] is None


def test_github_remotes_dedups_by_slug_and_names_excluded(tmp_path):
    refs = _remotes({
        "origin": "https://github.com/mirror-org/Agents.git",
        "mirror": "https://github.com/mirror-org/Agents",
        "upstream": "git@gitlab.com:rfd62794/Agents.git"})
    gh = [r for r in refs if r.slug]
    assert [(r.name, r.slug) for r in gh] == [("origin", "mirror-org/Agents")]
    assert gh[0].names == ("origin", "mirror")
    assert refs[-1].slug == "" and "gitlab.com" in refs[-1].host_note


# --- resolve_pr --------------------------------------------------------------

def test_resolve_picks_the_fork_that_actually_has_the_pr():
    remotes = _remotes({"origin": "https://github.com/mirror-org/Agents.git",
                        "upstream": "https://github.com/rfd62794/Agents.git"})
    res = merge_remotes.resolve_pr(8, remotes, _gh(
        {("mirror-org/Agents", 8): _view()}), canonical="upstream")
    assert res.slug == "mirror-org/Agents" and res.remote == "origin"
    assert not res.defer and not res.error


def test_resolve_defers_on_different_heads_with_the_candidate_table():
    remotes = _remotes({"origin": "https://github.com/mirror-org/Agents.git",
                        "upstream": "https://github.com/rfd62794/Agents.git"})
    res = merge_remotes.resolve_pr(8, remotes, _gh(
        {("mirror-org/Agents", 8): _view(head=H),
         ("rfd62794/Agents", 8): _view(head=H2)}))
    assert res.defer == "ambiguous fork" and len(res.candidates) == 2


def test_resolve_uses_the_canonical_copy_of_a_mirrored_pr():
    remotes = _remotes({"origin": "https://github.com/mirror-org/Agents.git",
                        "upstream": "https://github.com/rfd62794/Agents.git"})
    res = merge_remotes.resolve_pr(8, remotes, _gh(
        {("mirror-org/Agents", 8): _view(),
         ("rfd62794/Agents", 8): _view()}), canonical="upstream")
    assert res.slug == "rfd62794/Agents" and res.remote == "upstream"


def test_resolve_defers_when_a_fork_lookup_fails():
    remotes = _remotes({"origin": "https://github.com/mirror-org/Agents.git",
                        "upstream": "https://github.com/rfd62794/Agents.git"})
    # upstream answers pr view but the api probe fails -> 'failed', a defer
    # even though origin has the PR
    views = {("mirror-org/Agents", 8): _view()}
    calls = []

    def gh(*args):
        calls.append(args)
        if args[:2] == ("pr", "view"):
            v = views.get((args[args.index("--repo") + 1], int(args[2])))
            return json.dumps(v) if v else None
        if args[:1] == ("api",):
            return "{}" if "mirror-org" in args[1] else None
        return ""

    res = merge_remotes.resolve_pr(8, remotes, gh)
    assert res.defer.startswith("lookup failed:") and "rfd62794" in res.defer


def test_resolve_errors_when_no_fork_has_the_pr():
    res = merge_remotes.resolve_pr(9, _remotes(
        {"origin": "https://github.com/o/r.git"}), _gh({}))
    assert "no open PR" in res.error


def test_resolve_expect_head_pins_one_candidate():
    remotes = _remotes({"origin": "https://github.com/mirror-org/Agents.git",
                        "upstream": "https://github.com/rfd62794/Agents.git"})
    res = merge_remotes.resolve_pr(8, remotes, _gh(
        {("mirror-org/Agents", 8): _view(head=H),
         ("rfd62794/Agents", 8): _view(head=H2)}),
        expect_head=H[:12])
    assert res.slug == "mirror-org/Agents"
    res = merge_remotes.resolve_pr(8, remotes, _gh(
        {("mirror-org/Agents", 8): _view(head=H)}),
        expect_head="f" * 12)
    assert "no candidate head" in res.error


def test_resolve_only_remote_restricts_the_lookup():
    remotes = _remotes({"origin": "https://github.com/mirror-org/Agents.git",
                        "upstream": "https://github.com/rfd62794/Agents.git"})
    res = merge_remotes.resolve_pr(8, remotes, _gh(
        {("rfd62794/Agents", 8): _view()}), only_remote="upstream")
    assert res.slug == "rfd62794/Agents"
    res = merge_remotes.resolve_pr(8, remotes, _gh({}), only_remote="zzz")
    assert "no github remote named" in res.error


# --- the merge path through the seams fixture ---------------------------------

def test_merge_resolves_the_pr_on_the_fork_that_hosts_it(tmp_path):
    """The 2026-11-09 incident, replayed: PR #8 lives on origin's fork, not on
    canonical's - the merge must target mirror-org/Agents, pinned."""
    st = settings(tmp_path)
    evidence(tmp_path, "b8", H, st)
    v = dict(view(8, branch="b8", head=H))
    sm, calls = seams(tmp_path, views={f"mirror-org/{tmp_path.name}:8": v},
                      remote_urls={
                          "origin": f"https://github.com/mirror-org/{tmp_path.name}.git",
                          "upstream": f"https://github.com/rfd62794/{tmp_path.name}.git"})
    out = safe_merge.merge(tmp_path, ["8"], apply=True, settings=st, seams=sm)
    assert out[0].action == "merged"
    merges = [c for c in calls if c[:2] == ("gh", "pr") and c[2] == "merge"]
    assert f"--repo mirror-org/{tmp_path.name}" in " ".join(merges[0])
    assert out[0].target.startswith("target: mirror-org/")


def test_merge_defers_on_an_ambiguous_pr_number(tmp_path):
    st = settings(tmp_path)
    sm, calls = seams(tmp_path, views={
        f"mirror-org/{tmp_path.name}:8": dict(view(8, head=H, branch="b8")),
        f"rfd62794/{tmp_path.name}:8": dict(view(8, head=H2, branch="b8"))},
        remote_urls={
            "origin": f"https://github.com/mirror-org/{tmp_path.name}.git",
            "upstream": f"https://github.com/rfd62794/{tmp_path.name}.git"})
    out = safe_merge.merge(tmp_path, ["8"], apply=True, settings=st, seams=sm)
    assert out[0].action == "deferred" and "ambiguous fork" in out[0].detail
    assert not [c for c in calls if c[:2] == ("gh", "pr") and c[2] == "merge"]
    assert safe_merge._exit_code(out) == 4


def test_merge_head_pin_and_remote_flag_disambiguate(tmp_path):
    st = settings(tmp_path)
    evidence(tmp_path, "b8", H, st)
    evidence(tmp_path, "b8", H2, st)
    sm, calls = seams(tmp_path, views={
        f"mirror-org/{tmp_path.name}:8": dict(view(8, head=H, branch="b8")),
        f"rfd62794/{tmp_path.name}:8": dict(view(8, head=H2, branch="b8"))},
        remote_heads={"origin/b8": H, "upstream/b8": H2},
        remote_urls={
            "origin": f"https://github.com/mirror-org/{tmp_path.name}.git",
            "upstream": f"https://github.com/rfd62794/{tmp_path.name}.git"})
    # the stock verify reports head=H on every call; here each remote's branch
    # head differs, so the report must come back for the remote being merged
    sm.verify = lambda branch, base="main", remote="origin", fetch=True: \
        SimpleNamespace(
            safe=True, head={"upstream": H2}.get(remote, H), base_sha="b" * 40,
            counts={}, reasons=[], merged_tree="t" * 40,
            line="safe-merge: verified abc - suite -> 1 passed, 0 failed")
    out = safe_merge.merge(tmp_path, [f"8@{H[:12]}"], apply=True,
                           settings=st, seams=sm)
    assert out[0].action == "merged" and "mirror-org" in out[0].target
    out = safe_merge.merge(tmp_path, ["8"], apply=True,
                           only_remote="upstream", settings=st, seams=sm)
    assert out[0].action == "merged" and "rfd62794" in out[0].target


def test_merge_logs_the_resolved_slug(tmp_path):
    st = settings(tmp_path)
    evidence(tmp_path, "b8", H, st)
    sm, calls = seams(tmp_path, views={8: view(8, branch="b8", head=H)})
    out = safe_merge.merge(tmp_path, ["8"], apply=True, settings=st, seams=sm)
    assert out[0].action == "merged"
    merged = [r for r in merge_log(st) if r["result"] == "merged"]
    assert merged[0]["slug"] == f"o/{tmp_path.name}"


def test_mirror_pushes_the_merged_base_to_the_other_fork(tmp_path):
    st = settings(tmp_path)
    evidence(tmp_path, "b8", H, st)
    sm, calls = seams(tmp_path, views={8: view(8, branch="b8", head=H)},
                      remote_heads={"origin/b8": H, "origin/main": "m" * 40,
                                    "upstream/main": "o" * 40},
                      remote_urls={
                          "origin": f"https://github.com/mirror-org/{tmp_path.name}.git",
                          "upstream": f"https://github.com/rfd62794/{tmp_path.name}.git"})
    out = safe_merge.merge(tmp_path, ["8"], apply=True, settings=st, seams=sm)
    actions = [o.action for o in out]
    assert "mirrored" in actions
    pushes = [c for c in calls if c[:2] == ("git", "push")]
    assert any("upstream" in c and "origin/main:refs/heads/main" in c
               for c in pushes)


def test_mirror_dry_run_reports_would_mirror(tmp_path):
    st = settings(tmp_path)
    evidence(tmp_path, "b8", H, st)
    sm, calls = seams(tmp_path, views={8: view(8, branch="b8", head=H)},
                      remote_heads={"origin/b8": H, "origin/main": "m" * 40,
                                    "upstream/main": "o" * 40},
                      remote_urls={
                          "origin": f"https://github.com/mirror-org/{tmp_path.name}.git",
                          "upstream": f"https://github.com/rfd62794/{tmp_path.name}.git"})
    out = safe_merge.merge(tmp_path, ["8"], settings=st, seams=sm)
    assert any(o.action == "would mirror" for o in out)
    assert not [c for c in calls if c[:2] == ("git", "push")]


def test_mirror_skips_a_diverged_base(tmp_path):
    st = settings(tmp_path)
    evidence(tmp_path, "b8", H, st)
    sm, calls = seams(tmp_path, views={8: view(8, branch="b8", head=H)},
                      remote_heads={"origin/b8": H, "origin/main": "m" * 40,
                                    "upstream/main": "o" * 40},
                      ancestor=False,
                      remote_urls={
                          "origin": f"https://github.com/mirror-org/{tmp_path.name}.git",
                          "upstream": f"https://github.com/rfd62794/{tmp_path.name}.git"})
    out = safe_merge.merge(tmp_path, ["8"], apply=True, settings=st, seams=sm)
    assert any(o.action == "skipped" for o in out)
    results = [r["result"] for r in merge_log(st)]
    assert "mirror_skipped" in results
    assert not [c for c in calls if c[:2] == ("git", "push") and c[2] == "upstream"]


# --- declared suite + evidence record -----------------------------------------

def test_declared_suite_reads_the_agents_md_verify_command(tmp_path):
    (tmp_path / "AGENTS.md").write_text(
        "# Repo\n- Verify command: `python -m pytest tools/tests -q`\n",
        encoding="utf-8")
    assert verify_suite.declared_suite(tmp_path) == "python -m pytest tools/tests -q"
    cmd, _ = verify_suite.suite_decision(
        tmp_path, git=lambda *a: (1, ""))
    assert cmd == "python -m pytest tools/tests -q"


def test_a_repo_with_no_declared_command_produces_no_evidence(tmp_path):
    from agentflow_loop import verify as verify_mod
    repo = tmp_path / "NoDeclRepo"
    repo.mkdir()
    rep = verify_mod.verify(repo, "b", base="main", fetch=False)
    assert rep.no_declared_suite and not rep.safe
    assert "no declared test command" in rep.reasons[0]


def test_verify_evidence_record_carries_verifier_and_local_tier(tmp_path):
    from agentflow_loop import evidence as ev_mod
    from agentflow_loop import verify as verify_mod
    rep = verify_mod.Report(branch="b")
    rep.head, rep.base_sha, rep.merged_tree = H, "b" * 40, "t" * 40
    rep.counts = {"passed": 9, "failed": 0, "skipped": 0}
    rep.suite_cmd = "python -m pytest tools/tests -q"
    sd = tmp_path / "state"
    path = ev_mod.record_verify(tmp_path / "Agents", rep,
                                git=lambda *a: (1, ""), state_dir=sd)
    rec = json.loads((sd / "evidence" / f"Agents__{H[:12]}.json").read_text())
    assert path and rec["suite"]["tier"] == "local-verify"
    assert rec["suite"]["verifier"] == rec["by"]


def test_merge_scans_the_diff_of_the_resolved_fork(tmp_path):
    """PR #8 lives only on mirror-org's fork; the diff seam is slug-
    sensitive - the right fork's diff holds a secrets-looking line, the wrong
    fork's is clean - so the gate must defer, not merge on the wrong diff."""
    st = settings(tmp_path)
    evidence(tmp_path, "b8", H, st)
    right = f"mirror-org/{tmp_path.name}"
    sm, calls = seams(tmp_path, views={f"{right}:8": dict(view(8, branch="b8", head=H))},
                      remote_urls={
                          "origin": f"https://github.com/{right}.git",
                          "upstream": f"https://github.com/rfd62794/{tmp_path.name}.git"})
    # Assembled from two parts so this test's own source does not hold a
    # secrets-looking added line the merge gate's scan would defer on.
    sm.diff = lambda n, slug=None: (
        "diff --git a/x.py b/x.py\n+api_" "key = 'abc'\n" if slug == right else "")
    out = safe_merge.merge(tmp_path, ["8"], apply=True, settings=st, seams=sm)
    assert out[0].action == "deferred" and "secrets-looking" in out[0].detail
    assert not [c for c in calls if c[:2] == ("gh", "pr") and c[2] == "merge"]
