"""Seats phase 1: the relay-branch role lease store and `agentflow seat` (a local bare git
repo stands in for the relay remote; no network)."""

import json
import subprocess
from argparse import Namespace
from types import SimpleNamespace

import pytest

from agentflow_loop import mailbox_relay as mr
from agentflow_loop import seat_leases as sl
from agentflow_loop import seats
from agentflow_loop.cli_commands import seat as seat_cli
from agentflow_loop.cli_commands import overseer_sessions


def git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture
def remote(tmp_path):
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", str(origin))

    def clone(name):
        path = tmp_path / name
        git(tmp_path, "clone", "-q", str(origin), str(path))
        git(path, "config", "user.email", "t@t")
        git(path, "config", "user.name", "t")
        return path
    return SimpleNamespace(clone=clone, origin=origin, tmp=tmp_path)


def store(remote, name, clock, host="h1", **kw):
    return sl.LeaseStore(mr.Branch(remote.clone(name)), now=clock, host=host,
                         pid_alive=kw.pop("pid_alive", lambda pid: True), **kw)


def holder(key="s1", pid=100, host="h1", client="claude-code"):
    return {"key": key, "label": f"{client} {key}", "client": client, "pid": pid, "host": host}


def test_claim_free_role_writes_a_commit_on_the_relay_branch(remote):
    clock = Clock()
    a = store(remote, "a", clock)
    res = a.acquire("lead", "inst.claude.lead", holder())
    assert res.status == "claimed" and res.lease["ttl_s"] == a.ttl_s
    # another host sees it through the branch alone
    b = store(remote, "b", clock, host="h2")
    rec = b.read("lead")
    assert rec["seat"] == "inst.claude.lead" and rec["state"] == "held"
    assert rec["beat_at"].endswith("Z") and rec["holder"]["host"] == "h1"
    log = subprocess.run(["git", "log", "--format=%s", "claude/mailbox-relay"], cwd=remote.origin,
                         capture_output=True, text=True).stdout
    assert "lease lead: inst.claude.lead acquires" in log


def test_live_holder_refuses_another_session_and_another_seat(remote):
    clock = Clock()
    a = store(remote, "a", clock)
    a.acquire("lead", "inst.claude.lead", holder("s1"))
    b = store(remote, "b", clock, host="h2")
    clock.t += 60
    # same seat, different session on another host: the duplicate-container case
    res = b.acquire("lead", "inst.claude.lead", holder("s2", host="h2", pid=7))
    assert res.status == "refused" and res.lease["holder"]["key"] == "s1"
    # a different seat for the same role is refused too
    assert b.acquire("lead", "other.devin.lead", holder("s3", host="h2")).status == "refused"
    assert b.read("lead")["holder"]["key"] == "s1"          # nothing was written


def test_same_session_renews_and_keeps_started(remote):
    clock = Clock()
    a = store(remote, "a", clock)
    first = a.acquire("lead", "inst.claude.lead", holder()).lease
    clock.t += 300
    res = a.acquire("lead", "inst.claude.lead", holder())
    assert res.status == "renewed"
    assert res.lease["started"] == first["started"] and res.lease["beat_at"] > first["beat_at"]


def test_new_session_id_in_the_same_live_process_is_the_same_holder(remote):
    clock = Clock()
    a = store(remote, "a", clock)
    a.acquire("lead", "inst.claude.lead", holder("s1", pid=55))
    assert a.acquire("lead", "inst.claude.lead", holder("s9", pid=55)).status == "renewed"


def test_stale_lease_is_taken_over_and_recorded(remote):
    clock = Clock()
    a = store(remote, "a", clock)
    a.acquire("lead", "inst.claude.lead", holder("s1"))
    b = store(remote, "b", clock, host="h2")
    clock.t += a.ttl_s + 1
    res = b.acquire("lead", "inst.claude.lead", holder("s2", host="h2"))
    assert res.status == "takeover"
    assert res.lease["takeover_of"]["holder"]["key"] == "s1"
    assert res.lease["holder"]["key"] == "s2"


