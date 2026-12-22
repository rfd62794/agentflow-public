"""collective_serve: the fast-plane endpoint - tailnet bind, token auth, five surfaces."""

import io
import json
import os
import subprocess
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import collective_serve as cs, leases, relay_actor
from agentflow_loop import peer_events


def settings(tmp_path, **kw):
    token_file = tmp_path / "fastpath.token"
    token_file.write_text("s3cret\n", encoding="utf-8")
    base = dict(name="personal-laptop", state_dir=tmp_path / "state",
                collective={"fastpath_token_file": str(token_file)})
    base.update(kw)
    return SimpleNamespace(**base)


def seams(**kw):
    base = dict(
        tailnet_ip=lambda: "100.64.10.1",
        build=lambda st: {"install": st.name, "live": True},
        last_runs=lambda: {},
        pid_alive=lambda pid, proc_started=None: False,
        route=lambda st, msg: SimpleNamespace(text=f"routed:{msg.text}", who="agentflow"),
        probe=lambda url, token: (True, "answering"),
        task_registered=lambda name: True,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def headers(token="s3cret"):
    return {} if token is None else {"X-Fastpath-Token": token}


# --- auth: the token gates every endpoint ----------------------------------------


def test_every_endpoint_requires_the_token(tmp_path):
    app = cs.App(settings(tmp_path), seams=seams())
    assert app._auth(headers(None))[0] == 401
    assert app._auth(headers("wrong"))[0] == 401
    assert app._auth(headers("s3cret")) is None


def test_an_absent_token_key_refuses_with_a_clear_error(tmp_path):
    st = settings(tmp_path)
    st.collective = {}                                   # no fastpath_token_file at all
    app = cs.App(st, seams=seams())
    status, body = app._auth(headers("s3cret"))
    assert status == 503 and "fastpath_token_file" in body["error"]


def test_an_unreadable_token_file_is_a_service_error(tmp_path):
    st = settings(tmp_path)
    st.collective = {"fastpath_token_file": str(tmp_path / "missing")}
    app = cs.App(st, seams=seams())
    status, body = app._auth(headers("s3cret"))
    assert status == 503 and "unreadable" in body["error"]


def test_auth_throttles_after_ten_misses(tmp_path):
    st = settings(tmp_path)
    app = cs.App(st, seams=seams())
    for _ in range(cs.AUTH_MAX_FAILURES):
        assert app._auth(headers("wrong"), "10.0.0.9")[0] == 401
    status, body = app._auth(headers("wrong"), "10.0.0.9")
    assert status == 429
    assert body == {"error": "too many failed fastpath auth attempts; wait a minute"}
    # throttled means the token is not even compared; other callers are unaffected
    assert app._auth(headers("s3cret"), "10.0.0.9")[0] == 429
    assert app._auth(headers("s3cret"), "10.0.0.10") is None
    log = (st.state_dir / "chat.log").read_text(encoding="utf-8")
    assert "10.0.0.9" in log and "throttled" in log and "s3cret" not in log


def test_auth_success_clears_the_counter(tmp_path):
    app = cs.App(settings(tmp_path), seams=seams())
    for _ in range(cs.AUTH_MAX_FAILURES - 1):
        app._auth(headers("wrong"), "10.0.0.9")
    assert app._auth(headers("s3cret"), "10.0.0.9") is None
    assert "10.0.0.9" not in app._auth_failures
    # a cleared caller needs a fresh full window of misses before it throttles
    for _ in range(cs.AUTH_MAX_FAILURES):
        assert app._auth(headers("wrong"), "10.0.0.9")[0] == 401
    assert app._auth(headers("wrong"), "10.0.0.9")[0] == 429


# --- GET /status and /runs --------------------------------------------------------


def test_status_serves_the_live_build_document(tmp_path):
    app = cs.App(settings(tmp_path), seams=seams())
    status, body = app.get("/status")
    assert status == 200 and body == {"install": "personal-laptop", "live": True}


def test_runs_lists_live_dispatches_scoped_like_the_document(tmp_path):
    now = datetime.now()
    runs = {
        ("agentflow", "x_directive.md"): {"repo": "AgentFlow", "file": "X_Directive.md",
                                          "pid": 10, "started": (now - timedelta(seconds=90)).isoformat()},
        ("otherrepo", "s.md"): {"repo": "OtherRepo", "file": "Secret.md",
                                "pid": 11, "started": now.isoformat()},
        ("agentflow", "dead.md"): {"repo": "AgentFlow", "file": "Dead.md",
                                   "pid": 12, "started": now.isoformat()},
    }
    sm = seams(last_runs=lambda: runs, pid_alive=lambda pid, proc_started=None: pid in (10, 11))
    status, body = cs.App(settings(tmp_path), seams=sm).get("/runs")
    assert status == 200
    [run] = body["runs"]["agentflow"]
    assert run["file"] == "X_Directive.md" and run["pid"] == 10 and run["elapsed_s"] >= 89
    assert body["runs"]["other_count"] == 1               # non-AgentFlow stays a count (C2)


def test_runs_tags_liveness_verified_only_when_proc_started_is_recorded(tmp_path):
    now = datetime.now()
    runs = {
        ("agentflow", "old.md"): {"repo": "AgentFlow", "file": "Old.md",
                                  "pid": 10, "started": now.isoformat()},
        ("agentflow", "new.md"): {"repo": "AgentFlow", "file": "New.md",
                                  "pid": 11, "started": now.isoformat(),
                                  "proc_started": 1.0},
    }
    sm = seams(last_runs=lambda: runs, pid_alive=lambda pid, proc_started=None: True)
    status, body = cs.App(settings(tmp_path), seams=sm).get("/runs")
    assert status == 200
    by_file = {r["file"]: r for r in body["runs"]["agentflow"]}
    assert by_file["Old.md"]["liveness"] == "unverified"
    assert by_file["New.md"]["liveness"] == "verified"


def test_unknown_paths_are_404(tmp_path):
    app = cs.App(settings(tmp_path), seams=seams())
    assert app.get("/nope")[0] == 404
    assert app.post("/status", {})[0] == 404              # only /command, /announce, /claim post
    assert app.delete("/status", {})[0] == 404            # only /claim deletes


def test_status_caches_the_build_for_thirty_seconds(tmp_path):
    calls = []
    clock = {"t": 1000.0}
    sm = seams(build=lambda st: calls.append(1) or {"install": st.name},
               monotonic=lambda: clock["t"])
    app = cs.App(settings(tmp_path), seams=sm)
    assert app.get("/status")[1] == {"install": "personal-laptop"}
    clock["t"] += 29
    assert app.get("/status")[1] == {"install": "personal-laptop"}
    assert len(calls) == 1                                # served from the cache
    clock["t"] += 2
    app.get("/status")
    assert len(calls) == 2                                # expired: built again
    assert cs.STATUS_CACHE_S == 30


def test_status_reloads_settings_when_agentflow_toml_mtime_changes(tmp_path):
    source = tmp_path / "agentflow.toml"
    source.write_text("[install]\nname = 'personal-laptop'\n", encoding="utf-8")
    mtimes = {"t": source.stat().st_mtime}
    reload_calls = []
    new_settings = SimpleNamespace(name="updated", state_dir=tmp_path / "state2",
                                   collective={})

    def fake_stat(path):
        assert path == source
        return SimpleNamespace(st_mtime=mtimes["t"])

    def fake_reload(path):
        assert path == source
        reload_calls.append(1)
        return new_settings

    built_with = []
    sm = seams(stat=fake_stat, reload_settings=fake_reload,
               build=lambda st: built_with.append(st) or {"install": st.name},
               monotonic=lambda: 1000.0)
    app = cs.App(settings(tmp_path, source=source), seams=sm)
    assert app.get("/status")[1] == {"install": "personal-laptop"}
    mtimes["t"] += 1
    assert app.get("/status")[1] == {"install": "updated"}
    assert len(reload_calls) == 1
    assert built_with[-1] is new_settings


def test_status_does_not_reload_settings_when_mtime_is_unchanged(tmp_path):
    source = tmp_path / "agentflow.toml"
    source.write_text("x", encoding="utf-8")
    mtimes = {"t": source.stat().st_mtime}
    reload_calls = []

    def fake_stat(path):
        return SimpleNamespace(st_mtime=mtimes["t"])

    sm = seams(stat=fake_stat, reload_settings=lambda p: reload_calls.append(1) or settings(tmp_path),
               build=lambda st: {"install": st.name},
               monotonic=lambda: 1000.0)
    app = cs.App(settings(tmp_path, source=source), seams=sm)
    app.get("/status")
    app.get("/status")
    assert reload_calls == []


def test_status_reload_is_a_no_op_when_settings_has_no_source(tmp_path):
    reload_calls = []
    sm = seams(reload_settings=lambda p: reload_calls.append(1),
               build=lambda st: {"install": st.name},
               monotonic=lambda: 1000.0)
    app = cs.App(settings(tmp_path), seams=sm)
    # must not raise or attempt to reload
    assert app.get("/status")[1] == {"install": "personal-laptop"}
    assert reload_calls == []


def test_status_reload_failure_does_not_crash_or_change_settings(tmp_path):
    source = tmp_path / "agentflow.toml"
    source.write_text("x", encoding="utf-8")
    mtimes = {"t": source.stat().st_mtime}

    def fake_stat(path):
        return SimpleNamespace(st_mtime=mtimes["t"])

    sm = seams(stat=fake_stat,
               reload_settings=lambda p: (_ for _ in ()).throw(RuntimeError("bad toml")),
               build=lambda st: {"install": st.name},
               monotonic=lambda: 1000.0)
    st = settings(tmp_path, source=source)
    app = cs.App(st, seams=sm)
    mtimes["t"] += 1
    assert app.get("/status")[1] == {"install": "personal-laptop"}
    assert app.settings is st


# --- GET /head: the cheap decision-point view -------------------------------------


def test_head_reports_everything_a_peer_check_needs_without_a_build(tmp_path):
    st = settings(tmp_path)
    calls = []
    sm = seams(
        build=lambda s: calls.append(s) or {"expensive": True},
        last_runs=lambda: {("agentflow", "x.md"):
                           {"repo": "AgentFlow", "file": "X.md", "pid": 7,
                            "started": "2026-09-23T10:00:00", "proc_started": 1.0}},
        pid_alive=lambda pid, proc_started=None: pid == 7,
        repos=lambda s: [tmp_path / "AgentFlow", tmp_path / "Agents"],
        git=lambda repo, *a: (0, "f" * 40) if a[0] == "rev-parse" else (1, ""),
        monotonic=lambda: 1000.0)
    peer_events.record(st.state_dir, {"kind": "status_changed", "install": "tower-b",
                                      "repo": "AgentFlow", "directive": "X.md",
                                      "from": "Queued", "to": "In progress",
                                      "actor": "robert-claude-tower"})
    status, body = cs.App(st, seams=sm).get("/head")
    assert status == 200
    assert set(body) == {"install", "updated_at", "head", "runs", "queue_counts",
                         "recent_events"}
    assert body["install"] == "personal-laptop" and body["updated_at"]
    assert body["head"] == {"AgentFlow": "f" * 40, "Agents": "f" * 40}
    assert body["runs"]["agentflow"][0]["pid"] == 7
    assert body["queue_counts"] == {}                     # nothing cached or published
    assert [e["directive"] for e in body["recent_events"]] == ["X.md"]
    assert calls == []                                    # /head never builds /status


def test_head_carries_only_the_last_twenty_events(tmp_path):
    st = settings(tmp_path)
    for i in range(30):
        peer_events.record(st.state_dir, {"kind": "main_advanced", "n": i})
    sm = seams(repos=lambda s: [], git=lambda r, *a: (1, ""), monotonic=lambda: 1.0)
    body = cs.App(st, seams=sm).get("/head")[1]
    assert [e["n"] for e in body["recent_events"]] == list(range(10, 30))


def test_head_falls_back_to_master_and_skips_repos_without_either(tmp_path):
    def git(repo, *args):
        if args[-1] == "refs/heads/main" and repo.name == "A":
            return 0, "a" * 40
        if args[-1] == "refs/heads/master" and repo.name == "B":
            return 0, "b" * 40
        return 1, ""

    sm = seams(repos=lambda s: [tmp_path / "A", tmp_path / "B", tmp_path / "C"],
               git=git, monotonic=lambda: 1.0)
    status, body = cs.App(settings(tmp_path), seams=sm).get("/head")
    assert body["head"] == {"A": "a" * 40, "B": "b" * 40}


def git_repo(path: Path, branch: str = "main") -> str:
    def run(*args):
        return subprocess.run(["git", "-C", str(path), "-c", "user.name=t",
                               "-c", "user.email=t@e", *args],
                              check=True, capture_output=True, text=True).stdout
    path.mkdir(parents=True)
    run("init", "-q", "-b", branch)
    (path / "f.txt").write_text("x\n", encoding="utf-8")
    run("add", ".")
    run("commit", "-q", "-m", "init")
    return run("rev-parse", "HEAD").strip()


def test_head_reads_real_refs_loose_and_packed_without_calling_git(tmp_path):
    loose = git_repo(tmp_path / "ws" / "Loose")
    packed = git_repo(tmp_path / "ws" / "Packed", branch="master")
    subprocess.run(["git", "-C", str(tmp_path / "ws" / "Packed"), "pack-refs", "--all"],
                   check=True, capture_output=True)
    assert not (tmp_path / "ws" / "Packed" / ".git" / "refs" / "heads" / "master").exists()
    st = settings(tmp_path, workspace=tmp_path / "ws", protected=())
    sm = seams(git=lambda r, *a: pytest.fail(f"git {a} - refs are read off disk"),
               monotonic=lambda: 1.0)
    app = cs.App(st, seams=sm)
    app._published_doc = lambda: None
    body = app.get("/head")[1]
    assert body["head"] == {"Loose": loose, "Packed": packed}


def test_head_skips_protected_repos(tmp_path):
    git_repo(tmp_path / "ws" / "Open")
    git_repo(tmp_path / "ws" / "Service")
    st = settings(tmp_path, workspace=tmp_path / "ws", protected=("Service",))
    app = cs.App(st, seams=seams(monotonic=lambda: 1.0))
    app._published_doc = lambda: None
    assert set(app.get("/head")[1]["head"]) == {"Open"}


def test_head_stays_well_under_its_budget_on_real_git(tmp_path):
    """The directive's target is under 300 ms; the build it replaces was ~3.7s
    on the laptop. Twelve real checkouts, real ref reads, a deliberately slow
    build that /head must never touch."""
    for i in range(12):
        git_repo(tmp_path / "ws" / f"Repo{i}")
    slow_calls = []
    st = settings(tmp_path, workspace=tmp_path / "ws", protected=())
    app = cs.App(st, seams=seams(
        build=lambda s: slow_calls.append(1) or time.sleep(1) or {},
        monotonic=time.monotonic))
    app._published_doc = lambda: None
    started = time.perf_counter()
    status, body = app.get("/head")
    elapsed = time.perf_counter() - started
    assert status == 200 and len(body["head"]) == 12
    assert slow_calls == []
    assert elapsed < 0.3, f"/head took {elapsed * 1000:.0f} ms"


def test_head_queue_counts_come_from_the_fresh_status_cache(tmp_path):
    st = settings(tmp_path)
    doc = {"queue": {"agentflow": {"Approved": ["A.md"], "In progress": [],
                                  "Review": ["B.md", "C.md"], "Blocked": []},
                     "other": {"In progress": 2}}}
    sm = seams(build=lambda s: doc, repos=lambda s: [],
               git=lambda r, *a: (_ for _ in ()).throw(AssertionError("no git")),
               monotonic=lambda: 1000.0)
    app = cs.App(st, seams=sm)
    app.get("/status")                                    # fills the 30s cache
    status, body = app.get("/head")
    assert body["queue_counts"] == {"Approved": 1, "In progress": 2, "Review": 2}


def test_head_reads_queue_counts_from_the_published_doc_when_the_cache_is_cold(tmp_path):
    st = settings(tmp_path)
    doc = {"queue": {"agentflow": {"Approved": ["A.md"]}, "other": {"Blocked": 1}}}

    def git(repo, *args):
        if args[0] == "show" and args[1] == "refs/heads/status/personal-laptop:status.json":
            return 0, json.dumps(doc)
        return 1, ""

    sm = seams(repos=lambda s: [], git=git, monotonic=lambda: 1.0)
    status, body = cs.App(st, seams=sm).get("/head")
    assert body["queue_counts"] == {"Approved": 1, "Blocked": 1}


def test_head_tolerates_no_status_cache_and_no_published_doc(tmp_path):
    sm = seams(repos=lambda s: [], git=lambda r, *a: (1, ""), monotonic=lambda: 1.0)
    status, body = cs.App(settings(tmp_path), seams=sm).get("/head")
    assert status == 200 and body["queue_counts"] == {} and body["recent_events"] == []


# --- POST /announce: record only, never re-author ---------------------------------


def test_announce_records_each_known_kind(tmp_path):
    st = settings(tmp_path)
    app = cs.App(st, seams=seams())
    payloads = {
        "branch_published": {"branch": "directive/x", "sha": "a" * 40, "remote": "origin"},
        "main_advanced": {"remote": "upstream", "sha": "b" * 40,
                          "suite": {"passed": 10, "failed": 0, "skipped": 1}},
        "status_changed": {"directive": "X.md", "from": "Queued", "to": "Approved",
                           "actor": "robert"},
    }
    for kind, extra in payloads.items():
        status, body = app.post("/announce", {"kind": kind, "install": "tower-b",
                                              "repo": "AgentFlow", **extra})
        assert status == 202 and body == {"recorded": kind}
    events = peer_events.recent(st.state_dir)
    assert [e["kind"] for e in events] == list(payloads)
    assert all(e["install"] == "tower-b" and e["received_at"] for e in events)
    assert events[1]["suite"] == {"passed": 10, "failed": 0, "skipped": 1}


def test_announce_400s_an_unknown_kind_and_records_nothing(tmp_path):
    st = settings(tmp_path)
    app = cs.App(st, seams=seams())
    status, body = app.post("/announce", {"kind": "please_do_the_dishes"})
    assert status == 400 and "unknown announce kind" in body["error"]
    assert app.post("/announce", {})[0] == 400
    assert peer_events.recent(st.state_dir) == []


def test_announce_never_touches_a_queue_file(tmp_path):
    """Events are transport: recording one writes the log and nothing else."""
    st = settings(tmp_path)
    before = sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*"))
    cs.App(st, seams=seams(route=lambda *a: pytest.fail("no routing"))).post(
        "/announce", {"kind": "status_changed", "install": "tower-b",
                      "directive": "X.md", "from": "Queued", "to": "Done", "actor": "x"})
    after = sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*"))
    added = set(after) - set(before)
    assert added == {Path("state"), Path("state") / peer_events.EVENTS_FILE}


# --- /claim and /claims: the advisory same-install lease ----------------------------


def test_claim_grants_then_refuses_then_renews(tmp_path):
    """The demonstration from the directive: a 201 grant, a 409 to a second
    actor carrying holder + age, and a 200 renewal by the holder."""
    clock = {"t": 1000.0}
    app = cs.App(settings(tmp_path), seams=seams(wall=lambda: clock["t"]))
    status, body = app.post("/claim", {"key": "X_Directive.md", "actor": "devin"})
    assert status == 201
    assert body == {"kind": "directive", "key": "X_Directive.md", "holder": "devin",
                    "ttl_s": 300, "claimed_at": 1000.0, "expires_at": 1300.0}
    clock["t"] += 42
    status, body = app.post("/claim", {"key": "X_Directive.md",
                                       "actor": "robert-claude-laptop"})
    assert status == 409
    assert body["holder"] == "devin" and body["age_s"] == 42
    assert body["key"] == "X_Directive.md" and body["claimed_at"] == 1000.0
    status, body = app.post("/claim", {"key": "X_Directive.md", "actor": "devin",
                                       "ttl_s": 600})
    assert status == 200 and body["ttl_s"] == 600 and body["expires_at"] == 1042 + 600


def test_claim_expires_by_ttl_and_a_new_actor_can_take_it(tmp_path):
    clock = {"t": 1000.0}
    st = settings(tmp_path)
    app = cs.App(st, seams=seams(wall=lambda: clock["t"]))
    assert app.post("/claim", {"key": "X.md", "actor": "devin", "ttl_s": 60})[0] == 201
    clock["t"] += 61                                     # past the lease
    status, body = app.post("/claim", {"key": "X.md", "actor": "robert-claude-laptop"})
    assert status == 201 and body["holder"] == "robert-claude-laptop"
    # and the expired entry was dropped from claims.json on the read
    data = json.loads(leases.claims_path(st.state_dir).read_text(encoding="utf-8"))
    assert list(data) == ["directive:X.md"]
    assert data["directive:X.md"]["holder"] == "robert-claude-laptop"


def test_claim_ttl_defaults_and_caps(tmp_path):
    app = cs.App(settings(tmp_path), seams=seams(wall=lambda: 1000.0))
    status, body = app.post("/claim", {"key": "A.md", "actor": "a"})
    assert status == 201 and body["ttl_s"] == 300       # the default
    status, body = app.post("/claim", {"key": "B.md", "actor": "a", "ttl_s": 99999})
    assert status == 201 and body["ttl_s"] == 3600      # the cap
    status, body = app.post("/claim", {"key": "C.md", "actor": "a", "ttl_s": "junk"})
    assert status == 201 and body["ttl_s"] == 300       # unparseable -> default


def test_claim_requires_key_and_actor(tmp_path):
    app = cs.App(settings(tmp_path), seams=seams())
    assert app.post("/claim", {"actor": "a"})[0] == 400
    assert app.post("/claim", {"key": "X.md"})[0] == 400


def test_release_is_holder_only_by_post_or_delete(tmp_path):
    app = cs.App(settings(tmp_path), seams=seams(wall=lambda: 1000.0))
    assert app.post("/claim", {"key": "X.md", "actor": "devin"})[0] == 201
    # a non-holder cannot free it - by either spelling
    status, body = app.post("/claim", {"key": "X.md", "actor": "other",
                                       "release": True})
    assert status == 409 and body["holder"] == "devin"
    status, body = app.delete("/claim", {"key": "X.md", "actor": "other"})
    assert status == 409 and body["holder"] == "devin"
    # the holder frees it; a second release is a no-op, not a conflict
    assert app.delete("/claim", {"key": "X.md", "actor": "devin"}) \
        == (200, {"released": "X.md", "was_held": True})
    assert app.delete("/claim", {"key": "X.md", "actor": "devin"}) \
        == (200, {"released": "X.md", "was_held": False})
    # and the freed key can be claimed again
    assert app.post("/claim", {"key": "X.md", "actor": "other"})[0] == 201


def test_claims_lists_only_unexpired_claims(tmp_path):
    clock = {"t": 1000.0}
    app = cs.App(settings(tmp_path), seams=seams(wall=lambda: clock["t"]))
    app.post("/claim", {"key": "Live.md", "actor": "devin", "ttl_s": 300})
    app.post("/claim", {"key": "Short.md", "actor": "devin", "ttl_s": 10})
    clock["t"] += 20                                     # Short.md expired
    status, body = app.get("/claims")
    assert status == 200
    assert [c["key"] for c in body["claims"]] == ["Live.md"]


def test_claim_and_claims_are_token_gated_like_everything_else(tmp_path):
    app = cs.App(settings(tmp_path), seams=seams(wall=lambda: 1000.0))
    body = {"key": "X.md", "actor": "devin"}
    assert handler_call(app, "POST", "/claim", body, token=None)[0] == 401
    assert handler_call(app, "POST", "/claim", body, token="wrong")[0] == 401
    assert handler_call(app, "GET", "/claims", token="wrong")[0] == 401
    assert handler_call(app, "DELETE", "/claim", body, token="wrong")[0] == 401
    assert handler_call(app, "POST", "/claim", body)[0] == 201
    assert handler_call(app, "GET", "/claims")[1]["claims"][0]["key"] == "X.md"
    assert handler_call(app, "DELETE", "/claim", body)[0] == 200


def test_concurrent_claims_on_one_key_grant_exactly_once(tmp_path):
    """The race leases.locked() closes: two POST /claim on the same key
    released together get exactly one 201 - the loser sees a 409 naming the
    winner - and claims.json ends holding exactly one lease."""
    st = settings(tmp_path)
    app = cs.App(st, seams=seams(wall=lambda: 1000.0))
    barrier = threading.Barrier(2)
    results = []

    def claim(actor):
        barrier.wait()
        results.append(app.post("/claim", {"key": "X.md", "actor": actor}))

    threads = [threading.Thread(target=claim, args=(actor,))
               for actor in ("devin", "robert-claude-laptop")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    statuses = sorted(r[0] for r in results)
    assert statuses == [201, 409]
    [won] = [r for r in results if r[0] == 201]
    [lost] = [r for r in results if r[0] == 409]
    assert lost[1]["holder"] == won[1]["holder"]     # the refusal names the winner
    data = json.loads(leases.claims_path(st.state_dir).read_text(encoding="utf-8"))
    assert list(data) == ["directive:X.md"]
    assert data["directive:X.md"]["holder"] == won[1]["holder"]


def test_concurrent_claims_on_different_keys_keep_both(tmp_path):
    """A claim on key A racing a claim on key B keeps both: the lock serialises
    the two load-decide-save passes, it does not merge or drop either."""
    st = settings(tmp_path)
    app = cs.App(st, seams=seams(wall=lambda: 1000.0))
    barrier = threading.Barrier(2)
    results = {}

    def claim(key):
        barrier.wait()
        results[key] = app.post("/claim", {"key": key, "actor": "devin"})

    threads = [threading.Thread(target=claim, args=(key,)) for key in ("A.md", "B.md")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert {key: r[0] for key, r in results.items()} == {"A.md": 201, "B.md": 201}
    data = json.loads(leases.claims_path(st.state_dir).read_text(encoding="utf-8"))
    assert sorted(data) == ["directive:A.md", "directive:B.md"]


def handler_call(app, method, path, body=None, token="s3cret", remote="100.64.10.2"):
    """Drive the real Handler over in-memory streams - no socket."""
    raw = json.dumps(body).encode("utf-8") if body is not None else b""
    handler_cls = cs.make_handler(app)
    h = handler_cls.__new__(handler_cls)
    h.headers = {**headers(token), "Content-Length": str(len(raw))}
    h.client_address = (remote, 50000)
    h.path, h.command = path, method
    h.request_version, h.requestline = "HTTP/1.1", f"{method} {path} HTTP/1.1"
    h.rfile, h.wfile = io.BytesIO(raw), io.BytesIO()
    getattr(h, f"do_{method}")()
    head, _, payload = h.wfile.getvalue().decode("utf-8").partition("\r\n\r\n")
    return int(head.split(" ", 2)[1]), json.loads(payload)


def test_announce_and_head_are_token_gated_and_throttled_like_command(tmp_path):
    st = settings(tmp_path)
    app = cs.App(st, seams=seams(repos=lambda s: [], git=lambda r, *a: (1, ""),
                                 monotonic=lambda: 1.0))
    event = {"kind": "main_advanced", "install": "tower-b", "repo": "AgentFlow",
             "remote": "origin", "sha": "c" * 40}
    assert handler_call(app, "POST", "/announce", event, token=None)[0] == 401
    assert handler_call(app, "POST", "/announce", event, token="wrong")[0] == 401
    assert handler_call(app, "GET", "/head", token="wrong")[0] == 401
    assert peer_events.recent(st.state_dir) == []
    assert handler_call(app, "POST", "/announce", event) == (202, {"recorded": "main_advanced"})
    assert handler_call(app, "GET", "/head")[1]["recent_events"][0]["sha"] == "c" * 40
    for _ in range(cs.AUTH_MAX_FAILURES):
        handler_call(app, "POST", "/announce", event, token="wrong", remote="10.0.0.9")
    assert handler_call(app, "POST", "/announce", event, remote="10.0.0.9")[0] == 429


# --- POST /command: the attribution contract --------------------------------------


def relay_settings(tmp_path, *installs):
    """settings() with [collective] peers configured - the /command binding
    requires the named install to be one."""
    st = settings(tmp_path)
    st.collective = {**st.collective,
                     "peers": [{"install": name} for name in installs]}
    return st


def test_command_passes_channel_and_actor_to_the_router_unchanged(tmp_path):
    seen = {}

    def route(st, msg):
        seen["msg"] = msg
        return SimpleNamespace(text="ok", who="agentflow")

    st = relay_settings(tmp_path, "tower-b")
    status, body = cs.App(st, seams=seams(
        route=route, speaks_for=lambda install, actor: True)).post(
        "/command", {"command": "status", "channel": "slack", "actor": "devin-tower",
                     "install": "tower-b"})
    assert status == 200 and body == {"reply": "ok", "who": "agentflow"}
    msg = seen["msg"]
    assert (msg.channel, msg.chat_id, msg.user, msg.text) == ("slack", "relay", "devin-tower", "status")


def test_command_with_no_actor_is_refused_not_defaulted(tmp_path):
    app = cs.App(settings(tmp_path), seams=seams())
    status, body = app.post("/command", {"command": "status", "channel": "slack"})
    assert status == 400 and "actor" in body["error"]
    status, body = app.post("/command", {"channel": "slack", "actor": "robert-slack"})
    assert status == 400 and "command" in body["error"]


def test_command_logs_the_caller_not_the_install(tmp_path):
    st = relay_settings(tmp_path, "tower-b")
    app = cs.App(st, seams=seams(speaks_for=lambda install, actor: True))
    app.post("/command", {"command": "status", "channel": "slack",
                          "actor": "devin-tower", "install": "tower-b"})
    log = (st.state_dir / "chat.log").read_text(encoding="utf-8")
    assert "devin-tower@tower-b via slack" in log and "personal-laptop" not in log
    assert "s3cret" not in log                            # the token is never logged


def test_command_routes_through_the_real_router_under_the_callers_actor(tmp_path, monkeypatch):
    import agentflow_chat.router as router_mod
    import agentflow_chat.services as services_mod
    from agentflow_chat.message import Reply
    captured = {}

    class FakeServices:
        def __init__(self, settings, *, actor):
            captured["actor"] = actor

    monkeypatch.setattr(services_mod, "AgentFlowServices", FakeServices)

    def fake_handle(msg, services):
        captured["msg"] = msg
        return Reply("done it")

    monkeypatch.setattr(router_mod, "handle", fake_handle)
    st = relay_settings(tmp_path, "tower-b")
    status, body = cs.App(st, seams=seams(
        route=cs._route, speaks_for=lambda install, actor: True)).post(
        "/command", {"command": "queue AgentFlow", "channel": "slack",
                     "actor": "devin-tower", "install": "tower-b"})
    assert body["reply"] == "done it"
    assert captured["actor"] == "devin-tower"
    assert captured["msg"].text == "queue AgentFlow"


def test_a_router_failure_is_a_500_not_a_crash(tmp_path):
    def boom(st, msg):
        raise RuntimeError("router is down")

    st = relay_settings(tmp_path, "tower-b")
    status, body = cs.App(st, seams=seams(
        route=boom, speaks_for=lambda install, actor: True)).post(
        "/command", {"command": "x", "actor": "a", "install": "tower-b"})
    assert status == 500 and "router failed" in body["error"]


# --- the actor binding: install asserted, actor bound to it, verbs refused ------


def test_relay_actor_verdict_table(tmp_path):
    """The binding's rules as a table over the pure verdict, then through the
    handler: every refusal is a 403 with the reason in the body and one
    chat.log line, and the route seam is never touched."""
    declared = {"tower-b": {"devin-tower", "claude-tower"}}
    speaks_for = lambda install, actor: actor in declared.get(install, set())
    cases = [
        # (install, actor, command, expected refusal substring or None)
        ("tower-b", "robert-slack", "status", "a human"),
        # declared and human alike: the human rule wins - it is checked first
        ("tower-b", "robert-claude-tower", "status", "a human"),
        ("tower-b", "devin-tower", "approve AgentFlow X.md",
         "approve and done are never relayed"),
        ("tower-b", "devin-tower", "done AgentFlow X.md",
         "approve and done are never relayed"),
        ("tower-b", "devin-tower", "approve 3",          # the queue_action spelling
         "approve and done are never relayed"),
        ("tower-b", "devin-tower", "approve roadmap AgentFlow",
         "approve and done are never relayed"),
        ("tower-b", "aider-laptop", "status", "does not speak for"),
        ("stranger", "devin-tower", "status", "not a configured peer"),
        ("tower-b", "devin-tower", "status", None),
        # "done for today" resolves to an ask, not the verb - it proceeds
        ("tower-b", "devin-tower", "done for today", None),
    ]
    routed = []
    app = cs.App(relay_settings(tmp_path, "tower-b"), seams=seams(
        speaks_for=speaks_for,
        route=lambda s, msg: routed.append(msg) or SimpleNamespace(text="ok", who="w")))
    for install, actor, command, why in cases:
        verdict = relay_actor.relay_actor_verdict(
            install, actor, relay_actor.command_kind(command),
            peers={"tower-b"}, speaks_for=speaks_for)
        status, body = app.post("/command", {"install": install, "actor": actor,
                                             "command": command, "channel": "cli"})
        if why is None:
            assert verdict is None and status == 200, (install, actor, command)
        else:
            assert why in verdict and status == 403 and why in body["error"], \
                (install, actor, command)
    assert [m.user for m in routed] == ["devin-tower"] * 2
    log = (Path(app.settings.state_dir) / "chat.log").read_text(encoding="utf-8")
    assert "robert-slack@tower-b via cli" in log and "refused: actor" in log
    assert "s3cret" not in log


def test_relay_valid_pair_proceeds(tmp_path, monkeypatch):
    """A normal read verb under a valid install/actor pair reaches the router
    exactly as before - exercised against the real .actors binding, not a fake."""
    repo = tmp_path / "repo"
    (repo / "docs" / "identity").mkdir(parents=True)
    (repo / "docs" / "identity" / "tower-b.actors").write_text(
        "tower-b\ndevin-tower\n", encoding="utf-8")
    monkeypatch.setattr(cs, "REPO_ROOT", repo)
    seen = {}

    def route(s, msg):
        seen["msg"] = msg
        return SimpleNamespace(text="all quiet", who="agentflow")

    st = relay_settings(tmp_path, "tower-b")
    app = cs.App(st, seams=seams(route=route))
    status, body = app.post("/command", {"command": "status", "channel": "slack",
                                        "actor": "devin-tower", "install": "tower-b"})
    assert status == 200 and body == {"reply": "all quiet", "who": "agentflow"}
    msg = seen["msg"]
    assert (msg.channel, msg.chat_id, msg.user, msg.text) == ("slack", "relay", "devin-tower", "status")
    # an actor the install's .actors does not declare is refused by the real binding
    status, body = app.post("/command", {"command": "status", "channel": "slack",
                                        "actor": "aider-laptop", "install": "tower-b"})
    assert status == 403 and "does not speak for" in body["error"]


def test_relay_install_required(tmp_path):
    """`install` is the binding's second factor: absent is a 400 naming the
    upgrade; an install this install does not peer with is a 403."""
    st = relay_settings(tmp_path, "tower-b")
    app = cs.App(st, seams=seams(
        speaks_for=lambda install, actor: True,
        route=lambda *a: pytest.fail("a refused command is never routed")))
    status, body = app.post("/command", {"command": "status", "channel": "cli",
                                        "actor": "devin-tower"})
    assert status == 400 and "install" in body["error"] and "older version" in body["error"]
    status, body = app.post("/command", {"command": "status", "channel": "cli",
                                        "actor": "devin-tower", "install": "stranger"})
    assert status == 403 and "not a configured peer" in body["error"]


def test_relay_client_sends_its_install_name(tmp_path):
    """The /command body carries this install's own [install] name - the second
    factor the receiver binds the actor to."""
    token = tmp_path / "fastpath.token"
    token.write_text("s3cret\n", encoding="utf-8")
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text("[install]\nname = \"personal-laptop\"\n"
                   "[collective]\n"
                   f"fastpath_token_file = \"{token.as_posix()}\"\n"
                   "peers = [ { install = \"tower-b\", "
                   "fastpath_url = \"http://100.64.10.2:8788\" } ]\n",
                   encoding="utf-8")
    seen = {}

    class Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b'{"reply": "ok"}'

    def fake(req, timeout=None):
        seen.update(json.loads(req.data.decode("utf-8")))
        return Resp()

    out = cs.fastpath.relay("tower", "status", channel="cli", actor="devin-laptop",
                            env={"AGENTFLOW_CONFIG": str(cfg)}, urlopen=fake)
    assert out["reply"] == "ok"
    assert seen["install"] == "personal-laptop" and seen["actor"] == "devin-laptop"


# --- startup: fail closed ----------------------------------------------------------


def test_serve_refuses_without_a_tailnet_ip(tmp_path, capsys):
    st = settings(tmp_path)
    assert cs.serve(st, seams=seams(tailnet_ip=lambda: None)) == 2
    assert "no tailnet" in capsys.readouterr().err
    assert cs.serve(st, seams=seams(tailnet_ip=lambda: "0.0.0.0")) == 2


def test_serve_refuses_a_non_tailnet_address(tmp_path, capsys):
    st = settings(tmp_path)
    assert cs.serve(st, seams=seams(tailnet_ip=lambda: "192.168.1.5")) == 2
    err = capsys.readouterr().err
    assert "'192.168.1.5' is not a tailnet address (100.64.0.0/10)" in err
    assert "the fast path never binds LAN or WAN" in err


def test_serve_refuses_without_a_token(tmp_path, capsys):
    st = settings(tmp_path)
    st.collective = {}
    assert cs.serve(st, seams=seams()) == 2
    assert "fastpath_token_file" in capsys.readouterr().err


def test_serve_binds_the_tailnet_ip_and_configured_port(tmp_path, monkeypatch, capsys):
    bound = {}

    class FakeServer:
        def __init__(self, addr, handler):
            bound["addr"] = addr

        def serve_forever(self):
            bound["served"] = True

    monkeypatch.setattr(cs, "_Server", FakeServer)
    st = settings(tmp_path)
    st.collective = {**st.collective, "fastpath_port": 9999}
    assert cs.serve(st, seams=seams()) == 0
    assert bound["addr"] == ("100.64.10.1", 9999)
    assert bound["served"]
    # --port beats the config
    bound.clear()
    assert cs.serve(st, port=7777, seams=seams()) == 0
    assert bound["addr"] == ("100.64.10.1", 7777)


def test_serve_reports_a_bind_failure(tmp_path, monkeypatch, capsys):
    class DeadServer:
        def __init__(self, addr, handler):
            raise OSError("address in use")

    monkeypatch.setattr(cs, "_Server", DeadServer)
    assert cs.serve(settings(tmp_path), seams=seams()) == 2
    assert "cannot bind" in capsys.readouterr().err


# --- the doctor checks --------------------------------------------------------------


def test_fastpath_checks_report_nothing_when_unconfigured(tmp_path):
    st = settings(tmp_path)
    st.collective = {"peers": [{"install": "tower-b"}]}   # git-plane only
    assert cs.fastpath_checks(st, seams=seams()) == []


def test_fastpath_checks_cover_ip_token_and_peer_probes(tmp_path):
    st = settings(tmp_path)
    st.collective = {**st.collective,
                     "peers": [{"install": "tower-b", "fastpath_url": "http://100.64.10.2:8788"},
                               {"install": "quiet-box"}]}
    out = cs.fastpath_checks(st, seams=seams(probe=lambda url, token: (False, "down")))
    assert out[0] == (True, "fastpath: tailnet IPv4 100.64.10.1")
    assert out[1][0] is True
    assert out[2] == (True, "fastpath: 'AgentFlow Collective' scheduled task registered")
    assert out[3] == (False, "fastpath: peer tower-b down")
    # quiet-box has no endpoint - never probed - and no committed signing key,
    # so the relay binding's info line names it
    assert out[4] == (True, "relay: peer quiet-box has no .pub.sign on main - "
                            "/command from it is token-only")
    assert len(out) == 5


def test_the_default_peer_probe_rides_the_mailbox_proxy(tmp_path, monkeypatch):
    """Doctor hands the resolved [mailbox] proxy down: the default probe calls
    relay.probe_status with it (a peer's tailnet URL is unreachable direct on a
    userspace install). An injected `probe` seam keeps its (url, token)
    signature and never sees the kwarg."""
    st = settings(tmp_path)
    st.collective = {**st.collective, "peers": [
        {"install": "tower-b", "fastpath_url": "http://100.64.10.2:8788"}]}
    seen = []
    monkeypatch.setattr(cs.fastpath, "probe_status",
                        lambda url, token, **kw: seen.append((url, kw))
                        or (True, "answering via proxy http://localhost:1056"))
    out = cs.fastpath_checks(st, seams=seams(probe=None),
                             proxy="http://localhost:1056")
    assert seen == [("http://100.64.10.2:8788", {"proxy": "http://localhost:1056"})]
    assert out[-1] == (True, "fastpath: peer tower-b answering "
                             "via proxy http://localhost:1056")

    called = []
    out = cs.fastpath_checks(st, proxy="http://localhost:1056", seams=seams(
        probe=lambda url, token: called.append(url) or (True, "answering")))
    assert called == ["http://100.64.10.2:8788"]     # the seam's signature held
    assert out[-1] == (True, "fastpath: peer tower-b answering")


def test_doctor_informs_while_a_peer_has_no_published_signing_key(tmp_path, monkeypatch):
    """The info line for the binding's weak spot: a peer with no committed
    .pub.sign sends /command only the token vouches for. Once the key is
    committed the line goes away."""
    repo = tmp_path / "repo"
    (repo / "docs" / "identity").mkdir(parents=True)
    monkeypatch.setattr(cs, "REPO_ROOT", repo)
    st = settings(tmp_path)
    st.collective = {**st.collective, "peers": [
        {"install": "tower-b", "fastpath_url": "http://100.64.10.2:8788"}]}
    out = cs.fastpath_checks(st, seams=seams(probe=lambda url, token: (True, "answering")))
    assert (True, "relay: peer tower-b has no .pub.sign on main - "
                  "/command from it is token-only") in out
    (repo / "docs" / "identity" / "tower-b.pub.sign").write_text(
        "agentflow-ed25519 AAAA tower-b\n", encoding="ascii")
    out = cs.fastpath_checks(st, seams=seams(probe=lambda url, token: (True, "answering")))
    assert not any("relay:" in m for _, m in out)


def test_pulse_peer_rows_emit_the_backoff_note_once_per_window(tmp_path):
    """pulse=True: the standing "unreachable since" row is once per backoff
    window - the beats in between emit no peer row at all, and a hand-run
    (pulse=False) is untouched."""
    st = settings(tmp_path)
    st.state_dir.mkdir(parents=True, exist_ok=True)
    st.collective = {**st.collective, "peers": [
        {"install": "tower-b", "fastpath_url": "http://100.64.10.2:8788"}]}
    down = seams(probe=lambda url, token: (False, "down"))
    t0 = datetime(2026, 10, 8, 16, 0)
    out = cs.fastpath_checks(st, seams=down, pulse=True, now=t0)
    assert out[-1] == (False, "fastpath: peer tower-b down")   # the first failure
    out = cs.fastpath_checks(st, seams=down, pulse=True,
                             now=t0 + timedelta(seconds=60))
    assert out[-1] == (False, "fastpath: peer tower-b unreachable since "
                       f"{t0.isoformat(timespec='seconds')} (next probe "
                       f"{(t0 + timedelta(seconds=600)).isoformat(timespec='seconds')})")
    for seconds in (120, 300, 599):             # the rest of the window: silence
        out = cs.fastpath_checks(st, seams=down, pulse=True,
                                 now=t0 + timedelta(seconds=seconds))
        assert not any(m.startswith("fastpath: peer tower-b") for _, m in out)


def test_fastpath_checks_report_the_tailnet_ip_verdict(tmp_path):
    st = settings(tmp_path)
    out = cs.fastpath_checks(st, seams=seams(tailnet_ip=lambda: "192.168.1.5"))
    assert (False, "fastpath: tailnet ip 192.168.1.5") in out
    out = cs.fastpath_checks(st, seams=seams())
    assert len(out) == 3                        # a real tailnet address adds no verdict line


# --- the collective scheduled task -----------------------------------------------


def test_fastpath_checks_fail_when_the_collective_task_is_missing(tmp_path):
    """The task hand-registered on the Tower (2026-09-23) is what doctor watches:
    a configured fast path with no `AgentFlow Collective` task names the fix."""
    st = settings(tmp_path)
    seen = {}

    def query(name):
        seen["name"] = name
        return False

    out = cs.fastpath_checks(st, seams=seams(task_registered=query))
    assert seen["name"] == "AgentFlow Collective"
    assert (False, "fastpath: 'AgentFlow Collective' scheduled task not registered - "
                   "run `agentflow install-task collective`") in out


def test_fastpath_checks_skip_the_task_check_when_it_cannot_be_asked(tmp_path):
    st = settings(tmp_path)
    out = cs.fastpath_checks(st, seams=seams(task_registered=lambda name: None))
    assert (True, "fastpath: 'AgentFlow Collective' scheduled-task check unavailable") in out


def test_task_registered_queries_schtasks(monkeypatch):
    seen = {}
    monkeypatch.setattr(cs.os, "name", "nt")   # run is injected: nothing real is launched

    def run(cmd, **kw):
        seen["cmd"] = cmd
        return SimpleNamespace(returncode=0)

    assert cs.task_registered("AgentFlow Collective", run=run) is True
    assert seen["cmd"] == ["schtasks", "/query", "/tn", "AgentFlow Collective"]

    def missing(cmd, **kw):
        return SimpleNamespace(returncode=1)

    assert cs.task_registered("AgentFlow Collective", run=missing) is False
    assert cs.task_registered("X", run=lambda *a, **k: (_ for _ in ()).throw(
        OSError("no schtasks"))) is None


def test_task_registered_is_an_honest_unknown_off_windows(monkeypatch):
    monkeypatch.setattr(cs.os, "name", "posix")
    assert cs.task_registered("AgentFlow Collective",
                              run=lambda *a, **k: SimpleNamespace(returncode=0)) is None


def test_tailnet_ip_parses_the_first_line():
    def run(cmd, **kw):
        return SimpleNamespace(returncode=0, stdout="100.64.10.1\nfd7a::1\n")

    assert cs.tailnet_ip(run) == "100.64.10.1"
    assert cs.tailnet_ip(lambda cmd, **kw: SimpleNamespace(returncode=1, stdout="")) is None

    def dead(cmd, **kw):
        raise OSError("no tailscale")

    assert cs.tailnet_ip(dead) is None


def test_is_tailnet():
    assert cs.is_tailnet("100.64.10.1") is True
    assert cs.is_tailnet("100.127.255.255") is True   # top of 100.64.0.0/10
    assert cs.is_tailnet("100.128.0.1") is False      # just past it
    assert cs.is_tailnet("10.0.0.1") is False
    assert cs.is_tailnet("garbage") is False


def test_a_world_readable_token_file_refuses(tmp_path):
    token = tmp_path / "fastpath.token"
    token.write_text("abc", encoding="utf-8")
    st = settings(tmp_path, collective={"fastpath_token_file": str(token)})
    status, body = cs.App(st, seams=seams(
        stat=lambda p: SimpleNamespace(st_mode=0o100644)))._auth(headers("abc"))
    assert status == 503 and "world-readable" in body["error"]


# --- per-peer tokens on the calling side ------------------------------------------


def test_peer_probes_use_the_peer_entrys_token_file_when_set(tmp_path):
    """The token a peer accepts can live in its own peers[] entry; the probe must
    send that file's token, not this install's own."""
    peer_file = tmp_path / "tower.token"
    peer_file.write_text("peer-secret\n", encoding="utf-8")
    if os.name != "nt":
        os.chmod(peer_file, 0o600)
    st = settings(tmp_path)
    st.collective = {**st.collective, "peers": [
        {"install": "tower-b", "fastpath_url": "http://100.64.10.2:8788",
         "fastpath_token_file": str(peer_file)}]}
    sent = {}
    out = cs.fastpath_checks(st, seams=seams(
        probe=lambda url, token: sent.update(token=token) or (True, "answering")))
    assert sent["token"] == "peer-secret"
    assert out[-1] == (True, "fastpath: peer tower-b answering")


def test_peer_probes_fall_back_to_the_shared_token(tmp_path):
    st = settings(tmp_path)
    st.collective = {**st.collective, "peers": [
        {"install": "tower-b", "fastpath_url": "http://100.64.10.2:8788"}]}
    sent = {}
    cs.fastpath_checks(st, seams=seams(
        probe=lambda url, token: sent.update(token=token) or (True, "answering")))
    assert sent["token"] == "s3cret"                     # the install's own token


def test_a_peer_401_names_the_token_file_and_the_fix(tmp_path):
    st = settings(tmp_path)
    st.collective = {**st.collective, "peers": [
        {"install": "tower-b", "fastpath_url": "http://100.64.10.2:8788"}]}
    out = cs.fastpath_checks(st, seams=seams(
        probe=lambda url, token: (False, "HTTP 401: missing or wrong fastpath token")))
    ok, msg = out[-1]
    assert ok is False
    assert str(tmp_path / "fastpath.token") in msg       # which token file was used
    assert "the peer does not accept this token" in msg
    assert "agentflow fastpath rotate" in msg
    assert "s3cret" not in msg                           # the token is never printed


# --- the rotation grace window ------------------------------------------------------


def _prev(st, token="old-secret", age_hours=0):
    path = Path(str(tmp_token_file(st)) + ".prev")
    path.write_text(token + "\n", encoding="utf-8")
    if os.name != "nt":
        os.chmod(path, 0o600)
    if age_hours:
        old = time.time() - age_hours * 3600
        os.utime(path, (old, old))
    return path


def tmp_token_file(st):
    return Path(st.collective["fastpath_token_file"])


def test_auth_accepts_the_previous_token_during_the_grace_window(tmp_path):
    st = settings(tmp_path)
    _prev(st)
    app = cs.App(st, seams=seams())
    assert app._auth(headers("old-secret")) is None      # peer not yet switched
    assert app._auth(headers("s3cret")) is None          # peer already switched
    assert app._auth(headers("never-valid"))[0] == 401


def test_auth_rejects_the_previous_token_after_the_grace_window(tmp_path):
    st = settings(tmp_path)
    _prev(st, age_hours=cs.GRACE_HOURS + 1)
    app = cs.App(st, seams=seams())
    assert app._auth(headers("old-secret"))[0] == 401
    assert app._auth(headers("s3cret")) is None


def test_the_grace_window_is_configurable(tmp_path):
    st = settings(tmp_path)
    st.collective = {**st.collective, "fastpath_grace_hours": 0.5}
    _prev(st, age_hours=1)
    app = cs.App(st, seams=seams())
    assert app._auth(headers("old-secret"))[0] == 401


def test_a_missing_or_unreadable_prev_never_breaks_the_live_token(tmp_path):
    st = settings(tmp_path)
    assert cs.prev_token(st) is None                     # no .prev at all
    app = cs.App(st, seams=seams())
    assert app._auth(headers("s3cret")) is None


def test_prev_token_visibility(tmp_path):
    """A `.prev` auth is audible now: one chat.log line per caller per hour -
    the caller, its age into the window and the repoint fix, never the token -
    and doctor warns while the window runs and goes quiet once it ends."""
    st = settings(tmp_path)
    clock = {"t": 1000.0}
    app = cs.App(st, seams=seams(monotonic=lambda: clock["t"]))
    _prev(st, age_hours=2)
    for _ in range(3):                                  # a peer that polls all day
        assert app._auth(headers("old-secret"), "10.0.0.9") is None
    lines = (st.state_dir / "chat.log").read_text(encoding="utf-8").splitlines()
    prev_lines = [l for l in lines if "rotated-out token" in l]
    assert len(prev_lines) == 1                         # three auths, one line
    assert "10.0.0.9" in prev_lines[0]
    assert "2h into a 24h grace" in prev_lines[0]
    assert "repoint its peers[]" in prev_lines[0]
    assert "old-secret" not in "\n".join(lines)         # the token is never logged
    # per caller: another address gets its own line, and the hour re-arms the first
    assert app._auth(headers("old-secret"), "10.0.0.10") is None
    clock["t"] += cs.PREV_LOG_S
    assert app._auth(headers("old-secret"), "10.0.0.9") is None
    lines = (st.state_dir / "chat.log").read_text(encoding="utf-8").splitlines()
    assert sum("rotated-out token" in l for l in lines) == 3
    # doctor warns only while the window runs
    out = cs.fastpath_checks(st, seams=seams())
    assert (False, "fastpath: rotated token still accepted for 22h - confirm "
                   "every peer switched") in out
    _prev(st, age_hours=cs.GRACE_HOURS + 1)
    out = cs.fastpath_checks(st, seams=seams())
    assert not any("rotated token" in m for _, m in out)


# --- `agentflow fastpath rotate` -----------------------------------------------------


def ok_run(cmd, **kw):
    return SimpleNamespace(returncode=0, stdout="", stderr="")


def test_rotate_writes_a_new_owner_only_token_and_keeps_prev(tmp_path, capsys):
    st = settings(tmp_path)
    st.collective = {**st.collective, "peers": [
        {"install": "tower-b", "fastpath_url": "http://100.64.10.2:8788"}]}
    icacls = []

    def run(cmd, **kw):
        icacls.append(cmd)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    assert cs.rotate(st, run=run) == 0
    path = tmp_token_file(st)
    new = path.read_text(encoding="utf-8").strip()
    assert new and new != "s3cret"
    assert Path(str(path) + ".prev").read_text(encoding="utf-8").strip() == "s3cret"
    if os.name == "nt":                                  # both files locked via icacls
        assert len(icacls) == 2
        assert all(c[0] == "icacls" and "/grant:r" in c for c in icacls)
        assert {c[1] for c in icacls} == {str(path), str(path) + ".prev"}
    out = capsys.readouterr().out
    assert "tailscale file cp" in out and "tower-b" in out
    assert new not in out and "s3cret" not in out        # the token is never printed
    # and the rotated pair is what _auth accepts now
    app = cs.App(st, seams=seams())
    assert app._auth(headers(new)) is None
    assert app._auth(headers("s3cret")) is None


def test_rotate_without_an_existing_token_just_writes_one(tmp_path, capsys):
    st = settings(tmp_path)
    tmp_token_file(st).unlink()
    assert cs.rotate(st, run=ok_run) == 0
    path = tmp_token_file(st)
    assert path.read_text(encoding="utf-8").strip()
    assert not Path(str(path) + ".prev").exists()
    out = capsys.readouterr().out
    assert "tailscale file cp" in out and "<peer-host>" in out


def test_rotate_refuses_when_unconfigured(tmp_path, capsys):
    st = settings(tmp_path)
    st.collective = {}
    assert cs.rotate(st, run=ok_run) == 2
    assert "fastpath_token_file" in capsys.readouterr().err


def test_rotate_stops_when_the_acl_lock_fails(tmp_path, capsys):
    st = settings(tmp_path)
    if os.name == "nt":
        def run(cmd, **kw):
            return SimpleNamespace(returncode=1, stdout="", stderr="denied")

        assert cs.rotate(st, run=run) == 2
        assert "owner-only" in capsys.readouterr().err
