"""Trajectory harvester (silver spec D0): the silver row joined to the full run
- Claude transcript, Devin node tree or free-lane lines - plus the outcome
chain (directive text at base commit, final diff, review findings, merge sha).
Coordinator records cover the overseer project dir; the manifest makes re-runs
idempotent via content hashes. Every seam and directory is an injected fixture -
no real sessions.db, no real ~/.claude, no network. The doctor retention check
lives here too, which keeps this directive at one test file.
"""

import gzip
import json
import os
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import cli, doctor, trajectory
from agentflow_loop import trajectory_records as records
from directive_queue_mcp import queue_block as qb

DISPATCH_A = ("2026-09-24 10:00 · dispatcher · Approved → In progress — dispatched "
              "devin-laptop on personal-laptop in C:\\wt\\a; lane=strong; model=swe-2-high")
DISPATCH_B = ("2026-09-24 13:00 · dispatcher · Approved → In progress — dispatched "
              "claude on personal-laptop in C:\\wt\\b; lane=strong; model=claude-sonnet-5")
DISPATCH_F = ("2026-09-24 14:00 · dispatcher · Approved → In progress — dispatched "
              "aider on personal-laptop in C:\\wt\\f; lane=free; model=auto")
DISPATCH_P1 = ("2026-09-24 09:00 · dispatcher · Approved → In progress — dispatched "
               "claude on personal-laptop in C:\\wt\\p; lane=strong; model=claude-sonnet-5")
DISPATCH_P2 = ("2026-09-24 09:30 · dispatcher · Approved → In progress — dispatched "
               "claude on personal-laptop in C:\\wt\\p; lane=strong; model=claude-sonnet-5")

CREATED_A = datetime(2026, 9, 24, 10, 2).timestamp()     # inside the 10-minute window


def _workspace(tmp_path) -> Path:
    d = tmp_path / "R" / "docs" / "directives"
    d.mkdir(parents=True, exist_ok=True)
    (tmp_path / "R" / ".git").mkdir(exist_ok=True)
    return d


def _directive(d, name, log, *, base_commit="base0"):
    parts = [f"# {name}", ""]
    parts += ["", qb.render(qb.QueueState(
        status="Done", assigned_to="devin-laptop",
        branch=f"directive/r-{Path(name).stem.lower()}",
        base_commit=base_commit, log=tuple(log)))]
    (d / name).write_text("\n".join(parts), encoding="utf-8")


def _fixture(d):
    """A merged devin attempt, a pending claude attempt, a free-lane attempt and
    a directive dispatched twice (blocked then accepted - the pairs fixture)."""
    _directive(d, "A.md", [DISPATCH_A,
                           "2026-09-24 10:20 · devin-laptop · In progress → Review — ok",
                           "2026-09-24 10:30 · robert-claude · Review → Done"])
    _directive(d, "B.md", [DISPATCH_B,
                           "2026-09-24 13:40 · claude · In progress → Review — done"])
    _directive(d, "F.md", [DISPATCH_F,
                           "2026-09-24 14:40 · aider · In progress → Review — ok",
                           "2026-09-24 15:00 · robert-claude · Review → Done"])
    _directive(d, "P.md", [DISPATCH_P1,
                           "2026-09-24 09:10 · agentflow-tick · In progress → Blocked — "
                           "a tool call was rejected",
                           DISPATCH_P2,
                           "2026-09-24 10:20 · claude · In progress → Review — ok",
                           "2026-09-24 10:30 · robert-claude · Review → Done"])


def _git(repo, *args):
    if args[:2] == ("merge-base", "--is-ancestor"):
        return (0, "") if args[2] == "directive/r-a" else (1, "")
    if args[:1] == ("merge-base",):
        return (0, "abc123merge\n") if args[1] == "directive/r-a" else (1, "")
    if args[:1] == ("rev-parse",):
        return (0, "headsha1\n")
    if args[:1] == ("show",):
        return (0, f"text at {args[1]}\n")
    if args[:1] == ("diff",):
        return (0, "diff --git a/x b/x\n+change\n")
    return (1, "")


