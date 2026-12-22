"""Silver rows: one enriched row per dispatch attempt, joined from the queue log,
the directive text and a (faked) Devin session store. Fixture directives carry real
queue blocks; the seam fakes sessions/nodes/refusals/git so no real sessions.db,
worktree or remote is touched."""

import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import cli, eval_run, silver, silver_gate
from devin_cli_mcp.registry import ToolFailure
from directive_queue_mcp import queue_block as qb


@pytest.fixture(autouse=True)
def _no_real_state(monkeypatch, tmp_path):
    """silver.main reads <state_dir>/evals (denylist, quarantine, gate-last.json)
    and the configured secrets_file through eval_run's seams; every test here runs
    against tmp_path, never the real install's state."""
    monkeypatch.setattr(eval_run, "_settings", lambda: None)
    monkeypatch.setattr(eval_run, "_state_dir", lambda: tmp_path / "state")


DISPATCH_A = ("2026-09-24 10:00 · dispatcher · Approved → In progress — dispatched "
              "devin-laptop on personal-laptop in C:\\wt\\a; lane=strong; model=swe-2-high")
DISPATCH_B = ("2026-09-24 11:00 · dispatcher · Approved → In progress — dispatched "
              "devin on personal-laptop in C:\\wt\\b; lane=cheap; model=swe-1.5")
DISPATCH_C = ("2026-09-24 12:00 · dispatcher · Approved → In progress — dispatched "
              "devin on personal-laptop in C:\\wt\\c; lane=cheap")
DISPATCH_D = ("2026-09-24 13:00 · dispatcher · Approved → In progress — dispatched "
              "claude on tower-b in C:\\wt\\d; lane=strong")

#: Fake GitHub-token shape built by concatenation - never a token-shaped literal
#: (the directive linter's secret scanner and silver_gate itself would flag one).
GH_TOKEN = "gh" + "p_" + "f" * 30
GH_PAT = "github_pa" + "t_" + "f" * 30

CREATED_A = datetime(2026, 9, 24, 10, 2).timestamp()     # inside the 10-minute window
CREATED_B = datetime(2026, 9, 24, 11, 1).timestamp()


def _workspace(tmp_path) -> Path:
    d = tmp_path / "R" / "docs" / "directives"
    d.mkdir(parents=True, exist_ok=True)
    (tmp_path / "R" / ".git").mkdir(exist_ok=True)
    return d


def _directive(d, name, log, *, needs=None, check=None):
    parts = [f"# {name}", ""]
    if check:
        parts.append(f"<!-- check: {check} -->")
    if needs is not None:
        parts.append("## Sandbox needs\n\n" + "\n".join(f"- {r}" for r in needs))
    parts += ["", qb.render(qb.QueueState(
        status="Done", assigned_to="devin-laptop",
        branch=f"directive/r-{Path(name).stem.lower()}", log=tuple(log)))]
    text = "\n".join(parts)
    (d / name).write_text(text, encoding="utf-8")
    return text


def _fixture(d):
    """Four directives: a Done devin attempt, a refused Blocked devin attempt,
    a devin attempt with no session, and a claude attempt."""
    text_a = _directive(
        d, "A.md", [DISPATCH_A,
                    "2026-09-24 10:20 · devin-laptop · In progress → Review — ok",
                    "2026-09-24 10:30 · robert-claude · Review → Done"],
        needs=["Exec(uv run pytest)", "mcp__directive-queue__get_directive_status"],
        check="uv run pytest -q")
    _directive(d, "B.md", [DISPATCH_B,
                           "2026-09-24 11:30 · agentflow-tick · In progress → Blocked — "
                           "a tool call was rejected"])
    _directive(d, "C.md", [DISPATCH_C])
    _directive(d, "D.md", [DISPATCH_D,
                           "2026-09-24 13:40 · claude · In progress → Review — done"])
    return text_a


def _git(repo, *args):
    if args[:2] == ("merge-base", "--is-ancestor"):
        return (0, "") if args[2] == "directive/r-a" else (1, "")
    return (1, "")