def test_dead_pid_on_the_same_host_is_stale_before_the_ttl(remote):
    clock = Clock()
    a = store(remote, "a", clock)
    a.acquire("lead", "inst.claude.lead", holder("s1", pid=100))
    c = store(remote, "c", clock, host="h1", pid_alive=lambda pid: False)
    clock.t += 30
    assert c.acquire("lead", "inst.claude.lead", holder("s2", pid=200)).status == "takeover"
    # a pid on ANOTHER host is never probed locally
    d = store(remote, "d", clock, host="h3", pid_alive=lambda pid: False)
    assert d.acquire("lead", "x.agy.lead", holder("s5", host="h3")).status == "refused"


def test_release_then_anyone_claims(remote):
    clock = Clock()
    a = store(remote, "a", clock)
    a.acquire("lead", "inst.claude.lead", holder("s1"))
    b = store(remote, "b", clock, host="h2")
    assert b.release("lead", "inst.claude.lead", holder("s2", host="h2")).status == "refused"
    assert a.release("lead", "inst.claude.lead", holder("s1")).status == "released"
    assert a.read("lead")["state"] == "released"
    assert b.acquire("lead", "inst.claude.lead", holder("s2", host="h2")).status == "claimed"
    assert a.release("builder:x", "s", holder()).status == "none"


def test_cas_race_second_writer_redoes_its_decision_against_the_new_tip(remote, monkeypatch):
    """B decides on a stale tip while A's claim lands; B's push is refused as a non-fast-
    forward, it refetches, sees a live holder and is refused rather than overwriting."""
    clock = Clock()
    a = store(remote, "a", clock)
    b = store(remote, "b", clock, host="h2")
    real_fetch = b.branch.fetch
    calls = {"n": 0}

    def fetch():
        tip = real_fetch()
        calls["n"] += 1
        if calls["n"] == 1:                      # A wins between B's fetch and B's push
            a.acquire("lead", "inst.claude.lead", holder("s1"))
        return tip
    monkeypatch.setattr(b.branch, "fetch", fetch)
    res = b.acquire("lead", "inst.claude.lead", holder("s2", host="h2"))
    assert calls["n"] >= 2
    assert res.status == "refused" and res.lease["holder"]["key"] == "s1"
    assert real_fetch() and b.read("lead")["holder"]["key"] == "s1"


def test_cas_gives_up_after_retries_with_a_relay_error(remote, monkeypatch):
    a = store(remote, "a", Clock())
    real = a.branch.git

    def git_(repo, *args, **kw):
        if args[0] == "push":
            return 1, "! [rejected] (fetch first)"
        return real(repo, *args, **kw)
    monkeypatch.setattr(a.branch, "git", git_)
    with pytest.raises(mr.RelayError):
        a.acquire("lead", "inst.claude.lead", holder())


def test_list_and_corrupt_files(remote):
    clock = Clock()
    a = store(remote, "a", clock)
    a.acquire("lead", "inst.claude.lead", holder())
    a.acquire("builder:agentflow", "inst.claude.builder-agentflow", holder())
    a.branch.append("leases/junk.json", [], "noop")
    sha = a.branch._commit(a.branch.fetch(), {"leases/bad.json": "{not json"}, "bad")
    a.branch.git(a.branch.repo, "push", "-q", "origin", f"{sha}:refs/heads/claude/mailbox-relay")
    roles = [r["role"] for r in a.list()]
    assert roles == ["builder:agentflow", "lead"]


def test_hub_fast_path_is_read_only_and_falls_back(remote):
    clock = Clock()
    class Hub:
        def read(self, role): return {"role": role, "seat": "hub-seat", "state": "held"}
        def list(self): raise RuntimeError("hub down")
    a = store(remote, "a", clock, hub=Hub())
    assert a.read("lead")["seat"] == "hub-seat"
    a.acquire("lead", "inst.claude.lead", holder())            # writes ignore the hub
    plain = store(remote, "p", clock)
    assert plain.read("lead")["seat"] == "inst.claude.lead"
    assert [r["seat"] for r in a.list()] == ["inst.claude.lead"]   # failing hub -> branch