def _seams():
    sessions = {r"C:\wt\a": [{"id": "s1", "created_at": CREATED_A, "metadata": None}]}
    nodes = {
        "s1": [
            {"role": "assistant", "content": "looking",
             "tool_calls": [{"id": "e1", "name": "exec",
                             "arguments": {"command": "git status"}},
                            {"id": "e2", "name": "exec",
                             "arguments": {"command": "uv run pytest -q"}}]},
            {"role": "tool", "tool_call_id": "e1", "content": "ok"},
            {"role": "assistant", "content": "reading",
             "tool_calls": [{"id": "e3", "name": "read",
                             "arguments": {"file_path": r"C:\wt\a\src\x.py"}}]},
        ],
    }
    return SimpleNamespace(
        git=_git,
        sessions_for=lambda wd: sessions.get(str(wd), []),
        nodes=lambda sid: nodes.get(sid, []),
        refusals=lambda sid: [])


def _projects(tmp_path, workspace=None):
    """Fixture ~/.claude/projects: one worktree session for B, one for P's second
    attempt, plus the coordinator dir - named after the *workspace* path (the
    overseer runs in the plain checkout, not a worktree)."""
    root = tmp_path / "projects"
    sess_b = root / "C--wt-b"
    sess_b.mkdir(parents=True)
    (sess_b / "sess-b.jsonl").write_text("\n".join(json.dumps(o) for o in [
        {"type": "user", "timestamp": "2026-09-24T13:01:00",
         "message": {"role": "user", "content": "do the thing"}},
        {"type": "assistant", "timestamp": "2026-09-24T13:02:00",
         "message": {"role": "assistant", "content": [
             {"type": "text", "text": "looking at files"},
             {"type": "tool_use", "name": "read",
              "input": {"file_path": "x.py"}}]}},
        {"type": "user", "timestamp": "2026-09-24T13:03:00",
         "message": {"role": "user",
                     "content": [{"type": "tool_result", "content": "file body"}]}},
    ]), encoding="utf-8")
    sess_p = root / "C--wt-p"
    sess_p.mkdir(parents=True)
    (sess_p / "sess-p.jsonl").write_text("\n".join(json.dumps(o) for o in [
        {"type": "user", "timestamp": "2026-09-24T09:31:00",
         "message": {"role": "user", "content": "retry"}},
        {"type": "assistant", "timestamp": "2026-09-24T09:32:00",
         "message": {"role": "assistant",
                     "content": [{"type": "thinking", "thinking": "plan"}]}},
    ]), encoding="utf-8")
    coord = root / trajectory._project_name(workspace or tmp_path)
    coord.mkdir(parents=True)
    (coord / "overseer-1.jsonl").write_text("\n".join(json.dumps(o) for o in [
        {"type": "user", "timestamp": "2026-09-25T08:00:00",
         "message": {"role": "user", "content": "status?"}},
        {"type": "assistant", "timestamp": "2026-09-25T08:01:00",
         "message": {"role": "assistant",
                     "content": [{"type": "text", "text": "quiet"}]}},
    ]), encoding="utf-8")
    return root


def _state(tmp_path):
    state = tmp_path / "state"
    (state / "reviews").mkdir(parents=True)
    (state / "reviews" / "R--A.md").write_text("# review A\n\nlooks good\n",
                                             encoding="utf-8")
    (state / "free").mkdir(parents=True)
    (state / "free" / "runs.jsonl").write_text(json.dumps({
        "ts": "2026-09-24T14:05:00", "repo": "R", "file": "F.md",
        "model": "m1", "rc": 0, "seconds": 60, "commits": 1,
        "check": "ok"}) + "\n", encoding="utf-8")
    dlogs = tmp_path / "dlogs"
    dlogs.mkdir()
    (dlogs / "runs.jsonl").write_text(json.dumps({
        "agent_id": "01X", "type": "builder", "lane": "strong",
        "model": "claude-sonnet-5", "repo": "R", "file": "B.md",
        "agent": "claude", "pid": 1, "started": "2026-09-24T13:00:20",
        "log": str(dlogs / "b.log")}) + "\n", encoding="utf-8")
    return state, dlogs


def _harvest(tmp_path, install="personal-laptop"):
    _fixture(_workspace(tmp_path))
    projects = _projects(tmp_path)
    state, dlogs = _state(tmp_path)
    manifest = trajectory.harvest(tmp_path, state, _seams(),
                                  projects_roots=[projects],
                                  dispatch_log_dir=dlogs,
                                  now=datetime(2026, 9, 27, 12, 0),
                                  install=install)
    return manifest, state / "evals" / "trajectories"


