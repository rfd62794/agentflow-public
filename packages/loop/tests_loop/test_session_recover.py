"""session_recover: the dead-predecessor plan and its one-shot apply.

Real git against a local bare remote (test_mailbox_relay's convention) for the
dirty-tree/unpushed-commit checkpoint; the pid probe, cursor adoption, roster
end and claim-row scan are injected seams. No process is killed and nothing
touches a network."""

import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_core.domain import queue_block as qb
from agentflow_loop import session_ledger as sl
from agentflow_loop import session_recover as sr
from directive_queue_mcp import store

NOW = datetime(2026, 10, 8, 12, 0, 0, tzinfo=timezone.utc)
ACTOR = "robert-claude-tower"
INSTALL = "tower-b"
CALLER = sr.Caller(session_id="CALLER-1", actor=ACTOR, install=INSTALL,
                   cursor_name="claude-mail-call")


def run_git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                          text=True)


def seam_git(repo, *args, env=None, timeout=120):
    """The (code, combined output) seam shape, on real git."""
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                       text=True, env=env, timeout=timeout, stdin=subprocess.DEVNULL)
    return r.returncode, (r.stdout + r.stderr).strip()


def seam_push(tree, url, refspec):
    r = subprocess.run(["git", "-C", str(tree), "push", url, refspec],
                       capture_output=True, text=True, timeout=60)
    return r.returncode == 0, (r.stdout + r.stderr).strip()


@pytest.fixture
def remote(tmp_path):
    origin = tmp_path / "origin.git"
    run_git(tmp_path, "init", "-q", "--bare", str(origin))
    return origin


@pytest.fixture
def work(tmp_path, remote):
    """A dirty-able clone of the bare remote."""
    repo = tmp_path / "RepoX"
    run_git(tmp_path, "clone", "-q", str(remote), str(repo))
    run_git(repo, "config", "user.email", "t@example.invalid")
    run_git(repo, "config", "user.name", "t")
    # Off main so append_log's status-commit declines to run - the file write
    # still lands; this test is about the log line, not the push machinery.
    run_git(repo, "checkout", "-q", "-b", "recovered-work")
    return repo


def dead_session(sd, sid, cwd, *, cursor="claude-mail-dead"):
    return sl.begin(sd, actor=ACTOR, install=INSTALL, session_id=sid,
                    cwd=str(cwd), pid=4242, proc_started=1000.0, cursor=cursor,
                    env={}, now=NOW - timedelta(hours=2))


def seams_for(rows=(), *, pid_alive=lambda pid, started=None: False):
    calls = {"adopted": [], "ended": []}
    seams = SimpleNamespace(
        pid_alive=pid_alive,
        git=seam_git,
        push=seam_push,
        adopt_cursor=lambda frm, to: calls["adopted"].append((frm, to)) or "adopted",
        end_agent=lambda agent_id: calls["ended"].append(agent_id) or "ended",
        claim_rows=lambda: list(rows),
        append_log=store.append_log)
    return seams, calls


def claimed_directive(repo, *, session="DEAD-1"):
    """An In progress row whose newest claim marker names `session` (or none)."""
    path = repo / "docs" / "directives" / "Claimed_Directive.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    tail = f"; session {session}" if session else ""
    log = ("2026-10-08 10:00 · robert-claude-tower · none → Queued",
           "2026-10-08 10:05 · robert-claude-tower · Queued → In progress — "
           f"interactive claim: building it by hand; no dispatch{tail}")
    path.write_text("# Claimed\n\n" + qb.render(
        qb.QueueState("In progress", "claude", "directive/claimed", log=log)) + "\n",
        encoding="utf-8")
    return path, SimpleNamespace(repo=repo.name, path=path,
                                 queue_label="In progress", queue_log=log)


# --- the plan -------------------------------------------------------------------


def test_a_dead_predecessor_plans_cursor_roster_claim_and_checkpoint(
        tmp_path, remote, work):
    """The directive's verification case: a dead predecessor holding a claimed
    row, a dirty tree and an unpushed commit."""
    sd = tmp_path / "sd"
    path, row = claimed_directive(work)
    run_git(work, "add", "-A")
    run_git(work, "commit", "-q", "-m", "unpushed work")
    (work / "dirty.txt").write_text("dirty\n", encoding="utf-8")
    dead_session(sd, "DEAD-1", work)
    seams, _ = seams_for(rows=[row])

    actions = sr.plan(sd, sd, [work], caller=CALLER, now=NOW, seams=seams)

    assert sorted(a.kind for a in actions) == \
        ["checkpoint", "claim", "cursor", "roster"]
    cursor = next(a for a in actions if a.kind == "cursor")
    assert (cursor.data["from"], cursor.data["to"]) == \
        ("claude-mail-dead", "claude-mail-call")
    claim = next(a for a in actions if a.kind == "claim")
    assert claim.data["path"] == str(path)
    checkpoint = next(a for a in actions if a.kind == "checkpoint")
    assert checkpoint.data["ref"].startswith("refs/heads/wip/session-DEAD-1-")
    assert checkpoint.data["dirty"] and checkpoint.data["unpushed"] == 1


def test_a_live_session_is_never_planned(tmp_path, remote, work):
    sd = tmp_path / "sd"
    dead_session(sd, "LIVE-1", work)
    (work / "dirty.txt").write_text("dirty\n", encoding="utf-8")
    seams, _ = seams_for(pid_alive=lambda pid, started=None: True)
    assert sr.plan(sd, sd, [work], caller=CALLER, now=NOW, seams=seams) == []