def _seams(run_records=()):
    sessions = {
        r"C:\wt\a": [{"id": "s1", "created_at": CREATED_A,
                      "metadata": {"response_dimensions": [
                          {"uid": "input_tokens",
                           "kind": {"CumulativeMetric": {"value": 1200}}},
                          {"uid": "output_tokens",
                           "kind": {"CumulativeMetric": {"value": 300}}}]}},
                     {"id": "s0", "created_at": CREATED_A - 3600, "metadata": None}],
        r"C:\wt\b": [{"id": "s2", "created_at": CREATED_B, "metadata": None}],
    }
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
        "s2": [
            {"role": "assistant", "content": "x",
             "metadata": {"request_id": "r1",
                          "metrics": {"input_tokens": 50, "output_tokens": 10}},
             "tool_calls": [{"id": "e9", "name": "exec",
                             "arguments": {"command": "rm -rf build"}}]},
            {"role": "assistant", "content": "x",          # same request: once
             "metadata": {"request_id": "r1",
                          "metrics": {"input_tokens": 50, "output_tokens": 10}}},
        ],
    }
    refusals = {
        "s2": [ToolFailure(tool_call_id="e9", reason="Rejected", tool="exec",
                           command="curl -H 'Authorization: " + GH_TOKEN + "' x")],
    }
    return SimpleNamespace(
        git=_git,
        sessions_for=lambda wd: sessions.get(str(wd), []),
        nodes=lambda sid: nodes.get(sid, []),
        refusals=lambda sid: refusals.get(sid, []),
        run_records=lambda: list(run_records))


def _rows(tmp_path):
    d = _fixture(_workspace(tmp_path))
    return silver.rows(tmp_path, _seams())


def test_a_review_done_attempt_gets_the_full_enrichment(tmp_path):
    [a, *_] = _rows(tmp_path)
    assert a["attempt_id"] == "R/A.md@2026-09-24 10:00"
    assert (a["repo"], a["directive"], a["install"], a["agent"]) == \
        ("R", "A.md", "personal-laptop", "devin-laptop")
    assert (a["model"], a["agent_type"]) == ("swe-2-high", "-")
    assert (a["outcome"], a["accepted"], a["minutes"]) == ("review", True, 20.0)
    assert a["session_id"] == "s1"
    assert a["first_tool_calls"] == [
        {"tool": "exec", "command_or_target": "git status"},
        {"tool": "exec", "command_or_target": "uv run pytest -q"}]
    assert a["tool_calls"] == 3
    assert (a["tokens_in"], a["tokens_out"]) == (1200, 300)
    assert a["merged"] is True
    assert a["sandbox_needs"] == ["Exec(uv run pytest)",
                                "mcp__directive-queue__get_directive_status"]
    assert a["check_command"] == "uv run pytest -q"
    assert a["directive_chars"] == len(
        (tmp_path / "R" / "docs" / "directives" / "A.md").read_text(encoding="utf-8"))
    assert a["gaps"] == []


def test_a_blocked_attempt_carries_the_refused_command(tmp_path):
    b = _rows(tmp_path)[1]
    assert (b["outcome"], b["cause"]) == ("blocked", "refused")
    assert b["session_id"] == "s2"
    assert b["refused"] == [{"tool": "exec", "command": "[redacted]",
                             "reason": "Rejected"}]
    assert GH_TOKEN not in json.dumps(b)
    # per-node metrics, request_id deduped
    assert (b["tokens_in"], b["tokens_out"]) == (50, 10)
    assert b["merged"] is False


def test_an_attempt_with_no_session_names_the_gap(tmp_path):
    c = _rows(tmp_path)[2]
    assert c["outcome"] == "open"
    assert c["session_id"] is None
    assert c["first_tool_calls"] == [] and c["refused"] == []
    assert c["tool_calls"] is None
    assert (c["tokens_in"], c["tokens_out"]) == (None, None)
    assert "no session" in c["gaps"]


def test_a_claude_attempt_gets_null_session_fields(tmp_path):
    d = _rows(tmp_path)[3]
    assert d["agent"] == "claude"
    assert d["session_id"] is None and d["tool_calls"] is None
    assert "not a devin dispatch" in d["gaps"]
    assert d["outcome"] == "review" and d["accepted"] is None


def test_since_filters_by_start_day(tmp_path):
    assert _rows(tmp_path) == silver.rows(tmp_path, _seams(), since="2026-09-24")
    assert silver.rows(tmp_path, _seams(), since="2026-09-25") == []