def test_role_to_file_name_is_injective_and_bad_roles_are_refused():
    """`builder:x` and `builder_x` used to share leases/builder_x.json (a `_SAFE` sub);
    role keys are now validated to the seat-part charset, so `_` can only come from `:`."""
    assert sl.lease_path("builder:x") == "leases/builder_x.json"
    assert sl.lease_path("lead") == "leases/lead.json"
    for bad in ["builder_x", "Builder:x", "builder:X", "a:b:c", "", " ", ":x", "x:",
                "builder/x", "../x", "lead.json", "a" * 41, "lead\n:x", "builder:x\n:y", "lead\n", " lead", "lead ",
                "builder:x\t"]:
        with pytest.raises(ValueError):
            sl.lease_path(bad)
    keys = ["lead", "reviewer", "builder:x", "builder-x", "builder:x-y", "builder-x:y",
            "builder:agentflow", "builder-agentflow"]
    paths = [sl.lease_path(k) for k in keys]
    assert len(set(paths)) == len(keys)


def test_store_refuses_a_colliding_role_spelling(remote):
    clock = Clock()
    a = store(remote, "a", clock)
    a.acquire("builder:x", "inst.claude.builder-x", holder())
    with pytest.raises(ValueError):
        a.acquire("builder_x", "other.claude.builder-x", holder("s2"))
    with pytest.raises(ValueError):
        a.read("builder_x")
    assert a.read("builder:x")["seat"] == "inst.claude.builder-x"


def test_naive_iso_timestamp_is_utc_not_local(monkeypatch):
    """A beat_at with no offset (written by a runtime without AgentFlow) is UTC; read as
    local time it would shift liveness by the host's UTC offset."""
    import time as _time
    monkeypatch.setenv("TZ", "America/Los_Angeles")
    if hasattr(_time, "tzset"):
        _time.tzset()
    try:
        utc = sl._epoch("2027-01-15T10:00:00Z")
        assert sl._epoch("2027-01-15T10:00:00") == utc
        assert sl._epoch("2027-01-15T10:00:00+00:00") == utc
        assert sl._epoch("2027-01-15T12:00:00+02:00") == utc
        assert sl._epoch("garbage") == 0.0
        rec = {"state": "held", "beat_at": "2027-01-15T10:00:00", "ttl_s": 60, "holder": {}}
        assert sl.live(rec, utc + 30) and not sl.live(rec, utc + 61)
    finally:
        monkeypatch.delenv("TZ")
        if hasattr(_time, "tzset"):
            _time.tzset()


def test_hard_stop_switch(monkeypatch):
    monkeypatch.delenv("AGENTFLOW_SEAT_HARD_STOP", raising=False)
    assert sl.SECOND_HOLDER_HARD_STOP is False and sl.hard_stop() is False
    assert sl.hard_stop({"AGENTFLOW_SEAT_HARD_STOP": "1"}) is True
    monkeypatch.setattr(sl, "SECOND_HOLDER_HARD_STOP", True)
    assert sl.hard_stop({}) is True and sl.hard_stop({"AGENTFLOW_SEAT_HARD_STOP": "0"}) is False


def test_open_store_is_none_when_the_relay_is_off():
    assert sl.open_store({}, env={"AGENTFLOW_MAILBOX_RELAY": "off"}) is None


# ---- the CLI ----------------------------------------------------------------------------

@pytest.fixture
def cli(remote, tmp_path, monkeypatch):
    clock = Clock()
    state = tmp_path / "state"
    settings = SimpleNamespace(name="inst", state_dir=state)
    monkeypatch.setattr(seat_cli, "load_settings", lambda: settings)
    monkeypatch.delenv("AGENTFLOW_SEAT", raising=False)
    monkeypatch.delenv("AGENTFLOW_ENTITY", raising=False)
    holders = {"h": holder()}
    stores = {}

    def open_store(*a, **k):
        if "s" not in stores:
            stores["s"] = store(remote, "cli", clock)
        return stores["s"]
    monkeypatch.setattr(sl, "open_store", open_store)
    monkeypatch.setattr(sl, "holder_from", lambda session, host=None: holders["h"])

    def run(*argv):
        parser = __import__("argparse").ArgumentParser()
        sub = parser.add_subparsers(dest="cmd")
        seat_cli.add_parser(sub)
        return seat_cli.dispatch(parser.parse_args(["seat", *argv]))
    return SimpleNamespace(run=run, holders=holders, clock=clock, state=state, remote=remote)


