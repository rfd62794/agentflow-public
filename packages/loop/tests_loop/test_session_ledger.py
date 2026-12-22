"""session_ledger: the confirmed-dead rule and the predecessors query - every
liveness question answered by a faked pid probe, never a real process."""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import session_ledger as sl

NOW = datetime(2026, 10, 8, 12, 0, 0, tzinfo=timezone.utc)
ACTOR = "robert-claude-tower"
INSTALL = "tower-b"

# The fake process table: pid -> live process's start epoch. A probe answers
# True only when the pid is alive AND (no start recorded, or the recorded start
# matches the live one - runner.pid_alive's own 5s tolerance simplified to ==).
LIVE: dict[int, float] = {}


def probe(pid, proc_started=None):
    return pid in LIVE and (proc_started is None or LIVE[pid] == proc_started)


def begin(sd, sid, *, pid=4242, started=1000.0, actor=ACTOR, install=INSTALL,
          cwd="C:/ws/AgentFlow", at=None, cursor=""):
    return sl.begin(sd, actor=actor, install=install, session_id=sid, cwd=cwd,
                    pid=pid, proc_started=started, cursor=cursor, env={},
                    now=at or NOW - timedelta(hours=1))


def state(sd, sid, **kw):
    kw.setdefault("now", NOW)
    kw.setdefault("pid_alive", probe)
    return sl.state(sd, sid, **kw)


# --- state(): the confirmed-dead rule ------------------------------------------


def test_live_pid_is_live_whatever_the_beat_age(tmp_path):
    LIVE[4242] = 1000.0
    sd = tmp_path / "sd"
    begin(sd, "S1", pid=4242, started=1000.0, at=NOW - timedelta(days=2))
    assert state(sd, "S1") == "live"
    LIVE.clear()


def test_dead_pid_with_a_stale_heartbeat_is_dead(tmp_path):
    LIVE.clear()
    sd = tmp_path / "sd"
    begin(sd, "S1", pid=4242, started=1000.0, at=NOW - timedelta(hours=1))
    assert state(sd, "S1") == "dead"


def test_a_reused_pid_is_dead_not_live(tmp_path):
    """Same pid number, different start time: the recorded process is gone and
    the pid belongs to somebody else now."""
    LIVE[4242] = 9999.0                              # live pid, but not the recorded process
    sd = tmp_path / "sd"
    begin(sd, "S1", pid=4242, started=1000.0, at=NOW - timedelta(hours=1))
    assert state(sd, "S1") == "dead"
    LIVE.clear()


def test_no_pid_record_is_unknown_never_dead(tmp_path):
    LIVE.clear()
    sd = tmp_path / "sd"
    begin(sd, "S1", pid=0, started=None, at=NOW - timedelta(days=3))
    assert state(sd, "S1") == "unknown"
    assert state(sd, "never-seen") == "unknown"


def test_an_ended_session_is_ended_even_with_a_dead_pid(tmp_path):
    LIVE.clear()
    sd = tmp_path / "sd"
    begin(sd, "S1", pid=4242, started=1000.0)
    sl.end(sd, "S1", reason="done", env={}, now=NOW - timedelta(minutes=5))
    assert state(sd, "S1") == "ended"


def test_a_recent_beat_over_a_dead_pid_is_not_yet_dead(tmp_path):
    """The heartbeat is itself a sign of life: the pid may be wrong (recorded
    against a short-lived caller), so death waits for beats to go stale too."""
    LIVE.clear()
    sd = tmp_path / "sd"
    begin(sd, "S1", pid=4242, started=1000.0, at=NOW - timedelta(hours=2))
    sl.beat(sd, "S1", now=NOW - timedelta(minutes=5))
    assert state(sd, "S1") == "live"


def test_the_dead_after_bound_is_exact(tmp_path):
    LIVE.clear()
    sd = tmp_path / "sd"
    begin(sd, "S1", pid=4242, started=1000.0, at=NOW - timedelta(minutes=29))
    assert state(sd, "S1") == "live"
    begin(sd, "S2", pid=4343, started=1000.0, at=NOW - timedelta(minutes=31))
    assert state(sd, "S2") == "dead"
    assert state(sd, "S2", dead_after_min=60) == "live"   # [sessions] dead_after_min


# --- predecessors(): actor/install/caller/recovered scoping ---------------------


def predecessors(sd, caller, **kw):
    kw.setdefault("now", NOW)
    kw.setdefault("pid_alive", probe)
    return sl.predecessors(sd, ACTOR, INSTALL, exclude={caller}, **kw)


def test_predecessors_returns_only_confirmed_dead_same_actor_install(tmp_path):
    LIVE.clear()
    sd = tmp_path / "sd"
    begin(sd, "DEAD", pid=4242, started=1000.0, at=NOW - timedelta(hours=2))
    begin(sd, "OTHER-ACTOR", pid=4343, started=1000.0, at=NOW - timedelta(hours=2),
          actor="devin-laptop")
    begin(sd, "OTHER-INSTALL", pid=4545, started=1000.0, at=NOW - timedelta(hours=2),
          install="personal-laptop")
    LIVE[4646] = 1000.0
    begin(sd, "LIVE", pid=4646, started=1000.0, at=NOW - timedelta(hours=2))
    begin(sd, "SELF", pid=4747, started=1000.0, at=NOW - timedelta(minutes=1))
    assert [r["session_id"] for r in predecessors(sd, "SELF")] == ["DEAD"]