def test_same_minute_redispatches_get_distinct_stable_ids(tmp_path):
    # Auto_Verify_Merge_1_Verify_Lane_Directive.md@2026-09-27 16:06 had two.
    d = _workspace(tmp_path)
    redispatch = ("2026-09-24 16:06 · dispatcher · Blocked → In progress — dispatched "
                  "devin on personal-laptop in C:\\wt\\e; lane=cheap")
    _directive(d, "E.md", [
        "2026-09-24 16:06 · dispatcher · Approved → In progress — dispatched "
        "devin on personal-laptop in C:\\wt\\e; lane=cheap",
        "2026-09-24 16:06 · agentflow-tick · In progress → Blocked — process gone",
        redispatch,
        "2026-09-24 16:30 · devin-laptop · In progress → Review — ok"])
    _directive(d, "F.md", [DISPATCH_A])
    ids = [r["attempt_id"] for r in silver.rows(tmp_path, _seams())]
    assert ids == ["R/E.md@2026-09-24 16:06", "R/E.md@2026-09-24 16:06#2",
                   "R/F.md@2026-09-24 10:00"]                     # single: unchanged
    assert ids == [r["attempt_id"] for r in silver.rows(tmp_path, _seams())]
    assert [r["attempt_id"] for r in
            silver.rows(tmp_path, _seams(), since="2026-09-24")] == ids


def _session(sid, stamp):
    return {"id": sid, "created_at": datetime.strptime(
        stamp, "%Y-%m-%d %H:%M:%S").timestamp(), "metadata": None}


def _same_minute_e(d, first="", second=""):
    """Two dispatches of one directive in a single minute: the first is blocked
    inside the minute, the second reaches Review."""
    note = "dispatched devin on personal-laptop in C:\\wt\\e; lane=cheap"
    _directive(d, "E.md", [
        f"2026-09-24 16:06 · dispatcher · Approved → In progress — {note}{first}",
        "2026-09-24 16:06 · agentflow-tick · In progress → Blocked — process gone",
        f"2026-09-24 16:06 · dispatcher · Blocked → In progress — {note}{second}",
        "2026-09-24 16:30 · devin-laptop · In progress → Review — ok"])


def test_same_minute_attempts_claim_one_session_each_in_log_order(tmp_path):
    """Two attempts in one minute share a session window; each claims the
    earliest unclaimed session, so the pairing stays one-to-one."""
    d = _workspace(tmp_path)
    _same_minute_e(d)
    seams = _seams()
    seams.sessions_for = lambda wd: [
        _session("sess-early", "2026-09-24 16:06:30"),
        _session("sess-late", "2026-09-24 16:06:50")]
    e = [r for r in silver.rows(tmp_path, seams) if r["directive"] == "E.md"]
    assert [r["session_id"] for r in e] == ["sess-early", "sess-late"]


def test_same_minute_session_ties_break_on_id_and_never_share(tmp_path):
    """Equal created_at sorts by session id, so the pairing is deterministic
    and a session never serves two attempts."""
    d = _workspace(tmp_path)
    _same_minute_e(d)
    seams = _seams()
    seams.sessions_for = lambda wd: [
        _session("sess-b", "2026-09-24 16:06:30"),
        _session("sess-a", "2026-09-24 16:06:30")]
    e = [r for r in silver.rows(tmp_path, seams) if r["directive"] == "E.md"]
    assert [r["session_id"] for r in e] == ["sess-a", "sess-b"]


def test_a_lone_session_serves_only_the_first_same_minute_attempt(tmp_path):
    """When the window holds one session the second same-minute attempt reports
    no session rather than reusing the first's."""
    d = _workspace(tmp_path)
    _same_minute_e(d)
    seams = _seams()
    seams.sessions_for = lambda wd: [_session("sess", "2026-09-24 16:06:30")]
    e = [r for r in silver.rows(tmp_path, seams) if r["directive"] == "E.md"]
    assert [r["session_id"] for r in e] == ["sess", None]
    assert "no session" in e[1]["gaps"]