def test_cli_join_whoami_lease_release(cli, capsys):
    assert cli.run("join", "--kind", "claude", "--role", "lead") == 0
    assert "seat: inst.claude.lead" in capsys.readouterr().out
    assert cli.run("whoami", "--lease") == 0
    out = capsys.readouterr().out
    assert "seat: inst.claude.lead" in out and "resolved from: seat.json" in out
    assert "lease role: lead" in out and "lease: free" in out
    assert cli.run("lease", "claim") == 0
    assert "lead: claimed by inst.claude.lead" in capsys.readouterr().out
    assert cli.run("lease", "beat") == 0
    assert "renewed" in capsys.readouterr().out
    assert cli.run("lease", "show") == 0
    assert "lead  inst.claude.lead  live" in capsys.readouterr().out
    assert cli.run("release") == 0
    assert "lead: released" in capsys.readouterr().out
    assert not seats.read_records(cli.state)
    assert cli.run("lease", "show", "lead") == 0
    assert "released" in capsys.readouterr().out


def test_cli_claim_refused_exit_3_names_the_holder(cli, capsys):
    cli.run("lease", "claim", "lead", "--seat", "inst.claude.lead")
    capsys.readouterr()
    cli.holders["h"] = holder("other", pid=9, host="h9")
    assert cli.run("lease", "claim", "lead", "--seat", "inst.claude.lead") == 3
    err = capsys.readouterr().err
    assert "REFUSED" in err and "inst.claude.lead" in err and "h1" in err


def test_cli_beat_only_warns_until_hard_stop_flips(cli, capsys, monkeypatch):
    cli.run("lease", "claim", "lead", "--seat", "inst.claude.lead")
    capsys.readouterr()
    cli.holders["h"] = holder("other", pid=9, host="h9")
    assert cli.run("lease", "beat", "lead", "--seat", "inst.claude.lead") == 0
    assert "WARNING second holder" in capsys.readouterr().err
    monkeypatch.setattr(sl, "SECOND_HOLDER_HARD_STOP", True)
    assert cli.run("lease", "beat", "lead", "--seat", "inst.claude.lead") == 3
    assert "REFUSED" in capsys.readouterr().err


def test_cli_root_seat_needs_a_role_and_errors_are_exit_1(cli, capsys):
    assert cli.run("whoami") == 0
    assert "install: inst  (root seat" in capsys.readouterr().out
    assert cli.run("lease", "claim") == 1
    assert "root seat" in capsys.readouterr().err
    assert cli.run("join", "--kind", "claude") == 1
    assert cli.run("join", "--seat", "elsewhere.claude.lead") == 1
    assert cli.run("whoami", "--seat", "a.b") == 1


def test_cli_join_next_slot(cli, capsys):
    cli.run("join", "--kind", "claude", "--role", "builder-r", "--next")
    cli.run("join", "--kind", "claude", "--role", "builder-r", "--next")
    out = capsys.readouterr().out
    assert "seat: inst.claude.builder-r.1" in out and "seat: inst.claude.builder-r.2" in out


def test_cli_no_relay_is_exit_2(cli, monkeypatch, capsys):
    monkeypatch.setattr(sl, "open_store", lambda *a, **k: None)
    assert cli.run("lease", "claim", "lead", "--seat", "inst.claude.lead") == 2


