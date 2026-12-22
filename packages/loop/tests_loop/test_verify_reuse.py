"""verify_reuse: ledger-first tree lookup and the docs-only base-GREEN path
(Async_Work_Fabric phase 1). Real git against a local bare origin; only the
suite `run` seam is faked, and it counts calls so a reuse is provable."""

import json
import subprocess
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from agentflow_loop import verify, verify_cache, verify_reuse, verify_tier

GREEN = "..........\n10 passed in 0.10s\n"


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@e",
                           *args], check=True, capture_output=True, text=True).stdout


def commit(repo, name, text, msg="c"):
    (repo / name).parent.mkdir(parents=True, exist_ok=True)
    (repo / name).write_text(text, encoding="utf-8")
    git(repo, "add", name)
    git(repo, "commit", "-q", "-m", msg)


@pytest.fixture
def clone(tmp_path):
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    work = tmp_path / "work"
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True,
                   capture_output=True)
    git(work, "checkout", "-q", "-b", "main")
    commit(work, "app.py", "x = 1\n")
    commit(work, "pytest.ini", "[pytest]\n")
    commit(work, "tests/test_readme.py", "def test_r():\n    open('README.md')\n")
    commit(work, "README.md", "readme\n")
    commit(work, "RULES.md", "rules\n")
    commit(work, "docs/notes/a.md", "a\n")
    for check in {t.split("::")[0] for t in verify_reuse.DOCS_CHECK_TESTS}:
        commit(work, check, "def test_stub():\n    pass\n")
    git(work, "push", "-q", "-u", "origin", "main")
    return work


def branch(work, name, files):
    """`files`: path -> text, or path -> None to delete it, or path -> ("mv", new)."""
    subprocess.run(["git", "-C", str(work), "branch", "-D", name], capture_output=True)
    subprocess.run(["git", "-C", str(work), "push", "-q", "origin", "--delete", name],
                   capture_output=True)
    git(work, "checkout", "-q", "-b", name, "origin/main")
    for path, text in files.items():
        if text is None:
            git(work, "rm", "-q", path)
            git(work, "commit", "-q", "-m", "rm")
        elif isinstance(text, tuple):
            (work / text[1]).parent.mkdir(parents=True, exist_ok=True)
            git(work, "mv", path, text[1])
            git(work, "commit", "-q", "-m", "mv")
        else:
            commit(work, path, text)
    git(work, "push", "-q", "origin", name)
    git(work, "checkout", "-q", "main")


def settings(cache=None, docs_only=None):
    verify_cfg = {"cache": cache or {}}
    if docs_only is not None:
        verify_cfg["reuse"] = {"docs_only": docs_only}
    return SimpleNamespace(name="self", collective={"peers": [{"install": "peer-x"}]},
                           verify=verify_cfg)


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    monkeypatch.setattr(verify, "_load_settings", lambda: settings(docs_only="on"))


def use(monkeypatch, s):
    monkeypatch.setattr(verify, "_load_settings", lambda: s)


def seed_base_green(work, sd, cmd=verify.DEFAULT_SUITE, tier="full"):
    """A recorded GREEN for the base's own tree (what an earlier merge left)."""
    tree = git(work, "rev-parse", "origin/main^{tree}").strip()
    rep = SimpleNamespace(merged_tree=tree, safe=True, counts={"passed": 9},
                          env_hash=verify_cache.env_hash(verify._git, work, tree),
                          cache_cmd=cmd, suite_cmd=cmd, head="h" * 40, base_sha="b" * 40)
    assert verify_cache.record(sd, rep, work.name, tier=tier, settings=settings())
    return git(work, "rev-parse", "origin/main").strip()


def is_docs_checks(command):
    return "test_sandbox.py::" in command