def test_agent_id_notes_join_sessions_by_run_record_in_reverse_order(tmp_path):
    """The exact join: the note's agent_id resolves through its run record to
    the session that record bound - even when session recency alone would pair
    the two same-minute attempts the other way round."""
    d = _workspace(tmp_path)
    _same_minute_e(d, first="; agent_id=01AAA", second="; agent_id=01BBB")
    seams = _seams(run_records=[
        SimpleNamespace(agent_id="01AAA", session_id="sess-for-a", slug="r-1"),
        {"agent_id": "01BBB", "session_id": "sess-for-b", "slug": "r-2"}])
    seams.sessions_for = lambda wd: [
        _session("sess-for-b", "2026-09-24 16:06:20"),   # time alone pairs these
        _session("sess-for-a", "2026-09-24 16:06:50")]   # in the wrong order
    e = [r for r in silver.rows(tmp_path, seams) if r["directive"] == "E.md"]
    assert [r["session_id"] for r in e] == ["sess-for-a", "sess-for-b"]
    assert all("session by time" not in r["gaps"] for r in e)


def test_an_unbound_run_record_falls_back_to_time_and_says_so(tmp_path):
    """A record still under its provisional slug has bound no session, so the
    join drops to the time match and the row's gaps carry `session by time`."""
    d = _workspace(tmp_path)
    _directive(d, "G.md", [
        "2026-09-24 16:06 · dispatcher · Approved → In progress — dispatched "
        "devin on personal-laptop in C:\\wt\\g; lane=cheap; agent_id=01CCC",
        "2026-09-24 16:30 · devin-laptop · In progress → Review — ok"])
    seams = _seams(run_records=[
        {"agent_id": "01CCC", "session_id": "r-g", "slug": "r-g"}])
    seams.sessions_for = lambda wd: [_session("sess", "2026-09-24 16:06:30")]
    g = next(r for r in silver.rows(tmp_path, seams) if r["directive"] == "G.md")
    assert g["session_id"] == "sess"
    assert "session by time" in g["gaps"]


def test_a_session_created_after_the_attempt_ended_is_not_matched(tmp_path):
    """The ended stamp caps the window: a session first seen in a later minute
    belongs to whatever ran next, not to this attempt."""
    d = _workspace(tmp_path)
    _directive(d, "H.md", [
        "2026-09-24 16:00 · dispatcher · Approved → In progress — dispatched "
        "devin on personal-laptop in C:\\wt\\h; lane=cheap",
        "2026-09-24 16:05 · agentflow-tick · In progress → Blocked — process gone"])
    seams = _seams()
    seams.sessions_for = lambda wd: [_session("sess", "2026-09-24 16:06:30")]
    h = next(r for r in silver.rows(tmp_path, seams) if r["directive"] == "H.md")
    assert h["session_id"] is None
    assert "no session" in h["gaps"]


def test_csv_flattens_lists(tmp_path):
    _fixture(_workspace(tmp_path))
    out = tmp_path / "silver.csv"
    silver.write_csv(out, silver.rows(tmp_path, _seams()))
    lines = out.read_text(encoding="utf-8").splitlines()
    assert lines[0].startswith("attempt_id,repo,directive,")
    row_a = next(l for l in lines if "A.md" in l)
    assert "Exec(uv run pytest);mcp__directive-queue__get_directive_status" in row_a
    row_b = next(l for l in lines if "B.md" in l)
    assert "[redacted]" in row_b and "ghp_" not in row_b


def test_eval_rows_cli_writes_the_file(tmp_path):
    _fixture(_workspace(tmp_path))
    out = tmp_path / "silver.jsonl"
    assert cli.main(["eval", "rows", "--workspace", str(tmp_path),
                     "--out", str(out)]) == 0
    written = [json.loads(l) for l in out.read_text(encoding="utf-8").splitlines()]
    assert [r["directive"] for r in written] == ["A.md", "B.md", "C.md", "D.md"]
    # the real seams cannot reach a sessions.db or a remote here
    assert all(r["session_id"] is None for r in written)
    assert all("no session" in r["gaps"] or "not a devin dispatch" in r["gaps"]
               for r in written)


