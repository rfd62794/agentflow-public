"""handoff_brief: who counts as "this install", and what the resume file keeps.

resume_brief's write, no-record and turn-clipping paths are covered end to end in
test_handoff.py through handoff's re-export. This file covers the branches those
tests do not reach: the actor set _install_actors builds, the today's-queue filter
_queue_today applies, _transcript's direct-or-nested search across roots, and the
per-section failures (STATUS.md missing, the workspace scan down, the mailbox
raising) a resume brief is built to survive rather than fail on.
"""

import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from agentflow_budget import claude
from agentflow_loop import config, handoff, mail_beat
from agentflow_loop import handoff_brief as hb
from directive_queue_mcp import config as dq_config
from directive_queue_mcp import scanner, service

NOW = datetime(2026, 10, 3, 6, 0)
TODAY = "2026-10-03"


def s(tmp_path, **kw):
    sd = tmp_path / "state"
    base = dict(name="tower-b", workspace=tmp_path / "ws", state_dir=sd,
                budget={"claude_roots": []}, dispatch_logs=tmp_path / "dl")
    base.update(kw)
    return SimpleNamespace(**base)


def _ctx_sidecar(state_dir, cwd, session="sess-x", context=200000):
    """The context-latest.json record the spend ledger keeps per project slug."""
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "context-latest.json").write_text(json.dumps(
        {claude.project_slug(cwd): {"session": session, "context": context,
                                    "model": "m", "ts": "t"}}),
        encoding="utf-8")


def _directive(repo, name, log):
    return SimpleNamespace(repo=repo, path=Path(name), queue_log=log)


# --- _install_actors: whose queue writes count as this install's ---------------------


def test_install_actors_covers_the_harness_and_the_install_suffix(tmp_path):
    actors = hb._install_actors(s(tmp_path))
    assert {handoff.HANDOFF_ACTOR, handoff.TAKEOVER_ACTOR,
            "agentflow-beat", "devin"} <= actors
    # name "tower-b" -> suffix "tower": every per-install actor spelling
    assert {"devin-tower", "claude-tower", "robert-claude-tower",
            "tobor-tower"} <= actors


def test_install_actors_adds_the_queue_sides_actor_names(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "cli_actor", lambda env=None: "dq-cli")
    monkeypatch.setattr(dq_config, "human_actor",
                        lambda base, env=None: f"{base}-laptop")
    actors = hb._install_actors(s(tmp_path))
    assert "dq-cli" in actors and "robert-claude-laptop" in actors


def test_install_actors_survives_the_queue_side_failing(tmp_path, monkeypatch):
    def boom(env=None):
        raise RuntimeError("no queue package")
    monkeypatch.setattr(service, "cli_actor", boom)
    actors = hb._install_actors(s(tmp_path))
    # the suffix-derived names do not depend on the queue package answering
    assert "devin-tower" in actors and "robert-claude-tower" in actors


def test_install_actors_without_an_install_name_adds_no_suffixed_names(tmp_path):
    actors = hb._install_actors(s(tmp_path, name=""))
    assert "devin" in actors
    assert not [a for a in actors if a.endswith("-tower")]


# --- _queue_today: the status-log rows this install wrote today -----------------------


def test_queue_today_keeps_only_todays_rows_from_this_installs_actors(tmp_path, monkeypatch):
    infos = [_directive("AgentFlow", "X.md", [
        f"{TODAY} 06:10 · devin-tower · Queued → In progress — dispatched",
        f"{TODAY} 07:00 · robert-claude-laptop · none → Queued — another install",
        "2026-10-02 23:59 · devin-tower · In progress → Blocked — yesterday",
        "a log line with no separators",
    ])]
    monkeypatch.setattr(scanner, "scan_workspace", lambda root: infos)
    rows = hb._queue_today(s(tmp_path), NOW)
    assert rows == ["AgentFlow/X.md: Queued → In progress — dispatched"]


def test_queue_today_is_empty_when_the_workspace_scan_fails(tmp_path, monkeypatch):
    def boom(root):
        raise OSError("workspace gone")
    monkeypatch.setattr(scanner, "scan_workspace", boom)
    assert hb._queue_today(s(tmp_path), NOW) == []


def test_queue_today_keeps_only_the_newest_25_rows(tmp_path, monkeypatch):
    log = [f"{TODAY} 06:{i:02d} · devin · none → Queued — row {i}" for i in range(30)]
    monkeypatch.setattr(scanner, "scan_workspace",
                        lambda root: [_directive("AgentFlow", "X.md", log)])
    rows = hb._queue_today(s(tmp_path), NOW)
    assert len(rows) == 25
    assert rows[0].endswith("row 5") and rows[-1].endswith("row 29")


# --- _transcript: <root>/<slug>/<session>.jsonl, direct or nested ---------------------


def test_transcript_finds_the_file_sitting_directly_under_the_slug(tmp_path):
    base = tmp_path / "root" / "slug"
    base.mkdir(parents=True)
    f = base / "s1.jsonl"
    f.write_text("{}", encoding="utf-8")
    assert hb._transcript([tmp_path / "root"], "slug", "s1") == f


