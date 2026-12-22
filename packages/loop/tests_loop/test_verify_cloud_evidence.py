"""verify_cloud_evidence (Verify_Cloud_Lane P2): provenance, JUnit XML parsing,
recipe failure evidence tail, path/AST-closure classifier, and every accept()
refusal branch.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import (evidence, merge_defer, verify, verify_cache,
                            verify_cloud_evidence, verify_cloud_paths,
                            verify_lane, verify_ledger, verify_tier)

HEAD = "a" * 40
BASE = "b" * 40
SKIP_LIST = (
    "packages/loop/tests_loop/test_wake.py::test_pid_alive_nt_real_probe\n"
    "packages/queue/tests_queue/test_runner.py::test_create_process_runs_and_reports_exit_code\n"
)
LIST_IDS = verify_cloud_paths.parse_skip_list(SKIP_LIST)
LIST_SHA = verify_cloud_paths.list_sha(SKIP_LIST)
IDS_SHA = verify_cloud_paths.ids_sha(LIST_IDS)
GOOD_COUNTS = {"passed": 100, "failed": 0, "error": 0, "skipped": len(LIST_IDS)}
GOOD_REASON = f"{len(LIST_IDS)} skipped (the floor is 0 skipped)"
NOW = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)


def _settings(tmp_path, **cloud_over):
    cloud = {
        "accept": True,
        "repos": ["AgentFlow"],
        "peers": ["claude-cloud"],
        "pure_globs": ["docs/**", "packages/*/agentflow_*/**.py",
                       "packages/*/tests_*/**.py"],
        "deny_globs": ["docs/verify/*", "conftest.py", "*/conftest.py"],
        "burn_in_days": 0,
        "sample_rate": 0.0,
    }
    cloud.update(cloud_over)
    return SimpleNamespace(
        name="tower",
        state_dir=str(tmp_path / "state"),
        verify={"cloud": cloud},
        collective={"peers": [{"install": "claude-cloud", "gh_user": "cloud-bot"}]},
        accounts={"devin": {"github": "devin-gh"}, "claude": {"github": "tower-gh"}},
        protected=frozenset(),
    )


def _req(**over):
    d = {"type": "request", "id": "vr-1", "repo": "AgentFlow",
         "branch": "feat/clean", "sha": HEAD, "requester": "devin-gh",
         "base": "main", "tier": "full", "cloud_ok": True}
    d.update(over)
    return d


def _claim(**over):
    d = {"type": "claim", "id": "vr-1", "install": "claude-cloud",
         "at": "2026-12-09T11:00:00+00:00"}
    d.update(over)
    return d


def _res(**over):
    d = {"type": "result", "id": "vr-1", "install": "claude-cloud",
         "repo": "AgentFlow", "branch": "feat/clean", "sha": HEAD,
         "base_sha": BASE, "platform": "linux", "install_kind": "cloud",
         "tier": "full", "outcome": "not_safe", "safe": False,
         "counts": dict(GOOD_COUNTS), "junit_counts": dict(GOOD_COUNTS),
         "skip_list_sha": LIST_SHA, "skipped_ids_sha": IDS_SHA,
         "reasons": [GOOD_REASON], "at": "2026-12-09T11:10:00+00:00"}
    d.update(over)
    return d


def _fake_git(tree_files: dict[str, str]):
    def git(repo, *args):
        if args[:3] == ("ls-tree", "-r", "--name-only"):
            return 0, "\n".join(sorted(tree_files)) + "\n"
        if args[0] == "show" and ":" in args[1]:
            _sha, path = args[1].split(":", 1)
            if path in tree_files:
                return 0, tree_files[path]
            return 1, "missing"
        return 0, ""
    return git


CLEAN_TREE = {
    "packages/loop/agentflow_loop/clean_mod.py": "x = 1\n",
    "packages/loop/agentflow_loop/shared_mod.py": "y = 2\n",
    "packages/loop/tests_loop/test_wake.py": "from agentflow_loop import wake_lock\n",
    "packages/loop/agentflow_loop/wake_lock.py": "from agentflow_loop import shared_mod\n",
    "packages/queue/tests_queue/test_runner.py": "import os\n",
}


def _accept(tmp_path, *, settings=None, req=None, claim=None, res=None, **kw):
    st = settings or _settings(tmp_path)
    defaults = dict(
        head=HEAD,
        files=["packages/loop/agentflow_loop/clean_mod.py"],
        diff="diff --git a/clean_mod.py b/clean_mod.py\n+z = 3\n",
        builder="devin",
        branch_ref="feat/clean",
        author="devin-gh",
        list_at_base=SKIP_LIST,
        list_at_tip=SKIP_LIST,
        repo_root=tmp_path,
        git=_fake_git(CLEAN_TREE),
        now=NOW,
        base_tip=BASE,
        ledger=SimpleNamespace(read=lambda: []),
    )
    defaults.update(kw)
    return verify_cloud_evidence.accept(
        st, req or _req(), claim or _claim(), res or _res(), **defaults)


# ---- provenance & JUnit XML & recipe tail ------------------------------------------------------


def test_provenance_and_junit_parsing(tmp_path):
    (tmp_path / "packages" / "loop" / "tests_loop").mkdir(parents=True)
    (tmp_path / "packages" / "loop" / "tests_loop" / "test_wake.py").write_text("", encoding="utf-8")
    (tmp_path / "packages" / "queue" / "tests_queue").mkdir(parents=True)
    (tmp_path / "packages" / "queue" / "tests_queue" / "test_runner.py").write_text("", encoding="utf-8")
    jpath = tmp_path / "junit.xml"
    jpath.write_text(
        '<?xml version="1.0" encoding="utf-8"?>'
        '<testsuites><testsuite name="pytest" tests="102" failures="0" errors="0" skipped="2">'
        '<testcase classname="packages.loop.tests_loop.test_other" name="test_ok"/>'
        '<testcase classname="packages.loop.tests_loop.test_wake" name="test_pid_alive_nt_real_probe">'
        '<skipped message="windows-only: win32"/></testcase>'
        '<testcase classname="packages.queue.tests_queue.test_runner" name="test_create_process_runs_and_reports_exit_code">'
        '<skipped message="windows-only: createprocess"/></testcase>'
        '</testsuite></testsuites>',
        encoding="utf-8",
    )
    rep = verify.Report(branch="feat", head=HEAD, base_sha=BASE)
    seams = SimpleNamespace(platform="linux", git=_fake_git({verify_cloud_paths.SKIP_LIST_PATH: SKIP_LIST}))
    st = SimpleNamespace(verify={"cloud": {"serve": True}})
    prov = verify_cloud_evidence.provenance(seams, st, tmp_path, rep, junit_path=jpath)
    assert prov["platform"] == "linux"
    assert prov["install_kind"] == "cloud"
    assert prov["base_sha"] == BASE
    assert prov["skip_list_sha"] == LIST_SHA
    assert prov["junit_counts"] == GOOD_COUNTS
    assert prov["skipped_ids_sha"] == IDS_SHA


def test_run_request_adds_junit_outside_tree_and_provenance(tmp_path):
    from tests_loop.test_verify_cloud_lane import FakeLedger, _req as _lane_req, _seams
    ws = tmp_path / "ws"
    (ws / "AgentFlow").mkdir(parents=True)
    ledger = FakeLedger([_lane_req("vr-p", repo="AgentFlow", sha=HEAD, cloud_ok=True)])
    seen_suites = []

    def fake_verify(repo_root, branch, base, suite=None, tier=None, expected_sha=None):
        seen_suites.append((suite, tier))
        return verify.Report(branch=branch, head=HEAD, base_sha=BASE, safe=False,
                             counts={"passed": 5, "failed": 0, "skipped": 2, "error": 0},
                             reasons=["2 skipped (the floor is 0 skipped)"])

    seams = _seams(ledger, platform="linux",
                   git_fn=lambda repo, *a, **k: (0, HEAD if a[0] == "rev-parse" else SKIP_LIST),
                   verify_fn=fake_verify)
    st = SimpleNamespace(verify={"accept_requests": True,
                                 "cloud": {"serve": True, "repos": ["AgentFlow"]}},
                         verify_lane={"repos": ["AgentFlow"]},
                         limits=SimpleNamespace(min_free_ram_gb=4.0),
                         name="claude-cloud", protected=frozenset())
    res = verify_lane.run_one(ws, tmp_path / "sd", "claude-cloud", seams=seams, settings=st)
    assert res is not None and seen_suites
    suite_cmd, _ = seen_suites[0]
    assert "--junitxml=" in suite_cmd
    jarg = suite_cmd.split("--junitxml=", 1)[1].split()[0]
    assert not Path(jarg).exists()                  # cleaned up after provenance read
    assert res["platform"] == "linux" and res["install_kind"] == "cloud"
    assert res["base_sha"] == BASE and res["skip_list_sha"] == LIST_SHA
    # Old readers ignore additive provenance fields cleanly.
    assert verify_ledger._fold(ledger.records)["vr-p"]["result"]["platform"] == "linux"
    assert verify_cache.ingest(tmp_path / "sd", res, settings=st) == ""


def test_failing_recipe_step_keeps_last_80_lines_in_evidence(tmp_path):
    """Robert (mail #868341): a non-zero recipe step keeps last ~80 lines in tail."""
    work = tmp_path / "work"
    work.mkdir()
    recipe = verify.Recipe(setup=[], build=[], test=["pytest -q"])
    big_fail = "\n".join(f"line-{i}" for i in range(120))
    rep = verify.Report(branch="feat", head=HEAD, base="main", base_sha=BASE,
                        merged_tree="t" * 40, suite_cmd="recipe:work")
    seams = SimpleNamespace(run=lambda cmd, cwd, timeout: (1, big_fail))
    rep.suite_exit = verify._run_recipe(seams, recipe, work, 60, rep)
    rep.safe = False
    assert rep.suite_exit == 1
    assert rep.reasons == ["step 'test 1' exited 1"]
    assert rep.tail == [f"line-{i}" for i in range(40, 120)]
    ev_path = evidence.record_verify(work, rep, lambda r, *a: (0, ""), tmp_path / "sd")
    ev = json.loads(Path(ev_path).read_text(encoding="utf-8"))
    assert ev["suite"]["tail"] == rep.tail
    assert "line-119" in verify.render(rep)


def test_failing_recipe_step_redacts_secrets_in_tail_evidence_and_render(tmp_path):
    """Security merge condition: secret-shaped lines in a failing recipe step's
    output must be redacted in rep.tail, evidence JSON, and rendered output."""
    work = tmp_path / "work"
    work.mkdir()
    recipe = verify.Recipe(setup=[], build=[], test=["pytest -q"])
    tok_ghp = "ghp_" + "aB3xY7" * 4
    tok_sk = "sk-" + "aB3xY7" * 4
    tok_aiza = "AIza" + "b8C2dE" * 6
    pw_val = "supersecret99"
    ak_val = "apikeysecret99"
    pem_body = "MIIEowIBAAKCAQEA7p" + "Q1" * 10
    fail_out = "\n".join([
        "AssertionError: env dump follows",
        f"GH_TOKEN={tok_ghp}",
        f"OPENAI={tok_sk}",
        f"GOOGLE_KEY={tok_aiza}",
        "DB_" + "PASSWORD" + f"={pw_val}",
        "api_" + "key" + f"={ak_val}",
        "-----BEGIN RSA " + "PRIVATE " + "KEY-----",
        pem_body,
        "-----END RSA " + "PRIVATE " + "KEY-----",
        "trailing normal failure line",
    ])
    rep = verify.Report(branch="feat", head=HEAD, base="main", base_sha=BASE,
                        merged_tree="t" * 40, suite_cmd="recipe:work")
    seams = SimpleNamespace(run=lambda cmd, cwd, timeout: (1, fail_out))
    rep.suite_exit = verify._run_recipe(seams, recipe, work, 60, rep)
    rep.safe = False

    tail_text = "\n".join(rep.tail)
    ev_path = evidence.record_verify(work, rep, lambda r, *a: (0, ""), tmp_path / "sd")
    ev_text = Path(ev_path).read_text(encoding="utf-8")
    rendered = verify.render(rep)

    for surface_name, text in (("rep.tail", tail_text),
                               ("evidence", ev_text),
                               ("render", rendered)):
        hits = [label for label, rx in merge_defer._SECRET_RES if rx.search(text)]
        assert hits == [], f"{surface_name} leaked pattern: {hits}"
        for secret in (tok_ghp, tok_sk, tok_aiza, pw_val, ak_val, pem_body):
            assert secret not in text, f"{surface_name} leaked raw secret"
    assert "[REDACTED:" in tail_text
    assert "trailing normal failure line" in tail_text
    assert "trailing normal failure line" in rendered


def test_recipe_kill_and_flat_tail_also_redact_secrets(tmp_path):
    """Kill-marker recipe tails and flat-suite tail_of redact secrets without dropping markers."""
    work = tmp_path / "work"
    work.mkdir()
    recipe = verify.Recipe(setup=[], build=[], test=["pytest -q"])
    tok_ghp = "ghp_" + "cD4eF8" * 4
    out_timeout = "\n".join([f"LEAK={tok_ghp}", "timed out after 7s; killed", "<timed out>"])
    rep = verify.Report(branch="feat", head=HEAD, base="main", base_sha=BASE,
                        merged_tree="t" * 40, suite_cmd="recipe:work")
    seams = SimpleNamespace(run=lambda cmd, cwd, timeout: (1, out_timeout))
    verify._run_recipe(seams, recipe, work, 7, rep)
    assert "<timed out>" in rep.tail
    assert tok_ghp not in "\n".join(rep.tail)
    assert not any(rx.search("\n".join(rep.tail)) for _, rx in merge_defer._SECRET_RES)

    from agentflow_loop import verify_failure_evidence as vfe
    flat_tail = vfe.tail_of(f"normal line\nMY_" + "PASSWORD" + "=hunter99\n" + tok_ghp)
    assert tok_ghp not in "\n".join(flat_tail) and "hunter99" not in "\n".join(flat_tail)
    assert "normal line" in flat_tail


def test_pem_block_cut_by_the_tail_window_is_still_redacted(tmp_path):
    """The BEGIN line falls outside the kept tail: redaction must run over the
    whole output before the slice, or the key body goes out raw."""
    from agentflow_loop import verify_failure_evidence as vfe
    body = "MIIEowIBAAKCAQEA7p" + "Q1" * 10
    out = "\n".join(["-----BEGIN RSA " + "PRIVATE " + "KEY-----"] + [body] * 100
                    + ["-----END RSA " + "PRIVATE " + "KEY-----", "done"])
    assert body not in "\n".join(vfe.tail_of(out))
    work = tmp_path / "work"
    work.mkdir()
    recipe = verify.Recipe(setup=[], build=[], test=["pytest -q"])
    for extra in ("", "\ntimed out after 7s; killed\n<timed out>"):
        rep = verify.Report(branch="feat", head=HEAD, base="main", base_sha=BASE,
                            merged_tree="t" * 40, suite_cmd="recipe:work")
        seams = SimpleNamespace(run=lambda cmd, cwd, timeout, e=extra: (1, out + e))
        verify._run_recipe(seams, recipe, work, 7, rep)
        assert rep.tail and body not in "\n".join(rep.tail)


def test_run_request_ledger_tail_carries_no_raw_secret(tmp_path):
    """The `tail` written to the relay ledger (and posted on the PR) is
    redacted even when the report's own tail arrives raw."""
    from tests_loop.test_verify_cloud_lane import FakeLedger, _req as _lane_req, _seams
    ws = tmp_path / "ws"
    (ws / "AgentFlow").mkdir(parents=True)
    ledger = FakeLedger([_lane_req("vr-s", repo="AgentFlow", sha=HEAD)])
    tok = "ghp_" + "gH5iJ9" * 4

    def fake_verify(repo_root, branch, base, suite=None, tier=None, expected_sha=None):
        return verify.Report(branch=branch, head=HEAD, base_sha=BASE, safe=False,
                             tail=[f"LEAK={tok}"], reasons=["step exited 1"])

    seams = _seams(ledger, platform="linux",
                   git_fn=lambda repo, *a, **k: (0, HEAD if a[0] == "rev-parse" else ""),
                   verify_fn=fake_verify)
    st = SimpleNamespace(verify={"accept_requests": True},
                         verify_lane={"repos": ["AgentFlow"]},
                         limits=SimpleNamespace(min_free_ram_gb=4.0),
                         name="peer", protected=frozenset())
    res = verify_lane.run_one(ws, tmp_path / "sd", "peer", seams=seams, settings=st)
    stored = verify_ledger._fold(ledger.records)["vr-s"]["result"]
    assert res is not None and "[REDACTED:" in stored["tail"]
    assert tok not in stored["tail"]


# ---- accept() conjunction & every refusal branch -----------------------------------------------


def test_accept_happy_path_fast_track(tmp_path):
    ok, why = _accept(tmp_path)
    assert ok is True and why == ""


def test_accept_does_not_verify_signatures_cryptographically(tmp_path):
    """Documents current behaviour honestly: require_sig only checks that a
    non-empty sig+sigkey are present, so a forged pair is accepted. G0/cloud
    results are advisory until real verification exists."""
    st = _settings(tmp_path, require_sig=True)
    forged = _res(sig="not-a-real-signature", sigkey="forged-key")
    ok, why = _accept(tmp_path, settings=st, res=forged)
    assert ok is True and why == ""
    ok, why = _accept(tmp_path, settings=st, res=_res(sig="x"))     # sigkey missing
    assert not ok and "require_sig" in why


def test_accept_refuses_result_repo_mismatch(tmp_path):
    st = _settings(tmp_path, repos=["AgentFlow", "Other"])
    ok, why = _accept(tmp_path, settings=st, res=_res(repo="Other"))
    assert not ok and "repo" in why
    ok, why = _accept(tmp_path, settings=st, res=_res(repo=""))
    assert not ok and "repo" in why
    ok, why = _accept(tmp_path, settings=st, req=_req(repo=""))
    assert not ok and "repo" in why


def test_accept_empty_pure_globs_never_accepts(tmp_path):
    ok, why = _accept(tmp_path, settings=_settings(tmp_path, pure_globs=[]))
    assert not ok and "pure_globs" in why


def test_accept_refuses_every_failing_condition(tmp_path):
    assert _accept(tmp_path, settings=_settings(tmp_path, accept=False)) == (False, "cloud accept disabled")
    ok, why = _accept(tmp_path, settings=_settings(tmp_path, require_sig=True))
    assert not ok and "require_sig" in why

    ok, why = _accept(tmp_path, res=_res(platform="win32"))
    assert not ok and "linux" in why
    ok, why = _accept(tmp_path, res=_res(install="rogue"))
    assert not ok and "[verify.cloud] peers" in why

    no_coll = _settings(tmp_path)
    no_coll.collective = {"peers": []}
    ok, why = _accept(tmp_path, settings=no_coll)
    assert not ok and "collective peer" in why

    ok, why = _accept(tmp_path, claim=_claim(install="other-peer"))
    assert not ok and "claim install" in why
    ok, why = _accept(tmp_path, req=_req(requester="claude-cloud"))
    assert not ok and "requester" in why
    ok, why = _accept(tmp_path, author="claude-cloud")
    assert not ok and "PR author" in why

    # Builder != verifier & trusted_logins
    ok, why = _accept(tmp_path, branch_ref="claude/fix")
    assert not ok and "claude/*" in why
    ok, why = _accept(tmp_path, pr_body="notes\nassignee: claude-cloud\n")
    assert not ok and "assignee" in why
    ok, why = _accept(tmp_path, builder="cloud-bot")
    assert not ok and "verifier identity" in why
    ok, why = _accept(tmp_path, author="outsider")
    assert not ok and "trusted_logins" in why

    # Pin checks
    ok, why = _accept(tmp_path, req=_req(repo="OtherRepo"), res=_res(repo="OtherRepo"))
    assert not ok and "outside [verify.cloud] repos" in why
    ok, why = _accept(tmp_path, settings=_settings(tmp_path, protected=frozenset({"AgentFlow"})))
    # protected is on settings root, not cloud subtable
    st_prot = _settings(tmp_path)
    st_prot.protected = frozenset({"AgentFlow"})
    ok, why = _accept(tmp_path, settings=st_prot)
    assert not ok and "protected" in why
    ok, why = _accept(tmp_path, req=_req(tier="targeted"))
    assert not ok and "full-tier" in why
    ok, why = _accept(tmp_path, res=_res(sha=HEAD[:12]))
    assert not ok and "40-hex" in why
    for bad_out in ("moved", "cloud-lost", "queue-timeout", "expired",
                    "inconclusive", "verify-error", "resource-kill", "conflict",
                    "died", "unknown"):
        ok, why = _accept(tmp_path, res=_res(outcome=bad_out))
        assert not ok and bad_out in why
    ok, why = _accept(tmp_path, res=_res(outcome="safe", safe=True))
    assert ok and why == ""

    # Base & skip list checks
    ok, why = _accept(tmp_path, res=_res(base_sha=""))
    assert not ok and "base_sha" in why
    ok, why = _accept(tmp_path, list_at_base="")
    assert not ok and "absent or empty" in why
    ok, why = _accept(tmp_path, list_at_tip=SKIP_LIST + "extra::t\n")
    assert not ok and "changed between base_sha and base tip" in why
    ok, why = _accept(tmp_path, res=_res(skip_list_sha="0" * 64))
    assert not ok and "skip_list_sha" in why

    # Counts, JUnit, and exact reason checks
    ok, why = _accept(tmp_path, res=_res(counts={**GOOD_COUNTS, "failed": 1}))
    assert not ok and "not green" in why
    ok, why = _accept(tmp_path, res=_res(counts={**GOOD_COUNTS, "skipped": 99}))
    assert not ok and "skipped count" in why
    ok, why = _accept(tmp_path, res=_res(junit_counts=None))
    assert not ok and "junit_counts" in why
    ok, why = _accept(tmp_path, res=_res(junit_counts={**GOOD_COUNTS, "passed": 50}))
    assert not ok and "disagree" in why
    ok, why = _accept(tmp_path, res=_res(skipped_ids_sha="f" * 64))
    assert not ok and "skipped_ids_sha" in why
    ok, why = _accept(tmp_path, res=_res(reasons=["extra reason"]))
    assert not ok and "skip-floor reason" in why

    # Path checks
    ok, why = _accept(tmp_path, files=[])
    assert not ok and "empty" in why
    ok, why = _accept(tmp_path, files=["scripts/deploy.ps1"])
    assert not ok and "deny_globs" in why or "outside pure_globs" in why
    ok, why = _accept(tmp_path, files=["packages/loop/agentflow_loop/conftest.py"])
    assert not ok and "gate/verify path" in why
    ok, why = _accept(tmp_path, files=["docs/verify/linux_platform_skips.txt"])
    assert not ok and "gate/verify path" in why
    ok, why = _accept(tmp_path, files=["packages/loop/tests_loop/test_wake.py"])
    assert not ok and "skipped test file" in why
    ok, why = _accept(tmp_path, diff="+import winreg\n")
    assert not ok and "winreg" in why
    ok, why = _accept(tmp_path, diff="+if os.name == 'nt':\n")
    assert not ok and "os.name" in why

    # Transitive AST import closure & fail-closed bounds
    ok, why = _accept(tmp_path, files=["packages/loop/agentflow_loop/shared_mod.py"])
    assert not ok and "import closure" in why
    ok, why = _accept(tmp_path, max_files=1)
    assert not ok and "bound" in why


def _diff_git(paths, code=0):
    """Fake git that answers `diff --no-renames --name-only a b` with `paths`."""
    base = _fake_git(CLEAN_TREE)

    def git(repo, *args):
        if args and args[0] == "diff":
            return code, "\n".join(paths) + ("\n" if paths else "")
        return base(repo, *args)
    return git


DRIFT_TIP = "c" * 40


def test_accept_allows_docs_only_base_drift(tmp_path):
    """Drift that main's verify_tier puts at tier `skip` (docs/notes, STATUS,
    root README/CHANGELOG) landing on main while a cloud run is in flight no
    longer invalidates a green result (Robert, 2026-12-19)."""
    docs = ["docs/notes/2026-12-19-note.md", "STATUS.md", "README.md", "CHANGELOG.md"]
    assert _accept(tmp_path, base_tip=DRIFT_TIP, git=_diff_git(docs)) == (True, "")
    assert _accept(tmp_path, base_tip=DRIFT_TIP,
                   git=_diff_git(["docs/notes/x.md"])) == (True, "")


def test_accept_refuses_non_docs_base_drift(tmp_path):
    for path in ("packages/loop/agentflow_loop/clean_mod.py", "pyproject.toml",
                 ".github/workflows/ci.yml", "packages/loop/README.md",
                 "docs/../evil.py", "docs/notes/../../AGENTS.md",
                 "docs/verify/linux_platform_skips.txt", "scripts/deploy.ps1"):
        ok, why = _accept(tmp_path, base_tip=DRIFT_TIP,
                          git=_diff_git(["docs/notes/x.md", path]))
        assert not ok and "base moved" in why and "non-docs drift" in why, (path, why)


def test_accept_refuses_drift_main_would_not_skip(tmp_path):
    """PR #1628 review: the drift allowance reuses verify_tier, so held paths,
    directive files, runtime data under docs/ and scratch code all refuse."""
    for path in ("AGENTS.md", "CLAUDE.md", "RULES.md", "docs/COLLABORATION.md",
                 "docs/directives/Some_Directive.md",
                 "docs/identity/x.pub.sign", "docs/identity/x.revoked",
                 "docs/identity/x.rotation.json", "docs/schemas/verify.json",
                 "docs/lint-baseline.json", "docs/baseline-red.txt",
                 "docs/prompts/CONTRACT.md", "docs/VERIFY.md",
                 ".devin-scratch/x.py", ".devin-scratch/todo.md",
                 "docs/notes/data.txt"):
        for drift in ([path], ["docs/notes/x.md", path]):
            ok, why = _accept(tmp_path, base_tip=DRIFT_TIP, git=_diff_git(drift))
            assert not ok and "base moved" in why and path in why \
                and "not skip" in why, (drift, why)


def test_drift_tier_matches_verify_tier():
    """One classifier: the drift verdict is verify_tier.tier_for's own."""
    for files in (["docs/notes/x.md"], ["AGENTS.md"], ["docs/directives/D.md"],
                  ["docs/schemas/a.json"], [".devin-scratch/x.py"], ["STATUS.md"]):
        assert verify_cloud_evidence._drift_tier("AgentFlow", files) \
            == verify_tier.tier_for(files, None, "AgentFlow").tier, files


def test_accept_refuses_unreadable_or_empty_base_drift(tmp_path):
    ok, why = _accept(tmp_path, base_tip=DRIFT_TIP, git=_diff_git([], code=128))
    assert not ok and "base moved" in why
    ok, why = _accept(tmp_path, base_tip=DRIFT_TIP, git=_diff_git([]))
    assert not ok and "base moved" in why
    ok, why = _accept(tmp_path, base_tip=DRIFT_TIP, git=None)
    assert not ok and "base moved" in why
    ok, why = _accept(tmp_path, base_tip=DRIFT_TIP[:12], git=_diff_git(["docs/notes/x.md"]))
    assert not ok and "base moved" in why


def test_accept_docs_drift_still_checks_skip_list(tmp_path):
    ok, why = _accept(tmp_path, base_tip=DRIFT_TIP, git=_diff_git(["docs/notes/x.md"]),
                      list_at_tip=SKIP_LIST + "extra::t\n")
    assert not ok and "changed between base_sha and base tip" in why


def test_no_secret_token_shape_in_new_cloud_modules():
    pkg = Path(__file__).resolve().parents[1] / "agentflow_loop"
    paths = list(pkg.glob("verify_cloud*.py")) + [Path(__file__)]
    for path in paths:
        text = path.read_text(encoding="utf-8")
        hits = [label for label, rx in merge_defer._SECRET_RES if rx.search(text)]
        assert hits == [], f"{path.name}: {hits}"