def run_verify(work, sd, calls, lint_code=0, check=None, git_calls=None, **kw):
    """The suite/lint/docs-check `run` seam, faked and counted. `check(tree)`
    plays the docs-checks pytest run and returns its exit code."""
    def run(command, cwd, timeout):
        calls.append(command)
        if "lint_scope" in command:
            return lint_code, "veto"
        if is_docs_checks(command):
            code = check(cwd) if check else 0
            return code, ("1 failed" if code else "9 passed")
        return 0, GREEN

    def git_seam(*args, **k):
        if git_calls is not None:
            git_calls.append(args)
        return verify._git(*args, **k)
    return verify.verify(work, "feature", seams=SimpleNamespace(git=git_seam, run=run),
                         state_dir=sd, suite=verify.DEFAULT_SUITE, **kw)


# --- the classifier --------------------------------------------------------

@pytest.mark.parametrize("path", [
    "README.md", "CHANGELOG.md", "STATUS.md", "docs/notes/x.md", "docs/notes/sub/y.md"])
def test_docs_tier_allowlist_is_docs_only_shaped(path):
    assert verify_reuse.docs_only_shaped(path)
    assert verify_tier._docs_shaped(path)                # the router's own classifier


@pytest.mark.parametrize("path", [
    # root rule and identity files: never docs-only
    "AGENTS.md", "CLAUDE.md", "RULES.md", "RULES_extra.md", "docs/identity/x.md",
    "docs/decisions/standing-grants-and-decisions-register.md",
    "docs/directives/AGENTS.md", "docs/notes/RULES.md",
    # outside the docs tier's allowlist, runtime text, code and config
    "app.py", "pyproject.toml", "uv.lock", "docs/x.json", "docs/data.toml",
    "docs/ROADMAP.md", "docs/plans/p.md", "docs/superpowers/specs/s.md",
    "packages/agents/agentflow_agents/defs/personas/overseer.md",
    ".claude/skills/claude-loop/SKILL.md", ".devin/skills/overseer-loop/SKILL.md",
    "docs/runbooks/alerts/a.md", "docs/repo_manager_prompt.md", "tests/fixture.md",
    "src/README.md", "notes.MD.bak",
    # tests read docs/directives (test_sandbox's sweep, queue_snapshot), and a
    # .txt is never prose (requirements.txt is a dependency file)
    "docs/directives/D_Directive.md", "docs/notes/n.txt", "requirements.txt",
    "notes.txt", "docs/DEPENDENCIES.md", "docs/overseer/loop.seed.md",
    # cloud_rejoin reads these by glob, so read_by_code cannot see them
    "docs/notes/2026-12-13-secret-to-devbox-1.enc.md", "x-secret-to-y.enc.md"])
def test_rule_identity_runtime_code_and_unknown_files_are_not(path):
    assert not verify_reuse.docs_only_shaped(path)


def test_router_docs_globs_only_narrow_it():
    assert not verify_reuse.docs_only_shaped("README.md", globs=("docs/notes/**",))
    assert verify_reuse.docs_only_shaped("docs/notes/a.md", globs=("docs/notes/**",))


def test_mode_defaults_to_shadow_and_never_reads_on_by_accident():
    assert verify_reuse.docs_mode(settings()) == "shadow"
    assert verify_reuse.docs_mode(None) == "shadow"
    for raw, want in (("on", "on"), ("off", "off"), (True, "shadow"), ("yes", "shadow")):
        assert verify_reuse.docs_mode(settings(docs_only=raw)) == want


def docs_only_of(clone, name):
    base = git(clone, "rev-parse", "origin/main").strip()
    git(clone, "checkout", "-q", "--detach", f"origin/{name}")
    tree = git(clone, "rev-parse", "HEAD^{tree}").strip()
    try:
        return verify_reuse.docs_only(verify._git, clone, clone, base, tree)
    finally:
        git(clone, "checkout", "-q", "main")


def test_a_doc_a_test_reads_is_not_docs_only(clone):
    branch(clone, "feature", {"README.md": "changed\n"})
    files, why = docs_only_of(clone, "feature")
    assert files is None and "named by code or tests: README.md" in why