def test_overseer_sessions_lists_role_leases(cli, monkeypatch, capsys, tmp_path):
    cli.run("lease", "claim", "lead", "--seat", "inst.claude.lead")
    capsys.readouterr()
    args = Namespace(touch=False, as_=None, no_leases=False)
    assert overseer_sessions.dispatch(args, SimpleNamespace(state_dir=tmp_path)) == 0
    out = capsys.readouterr().out
    assert "role lead  seat=inst.claude.lead  live" in out
    args.no_leases = True
    overseer_sessions.dispatch(args, SimpleNamespace(state_dir=tmp_path))
    assert "role lead" not in capsys.readouterr().out
    monkeypatch.setattr(sl, "open_store", lambda *a, **k: (_ for _ in ()).throw(OSError("x")))
    args.no_leases = False
    assert overseer_sessions.dispatch(args, SimpleNamespace(state_dir=tmp_path)) == 0


def test_registry_loads_the_seat_verb():
    from agentflow_loop import cli_registry
    assert cli_registry.load("seat") is seat_cli


# ---- an unreachable relay: one line and exit 2, never a traceback ------------------------

def _unreachable_errors():
    return [mr.RelayError("git fetch claude/mailbox-relay failed: Could not resolve host"),
            FileNotFoundError(2, "No such file or directory: 'git'"),
            subprocess.TimeoutExpired(["git", "fetch"], 120)]


def _break_relay(cli, monkeypatch, exc):
    s = sl.open_store()

    def boom(*a, **k):
        raise exc
    monkeypatch.setattr(s.branch, "fetch", boom)
    return s


@pytest.mark.parametrize("exc", _unreachable_errors(), ids=["relay", "oserror", "timeout"])
@pytest.mark.parametrize("argv", [
    ("lease", "claim", "lead", "--seat", "inst.claude.lead"),
    ("lease", "beat", "lead", "--seat", "inst.claude.lead"),
    ("lease", "release", "lead", "--seat", "inst.claude.lead"),
    ("lease", "show", "lead"),
    ("lease", "show"),
    ("whoami", "--lease", "--seat", "inst.claude.lead"),
], ids=["claim", "beat", "lease-release", "show-role", "show-all", "whoami-lease"])
def test_cli_unreachable_relay_is_one_line_exit_2(cli, monkeypatch, capsys, argv, exc):
    _break_relay(cli, monkeypatch, exc)
    assert cli.run(*argv) == 2
    err = capsys.readouterr().err.strip()
    assert "relay branch unreachable" in err and type(exc).__name__ in err
    assert len(err.splitlines()) == 1 and "Traceback" not in err


@pytest.mark.parametrize("exc", _unreachable_errors(), ids=["relay", "oserror", "timeout"])
def test_cli_release_with_unreachable_relay_still_drops_the_local_seat(cli, monkeypatch,
                                                                       capsys, exc):
    assert cli.run("join", "--kind", "claude", "--role", "lead") == 0
    assert seats.read_records(cli.state)
    capsys.readouterr()
    _break_relay(cli, monkeypatch, exc)
    assert cli.run("release") == 2
    err = capsys.readouterr().err
    assert "relay branch unreachable" in err and "Traceback" not in err
    assert not seats.read_records(cli.state)


def test_cli_relay_that_fails_to_open_is_exit_2(cli, monkeypatch, capsys):
    def boom(*a, **k):
        raise mr.RelayError("relay clone failed")
    monkeypatch.setattr(sl, "open_store", boom)
    assert cli.run("lease", "claim", "lead", "--seat", "inst.claude.lead") == 2
    assert "relay branch unreachable (RelayError: relay clone failed)" in capsys.readouterr().err
    cli.run("join", "--kind", "claude", "--role", "lead")
    assert cli.run("release") == 2
    assert not seats.read_records(cli.state)


def test_cli_refused_release_keeps_the_local_seat_record(cli, capsys):
    """Another live session holds the role: the release is REFUSED (exit 3) and this
    seat's local record is NOT deleted - only a real release (or a dead relay) drops it."""
    assert cli.run("join", "--kind", "claude", "--role", "lead") == 0
    cli.holders["h"] = holder("other", pid=9, host="h9")
    assert cli.run("lease", "claim") == 0                   # the other session holds lead
    cli.holders["h"] = holder("me", pid=10, host="h10")
    capsys.readouterr()
    assert cli.run("release") == 3
    out, err = capsys.readouterr()
    assert "lead: refused" in out and "record kept" in err
    assert "inst.claude.lead" in seats.read_records(cli.state)
    assert sl.open_store().read("lead")["holder"]["key"] == "other"