def test_a_recovered_session_is_never_a_predecessor_again(tmp_path):
    LIVE.clear()
    sd = tmp_path / "sd"
    begin(sd, "DEAD", pid=4242, started=1000.0, at=NOW - timedelta(hours=2))
    assert [r["session_id"] for r in predecessors(sd, "SELF")] == ["DEAD"]
    sl.record_recovered(sd, "DEAD", by="SELF", now=NOW)
    assert predecessors(sd, "SELF") == []


def test_predecessors_can_scope_to_a_cwd(tmp_path):
    LIVE.clear()
    sd = tmp_path / "sd"
    begin(sd, "HERE", pid=4242, started=1000.0, at=NOW - timedelta(hours=2),
          cwd="C:/ws/AgentFlow")
    begin(sd, "ELSEWHERE", pid=4343, started=1000.0, at=NOW - timedelta(hours=2),
          cwd="C:/ws/OtherRepo")
    got = predecessors(sd, "SELF", cwd="C:/ws/AgentFlow")
    assert [r["session_id"] for r in got] == ["HERE"]


# --- identity, implicit begin, the pointer --------------------------------------


def test_beat_implicitly_begins_a_session(tmp_path):
    LIVE[777] = 2000.0
    sd = tmp_path / "sd"
    sl.beat(sd, "S9", actor=ACTOR, install=INSTALL, cwd="C:/ws/Repo", pid=777,
            now=NOW)
    rec = sl.sessions(sd)["S9"]
    assert rec["actor"] == ACTOR and rec["cwd"] == "C:/ws/Repo"
    assert rec["pid"] == 777
    assert state(sd, "S9") == "live"          # the begin carried the pid anchor
    LIVE.clear()


def test_an_ended_id_is_never_revived_by_a_beat(tmp_path):
    sd = tmp_path / "sd"
    begin(sd, "S1")
    sl.end(sd, "S1", env={})
    assert sl.beat(sd, "S1", now=NOW) is None
    assert state(sd, "S1") == "ended"


def test_session_id_resolution_env_then_pointer(tmp_path, monkeypatch):
    sd = tmp_path / "sd"
    assert sl.resolve_session_id(sd, env={"AGENTFLOW_SESSION_ID": "A",
                                        "CLAUDE_SESSION_ID": "C"}) == "A"
    assert sl.resolve_session_id(sd, env={"CLAUDE_SESSION_ID": "C"}) == "C"
    # No env at all: `begin` mints a ULID and leaves the pointer for this cwd.
    rec = sl.begin(sd, actor=ACTOR, install=INSTALL, cwd=str(tmp_path), env={},
                   pid=4242, proc_started=1000.0, now=NOW)
    assert len(rec["session_id"]) == 26
    assert sl.resolve_session_id(sd, env={}, cwd=str(tmp_path)) == rec["session_id"]
    # ... until the session ends - an ended id never comes back.
    sl.end(sd, env={}, cwd=str(tmp_path), now=NOW)
    assert sl.resolve_session_id(sd, env={}, cwd=str(tmp_path)) == ""


# --- the doctor row -------------------------------------------------------------


def test_doctor_counts_and_the_24h_warning(tmp_path):
    LIVE.clear()
    sd = tmp_path / "sd"
    settings = SimpleNamespace(state_dir=sd, sessions={})
    begin(sd, "DEAD-OLD", pid=4242, started=1000.0, at=NOW - timedelta(hours=30))
    begin(sd, "DEAD-FRESH", pid=4343, started=1000.0, at=NOW - timedelta(hours=1))
    LIVE[4646] = 1000.0
    begin(sd, "LIVE", pid=4646, started=1000.0)
    begin(sd, "NOPID", pid=0, started=None)
    rows = sl.doctor_checks(settings, now=NOW, pid_alive=probe)
    assert rows[0] == (True, "sessions: 1 live, 2 dead awaiting recovery, "
                             "1 unknown, 0 ended")
    warns = [m for ok, m in rows if not ok]
    assert len(warns) == 1 and "DEAD-OLD" in warns[0] and "recover" in warns[0]
    LIVE.clear()


# --- the command surface --------------------------------------------------------


def test_the_session_parser_builds_all_four_verbs():
    """add_parser's own contract: the verbs, --session/--reason/--apply/--json.
    dispatch() itself writes state, so the parser is what this test exercises."""
    import argparse
    from agentflow_loop.cli_commands import session
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    session.add_parser(sub)
    args = ap.parse_args(["session", "begin"])
    assert args.cmd == "session" and args.session_cmd == "begin"
    args = ap.parse_args(["session", "end", "--reason", "done", "--session", "S"])
    assert args.reason == "done" and args.session == "S"
    args = ap.parse_args(["session", "recover", "--apply", "--json"])
    assert args.apply and args.json