def test_a_claim_without_a_session_id_is_reported_not_transferred(
        tmp_path, remote, work):
    sd = tmp_path / "sd"
    _, row = claimed_directive(work, session=None)        # a pre-session marker
    dead_session(sd, "DEAD-1", work)
    seams, _ = seams_for(rows=[row])
    actions = sr.plan(sd, sd, [work], caller=CALLER, now=NOW, seams=seams)
    report = [a for a in actions if a.kind == "report"]
    assert len(report) == 1 and report[0].report_only \
        and "no session id" in report[0].detail
    assert not any(a.kind == "claim" for a in actions)


def test_a_predecessor_without_cwd_reports_instead_of_checkpointing(tmp_path):
    sd = tmp_path / "sd"
    dead_session(sd, "DEAD-1", "")
    seams, _ = seams_for()
    actions = sr.plan(sd, sd, [], caller=CALLER, now=NOW, seams=seams)
    report = [a for a in actions if a.kind == "report"]
    assert len(report) == 1 and "no cwd" in report[0].detail
    assert not any(a.kind == "checkpoint" for a in actions)


def test_cursor_adoption_delegates_to_the_landed_mailbox_cursor(monkeypatch):
    """mailbox_cursor landed with Mailbox_History_And_Backlog: the seam hands
    the fold to it, never touching cursor files itself."""
    from directive_queue_mcp import mailbox_cursor
    calls = []
    monkeypatch.setattr(mailbox_cursor, "adopt_cursor",
                        lambda frm, to: calls.append((frm, to)) or (7, "k"))
    assert sr.adopt_cursor("claude-mail-dead", "claude-mail-call") == "(7, 'k')"
    assert calls == [("claude-mail-dead", "claude-mail-call")]


def test_cursor_adoption_still_fails_clearly_when_the_module_is_absent(monkeypatch):
    """On a queue install older than Mailbox_History_And_Backlog the import
    raises ImportError and the seam still says so rather than guessing at
    cursor files."""
    import sys
    import directive_queue_mcp
    monkeypatch.delattr(directive_queue_mcp, "mailbox_cursor", raising=False)
    monkeypatch.setitem(sys.modules, "directive_queue_mcp.mailbox_cursor", None)
    with pytest.raises(sr.CursorUnavailable, match="not available"):
        sr.adopt_cursor("claude-mail-dead", "claude-mail-call")


# --- the apply ------------------------------------------------------------------


def test_apply_recovers_once_and_the_second_plan_is_empty(tmp_path, remote, work):
    sd = tmp_path / "sd"
    path, row = claimed_directive(work)
    run_git(work, "add", "-A")
    run_git(work, "commit", "-q", "-m", "unpushed work")
    (work / "dirty.txt").write_text("dirty\n", encoding="utf-8")
    dead_session(sd, "DEAD-1", work)
    seams, calls = seams_for(rows=[row])

    actions = sr.plan(sd, sd, [work], caller=CALLER, now=NOW, seams=seams)
    sr.apply(sd, actions, by=CALLER.session_id, actor=ACTOR, now=NOW, seams=seams)

    assert all(a.done for a in actions)
    assert calls["adopted"] == [("claude-mail-dead", "claude-mail-call")]
    assert calls["ended"] == ["DEAD-1"]

    # the claim moved to the caller without touching the row's status
    state = store.read_state(path)
    assert state.status == "In progress"
    assert "recovered from DEAD-1" in state.log[-1]
    assert f"session {CALLER.session_id}" in state.log[-1]

    # the wip ref reached the bare remote carrying the dirty file AND the
    # unpushed commit (the snapshot parents the checkout's HEAD)
    ref = next(a for a in actions if a.kind == "checkpoint").data["ref"]
    assert run_git(remote, "rev-parse", "--verify", "-q", ref).stdout.strip()
    assert run_git(remote, "show", f"{ref}:dirty.txt").stdout == "dirty\n"
    assert run_git(remote, "rev-list", "--count", ref).stdout.strip() == "2"
    # and the checkout itself was never touched by the snapshot: the dirty file
    # survives, the wip edit is not committed anywhere but the remote ref
    status = run_git(work, "status", "--porcelain").stdout
    assert "?? dirty.txt" in status
    assert (work / "dirty.txt").read_text() == "dirty\n"

    # idempotent: the recovered record retires the predecessor entirely
    assert sr.plan(sd, sd, [work], caller=CALLER, now=NOW, seams=seams) == []
    rec = sl.sessions(sd)["DEAD-1"]
    assert rec["recovered"] and rec["recovered_by"] == CALLER.session_id


def test_a_failed_action_leaves_the_predecessor_plannable(tmp_path, remote, work):
    """A push refusal must not lose the predecessor: no tombstone, next run
    plans the failed action again."""
    sd = tmp_path / "sd"
    claimed_directive(work)
    (work / "dirty.txt").write_text("dirty\n", encoding="utf-8")
    dead_session(sd, "DEAD-1", work)
    seams, _ = seams_for()
    seams.push = lambda tree, url, refspec: (False, "remote refused")

    actions = sr.plan(sd, sd, [work], caller=CALLER, now=NOW, seams=seams)
    sr.apply(sd, actions, by=CALLER.session_id, actor=ACTOR, now=NOW, seams=seams)

    checkpoint = next(a for a in actions if a.kind == "checkpoint")
    assert not checkpoint.done and "refused" in checkpoint.result
    assert not sl.sessions(sd)["DEAD-1"].get("recovered")
    again = sr.plan(sd, sd, [work], caller=CALLER, now=NOW, seams=seams)
    assert any(a.kind == "checkpoint" for a in again)