def test_unreferenced_docs_and_mixed_diffs(clone):
    branch(clone, "feature", {"docs/notes/a.md": "b\n", "docs/notes/new.md": "n\n"})
    branch(clone, "mixed", {"docs/notes/a.md": "b\n", "app.py": "x = 2\n"})
    branch(clone, "rules", {"RULES.md": "loosened\n"})
    assert docs_only_of(clone, "feature")[0] is not None
    assert docs_only_of(clone, "mixed")[0] is None
    files, why = docs_only_of(clone, "rules")
    assert files is None and "RULES.md" in why


def test_renames_and_deletes_are_never_docs_only(clone):
    """A rename is the delete + add it is, and a delete is never a plain edit:
    a test or loader may name the path that went away."""
    branch(clone, "ren-docs", {"docs/notes/a.md": ("mv", "docs/notes/b.md")})
    branch(clone, "ren-rules", {"RULES.md": ("mv", "docs/notes/rules-old.md")})
    branch(clone, "del-doc", {"docs/notes/a.md": None})
    for name in ("ren-docs", "ren-rules", "del-doc"):
        files, why = docs_only_of(clone, name)
        assert files is None and "not a plain text edit (D " in why, (name, why)


def _branch_ops(work, name, op, after_add=None):
    subprocess.run(["git", "-C", str(work), "branch", "-D", name], capture_output=True,
                   check=False)
    git(work, "checkout", "-q", "-b", name, "origin/main")
    op(work)
    git(work, "add", "-A")
    if after_add is not None:
        after_add(work)
    git(work, "commit", "-q", "-m", "ops")
    git(work, "push", "-q", "-f", "origin", name)
    git(work, "checkout", "-q", "main")


@pytest.mark.parametrize("kind", ["mode", "symlink", "binary"])
def test_mode_changes_symlinks_and_binaries_are_never_docs_only(clone, kind):
    import os
    ops = {
        "mode": lambda w: os.chmod(w / "docs/notes/a.md", 0o755),
        "symlink": lambda w: os.symlink("a.md", w / "docs/notes/link.md"),
        "binary": lambda w: (w / "docs/notes/bin.md").write_bytes(b"\x00\x01\x02bin"),
    }
    after_add = {
        "mode": lambda w: git(w, "update-index", "--chmod=+x", "docs/notes/a.md"),
    }.get(kind)
    if kind == "symlink":
        probe = clone.parent / ".symlink-probe"
        try:
            os.symlink("a.md", probe)
        except (OSError, NotImplementedError) as exc:
            probe.unlink(missing_ok=True)
            pytest.skip(reason="symlink creation is unavailable here; Windows may require "
                               f"developer mode or administrator privileges: {exc}")
        probe.unlink()
    _branch_ops(clone, "odd", ops[kind], after_add)
    files, why = docs_only_of(clone, "odd")
    assert files is None, why


def test_read_by_code_is_one_git_grep(clone):
    calls = []

    def counting(cwd, *args):
        calls.append(args)
        return verify._git(cwd, *args)
    files = ["docs/notes/a.md", "README.md", "docs/notes/new.md"]
    assert verify_reuse.read_by_code(counting, clone, files) == ["README.md"]
    assert len(calls) == 1 and calls[0][0] == "grep"
    assert calls[0].count("-e") == 3
    # doubt: a grep error counts every file as read
    assert verify_reuse.read_by_code(lambda *a: (128, "fatal"), clone, files) == \
        ["README.md", "a.md", "new.md"]


# --- the reuse path (`[verify.reuse] docs_only = "on"`) -------------------