def test_cli_bad_role_key_is_exit_1(cli, capsys):
    assert cli.run("lease", "claim", "builder_x", "--seat", "inst.claude.lead") == 1
    assert "role 'builder_x'" in capsys.readouterr().err


def test_acquire_and_release_refuse_an_untrimmed_role_and_write_nothing(remote):
    """`lead\n` used to be stripped for the file name but stored raw as the record's role."""
    a = store(remote, "a", Clock())
    for bad in ["lead\n", " lead"]:
        with pytest.raises(ValueError):
            a.acquire(bad, "inst.claude.lead", holder())
        with pytest.raises(ValueError):
            a.release(bad, "inst.claude.lead", holder())
    assert a.list() == []
    assert a.acquire("lead", "inst.claude.lead", holder()).lease["role"] == "lead"


@pytest.mark.parametrize("patch, beat_age, want", [
    ({"ttl_s": "abc"}, 5, True),            # garbage ttl -> the default ttl, not a crash
    ({"ttl_s": "abc"}, 5000, False),        # ... and the default still expires it
    ({"ttl_s": -5}, 5, True),
    ({"ttl_s": float("inf")}, 5000, False),  # an endless ttl cannot hold a role forever
    ({"holder": {"pid": "x", "host": "h1"}}, 5, True),
    ({"holder": "junk"}, 5, True),
    ({}, -10, True),                         # small clock skew is still live
    ({}, -999_999, False),                   # a beat from the far future is not a live lease
])
def test_a_garbled_lease_record_never_crashes_or_blocks_forever(patch, beat_age, want):
    """Lease files on the relay are untrusted input: bad ttl/pid/holder or a beat from the
    far future must not raise, and must not hold the role forever."""
    now = 1_800_000_000.0
    rec = {"role": "lead", "seat": "x.claude.lead", "state": "held", "ttl_s": 1200,
           "beat_at": sl._iso(now - beat_age), "holder": {"pid": 1, "host": "h9"}, **patch}
    assert sl.live(rec, now, host="h1", pid_alive=lambda pid: True) is want
    assert sl.same_holder(rec, "x.claude.lead", {"pid": 1, "host": "h1"}, "h1") is False


def test_renew_of_a_record_missing_started_does_not_raise(remote):
    clock = Clock()
    a = store(remote, "a", clock)
    first = a.acquire("lead", "inst.claude.lead", holder()).lease
    rec = {k: v for k, v in first.items() if k != "started"}
    path = sl.lease_path("lead")
    tip = a.branch.fetch()
    sha = a.branch._commit(tip, {path: json.dumps(rec) + "\n"}, "drop started")
    git(a.branch.repo, "push", "-q", a.branch.remote, f"{sha}:refs/heads/{a.branch.branch}")
    res = a.acquire("lead", "inst.claude.lead", holder())
    assert res.status == "renewed" and res.lease["started"]


def _put_raw(st, path, text):
    """Write `text` verbatim at `path` on the relay branch (a foreign or broken writer)."""
    tip = st.branch.fetch()
    sha = st.branch._commit(tip, {path: text}, "raw")
    git(st.branch.repo, "push", "-q", st.branch.remote, f"{sha}:refs/heads/{st.branch.branch}")


def _rec(**kw):
    base = {"role": "lead", "seat": "x.claude.lead", "state": "held", "ttl_s": 1200,
            "beat_at": sl._iso(1_800_000_000.0), "started": sl._iso(1_800_000_000.0),
            "holder": {"key": "other", "pid": 7, "host": "h9", "client": "claude-code"}}
    return {**base, **kw}


