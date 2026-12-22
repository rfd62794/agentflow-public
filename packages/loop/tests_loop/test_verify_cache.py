"""verify_cache: the merged-tree result cache (Verify_Result_Cache_Directive).

Same pattern as test_verify.py: real git against a local bare "origin", only
the suite `run` seam is faked (it counts calls so a cache hit is provable);
`tmp_path` is the state dir and `_load_settings` is monkeypatched so the cache
sees a named install with a known peers list.
"""

import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import verify, verify_cache

GREEN = "..........\n10 passed in 0.10s\n"
# 1 failed of 100 collected stays under the env-suspect thresholds: a plain
# failing run, so the suite is called exactly once.
RED = "FAILED a/test_x.py::test_one - boom\n1 failed, 99 passed in 0.20s\n"


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@e",
                           *args], check=True, capture_output=True, text=True).stdout


def commit(repo, name, text, msg):
    (repo / name).parent.mkdir(parents=True, exist_ok=True)
    (repo / name).write_text(text, encoding="utf-8")
    git(repo, "add", name)
    git(repo, "commit", "-q", "-m", msg)


def make_clone(tmp_path, name="work"):
    origin = tmp_path / f"{name}-origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    work = tmp_path / name
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True,
                   capture_output=True)
    git(work, "checkout", "-q", "-b", "main")
    commit(work, "app.py", "x = 1\n", "init")
    # pytest.ini declares the default suite under the declared-suite gate
    # (verify_suite.suite_decision) - same fixture update as test_verify's.
    commit(work, "pytest.ini", "[pytest]\n", "declare the pytest suite")
    git(work, "push", "-q", "-u", "origin", "main")
    return work


def branch(work, name, files, base="main"):
    git(work, "checkout", "-q", "-b", name, f"origin/{base}")
    for path, text in files.items():
        commit(work, path, text, f"{name}: {path}")
    git(work, "push", "-q", "origin", name)
    git(work, "checkout", "-q", "main")


@pytest.fixture
def clone(tmp_path):
    return make_clone(tmp_path)


def settings(cache=None, peers=("peer-x",), name="self"):
    return SimpleNamespace(
        name=name,
        collective={"peers": [{"install": p} for p in peers]},
        verify={"cache": cache if cache is not None else {}})


def counting_run(outputs, calls):
    queue = list(outputs)

    def run(command, cwd, timeout):
        calls.append(command)
        return (0, queue.pop(0) if queue else GREEN)
    return run


def seams(outputs, calls):
    return SimpleNamespace(git=verify._git, run=counting_run(outputs, calls))


def run_verify(clone, sd, cfg=None, seen=None, **kw):
    return verify.verify(clone, "feature",
                         seams=seams([GREEN, GREEN], seen if seen is not None else []),
                         state_dir=sd, suite=verify.DEFAULT_SUITE, **kw)


def test_key_components_and_conflict_has_no_key(clone, tmp_path, monkeypatch):
    k1 = verify_cache.key_for("tree1", "cmd -n 4", "full", "env1")
    assert k1 and len(k1) == 64
    assert k1 == verify_cache.key_for("tree1", "cmd", "full", "env1")   # -n stripped
    assert k1 != verify_cache.key_for("tree2", "cmd", "full", "env1")
    assert k1 != verify_cache.key_for("tree1", "cmd", "targeted", "env1")
    assert k1 != verify_cache.key_for("tree1", "cmd2", "full", "env1")
    assert k1 != verify_cache.key_for("tree1", "cmd", "full", "env2")
    assert verify_cache.key_for("", "cmd", "full", "env") == ""          # conflict: no key
    monkeypatch.setattr(verify, "_load_settings", lambda: settings())
    branch(clone, "feature", {"app.py": "y = 9\n"})
    commit(clone, "app.py", "x = 2\n", "main moves")                     # same file -> conflict
    git(clone, "push", "-q", "origin", "main")
    calls = []
    rep = run_verify(clone, tmp_path / "sd", seen=calls)
    assert rep.conflicts and rep.merged_tree == "" and calls == []       # never ran, no key