def _rerun(tmp_path, hour=13, install="personal-laptop"):
    return trajectory.harvest(tmp_path, tmp_path / "state", _seams(),
                              projects_roots=[tmp_path / "projects"],
                              dispatch_log_dir=tmp_path / "dlogs",
                              now=datetime(2026, 9, 27, hour, 0), install=install)


def _read(path) -> dict:
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        return json.loads(fh.readline())


def _by_directive(out_dir, name) -> dict:
    # the filename is the sanitised attempt_id: "R/A.md@..." -> "R_A.md_..."
    return _read(next(f for f in out_dir.glob("*.jsonl.gz")
                      if f"_{name}_" in f.name))


def test_devin_attempt_gets_nodes_and_the_outcome_chain(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENTFLOW_CONFIG", raising=False)   # canonical default -> personal
    manifest, out_dir = _harvest(tmp_path)
    rec = _by_directive(out_dir, "A.md")
    assert rec["kind"] == "attempt"
    assert rec["attempt_id"] == "R/A.md@2026-09-24 10:00"   # exact, unsanitised
    assert rec["data_class"] == "personal"
    assert rec["directive_text"] == "text at base0:docs/directives/A.md\n"
    assert rec["final_diff"] == "diff --git a/x b/x\n+change\n"
    assert rec["merge_sha"] == "abc123merge"                 # merged=True on the row
    assert rec["merged"] is True and rec["accepted"] is True
    assert rec["outcome_note"] == "ok"
    assert rec["review_findings"] == "# review A\n\nlooks good\n"
    assert rec["verify_report"] is None
    assert "no verify report" in rec["gaps"]
    calls = [s for s in rec["steps"] if s["type"] == "tool_use"]
    assert [s["tool"] for s in calls] == ["exec", "exec", "read"]
    assert {"role", "type", "tool", "input", "output", "ts"} <= set(calls[0])
    assert manifest["attempt_records"] == 5


def test_claude_attempt_joins_transcript_and_dispatch_ledger(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENTFLOW_CONFIG", raising=False)
    _harvest(tmp_path)
    out_dir = tmp_path / "state" / "evals" / "trajectories"
    rec = _by_directive(out_dir, "B.md")
    tools = [s for s in rec["steps"] if s["type"] == "tool_use"]
    assert [s["tool"] for s in tools] == ["read"]
    assert tools[0]["input"] == {"file_path": "x.py"}
    assert any(s["type"] == "tool_result" and s["output"] == "file body"
               for s in rec["steps"])
    assert rec["dispatch"]["agent_id"] == "01X"              # the runs.jsonl join
    assert rec["dispatch"]["log"].endswith("b.log")


def test_free_lane_attempt_joins_runs_jsonl(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENTFLOW_CONFIG", raising=False)
    _harvest(tmp_path)
    out_dir = tmp_path / "state" / "evals" / "trajectories"
    rec = _by_directive(out_dir, "F.md")
    assert rec["free_attempts"][0]["model"] == "m1"
    assert rec["free_attempts"][0]["commits"] == 1
    assert rec["steps"][0]["type"] == "attempt" and rec["steps"][0]["tool"] == "m1"


def test_a_retry_pair_is_rejected_then_chosen(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENTFLOW_CONFIG", raising=False)
    manifest, out_dir = _harvest(tmp_path)
    pairs = [json.loads(line) for line in
             (out_dir / "pairs.jsonl").read_text(encoding="utf-8").splitlines()]
    assert pairs == [{"directive": "P.md", "repo": "R",
                      "rejected": "R/P.md@2026-09-24 09:00",
                      "chosen": "R/P.md@2026-09-24 09:30"}]
    assert manifest["pairs"] == 1
    first = _read(out_dir / "R_P.md_2026-09-24_09_00.jsonl.gz")
    assert "no transcript" in first["gaps"]          # 09:31 session is outside its window
    second = _read(out_dir / "R_P.md_2026-09-24_09_30.jsonl.gz")
    assert any(s["type"] == "thinking" for s in second["steps"])


def test_coordinator_records_and_manifest(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENTFLOW_CONFIG", raising=False)
    manifest, out_dir = _harvest(tmp_path)
    rec = _read(out_dir / "coordinator" / "overseer-1.jsonl.gz")
    assert rec["kind"] == "coordinator" and rec["data_class"] == "personal"
    assert rec["session_id"] == "overseer-1"
    assert rec["started"] == "2026-09-25T08:00:00"
    assert rec["ended"] == "2026-09-25T08:01:00"
    assert manifest["coordinator_records"] == 1
    assert manifest["bytes_total"] > 0
    assert manifest["oldest_transcript_mtime"] is not None
    assert manifest["hashes"]["R/A.md@2026-09-24 10:00"]


def test_coordinator_data_class_comes_from_the_install_and_fails_closed(tmp_path, monkeypatch):
    # cleanroom review fix 1: never a hardcoded "personal" - an unknown install,
    # tower-b, or no install name at all (unset config) stamps "team".
    monkeypatch.delenv("AGENTFLOW_CONFIG", raising=False)
    _, out_dir = _harvest(tmp_path, install="some-new-box")
    rec = _read(out_dir / "coordinator" / "overseer-1.jsonl.gz")
    assert rec["data_class"] == "team"
    assert _rerun(tmp_path, install="cleanroom")["last_run"]["coordinator_written"] == 1
    assert _read(out_dir / "coordinator" / "overseer-1.jsonl.gz")["data_class"] == "personal"
    assert _rerun(tmp_path, hour=14, install=None)["last_run"]["coordinator_written"] == 1
    assert _read(out_dir / "coordinator" / "overseer-1.jsonl.gz")["data_class"] == "team"
    assert [records._install_data_class(n) for n in
            ("personal-laptop", "cleanroom", "tower-b", "", None)] == \
        ["personal", "personal", "team", "team", "team"]


def test_secret_patterns_count_as_warnings_never_redact(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENTFLOW_CONFIG", raising=False)
    _fixture(_workspace(tmp_path))
    projects = _projects(tmp_path)
    # a secret-shaped line inside the claude transcript: counted, kept verbatim
    # plus prose that only *talks* about secrets - silver._SECRET_RE matches these
    # ("token", "Bearer ", "KEY=", "sk-"), the credential shape does not
    sess = projects / "C--wt-b" / "sess-b.jsonl"
    prose = ["the token expired, refresh it", "send a Bearer header",
             "set KEY= in the env file", "an sk- prefix means an API key"]
    sess.write_text(sess.read_text(encoding="utf-8") + "\n" + "\n".join(json.dumps({
        "type": "user", "timestamp": "2026-09-24T13:04:00",
        "message": {"role": "user", "content": text}})
        for text in prose + ["here is the key ghp_faketokenfaketoken1234"]) + "\n",
        encoding="utf-8")
    state, dlogs = _state(tmp_path)
    manifest = trajectory.harvest(tmp_path, state, _seams(),
                                  projects_roots=[projects],
                                  dispatch_log_dir=dlogs,
                                  now=datetime(2026, 9, 27, 12, 0))
    # cleanroom review fix 2: one credential-shaped line, counted once
    assert manifest["secret_pattern_warnings"] == 1
    rec = _by_directive(state / "evals" / "trajectories", "B.md")
    assert "ghp_faketokenfaketoken1234" in json.dumps(rec)          # nothing removed


def test_a_second_run_is_a_no_op(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENTFLOW_CONFIG", raising=False)
    _harvest(tmp_path)
    manifest = _rerun(tmp_path)
    r = manifest["last_run"]
    assert r["written"] == 0 and r["coordinator_written"] == 0
    assert r["skipped"] == 5 and r["coordinator_skipped"] == 1
    assert manifest["attempt_records"] == 5


def test_an_unchanged_coordinator_transcript_is_not_reparsed(tmp_path, monkeypatch):
    # cleanroom review fix 3: the size+mtime gate runs before _claude_steps, so a
    # second harvest parses no coordinator transcript at all.
    monkeypatch.delenv("AGENTFLOW_CONFIG", raising=False)
    first, out_dir = _harvest(tmp_path)
    coord = tmp_path / "projects" / trajectory._project_name(tmp_path)
    parsed = []
    real = records._claude_steps
    monkeypatch.setattr(records, "_claude_steps",
                        lambda f: parsed.append(Path(f)) or real(f))
    second = _rerun(tmp_path)
    assert not [f for f in parsed if coord in f.parents]
    assert second["last_run"]["coordinator_skipped"] == 1
    assert second["secret_pattern_warnings"] == first["secret_pattern_warnings"]
    # a session that keeps appending is re-read and restaged
    sess = coord / "overseer-1.jsonl"
    sess.write_text(sess.read_text(encoding="utf-8") + "\n" + json.dumps({
        "type": "user", "timestamp": "2026-09-25T09:00:00",
        "message": {"role": "user", "content": "again?"}}), encoding="utf-8")
    third = _rerun(tmp_path, hour=14)
    assert [f for f in parsed if coord in f.parents] == [sess]
    assert third["last_run"]["coordinator_written"] == 1
    assert _read(out_dir / "coordinator" / "overseer-1.jsonl.gz")["ended"] == \
        "2026-09-25T09:00:00"


def test_cli_harvest_runs_writes_the_manifest(tmp_path, monkeypatch, capsys):
    ws = tmp_path / "ws"                       # state_dir must sit outside workspace
    _fixture(_workspace(ws))
    projects = _projects(tmp_path, workspace=ws)
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(f"""
[install]
name = "t"
workspace = "{ws.as_posix()}"
state_dir = "{(tmp_path / 'state').as_posix()}"
[approvers]
humans = ["robert"]
[accounts.claude]
auth_method = "claude.ai"
org_id = "o"
[accounts.devin]
team_id = "d"
[budget]
claude_roots = ["{projects.as_posix()}"]
""", encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    assert cli.main(["eval", "harvest-runs", "--workspace", str(ws)]) == 0
    out = capsys.readouterr().out
    assert "harvest:" in out and "attempt record(s)" in out
    out_dir = tmp_path / "state" / "evals" / "trajectories"
    manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["attempt_records"] == 5 and manifest["pairs"] == 1
    # the real seams cannot reach a sessions.db or a remote here
    rec = _by_directive(out_dir, "A.md")
    assert rec["merge_sha"] is None and rec["final_diff"] is None
    assert rec["directive_text"].startswith("# A.md")      # fell back to the file


def _settings_for(root):
    return SimpleNamespace(budget={"claude_roots": [str(root)]},
                           name="t", state_dir=root)


def test_retention_check_warns_on_unset_and_short_periods(tmp_path):
    settings = _settings_for(tmp_path / "no-transcripts")
    settings_path = tmp_path / "settings.json"
    out = doctor.trajectory_retention_checks(settings, settings_path,
                                             now=datetime(2026, 9, 27, 12, 0))
    assert out[0] == (False, out[0][1])                    # unset -> 30-day default
    assert "unset" in out[0][1]
    settings_path.write_text(json.dumps({"cleanupPeriodDays": 30}), encoding="utf-8")
    out = doctor.trajectory_retention_checks(settings, settings_path,
                                             now=datetime(2026, 9, 27, 12, 0))
    assert out[0][0] is False and "30" in out[0][1]
    settings_path.write_text(json.dumps({"cleanupPeriodDays": 3650}), encoding="utf-8")
    out = doctor.trajectory_retention_checks(settings, settings_path,
                                             now=datetime(2026, 9, 27, 12, 0))
    assert out[0][0] is True
    assert out[1] == (True, "transcripts: no session transcripts found")


def test_retention_check_warns_when_oldest_is_inside_the_cutoff(tmp_path):
    proj = tmp_path / "projects"
    fdir = proj / "C--work"
    fdir.mkdir(parents=True)
    f = fdir / "old.jsonl"
    f.write_text("{}\n", encoding="utf-8")
    now = datetime(2026, 9, 27, 12, 0)
    old = (now - timedelta(days=29)).timestamp()           # inside 30 - 3 days
    os.utime(f, (old, old))
    settings_path = tmp_path / "settings.json"
    settings_path.write_text(json.dumps({"cleanupPeriodDays": 30}), encoding="utf-8")
    out = doctor.trajectory_retention_checks(_settings_for(proj), settings_path,
                                             now=now)
    assert out[1][0] is False and "cleanup cutoff" in out[1][1]
    settings_path.write_text(json.dumps({"cleanupPeriodDays": 3650}),
                             encoding="utf-8")
    out = doctor.trajectory_retention_checks(_settings_for(proj), settings_path,
                                             now=now)
    assert out[1][0] is True and "29d old" in out[1][1]


def test_the_dispatch_ledger_join_prefers_the_exact_agent_id():
    """A runs.jsonl line carrying the note's agent_id wins even when another
    line stamps nearer the queue claim - the key beats the clock."""
    row = {"repo": "R", "directive": "B.md", "started": "2026-09-24 13:00"}
    nearer = {"repo": "R", "file": "B.md", "agent_id": "01NEAR",
              "started": "2026-09-24T13:00:05"}
    keyed = {"repo": "R", "file": "B.md", "agent_id": "01KEY",
             "started": "2026-09-24T13:01:50"}
    taken = set()
    assert records._dispatch_record(row, [nearer, keyed], taken,
                                    agent_id="01KEY") is keyed
    assert taken == {1}


def test_a_claimed_ledger_line_never_serves_two_attempts():
    """Two same-minute attempts claim ledger lines in append order - each line
    to one attempt, so the second attempt does not re-take the first's."""
    row = {"repo": "R", "directive": "B.md", "started": "2026-09-24 13:00"}
    ledger = [{"repo": "R", "file": "B.md", "started": "2026-09-24T13:00:05"}]
    taken = set()
    assert records._dispatch_record(row, ledger, taken) is ledger[0]
    assert records._dispatch_record(row, ledger, taken) is None


def test_an_unresolved_agent_id_falls_back_to_the_time_match():
    """A note key no ledger line carries - and an old note with no key at all -
    reach the same nearest-unclaimed time match."""
    row = {"repo": "R", "directive": "B.md", "started": "2026-09-24 13:00"}
    ledger = [{"repo": "R", "file": "B.md", "agent_id": "01OTHER",
               "started": "2026-09-24T13:00:05"}]
    assert records._dispatch_record(row, ledger, set(),
                                    agent_id="01GONE") is ledger[0]
    no_key = [{"repo": "R", "file": "B.md", "started": "2026-09-24T13:00:07"}]
    assert records._dispatch_record(row, no_key, set()) is no_key[0]


def test_a_transcript_first_stamped_after_ended_is_not_matched(tmp_path):
    """The ended stamp caps the transcript window too: a file first written in
    a later minute belongs to a later attempt, not this one."""
    pdir = tmp_path / "projects" / "C--wt-z"
    pdir.mkdir(parents=True)
    f = pdir / "sess-z.jsonl"
    f.write_text(json.dumps({
        "type": "user", "timestamp": "2026-09-24T13:35:00",
        "message": {"role": "user", "content": "late"}}) + "\n",
        encoding="utf-8")
    roots = [tmp_path / "projects"]
    assert records._claude_session_file(
        roots, r"C:\wt\z", "2026-09-24 13:30", ended="2026-09-24 13:34") is None
    assert records._claude_session_file(
        roots, r"C:\wt\z", "2026-09-24 13:30", ended="2026-09-24 13:36") == f


def test_same_minute_attempts_claim_distinct_transcripts_in_log_order(tmp_path):
    """One projects dir serves two same-minute attempts; each claims the
    earliest unclaimed file, so a transcript never counts for two."""
    pdir = tmp_path / "projects" / "C--wt-e"
    pdir.mkdir(parents=True)
    first, second = pdir / "a.jsonl", pdir / "b.jsonl"
    for f, ts in ((first, "2026-09-24T16:06:30"),
                  (second, "2026-09-24T16:06:50")):
        f.write_text(json.dumps({
            "type": "user", "timestamp": ts,
            "message": {"role": "user", "content": "x"}}) + "\n",
            encoding="utf-8")
    roots, taken = [tmp_path / "projects"], set()
    # the first attempt ended inside its own minute; a transcript stamped then
    # is still its own - the ended cap lands at the next minute's start.
    assert records._claude_session_file(
        roots, r"C:\wt\e", "2026-09-24 16:06", taken=taken,
        ended="2026-09-24 16:06") == first
    assert records._claude_session_file(
        roots, r"C:\wt\e", "2026-09-24 16:06", taken=taken,
        ended="2026-09-24 16:30") == second
