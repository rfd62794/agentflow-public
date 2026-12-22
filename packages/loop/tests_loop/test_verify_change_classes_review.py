"""PR #1107 review blockers for the change-classes gate - every ambiguity
fails closed (full tier / defer), never open.

1. A scaffold declaration only stands in for a skip/docs diff: on a targeted
   or test-only diff it is incomparable and resolves to full - through the
   real request path, not only tier_for.
2. Peer-comment, local-verify and ledger evidence carry the tier they
   actually ran; a scoped run cannot meet a full/feature floor, and an
   absent or unknown tier defers.
3. Classification diffs run with --no-renames, so `git mv RULES.md ...`
   still lists RULES.md and hits the protected-path override.
"""

import json
import subprocess
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agentflow_loop import merge_defer, merge_peer_evidence, verify, \
    verify_lane, verify_tier
from tests_loop.test_merge_defer import H, facts, _ledger, _ledger_pair, \
    _ledger_identity_root, _local_verify_report, _sign  # noqa: F401 - autouse fixture
from tests_loop.test_verify_lane import PKG_FILES, PKG_NUMSTAT, FakeLedger, \
    _req, _req_settings, _serve_seams, _tier_git

PKG = ["packages/loop/agentflow_loop/foo.py"]
TESTS = ["packages/loop/tests_loop/test_foo.py"]


def _tier(files, declared=None):
    numstat = "".join(f"1\t1\t{f}\n" for f in files)
    return verify_tier.tier_for(files, numstat, "work", declared=declared)


# --- blocker 1: scaffold never replaces a pytest tier ----------------------------

def test_scaffold_declared_on_a_code_or_test_diff_resolves_full():
    assert _tier(PKG).tier == "targeted"
    assert _tier(PKG, declared="scaffold").tier == "full"
    assert _tier(TESTS).tier == "test-only"
    assert _tier(TESTS, declared="scaffold").tier == "full"
    # scaffold still stands in for the shapes it was built for
    assert _tier(["docs/notes/n.md"], declared="scaffold").tier == "scaffold"
    # a directive diff needs the lint, which scaffold's compileall never runs
    assert _tier(["docs/directives/X.md"], declared="scaffold").tier == "full"


def test_tier_meets_treats_scaffold_and_scoped_pytest_as_incomparable():
    meets = verify_tier.tier_meets
    for scoped in ("test-only", "targeted"):
        assert not meets("scaffold", scoped)
        assert not meets(scoped, "scaffold")
    assert not meets("scaffold", "docs") and meets("full", "scaffold")
    assert meets("scaffold", "skip")
    assert not meets("", "skip") and not meets("bogus", "skip")
    assert not meets("targeted", "full")
    # a request ceiling can never resolve to an incomparable eligible tier
    assert verify_tier.resolve_tier("targeted", "scaffold") == "full"
    assert verify_tier.resolve_tier("scaffold", "targeted") == "full"
    assert verify_tier.resolve_tier("skip", "bogus") == "full"


def test_a_scaffold_request_on_a_targeted_diff_runs_the_full_suite(tmp_path):
    """The real request path: classify(declared=scaffold) yields eligible
    `full`, so the lane makes the plain full-suite call - never compileall."""
    sha = "b" * 40
    ledger = FakeLedger([_req(sha=sha, tier="scaffold")])
    verified = []
    rep = verify.Report(branch="feat", head=sha, safe=True)
    seams = _serve_seams(
        ledger, git_fn=_tier_git(sha, PKG_FILES, PKG_NUMSTAT),
        verify_fn=lambda repo_root, br, base, expected_sha=None:
        (verified.append(br), rep)[1])
    out = verify_lane.run_one(tmp_path, tmp_path / "sd", "tower", seams=seams,
                              settings=_req_settings())
    assert verified == ["feat"]                     # the plain full-suite call
    assert out["declared_class"] == "scaffold" and out["effective_tier"] == "full"


# --- blocker 2: the tier a piece of evidence actually ran -------------------------

def _peer(body):
    return merge_peer_evidence.report_from_comments(
        [body], authors=["peer"], head=H, trusted_logins={"peer"})


@pytest.mark.parametrize("line,tier", [
    (f"safe-merge: verified {H[:10]} - suite -> 9 passed, 0 failed", "full"),
    (f"safe-merge: verified {H[:10]} - tier=targeted uv run pytest -q "
     "packages/loop/tests_loop -> 9 passed, 0 failed", "targeted"),
    (f"safe-merge: verified {H[:10]} - tier=test-only uv run pytest -q "
     "packages/loop/tests_loop -> 9 passed, 0 failed", "test-only"),
    (f"safe-merge: verified {H[:10]} - tier=skip merge+integrity -> 0 passed, "
     "0 failed", "skip"),
])
def test_a_peer_line_records_the_tier_it_ran(line, tier):
    assert _peer(line)["run_tier"] == tier


@pytest.mark.parametrize("tier", ["targeted", "test-only", "docs", "skip",
                                  "scaffold", "weird"])
def test_a_scoped_peer_run_cannot_merge_a_full_declared_row(tier):
    report = _peer(f"safe-merge: verified {H[:10]} - tier={tier} cmd "
                   "-> 9 passed, 0 failed")
    for declared in ("full", "feature"):
        assert merge_defer.defer_reason(facts(declared_class=declared,
                                              report=report)), (tier, declared)