def test_hit_skips_suite_and_reports_source(clone, tmp_path, monkeypatch):
    monkeypatch.setattr(verify, "_load_settings", lambda: settings())
    sd = tmp_path / "sd"
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    calls = []
    rep1 = run_verify(clone, sd, seen=calls)
    assert rep1.safe and len(calls) == 1 and rep1.cached is None
    assert list(verify_cache.dir_for(sd).glob("*.json"))                 # a record landed
    rep2 = run_verify(clone, sd, seen=calls)
    assert rep2.safe, rep2.reasons
    assert len(calls) == 1                                               # suite NOT re-run
    stored = json.loads(next(verify_cache.dir_for(sd).glob("*.json")).read_text())
    assert stored["evidence_ref"]
    assert rep2.cached == {"by": "self", "at": rep2.cached["at"],
                           "evidence_ref": stored["evidence_ref"]}       # the evidence link
    assert "cached from self at" in verify.render(rep2)
    assert f"evidence {stored['evidence_ref']}" in verify.render(rep2)
    assert f"cached {verify.DEFAULT_SUITE}" in rep2.line                 # safe-line marks it


def test_any_key_component_change_misses(clone, tmp_path, monkeypatch):
    monkeypatch.setattr(verify, "_load_settings", lambda: settings())
    sd = tmp_path / "sd"
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    calls = []
    run_verify(clone, sd, seen=calls)
    run_verify(clone, sd, seen=calls)
    assert len(calls) == 1                                               # second run was a hit
    # a different suite command -> a different key -> the suite runs again
    calls.clear()
    rep = verify.verify(clone, "feature", seams=seams([GREEN], calls),
                        state_dir=sd, suite=verify.DEFAULT_SUITE + " -q")
    assert len(calls) == 1 and rep.cached is None
    # unit level: merged tree, tier and env changes are each a different key
    base = verify_cache.key_for("t", "c", "full", "e")
    for args in (("u", "c", "full", "e"), ("t", "c", "docs", "e"),
                 ("t", "c", "full", "f")):
        assert verify_cache.key_for(*args) != base


def test_failing_result_never_reused(clone, tmp_path, monkeypatch):
    monkeypatch.setattr(verify, "_load_settings", lambda: settings())
    sd = tmp_path / "sd"
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    calls = []
    rep1 = verify.verify(clone, "feature", seams=seams([RED], calls),
                         state_dir=sd, suite=verify.DEFAULT_SUITE)
    assert not rep1.safe and len(calls) == 1
    assert not list(verify_cache.dir_for(sd).glob("*.json"))             # a fail files nothing
    rep2 = run_verify(clone, sd, seen=calls)
    assert len(calls) == 2                                               # suite ran fresh
    assert rep2.cached is None and rep2.safe                             # ...and never read as green


def test_untrusted_expired_or_skipped_records_ignored(tmp_path):
    sd = tmp_path / "sd"
    good = {"key": "", "repo": "R", "merged_tree": "t", "suite_cmd": "c",
            "tier": "full", "env_hash": "e", "passed": 5, "failed": 0,
            "skipped": 0, "seconds": 1.0, "safe": True, "outcome": "pass",
            "collected": 5, "floor": 5,
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "by": "self", "local": True, "head": "h", "base": "b",
            "evidence_ref": "R__h"}
    key = verify_cache.key_for("t", "c", "full", "e")
    st = settings()

    def placed(**over):
        rec = {**good, **over, "key": key}
        verify_cache._write_file(sd, key, rec)

    placed(by="stranger")
    assert verify_cache.lookup(sd, key, settings=st) is None             # unknown install
    placed(by="")
    assert verify_cache.lookup(sd, key, settings=st) is None             # empty by
    placed(at="2019-01-01T00:00:00+00:00")
    assert verify_cache.lookup(sd, key, settings=st) is None             # expired (>72h)
    placed(skipped=1)
    assert verify_cache.lookup(sd, key, settings=st) is None             # the 0-skipped floor
    placed(local=None)
    assert verify_cache.lookup(sd, key, settings=st) is None             # 'own' needs local
    placed()
    assert verify_cache.lookup(sd, key, settings=st) is not None         # the control hits