@pytest.mark.parametrize("text, can_claim", [
    # a fresh beat stays live for a bounded ttl (default / MAX_TTL_S), then frees the role
    ('{"role": "lead", "state": "held", "ttl_s": 1' + "0" * 400 + ', "beat_at": "%s"}', False),
    (json.dumps(_rec(holder={"pid": float("inf"), "host": "h1"})), False),
    (json.dumps(_rec(ttl_s=1e300)), False),
    (json.dumps(_rec(holder="bob")), False),
    (json.dumps(_rec(holder=[1])), False),
    (json.dumps(_rec(role="reviewer")), True),       # role != key: not this lease
    (json.dumps(_rec(role=["x"])), True),
    ("[1, 2]", True),
    ("{" * 5000, True),
])
def test_garbled_relay_records_never_raise_and_never_hold_forever(remote, text, can_claim):
    clock = Clock()
    a = store(remote, "a", clock, pid_alive=lambda pid: False)
    _put_raw(a, sl.lease_path("lead"), text.replace("%s", sl._iso(clock.t)))
    rec = a.read("lead")
    assert rec is None or (rec["role"] == "lead" and isinstance(rec["holder"], dict))
    a.list()
    res = a.acquire("lead", "inst.claude.lead", holder())
    assert res.ok == can_claim
    if not res.ok:
        sl.second_holder_line("lead", "inst.claude.lead", res.lease)   # never AttributeError
        clock.t += sl.MAX_TTL_S + 1                     # ... and never past the ttl cap
        assert a.acquire("lead", "inst.claude.lead", holder()).ok


def test_a_record_is_only_reachable_under_its_own_key(remote):
    a = store(remote, "a", Clock())
    _put_raw(a, sl.lease_path("lead"), json.dumps(_rec(role="reviewer")))
    assert a.read("lead") is None and a.read("reviewer") is None and a.list() == []


def test_hub_records_are_sanitized_too(remote):
    class Hub:
        def read(self, role):
            return _rec(role="reviewer")
        def list(self):
            return [_rec(holder="bob"), {"role": ["x"]}, "junk"]
    a = store(remote, "a", Clock(), hub=Hub())
    assert a.read("lead") is None                       # mismatch -> falls back to the branch
    [only] = a.list()
    assert only["role"] == "lead" and only["holder"]["label"] == ""


def test_cli_show_and_claim_survive_a_non_dict_holder(cli, capsys):
    assert cli.run("join", "--kind", "claude", "--role", "lead") == 0
    st = sl.open_store()
    _put_raw(st, sl.lease_path("lead"), json.dumps(_rec(holder="bob",
                                                         beat_at=sl._iso(cli.clock.t))))
    capsys.readouterr()
    assert cli.run("lease", "show") == 0
    assert "x.claude.lead  live" in capsys.readouterr().out
    assert cli.run("lease", "claim") == 3                # refused, named, no traceback
    assert "x.claude.lead" in capsys.readouterr().err + capsys.readouterr().out


# ---- review follow-ups: role keys from seat roles, ttl from the env, terminal output -----

def test_cli_join_then_claim_works_for_a_double_dash_builder_role(cli, capsys):
    """`builder--x` used to map to the invalid key `builder:-x`: join said yes, claim exit 1."""
    assert cli.run("join", "--kind", "claude", "--role", "builder--x") == 0
    assert "lease role: builder--x" in capsys.readouterr().out
    assert cli.run("lease", "claim") == 0
    assert "builder--x: claimed by inst.claude.builder--x" in capsys.readouterr().out
    assert cli.run("release") == 0


@pytest.mark.parametrize("raw, want", [
    (None, 20 * 60), ("", 20 * 60),
    ("inf", 20 * 60), ("-inf", 20 * 60), ("nan", 20 * 60), ("1e400", 20 * 60),
    ("0", 20 * 60), ("-5", 20 * 60), ("abc", 20 * 60),
    ("30", 30 * 60), ("0.5", 30), ("0.001", 1),
    ("1e300", sl.MAX_TTL_S), (str(10 ** 6), sl.MAX_TTL_S),
])
def test_ttl_default_from_env_is_finite_positive_and_capped(monkeypatch, raw, want):
    monkeypatch.setattr(sl.si, "STALE_MINUTES", 20)
    env = {} if raw is None else {"AGENTFLOW_SESSION_LEASE_MINUTES": raw}
    got = sl.ttl_default(env)
    assert got == want and isinstance(got, int) and 0 < got <= sl.MAX_TTL_S