def test_docs_only_reuses_base_green_and_still_runs_the_docs_checks(clone, tmp_path):
    sd = tmp_path / "sd"
    base = seed_base_green(clone, sd)
    base_tree = git(clone, "rev-parse", "origin/main^{tree}").strip()
    branch(clone, "feature", {"docs/notes/a.md": "changed\n"})
    calls = []
    rep = run_verify(clone, sd, calls)
    assert rep.safe, rep.reasons
    assert len(calls) == 1 and is_docs_checks(calls[0])  # no suite, no lint (no directive)
    for check in verify_reuse.DOCS_CHECK_TESTS:
        assert check in calls[0]
    assert "--basetemp=" in calls[0] and rep.steps[-1]["name"] == "docs-checks"
    assert rep.reuse["kind"] == "docs-only" and rep.reuse["tree"] == base_tree
    assert rep.reuse["reason"].startswith(f"docs-only: reused base GREEN {base[:7]}")
    assert f"base tree {base_tree[:7]}" in rep.reuse["reason"]
    assert rep.counts["passed"] == 9 and rep.cached["tree"] == base_tree
    out = verify.render(rep)
    assert f"reused: docs-only: reused base GREEN {base[:7]}" in out
    assert f"(tree {base_tree[:7]}, full)" in out        # the base tree, not the merged one
    assert "docs-only: reused base GREEN" in rep.line
    ev = json.loads(open(rep.evidence, encoding="utf-8").read())
    assert ev["suite"]["reused"].startswith("docs-only: reused base GREEN")
    # derived: never filed as a real run in the cache
    key = verify_cache.key_for(rep.merged_tree, verify.DEFAULT_SUITE, "full", rep.env_hash)
    assert verify_cache.lookup(sd, key, settings=settings()) is None


def test_a_failing_docs_check_fails_the_run(clone, tmp_path):
    sd = tmp_path / "sd"
    seed_base_green(clone, sd)
    branch(clone, "feature", {"docs/notes/a.md": "changed\n"})
    rep = run_verify(clone, sd, [], check=lambda tree: 1)
    assert not rep.safe and any("docs check failed (docs-checks)" in r for r in rep.reasons)


CLAUDE_REFUSED = """# Refused need

| Field | Value |
|---|---|
| Assigned to | claude |

## Steps

Then run `git merge origin/main`.
"""


def test_a_claude_directive_with_a_refused_need_does_not_pass_on_base_green(clone, tmp_path):
    """The hole the review found: the directive lint checks refused commands only
    for devin/free-agent directives, so a docs-only PR adding a claude-assigned
    directive with a refused need passed on the base's GREEN and turned main red
    at test_sandbox.py's all-directives sweep. docs/directives/ is never
    docs-only now, so the full suite (and that sweep) runs."""
    sd = tmp_path / "sd"
    seed_base_green(clone, sd)
    branch(clone, "feature", {"docs/directives/Refused_Need_Directive.md": CLAUDE_REFUSED})
    calls = []
    rep = run_verify(clone, sd, calls)
    assert calls == [verify.DEFAULT_SUITE] and rep.reuse is None


def test_no_base_green_falls_back_to_a_full_run(clone, tmp_path):
    branch(clone, "feature", {"docs/notes/a.md": "changed\n"})
    calls = []
    rep = run_verify(clone, tmp_path / "sd", calls)
    assert rep.safe and calls == [verify.DEFAULT_SUITE] and rep.reuse is None
    assert "no base GREEN" in rep.reuse_miss and "running the full suite" in verify.render(rep)


def test_a_tree_without_the_docs_checks_runs_in_full(clone, tmp_path):
    sd = tmp_path / "sd"
    git(clone, "rm", "-q", "packages/queue/tests_queue/test_sandbox.py")
    git(clone, "commit", "-q", "-m", "rm")
    git(clone, "push", "-q", "origin", "main")
    seed_base_green(clone, sd)
    branch(clone, "feature", {"docs/notes/a.md": "changed\n"})
    calls = []
    rep = run_verify(clone, sd, calls)
    assert calls == [verify.DEFAULT_SUITE] and rep.reuse is None
    assert "test_sandbox.py is not in this tree" in rep.reuse_miss


def test_base_green_for_another_suite_or_tier_is_no_green(clone, tmp_path):
    sd = tmp_path / "sd"
    seed_base_green(clone, sd, cmd="other --suite")
    seed_base_green(clone, sd, tier="targeted")
    branch(clone, "feature", {"docs/notes/a.md": "changed\n"})
    calls = []
    rep = run_verify(clone, sd, calls)
    assert calls == [verify.DEFAULT_SUITE] and rep.reuse is None