def test_rows_are_stamped_personal_when_no_override(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENTFLOW_CONFIG", raising=False)
    rows = _rows(tmp_path)
    assert all(r["data_class"] == "personal" for r in rows)
    assert all(r["redaction"] is None for r in rows)


def test_rows_are_stamped_company_under_a_canonical_override(tmp_path, monkeypatch):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[repos.canonical_overrides]\nR = "mirror-org"\n',
                   encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    assert all(r["data_class"] == "team" for r in _rows(tmp_path))


def test_data_class_fails_closed_on_empty_repo():
    assert silver._data_class("") == "team"


def _export(tmp_path, monkeypatch, fixture_rows):
    """Drive silver.main over `fixture_rows` with every seam under tmp_path/state."""
    state = tmp_path / "state"
    monkeypatch.setattr(silver, "rows", lambda *a, **k: fixture_rows)
    monkeypatch.setattr(eval_run, "_state_dir", lambda: state)
    monkeypatch.setattr(eval_run, "_settings", lambda: SimpleNamespace(
        secrets_file=None, state_dir=state, log_file=state / "agentflow.log"))
    out = tmp_path / "out.jsonl"
    args = SimpleNamespace(format="jsonl", out=str(out),
                           workspace=str(tmp_path), since=None)
    assert silver.main(args) == 0
    written = [json.loads(l) for l in out.read_text(encoding="utf-8").splitlines()]
    summary = json.loads((state / "evals" / "gate-last.json").read_text(encoding="utf-8"))
    return state, written, summary


def test_a_refusal_token_is_scrubbed_at_the_source_and_the_row_exports(tmp_path, monkeypatch):
    """Layer one (Silver_D1 amendment, 2026-10-01): _clean redacts B's ghp_-shaped
    refusal command inside _row(), before the gate ever sees it, so B exports with
    `[redacted]` and the gate has nothing to quarantine."""
    state, written, summary = _export(tmp_path, monkeypatch, _rows(tmp_path))
    assert [r["directive"] for r in written] == ["A.md", "B.md", "C.md", "D.md"]
    assert written[1]["refused"][0]["command"] == "[redacted]"
    assert GH_TOKEN[:4] not in json.dumps(written)
    assert all(r["redaction"] == silver_gate.RULES_VERSION for r in written)
    assert summary["quarantined"] == 0 and summary["exported"] == 4
    assert not (state / "evals" / "quarantine").exists()


def test_export_quarantines_a_token_in_a_field_clean_does_not_touch(tmp_path, monkeypatch):
    """Layer two: sandbox_needs is copied verbatim from the directive, so a token
    there reaches the gate, which pulls the whole row into
    <state_dir>/evals/quarantine/ and says so in the pulse log."""
    fixture_rows = _rows(tmp_path)
    fixture_rows[1]["sandbox_needs"] = ["Exec(curl -H 'x: " + GH_PAT + "')"]
    state, written, summary = _export(tmp_path, monkeypatch, fixture_rows)
    assert [r["directive"] for r in written] == ["A.md", "C.md", "D.md"]
    assert GH_PAT[:10] not in json.dumps(written)
    qfiles = list((state / "evals" / "quarantine").glob("*.jsonl"))
    assert len(qfiles) == 1
    records = [json.loads(l) for l in qfiles[0].read_text(encoding="utf-8").splitlines()]
    assert len(records) == 1
    assert records[0]["reasons"] == \
        ["secret pattern (github fine-grained token) in sandbox_needs[0]"]
    assert summary["quarantined"] == 1 and summary["exported"] == 3
    last_log = (state / "agentflow.log").read_text(encoding="utf-8").splitlines()[-1]
    assert "silver: 1 rows quarantined (secret pattern (github fine-grained token))" \
        in last_log


def test_export_quarantines_a_row_with_an_unproven_data_class(tmp_path, monkeypatch):
    """Fail closed: a row whose class cannot be proven never reaches silver.jsonl."""
    fixture_rows = _rows(tmp_path)
    del fixture_rows[2]["data_class"]
    _state, written, summary = _export(tmp_path, monkeypatch, fixture_rows)
    assert [r["directive"] for r in written] == ["A.md", "B.md", "D.md"]
    assert summary["quarantined"] == 1 and summary["reasons"] == {"unproven data_class": 1}


def test_csv_header_carries_the_two_new_columns(tmp_path):
    out = tmp_path / "s.csv"
    silver.write_csv(out, [])
    cols = out.read_text(encoding="utf-8").splitlines()[0].split(",")
    assert cols.index("data_class") == cols.index("install") + 1
    assert cols[cols.index("data_class") + 1] == "agent"
    assert cols[-1] == "redaction"
