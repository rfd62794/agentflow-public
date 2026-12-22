"""relay_snapshot: one bounded, shared relay read per doctor pass - same answers
as the per-file `git show` path, a fixed handful of git processes."""

import subprocess
from types import SimpleNamespace

import pytest

from agentflow_loop import doctor, mailbox_manager
from agentflow_loop import mailbox_relay as mr
from agentflow_loop import relay_snapshot as rs


def git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


@pytest.fixture
def relay(tmp_path):
    """A writer Branch and a bare remote carrying 5 agents' outbox/inbox files,
    plus a reader clone whose Branch has never fetched."""
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", str(origin))

    def clone(name):
        path = tmp_path / name
        git(tmp_path, "clone", "-q", str(origin), str(path))
        return path
    writer = mr.Branch(clone("writer"))
    for i in range(5):
        writer.append(mr.outbox_path(f"a{i}"),
                      [{"seq": 1, "mid": f"m{i}", "from": f"a{i}", "to": "all",
                        "text": f"hi {i}", "at": "2026-01-01T00:00:00+00:00"}], "seed")
    writer.append(mr.inbox_path("a0"), [{"seq": 1, "mid": "m3", "from": "a3", "to": "a0",
                                         "text": "hi 3", "at": "2026-01-01T00:00:00+00:00"}], "seed")
    return SimpleNamespace(reader=clone("reader"), origin=origin, tmp=tmp_path)


def counting(monkeypatch):
    calls = []
    real = subprocess.run

    def run(cmd, *a, **kw):
        calls.append(list(cmd[1:3]))
        return real(cmd, *a, **kw)
    monkeypatch.setattr(rs.subprocess, "run", run)
    return calls


def test_snapshot_answers_match_the_per_file_path_with_few_git_calls(relay, monkeypatch):
    plain = mr.Branch(relay.reader)
    want_view = mailbox_manager.collect_view(plain)
    want_status = mr.relay_status(plain)
    snap = rs.SnapshotBranch(mr.Branch(relay.reader))
    calls = counting(monkeypatch)
    assert mailbox_manager.collect_view(snap) == want_view
    assert mr.relay_status(snap) == want_status
    assert len(want_status["keys"]) == 5
    # one fetch, one rev-parse, one ls-tree, one batch read - not a `show` per file
    assert sorted(c[0] for c in calls) == ["cat-file", "fetch", "ls-tree", "rev-parse"]


def test_failed_fetch_is_remembered_not_retried(tmp_path, monkeypatch):
    git(tmp_path, "init", "-q", str(tmp_path / "w"))
    snap = rs.SnapshotBranch(mr.Branch(tmp_path / "w", remote="nowhere"))
    calls = counting(monkeypatch)
    for _ in range(3):
        with pytest.raises(mr.RelayError):
            snap.fetch()
    assert len(calls) == 1
    assert mr.relay_status(snap)["reachable"] is False       # relay_status degrades quietly
    assert len(calls) == 1


def test_a_git_call_past_the_timeout_is_a_failure_not_a_hang(monkeypatch):
    def hang(cmd, *a, **kw):
        raise subprocess.TimeoutExpired(cmd, kw["timeout"])
    monkeypatch.setattr(rs.subprocess, "run", hang)
    code, out = rs._bounded_git(7)(".", "fetch")
    assert code == 124 and "timed out after 7s" in out


def test_a_failed_batch_read_falls_back_to_per_file_reads(relay, monkeypatch):
    plain = mr.Branch(relay.reader)
    want = mr.relay_status(plain)
    monkeypatch.setattr(rs, "_cat_batch", lambda *a, **k: None)
    assert mr.relay_status(rs.SnapshotBranch(mr.Branch(relay.reader))) == want


def test_wrap_snapshots_only_a_real_branch(relay):
    fake = SimpleNamespace(remote="x")
    assert rs.wrap(None) is None and rs.wrap(fake) is fake
    custom = mr.Branch(relay.reader, git=lambda *a, **k: (1, ""))
    assert rs.wrap(custom) is custom
    assert isinstance(rs.wrap(mr.Branch(relay.reader)), rs.SnapshotBranch)


def test_doctor_keeps_hub_rows_when_the_relay_view_cannot_be_read(tmp_path, monkeypatch):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[mailbox]\nhub_url = ["http://100.1.2.3:8789"]\n', encoding="utf-8")
    st = SimpleNamespace(source=cfg, state_dir=tmp_path / "state")

    class Down:
        remote = "upstream"

        def fetch(self):
            raise mr.RelayError("git fetch claude/mailbox-relay failed: timed out after 30s")
    monkeypatch.delenv("AGENTFLOW_MAILBOX_RELAY", raising=False)
    monkeypatch.setattr("agentflow_loop.mailbox_relay.open_relay",
                        lambda block, repo=None, env=None: Down())
    rows = doctor.mailbox_checks(st, lambda hub: (True, "answers"))
    msgs = [m for _ok, m in rows]
    assert "mailbox hub http://100.1.2.3:8789: answers" in msgs
    partial = [(ok, m) for ok, m in rows if m.startswith("mailbox relay: partial")]
    assert len(partial) == 1 and not partial[0][0] and "timed out after 30s" in partial[0][1]
    assert any(m.startswith("mailbox relay: unreachable") for m in msgs)