def test_a_doc_read_by_a_test_still_runs_the_suite(clone, tmp_path):
    sd = tmp_path / "sd"
    seed_base_green(clone, sd)
    branch(clone, "feature", {"README.md": "changed\n"})
    calls = []
    rep = run_verify(clone, sd, calls)
    assert calls == [verify.DEFAULT_SUITE] and rep.reuse is None
    assert rep.reuse_miss == ""                           # no base-GREEN claim made either


def test_a_lockfile_or_env_change_misses(clone, tmp_path):
    sd = tmp_path / "sd"
    seed_base_green(clone, sd)
    branch(clone, "feature", {"docs/notes/a.md": "changed\n", "uv.lock": "version = 1\n"})
    calls = []
    rep = run_verify(clone, sd, calls)
    assert calls == ["uv sync", verify.DEFAULT_SUITE] and rep.reuse is None
    # a tree GREEN filed under another env hash is no GREEN for this one
    branch(clone, "feature", {"app.py": "x = 3\n"})
    merged = git(clone, "merge-tree", "--write-tree", "origin/main", "origin/feature") \
        .splitlines()[0].strip()
    stale = SimpleNamespace(merged_tree=merged, safe=True, counts={"passed": 5},
                            env_hash="other-env", cache_cmd=verify.DEFAULT_SUITE,
                            head="h" * 40, base_sha="b" * 40)
    assert verify_cache.record(sd, stale, clone.name, tier="full", settings=settings())
    calls.clear()
    rep = run_verify(clone, sd, calls)
    assert calls == [verify.DEFAULT_SUITE] and rep.reuse is None and rep.cached is None


def test_code_diff_and_no_cache_flag_run_in_full(clone, tmp_path):
    sd = tmp_path / "sd"
    seed_base_green(clone, sd)
    branch(clone, "feature", {"app.py": "x = 2\n"})
    calls = []
    assert run_verify(clone, sd, calls).reuse is None and len(calls) == 1
    branch(clone, "feature", {"docs/notes/a.md": "changed\n"})
    calls.clear()
    rep = run_verify(clone, sd, calls, no_cache=True)
    assert rep.reuse is None and len(calls) == 1


@pytest.mark.parametrize("files", [
    {"docs/directives/D_Directive.md": "# d\n"},       # tests glob the directives
    {"requirements.txt": "requests\n"},                # a dependency file, not prose
    {"RULES.md": "changed\n"},                         # a merge_ready hold
    {"docs/plans/p.md": "plan\n"},                     # outside DOCS_GLOBS
])
def test_files_outside_the_allow_list_run_the_full_suite(clone, tmp_path, files):
    sd = tmp_path / "sd"
    seed_base_green(clone, sd)
    branch(clone, "feature", files)
    calls = []
    rep = run_verify(clone, sd, calls)
    assert calls[-1] == verify.DEFAULT_SUITE and rep.reuse is None
    assert not any(is_docs_checks(c) or "lint_scope" in c for c in calls)


def test_force_full_takes_no_docs_only_reuse(clone, tmp_path):
    sd = tmp_path / "sd"
    seed_base_green(clone, sd)
    branch(clone, "feature", {"docs/notes/a.md": "changed\n"})
    calls = []
    rep = run_verify(clone, sd, calls, force_full=True)
    assert calls == [verify.DEFAULT_SUITE] and rep.reuse is None
    assert not rep.reuse_miss and not rep.reuse_shadow


def _find_rep(clone, sd):
    """A Report-shaped namespace factory for the docs-only `feature` branch."""
    base = seed_base_green(clone, sd)
    branch(clone, "feature", {"docs/notes/a.md": "changed\n"})
    merged = git(clone, "merge-tree", "--write-tree", "origin/main", "origin/feature") \
        .splitlines()[0].strip()
    git(clone, "checkout", "-q", "--detach", "origin/feature")
    return lambda: SimpleNamespace(
        merged_tree=merged, cache_cmd=verify.DEFAULT_SUITE, base_sha=base, tier="full",
        env_hash=verify_cache.env_hash(verify._git, clone, merged), reuse=None,
        reuse_miss="", reuse_shadow="")