def test_a_full_peer_run_meets_a_full_declared_row():
    report = _peer(f"safe-merge: verified {H[:10]} - suite -> 9 passed, 0 failed")
    reason = merge_defer.defer_reason(facts(declared_class="full", report=report))
    assert not reason or "declared class" not in reason


def _local(tmp_path, run_tier):
    suite = {"passed": 9, "failed": 0, "skipped": 0, "cmd": "uv run pytest"}
    if run_tier is not None:
        suite["run_tier"] = run_tier
    return _local_verify_report(tmp_path, suite)


def test_local_verify_evidence_carries_its_run_tier_into_the_floor_check(tmp_path):
    scoped = _local(tmp_path, "targeted")
    assert scoped.report["run_tier"] == "targeted"
    reason = merge_defer.defer_reason(
        replace(scoped, declared_class="full"))
    assert reason and "declared class" in reason
    full = _local(tmp_path, "full")
    assert merge_defer.defer_reason(full) is None
    assert merge_defer.defer_reason(
        replace(full, declared_class="full")) is None


def test_local_verify_evidence_without_a_run_tier_defers_a_declared_row(tmp_path):
    legacy = _local(tmp_path, None)
    assert legacy.report["run_tier"] == ""
    reason = merge_defer.defer_reason(
        replace(legacy, declared_class="patch"))
    assert reason and "unrecorded tier" in reason


def test_a_ledger_result_with_no_tier_is_unknown_never_full():
    seams = SimpleNamespace(ledger=_ledger(_ledger_pair()))     # no tier field
    report, verdict = merge_defer._ledger_evidence(SimpleNamespace(), seams,
                                                   "AgentFlow", "b", H)
    assert report["run_tier"] == ""
    reason = merge_defer.defer_reason(facts(declared_class="full",
                                            report=report, verdict=verdict))
    assert reason and "declared class" in reason
    # a result that records its tier keeps it
    pair = _ledger_pair(signed=False)
    pair[1] = _sign(dict(pair[1], tier="targeted", effective_tier="targeted"))
    report, verdict = merge_defer._ledger_evidence(
        SimpleNamespace(), SimpleNamespace(ledger=_ledger(pair)), "AgentFlow",
        "b", H)
    assert report["run_tier"] == "targeted"
    assert merge_defer.defer_reason(facts(declared_class="feature",
                                          report=report, verdict=verdict))


# --- blocker 3: a rename is a delete + add -----------------------------------------

def _git(repo, *args):
    p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                       text=True)
    return p.returncode, p.stdout


def _renamed_repo(tmp_path, src, dst):
    origin, repo = tmp_path / "origin", tmp_path / "repo"
    origin.mkdir()
    run = lambda *a, cwd=origin: subprocess.run(            # noqa: E731
        ["git", *a], cwd=cwd, check=True, capture_output=True, text=True)
    run("init", "-q", "-b", "main")
    run("config", "user.email", "t@example.invalid")
    run("config", "user.name", "t")
    path = origin / src
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("rules\n" * 20, encoding="utf-8")
    run("add", "-A")
    run("commit", "-q", "-m", "base")
    run("checkout", "-q", "-b", "feat")
    (origin / dst).parent.mkdir(parents=True, exist_ok=True)
    run("mv", src, dst)
    run("commit", "-q", "-m", "rename")
    run("clone", "-q", str(origin), str(repo), cwd=tmp_path)
    return repo


@pytest.mark.parametrize("src,dst", [
    ("RULES.md", "docs/old-rules.md"),
    (".github/workflows/ci.yml", "docs/ci-notes.md"),
])
def test_a_renamed_held_path_still_forces_full(tmp_path, src, dst):
    repo = _renamed_repo(tmp_path, src, dst)
    files, numstat = verify_tier.diff_scope(_git, repo, "origin/main",
                                            "origin/feat")
    assert src in files and dst in files
    tier, _cmd, _files = verify_tier.classify(_git, repo, "work", "origin/main",
                                              "origin/feat", declared="patch")
    assert tier == "full"


# --- non-blocking: skip is *.md only; the merge machinery forces full ---------------

def test_docs_data_files_are_not_zero_behavior():
    # docs data outside the docs allowlist (Verify_Lane_Width P1) is not even
    # docs-shaped: tests load it, so it gets a real suite
    for f in ("docs/architecture/allowed-edges.toml", "docs/data/x.json"):
        assert _tier([f]).tier not in ("docs", "skip"), f
    assert _tier(["docs/notes/fixture.txt"]).tier == "docs"
    assert _tier(["docs/notes/n.md"]).tier == "skip"


def test_the_merge_machinery_is_always_full():
    for name in ("merge_defer.py", "merge_peer_evidence.py", "lint_scope.py"):
        assert _tier([f"packages/loop/agentflow_loop/{name}"]).tier == "full"
        assert _tier([f"packages/loop/agentflow_loop/{name}"],
                     declared="patch").tier == "full"


def test_the_peer_report_is_plain_json():
    """The synthesized report stays serializable (the CLI prints it)."""
    report = _peer(f"safe-merge: verified {H[:10]} - tier=docs lint -> 0 passed, "
                   "0 failed")
    assert json.loads(json.dumps(report))["run_tier"] == "docs"