def _timing_out(monkeypatch, which):
    """subprocess.run in relay_snapshot that times out on git subcommand `which`."""
    real = subprocess.run

    def run(cmd, *a, **kw):
        if cmd[1] == which:
            raise subprocess.TimeoutExpired(cmd, kw.get("timeout", 1))
        return real(cmd, *a, **kw)
    monkeypatch.setattr(rs.subprocess, "run", run)


def test_a_fetch_timeout_is_a_relay_error_with_the_reason(relay, monkeypatch):
    _timing_out(monkeypatch, "fetch")
    with pytest.raises(mr.RelayError, match="timed out after"):
        rs.SnapshotBranch(mr.Branch(relay.reader)).fetch()


def test_a_non_fetch_timeout_raises_never_an_empty_answer(relay, monkeypatch):
    for which in ("ls-tree", "rev-parse"):
        _timing_out(monkeypatch, which)
        snap = rs.SnapshotBranch(mr.Branch(relay.reader))
        if which == "ls-tree":
            with pytest.raises(mr.RelayError, match="ls-tree timed out"):
                snap.files()
            with pytest.raises(mr.RelayError):
                mailbox_manager.collect_view(rs.SnapshotBranch(mr.Branch(relay.reader)))
        else:
            # rev-parse gone: the tip is unknowable, so the relay reads as unreachable
            assert mr.relay_status(snap) == {"reachable": False, "keys": set(),
                                             "at_by_key": {}, "stuck": [], "agents": []}


def test_a_snapshot_never_writes(relay):
    snap = rs.SnapshotBranch(mr.Branch(relay.reader))
    with pytest.raises(mr.RelayError, match="read-only"):
        snap.append(mr.outbox_path("x"), [{"seq": 1}], "nope")
    with pytest.raises(mr.RelayError, match="read-only"):
        mr.register(snap, "newcomer")
    assert "newcomer" not in mr.agents(mr.Branch(relay.reader))


def test_a_path_with_a_space_reads_whole(relay):
    """Branch.files() whitespace-splits `ls-tree --name-only`, so the per-file path
    cuts "relay/odd name.outbox.jsonl" in two and never reads it; the snapshot
    parses ls-tree's tab-separated rows and reads the file."""
    writer = mr.Branch(relay.tmp / "writer")
    writer.append("relay/odd name.outbox.jsonl",
                  [{"seq": 1, "mid": "sp1", "from": "odd name", "to": "all", "text": "x",
                    "at": "2026-01-01T00:00:00+00:00"}], "seed")
    snap = rs.SnapshotBranch(mr.Branch(relay.reader))
    status = mr.relay_status(snap)
    assert "sp1" in status["keys"] and "odd name" in status["agents"]
    assert "relay/odd name.outbox.jsonl" in snap.files()


def test_the_per_file_fallback_has_a_total_budget(relay, monkeypatch):
    monkeypatch.setattr(rs, "_cat_batch", lambda *a, **k: None)
    ticks = iter(range(0, 1000, 20))                 # every fallback read "takes" 20s
    snap = rs.SnapshotBranch(mr.Branch(relay.reader), fallback_budget_s=30,
                             clock=lambda: next(ticks))
    with pytest.raises(mr.RelayError, match="budget spent"):
        mailbox_manager.collect_view(snap)


def test_doctor_skips_the_manager_verdict_when_the_view_is_unreadable(tmp_path, monkeypatch):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[mailbox]\nhub_url = ["http://100.1.2.3:8789"]\n', encoding="utf-8")
    st = SimpleNamespace(source=cfg, state_dir=tmp_path / "state")

    class Down:
        remote = "upstream"

        def fetch(self):
            raise mr.RelayError("down")
    monkeypatch.delenv("AGENTFLOW_MAILBOX_RELAY", raising=False)
    monkeypatch.setattr("agentflow_loop.mailbox_relay.open_relay",
                        lambda block, repo=None, env=None: Down())
    probe = lambda hub: (True, "answers", {"ids_per_min": 0.0})        # noqa: E731
    msgs = [m for _ok, m in doctor.mailbox_checks(st, probe)]
    assert any(m.startswith("mailbox relay: partial") for m in msgs)
    assert not any(m.startswith("mailbox manager:") for m in msgs)