def test_a_recipe_or_force_full_disables_the_docs_only_path(clone, tmp_path):
    sd = tmp_path / "sd"
    make = _find_rep(clone, sd)
    seams = SimpleNamespace(git=verify._git)
    args = (seams, clone, clone, sd, settings(docs_only="on"), "origin", "full")
    hit, reuse = verify_reuse.find(make(), *args)
    assert hit is None and reuse is not None                 # sanity: it qualifies
    assert verify_reuse.find(make(), *args, recipe=object()) == (None, None)
    assert verify_reuse.find(make(), *args, force_full=True) == (None, None)
    git(clone, "checkout", "-q", "main")


def test_force_full_skips_the_peer_ledger(clone, tmp_path, monkeypatch):
    sd = tmp_path / "sd"
    make = _find_rep(clone, sd)
    seen = []
    monkeypatch.setattr(verify_reuse, "ingest_relay", lambda *a, **k: seen.append(a) or 0)
    seams = SimpleNamespace(git=verify._git)
    s = settings({"trust_peers": True}, docs_only="on")
    verify_reuse.find(make(), seams, clone, clone, sd, s, "origin", "full", force_full=True)
    assert seen == []
    verify_reuse.find(make(), seams, clone, clone, sd, s, "origin", "full")
    assert len(seen) == 1
    git(clone, "checkout", "-q", "main")


def _cached_rep(clone, sd):
    """A Report-shaped namespace for a code-diff `feature` branch (no
    docs-only path to fall back on), its merged tree's key."""
    branch(clone, "feature", {"app.py": "x = 3\n"})
    merged = git(clone, "merge-tree", "--write-tree", "origin/main", "origin/feature") \
        .splitlines()[0].strip()
    env = verify_cache.env_hash(verify._git, clone, merged)
    return lambda: SimpleNamespace(
        merged_tree=merged, cache_cmd=verify.DEFAULT_SUITE, suite_cmd=verify.DEFAULT_SUITE,
        base_sha="b" * 40, head="h" * 40, tier="full", env_hash=env, reuse=None,
        reuse_miss="", reuse_shadow="", safe=True, counts={"passed": 7})


def test_force_full_never_reuses_a_peer_green_already_in_the_cache(clone, tmp_path,
                                                                   monkeypatch):
    sd = tmp_path / "sd"
    make = _cached_rep(clone, sd)
    r = make()
    s = settings({"trust_peers": True}, docs_only="on")
    # the verify lane's own ledger read put a trusted peer's GREEN in the cache
    assert verify_cache.ingest(sd, {
        "install": "peer-x", "repo": "work", "sha": "a" * 40, "base": "b" * 40,
        "merged_tree": r.merged_tree, "suite_cmd": r.cache_cmd, "env_hash": r.env_hash,
        "tier": "full", "counts": {"passed": 7, "failed": 0, "skipped": 0},
        "outcome": "safe", "safe": True,
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}, settings=s)
    monkeypatch.setattr(verify_reuse, "ingest_relay", lambda *a, **k: 0)
    seams = SimpleNamespace(git=verify._git)
    args = (seams, clone, clone, sd, s, "origin", "full")
    hit, _ = verify_reuse.find(r, *args)
    assert hit is not None and hit["by"] == "peer-x"         # sanity: reused normally
    rep = make()
    assert verify_reuse.find(rep, *args, force_full=True) == (None, None)
    assert rep.reuse is None
    git(clone, "checkout", "-q", "main")


def test_force_full_still_reuses_this_installs_own_green(clone, tmp_path):
    sd = tmp_path / "sd"
    make = _cached_rep(clone, sd)
    s = settings({"trust_peers": True}, docs_only="on")
    assert verify_cache.record(sd, make(), "work", tier="full", settings=s)
    rep = make()
    hit, reuse = verify_reuse.find(rep, SimpleNamespace(git=verify._git), clone, clone,
                                   sd, s, "origin", "full", force_full=True)
    assert hit is not None and hit.get("local") is True and reuse is None
    assert rep.reuse["kind"] == "tree"
    git(clone, "checkout", "-q", "main")