def test_transcript_finds_a_transcript_nested_under_the_session_dir(tmp_path):
    # a subagent's agent-<id>.jsonl sits under its parent's folder, not beside it
    f = tmp_path / "root" / "slug" / "nested" / "s1.jsonl"
    f.parent.mkdir(parents=True)
    f.write_text("{}", encoding="utf-8")
    assert hb._transcript([tmp_path / "root"], "slug", "s1") == f


def test_transcript_takes_the_first_root_that_has_the_session(tmp_path):
    r1, r2 = tmp_path / "r1", tmp_path / "r2"
    for root in (r1, r2):
        (root / "slug").mkdir(parents=True)
        (root / "slug" / "s1.jsonl").write_text("{}", encoding="utf-8")
    assert hb._transcript([r1, r2], "slug", "s1") == r1 / "slug" / "s1.jsonl"


def test_transcript_is_none_when_no_root_has_the_session(tmp_path):
    assert hb._transcript([tmp_path / "root"], "slug", "s1") is None


# --- resume_brief: the sections and failure paths test_handoff.py does not reach -------


def test_resume_brief_lists_only_this_installs_in_flight_rows(tmp_path, monkeypatch):
    st = s(tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "STATUS.md").write_text(
        "## In flight\n\n| What | Who |\n|---|---|\n"
        "| Fix the loop handoff | devin-tower |\n"
        "| Ship the slack adapter | claude-laptop |\n", encoding="utf-8")
    monkeypatch.setattr(config, "REPO_ROOT", repo)
    monkeypatch.setattr(scanner, "scan_workspace", lambda root: [])
    monkeypatch.setattr(mail_beat, "unread", lambda sd, cursor=None: [])
    cwd = str(tmp_path / "proj")
    _ctx_sidecar(st.state_dir, cwd, session="s9")
    text = hb.resume_brief(st, cwd, now=NOW).read_text(encoding="utf-8")
    assert "## In flight (this install)" in text
    assert "Fix the loop handoff" in text
    assert "slack adapter" not in text              # the other install's row is filtered out


def test_resume_brief_carries_the_queue_and_mail_sections(tmp_path, monkeypatch):
    st = s(tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()                                    # no STATUS.md: that section is skipped
    monkeypatch.setattr(config, "REPO_ROOT", repo)
    infos = [_directive("AgentFlow", "X.md",
                        [f"{TODAY} 06:10 · devin-tower · Queued → In progress — go"])]
    monkeypatch.setattr(scanner, "scan_workspace", lambda root: infos)
    monkeypatch.setattr(mail_beat, "unread", lambda sd, cursor=None: [
        {"id": 7, "to_name": "devin", "from": "claude-tower",
         "verified": True, "text": "look at the dispatch"}])
    cwd = str(tmp_path / "proj")
    _ctx_sidecar(st.state_dir, cwd, session="s9")
    text = hb.resume_brief(st, cwd, now=NOW).read_text(encoding="utf-8")
    assert "## Queue rows this install touched today" in text
    assert "AgentFlow/X.md: Queued → In progress — go" in text
    assert "## Open mail" in text and "mail #7" in text


def test_resume_brief_still_writes_when_the_scan_and_mailbox_are_down(tmp_path, monkeypatch):
    st = s(tmp_path)
    monkeypatch.setattr(config, "REPO_ROOT", tmp_path / "no-repo")
    monkeypatch.setattr(scanner, "scan_workspace",
                        lambda root: (_ for _ in ()).throw(OSError("down")))

    def boom(sd, cursor=None):
        raise RuntimeError("mailbox unreachable")
    monkeypatch.setattr(mail_beat, "unread", boom)
    cwd = str(tmp_path / "proj")
    _ctx_sidecar(st.state_dir, cwd, session="s9")
    text = hb.resume_brief(st, cwd, now=NOW).read_text(encoding="utf-8")
    assert text.startswith("# Resume brief - session s9")
    assert "## Open mail" not in text and "## Queue rows" not in text


def test_resume_brief_is_none_when_the_record_names_no_session(tmp_path):
    st = s(tmp_path)
    cwd = str(tmp_path / "proj")
    _ctx_sidecar(st.state_dir, cwd, session="")
    assert hb.resume_brief(st, cwd, now=NOW) is None
    assert not (st.state_dir / "resume-.md").exists()


def test_resume_brief_truncates_the_head_itself_when_it_exceeds_the_cap(tmp_path, monkeypatch):
    # The greedy turn-drop keeps body <= cap only while the head fits under it; an
    # oversized head is cut to cap - 2 and closed with "…", never left over the cap.
    st = s(tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    rows = "".join(f"| work item number {i} {'x' * 40} | devin-tower |\n"
                   for i in range(30))
    (repo / "STATUS.md").write_text(
        "## In flight\n\n| What | Who |\n|---|---|\n" + rows, encoding="utf-8")
    monkeypatch.setattr(config, "REPO_ROOT", repo)
    monkeypatch.setattr(scanner, "scan_workspace", lambda root: [])
    monkeypatch.setattr(mail_beat, "unread", lambda sd, cursor=None: [])
    cwd = str(tmp_path / "proj")
    _ctx_sidecar(st.state_dir, cwd, session="s9")
    text = hb.resume_brief(st, cwd, cap=400, now=NOW).read_text(encoding="utf-8")
    assert len(text) <= 400
    assert text.endswith("…\n")