def test_cli_claim_with_an_infinite_ttl_env_is_not_reported_unreachable(cli, monkeypatch,
                                                                        capsys):
    monkeypatch.setenv("AGENTFLOW_SESSION_LEASE_MINUTES", "inf")
    sl.open_store().ttl_s = sl.ttl_default()          # the fixture's store predates the env
    assert cli.run("lease", "claim", "lead", "--seat", "inst.claude.lead") == 0
    out, err = capsys.readouterr()
    assert "lead: claimed" in out and "unreachable" not in err


def test_printable_escapes_control_characters():
    assert sl.printable("plain text-1:2") == "plain text-1:2"
    assert sl.printable("a\x1b[31mb\r\nc\x00\u202e") == "a\\x1b[31mb\\r\\nc\\x00\\u202e"
    assert sl.printable(None) == "None"
    assert sl.ttl_text(1200) == sl.ttl_text(1200.0) == "1200s"
    assert sl.ttl_text("x") == sl.ttl_text(float("inf")) == "?"


_EVIL = "e\x1b[2J\rvil\n"


def _evil_rec(clock):
    return _rec(seat=_EVIL, beat_at=sl._iso(clock.t),
                holder={"key": "other", "pid": 7, "host": "h\x1b]0;x\x07",
                        "label": "lab\nel", "client": "claude-code"})


def _assert_no_controls(text):
    assert not [ch for ch in text if not ch.isprintable() and ch != "\n"], repr(text)


def test_cli_show_and_warnings_escape_relay_text(cli, monkeypatch, capsys):
    st = sl.open_store()
    _put_raw(st, sl.lease_path("lead"), json.dumps(_evil_rec(cli.clock)))
    capsys.readouterr()
    assert cli.run("lease", "show") == 0
    out = capsys.readouterr().out
    assert out.count("\n") == 1 and "e\\x1b[2J\\rvil\\n  live" in out and "lab\\nel" in out
    assert "ttl 1200s " in out
    _assert_no_controls(out)
    assert cli.run("lease", "claim", "lead", "--seat", "inst.claude.lead") == 3
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and "REFUSED" in err and "h\\x1b]0;x\\x07" in err
    _assert_no_controls(err)
    assert cli.run("lease", "beat", "lead", "--seat", "inst.claude.lead") == 0
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and "WARNING second holder" in err
    _assert_no_controls(err)
    assert cli.run("whoami", "--lease", "--seat", "inst.claude.lead") == 0
    out = capsys.readouterr().out
    assert "lease: e\\x1b[2J\\rvil\\n  live" in out
    _assert_no_controls(out)
    cli.clock.t += sl.MAX_TTL_S + 1                    # stale: the claim takes it over
    assert cli.run("lease", "claim", "lead", "--seat", "inst.claude.lead") == 0
    out = capsys.readouterr().out
    assert "took over from e\\x1b[2J\\rvil\\n" in out
    _assert_no_controls(out)


def test_cli_claim_prints_whole_second_ttl(cli, capsys):
    sl.open_store().ttl_s = 1200.0
    assert cli.run("lease", "claim", "lead", "--seat", "inst.claude.lead") == 0
    out = capsys.readouterr().out
    assert "ttl 1200s)" in out and "1200.0" not in out
    assert cli.run("lease", "show") == 0
    out = capsys.readouterr().out
    assert "ttl 1200s " in out and "1200.0" not in out


def test_overseer_sessions_escapes_relay_text(cli, capsys, tmp_path):
    st = sl.open_store()
    _put_raw(st, sl.lease_path("lead"), json.dumps(_evil_rec(cli.clock)))
    capsys.readouterr()
    args = Namespace(touch=False, as_=None, no_leases=False)
    assert overseer_sessions.dispatch(args, SimpleNamespace(state_dir=tmp_path)) == 0
    out = capsys.readouterr().out
    [line] = [ln for ln in out.splitlines() if ln.startswith("role ")]
    assert "seat=e\\x1b[2J\\rvil\\n" in line and "holder=lab\\nel on h\\x1b]0;x\\x07" in line
    _assert_no_controls(out)