def test_a_forged_local_marker_from_a_peer_is_not_local(tmp_path):
    s = settings({"trust_peers": True})
    assert verify_cache.is_local({"by": "self", "local": True}, s)
    assert not verify_cache.is_local({"by": "peer-x", "local": True}, s)
    assert not verify_cache.is_local({"by": "self"}, s)
    assert not verify_cache.is_local({"by": "", "local": True}, s)


def test_a_secret_note_is_never_docs_only(clone):
    branch(clone, "feature", {"docs/notes/2026-12-13-secret-to-devbox-1.enc.md": "x\n"})
    files, why = docs_only_of(clone, "feature")
    assert files is None and "not docs-shaped" in why


# --- the gate: shadow by default, off, and the agreement log ------------

def test_shadow_is_the_default_and_runs_the_full_suite(clone, tmp_path, monkeypatch):
    use(monkeypatch, settings())                          # no [verify.reuse] at all
    sd = tmp_path / "sd"
    base = seed_base_green(clone, sd)
    branch(clone, "feature", {"docs/notes/a.md": "changed\n"})
    calls = []
    rep = run_verify(clone, sd, calls)
    assert rep.safe and calls == [verify.DEFAULT_SUITE] and rep.reuse is None
    assert rep.reuse_shadow.startswith(f"docs-only would reuse base GREEN {base[:7]}")
    assert "reuse shadow: docs-only would reuse" in verify.render(rep)
    log = json.loads((sd / verify_reuse.SHADOW_FILE).read_text(encoding="utf-8"))
    assert log["runs"][-1]["agree"] is True and log["runs"][-1]["base"] == base
    assert verify_reuse.agreement(sd) == {"runs": 1, "agree": 1, "disagree": 0}
    # a real run: filed in the cache like any other
    key = verify_cache.key_for(rep.merged_tree, verify.DEFAULT_SUITE, "full", rep.env_hash)
    assert verify_cache.lookup(sd, key, settings=settings()) is not None


def test_off_says_nothing_and_logs_nothing(clone, tmp_path, monkeypatch):
    use(monkeypatch, settings(docs_only="off"))
    sd = tmp_path / "sd"
    seed_base_green(clone, sd)
    branch(clone, "feature", {"docs/notes/a.md": "changed\n"})
    rep = run_verify(clone, sd, [])
    assert rep.reuse is None and rep.reuse_shadow == "" and rep.reuse_miss == ""
    assert not (sd / verify_reuse.SHADOW_FILE).exists()


def test_shadow_agreement_reads_failures_against_the_docs_checks(tmp_path):
    sd = tmp_path / "sd"
    def rep(safe, failures):
        return SimpleNamespace(reuse_shadow="would", merged_tree="t", base_sha="b",
                               safe=safe, failures=failures)
    sandbox_node = verify_reuse.DOCS_CHECK_TESTS[0]
    assert verify_reuse.log_shadow(sd, rep(False, [sandbox_node]))["agree"] is True
    assert verify_reuse.log_shadow(
        sd, rep(False, ["packages/board/tests_board/test_roadmap.py::test_x"]))["agree"]
    assert verify_reuse.log_shadow(sd, rep(False, ["tests/test_app.py::t"]))["agree"] is False
    assert verify_reuse.log_shadow(sd, rep(False, []))["agree"] is False   # red, no failures
    assert verify_reuse.log_shadow(sd, SimpleNamespace(reuse_shadow="")) is None
    assert verify_reuse.agreement(sd) == {"runs": 4, "agree": 2, "disagree": 2}
    assert verify_reuse.agreement(tmp_path / "none") == {"runs": 0, "agree": 0, "disagree": 0}


# --- ledger-first tree reuse ----------------------------------------------

def push_relay(clone, record):
    git(clone, "checkout", "-q", "--orphan", "relay")
    git(clone, "rm", "-rfq", ".")
    commit(clone, "verify/requests.jsonl", json.dumps(record) + "\n")
    git(clone, "push", "-q", "-f", "origin", "relay:claude/mailbox-relay")
    git(clone, "checkout", "-q", "-f", "main")