def test_a_ledger_record_claiming_our_own_name_is_a_peer(tmp_path):
    """#1626 follow-up: `install` is self-declared on the unauthenticated
    ledger — a forged record naming THIS install is stored, but it reads as
    a peer record (no `local` marker), never as our own pass."""
    sd = tmp_path / "sd"
    forged = {"type": "result", "id": "vr-9", "install": "self", "repo": "Repo",
              "sha": "a" * 40, "base": "b" * 40, "merged_tree": "t" * 40,
              "suite_cmd": verify.DEFAULT_SUITE, "env_hash": "e" * 64,
              "tier": "full", "counts": {"passed": 9, "failed": 0, "skipped": 0},
              "outcome": "safe", "safe": True,
              "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    assert verify_cache.ingest(sd, forged, settings=settings())
    key = verify_cache.key_for("t" * 40, verify.DEFAULT_SUITE, "full", "e" * 64)
    # stored, but 'own' can never be claimed without the local marker — a
    # forged own-name record misses under every trust setting
    stored = verify_cache._read(sd, key)
    assert stored["by"] == "self" and "local" not in stored
    assert verify_cache.lookup(sd, key, settings=settings()) is None
    st = settings(peers=("self",), cache={"trust_peers": True})
    assert verify_cache.lookup(sd, key, settings=st) is None
    # and a REAL local record under the same key is still 'own'
    rep = SimpleNamespace(safe=True, merged_tree="t" * 40, env_hash="e" * 64,
                          cache_cmd=verify.DEFAULT_SUITE,
                          suite_cmd=verify.DEFAULT_SUITE,
                          counts={"passed": 9, "failed": 0, "skipped": 0},
                          suite_seconds=1.0, head="h" * 20, base_sha="b" * 20)
    assert verify_cache.record(sd, rep, "Repo", settings=settings())
    rec = verify_cache.lookup(sd, key, settings=settings())
    assert rec is not None and rec["local"] is True


def test_lookup_requires_a_recorded_pass(tmp_path):
    """#1621 blocker 1: green-looking counts without the pass markers never hit."""
    sd = tmp_path / "sd"
    good = {"key": "", "repo": "R", "merged_tree": "t", "suite_cmd": "c",
            "tier": "full", "env_hash": "e", "passed": 5, "failed": 0,
            "skipped": 0, "seconds": 1.0, "safe": True, "outcome": "pass",
            "collected": 5, "floor": 5,
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "by": "self", "local": True, "head": "h", "base": "b",
            "evidence_ref": "R__h"}
    key = verify_cache.key_for("t", "c", "full", "e")
    st = settings()

    def placed(**over):
        rec = {**good, **over, "key": key}
        verify_cache._write_file(sd, key, rec)

    placed(safe=False)                     # suite_exit 1 with green-looking counts
    assert verify_cache.lookup(sd, key, settings=st) is None
    placed(outcome="not_safe")             # any verdict but the pass outcome
    assert verify_cache.lookup(sd, key, settings=st) is None
    placed(safe=False, outcome=None, passed=0)   # timeout / no-summary zeros
    assert verify_cache.lookup(sd, key, settings=st) is None
    placed(passed=0)                       # a "pass" with no tests is not green
    assert verify_cache.lookup(sd, key, settings=st) is None
    placed(collected=3, floor=5)           # partial collect under the known floor
    assert verify_cache.lookup(sd, key, settings=st) is None
    verify_cache._write_file(sd, key, {**good, "key": "f" * 64})   # misfiled full key
    assert verify_cache.lookup(sd, key, settings=st) is None
    placed()
    assert verify_cache.lookup(sd, key, settings=st) is not None         # control hits


def test_peer_result_ingested_and_trust_flag(tmp_path):
    sd = tmp_path / "sd"
    result = {"type": "result", "id": "vr-1", "install": "peer-x", "repo": "Repo",
              "sha": "a" * 40, "base": "b" * 40, "merged_tree": "t" * 40,
              "suite_cmd": verify.DEFAULT_SUITE, "env_hash": "e" * 64,
              "tier": "full", "counts": {"passed": 7, "failed": 0, "skipped": 0},
              "outcome": "safe", "safe": True, "duration_s": 12.0,
              "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    assert verify_cache.ingest(sd, result, settings=settings())
    key = verify_cache.key_for("t" * 40, verify.DEFAULT_SUITE, "full", "e" * 64)
    # trust_peers defaults false: a peer verdict is stored but never reused
    assert verify_cache.lookup(sd, key, settings=settings(peers=("peer-x",))) is None
    trusting = settings(peers=("peer-x",), cache={"trust_peers": True})
    rec = verify_cache.lookup(sd, key, settings=trusting)
    assert rec is not None and rec["by"] == "peer-x" and rec["passed"] == 7
    # a record missing the key fields ingests to nothing
    assert verify_cache.ingest(sd, {"type": "result", "install": "peer-x"}) == ""


def test_ingest_only_pass_verdicts(tmp_path):
    """#1621 blocker 1/2: a ledger record that is not a pass files nothing, an
    empty-counts record files nothing, a future `at` is clamped to now."""
    sd = tmp_path / "sd"
    base = {"type": "result", "id": "vr-1", "install": "peer-x", "repo": "Repo",
            "sha": "a" * 40, "base": "b" * 40, "merged_tree": "t" * 40,
            "suite_cmd": verify.DEFAULT_SUITE, "env_hash": "e" * 64,
            "tier": "full", "counts": {"passed": 7, "failed": 0, "skipped": 0}}
    for bad in ({"outcome": "not_safe", "safe": False},
                {"outcome": "safe", "safe": False},
                {"outcome": "safe", "safe": True, "counts": {}},
                {"outcome": "safe", "safe": True,
                 "counts": {"passed": 0, "failed": 0, "skipped": 0}}):
        assert verify_cache.ingest(sd, {**base, **bad}, settings=settings()) == ""
    assert not list(verify_cache.dir_for(sd).glob("*.json"))

    future = (datetime.now(timezone.utc) + timedelta(days=400)).isoformat()
    ok = {**base, "outcome": "safe", "safe": True, "at": future}
    assert verify_cache.ingest(sd, ok, settings=settings())
    key = verify_cache.key_for("t" * 40, verify.DEFAULT_SUITE, "full", "e" * 64)
    rec = verify_cache._read(sd, key)
    assert rec["at"] < future                      # clamped - no 400-day expiry


def test_ingest_ledger_is_bounded(tmp_path, monkeypatch):
    """#1621 blocker 2: each pass ingests only the ledger tail past the
    waterline; a rotated ledger rescans."""
    sd = tmp_path / "sd"
    st = SimpleNamespace(state_dir=str(sd))
    seen_calls = []
    monkeypatch.setattr(verify_cache, "ingest_records",
                        lambda sd_, recs, settings=None: seen_calls.append(len(recs)))
    ledger = [{"type": "result", "id": n} for n in range(5)]
    assert verify_cache.ingest_ledger(st, ledger) is ledger
    assert seen_calls == [5]
    verify_cache.ingest_ledger(st, ledger)                 # same read: nothing new
    verify_cache.ingest_ledger(st, ledger + [{"type": "result", "id": 9}])
    assert seen_calls == [5, 1]                            # only the tail
    verify_cache.ingest_ledger(st, ledger[:2])             # rotated shorter: rescan
    assert seen_calls == [5, 1, 2]


def test_no_cache_flag_bypasses_lookup_and_writes(clone, tmp_path, monkeypatch):
    monkeypatch.setattr(verify, "_load_settings", lambda: settings())
    sd = tmp_path / "sd"
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    calls = []
    run_verify(clone, sd, seen=calls)
    rep = run_verify(clone, sd, seen=calls)
    assert rep.cached is not None and len(calls) == 1                    # the hit exists
    rep2 = verify.verify(clone, "feature", seams=seams([GREEN], calls),
                         state_dir=sd, suite=verify.DEFAULT_SUITE, no_cache=True)
    assert len(calls) == 2                                               # lookup bypassed: ran fresh
    assert rep2.cached is None and rep2.safe
    assert list(verify_cache.dir_for(sd).glob("*.json"))                 # fresh verdict re-wrote


def test_malformed_cache_file_is_a_miss(clone, tmp_path, monkeypatch):
    monkeypatch.setattr(verify, "_load_settings", lambda: settings())
    sd = tmp_path / "sd"
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    calls = []
    run_verify(clone, sd, seen=calls)
    key = verify_cache.key_for("x", "y", "full", "z")
    path = verify_cache.path_for(sd, key)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("not json {{{", encoding="utf-8")
    assert verify_cache.lookup(sd, key, settings=settings()) is None
    path.write_bytes(b"\xff\xfe\x00")                                    # unreadable, same answer
    assert verify_cache.lookup(sd, key, settings=settings()) is None
    rep = run_verify(clone, sd, seen=calls)                              # and verify itself: a hit
    assert rep.cached is not None and len(calls) == 1


def test_integrity_check_runs_on_hit(clone, tmp_path, monkeypatch):
    monkeypatch.setattr(verify, "_load_settings", lambda: settings())
    sd = tmp_path / "sd"
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    calls, checked = [], []
    real_check = verify.integrity.check

    def check(repo_root, base_ref, head_ref, seam):
        checked.append((base_ref, head_ref))
        return real_check(repo_root, base_ref, head_ref, seam)
    monkeypatch.setattr(verify.integrity, "check", check)
    run_verify(clone, sd, seen=calls)
    rep = run_verify(clone, sd, seen=calls)
    assert rep.cached is not None and len(calls) == 1                    # suite was cached
    assert len(checked) == 2                                             # integrity ran BOTH times


def test_record_files_only_passes(tmp_path):
    """record() writes nothing for a non-safe rep or a test-free "pass"."""
    rep = SimpleNamespace(safe=False, merged_tree="t" * 40, env_hash="e" * 64,
                          cache_cmd="pytest -q", suite_cmd="pytest -q",
                          counts={"passed": 5, "failed": 0, "skipped": 0},
                          suite_seconds=1.0, head="h" * 20, base_sha="b" * 20)
    assert verify_cache.record(tmp_path, rep, "R", settings=settings()) == ""
    rep.safe = True
    rep.counts = {"passed": 0, "failed": 0, "skipped": 0}
    assert verify_cache.record(tmp_path, rep, "R", settings=settings()) == ""
    assert not list(verify_cache.dir_for(tmp_path).glob("*.json"))


def test_record_keys_on_cache_cmd(tmp_path):
    """A recipe run files under its joined step commands, not suite_cmd."""
    sd = tmp_path / "sd"
    rep = SimpleNamespace(safe=True, merged_tree="t" * 40, env_hash="e" * 64,
                          cache_cmd="install; build; pytest -q", suite_cmd="pytest -q",
                          counts={"passed": 9, "failed": 0, "skipped": 0},
                          suite_seconds=3.0, head="h" * 20, base_sha="b" * 20)
    assert verify_cache.record(sd, rep, "Repo", settings=settings())
    key = verify_cache.key_for("t" * 40, "install; build; pytest -q", "full", "e" * 64)
    assert verify_cache.lookup(sd, key, settings=settings()) is not None
    other = verify_cache.key_for("t" * 40, "pytest -q", "full", "e" * 64)
    assert verify_cache.lookup(sd, other, settings=settings()) is None


def test_partial_collect_never_evicts_a_fuller_record(tmp_path):
    """A run that collected fewer tests than the stored floor writes nothing,
    leaving the fuller green record reusable."""
    sd = tmp_path / "sd"
    full = SimpleNamespace(safe=True, merged_tree="t" * 40, env_hash="e" * 64,
                           cache_cmd="pytest -q", suite_cmd="pytest -q",
                           counts={"passed": 100, "failed": 0, "skipped": 0},
                           suite_seconds=9.0, head="h" * 20, base_sha="b" * 20)
    partial = SimpleNamespace(**{**vars(full), "counts":
                                 {"passed": 3, "failed": 0, "skipped": 0}})
    assert verify_cache.record(sd, full, "R", settings=settings())
    key = verify_cache.key_for("t" * 40, "pytest -q", "full", "e" * 64)
    assert verify_cache.lookup(sd, key, settings=settings())["passed"] == 100
    assert verify_cache.record(sd, partial, "R", settings=settings()) == ""
    rec = verify_cache.lookup(sd, key, settings=settings())
    assert rec["passed"] == 100 and rec["floor"] == 100      # the full run kept
    # and a hand-placed partial file under the floor never reads green
    verify_cache._write_file(sd, key, {**rec, "collected": 3, "passed": 3})
    assert verify_cache.lookup(sd, key, settings=settings()) is None


def test_env_hash_differs_between_win32_and_linux(clone):
    tree = git(clone, "rev-parse", "HEAD^{tree}").strip()
    h_win = verify_cache.env_hash(verify._git, clone, tree, platform_name="win32")
    h_lin = verify_cache.env_hash(verify._git, clone, tree, platform_name="linux")
    assert h_win != h_lin
    assert h_win == verify_cache.env_hash(verify._git, clone, tree, platform_name="win32")