def relay_green(clone, **over):
    branch(clone, "feature", {"app.py": "x = 2\n"})
    merged = git(clone, "merge-tree", "--write-tree", "origin/main", "origin/feature") \
        .splitlines()[0].strip()
    env = verify_cache.env_hash(verify._git, clone, merged)
    result = {"type": "result", "id": "vr-1", "install": "peer-x", "repo": "work",
              "sha": "a" * 40, "base": "b" * 40, "merged_tree": merged,
              "suite_cmd": verify.DEFAULT_SUITE, "env_hash": env, "tier": "full",
              "counts": {"passed": 7, "failed": 0, "skipped": 0}, "outcome": "safe",
              "safe": True, "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
              **over}
    push_relay(clone, result)
    return merged


def test_green_on_the_relay_ledger_is_reused_by_tree(clone, tmp_path, monkeypatch):
    sd = tmp_path / "sd"
    relay_green(clone)
    use(monkeypatch, settings({"trust_peers": True}))
    calls = []
    rep = run_verify(clone, sd, calls)
    assert rep.safe and calls == []
    assert rep.reuse["kind"] == "tree" and "tree-hit" in rep.reuse["reason"]
    assert "peer-x" in rep.reuse["reason"] and rep.counts["passed"] == 7
    # a reuse is never re-recorded as this install's own local run
    key = verify_cache.key_for(rep.merged_tree, verify.DEFAULT_SUITE, "full", rep.env_hash)
    rec = json.loads(verify_cache.path_for(sd, key).read_text(encoding="utf-8"))
    assert rec["by"] == "peer-x" and rec.get("local") is not True


def test_trust_peers_off_never_fetches_or_ingests_the_relay(clone, tmp_path):
    sd = tmp_path / "sd"
    relay_green(clone)
    calls, git_calls = [], []
    rep = run_verify(clone, sd, calls, git_calls=git_calls)
    assert calls == [verify.DEFAULT_SUITE] and rep.reuse is None
    assert not any("claude/mailbox-relay" in " ".join(map(str, a)) for a in git_calls)
    # only this run's own GREEN is in the cache: nothing came from the relay
    recs = [json.loads(p.read_text(encoding="utf-8"))
            for p in verify_cache.dir_for(sd).glob("*.json")]
    assert recs and all(r.get("local") is True and r["by"] == "self" for r in recs)


@pytest.mark.parametrize("forged", [
    {"install": "self"},                                  # claims this install's own name
    {"install": "mallory"},                               # not a known peer
    {"install": ""},
    {"counts": {"passed": 7, "failed": 1, "skipped": 0}},  # not a pass
    {"outcome": "unsafe", "safe": False},
    {"reuse_kind": "docs-only"},                          # derived, never seeded
])
def test_forged_or_untrusted_relay_records_are_never_reused(clone, tmp_path, monkeypatch,
                                                            forged):
    sd = tmp_path / "sd"
    relay_green(clone, **forged)
    use(monkeypatch, settings({"trust_peers": True}))
    calls = []
    rep = run_verify(clone, sd, calls)
    assert calls == [verify.DEFAULT_SUITE] and rep.reuse is None and rep.cached is None


def test_docs_only_results_are_never_ingested_and_carry_audit_fields():
    rep = SimpleNamespace(merged_tree="t", cache_cmd="c", env_hash="e",
                          reuse={"kind": "docs-only", "reason": "docs-only: reused base GREEN abc"})
    fields = verify_cache.result_fields(rep)
    assert fields["reuse_kind"] == "docs-only" and "base GREEN" in fields["reuse_reason"]
    assert verify_cache.result_fields(SimpleNamespace(merged_tree="t"))["merged_tree"] == "t"
    result = {"type": "result", "install": "peer-x", "repo": "R", "merged_tree": "t" * 40,
              "suite_cmd": "c", "env_hash": "e", "tier": "full", "outcome": "safe",
              "safe": True, "counts": {"passed": 3}, **fields}
    assert verify_cache.ingest("/nonexistent-never-written", result) == ""
