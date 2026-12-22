import json
from datetime import datetime

import pytest

from agentflow_budget import claude, context


def L(y=2026, mo=9, d=21, h=13, mi=34):
    """An aware datetime in the machine's local zone."""
    return datetime(y, mo, d, h, mi).astimezone()


def _write(path, lines):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _turn(msg_id, ts, input=10, cc=0, cr=0, output=2, model="claude-sonnet-4"):
    return json.dumps({
        "type": "assistant", "timestamp": ts, "sessionId": "s1",
        "message": {"id": msg_id, "model": model,
                    "usage": {"input_tokens": input,
                              "cache_creation_input_tokens": cc,
                              "cache_read_input_tokens": cr,
                              "output_tokens": output}},
    })


def _msg(kind, text, **extra):
    obj = {"type": kind,
           "message": {"content": [{"type": "text", "text": text}]}}
    obj.update(extra)
    return json.dumps(obj)


def _state():
    return {"context": {
        "a": {"project": "p", "parent": "", "work": "session:a",
              "turns": [{"ts": "2026-09-21T10:00:00", "model": "claude-sonnet-4",
                         "context": 1000, "output": 5, "kind": "interactive"}]},
        "b": {"project": "p", "parent": "", "work": "session:b",
              "turns": [{"ts": "2026-09-21T11:00:00", "model": "claude-sonnet-4",
                         "context": 2000, "output": 6, "kind": "interactive"}]},
        "c": {"project": "q", "parent": "", "work": "",
              "turns": [{"ts": "2026-09-21T09:00:00", "model": "claude-fable-5",
                         "context": 500, "output": 1, "kind": "interactive"}]},
    }}


# ---- the ledger write side (claude.scan) --------------------------------------

def test_scan_fills_context_ledger_with_expected_numbers(tmp_path):
    # A synthetic 3-turn transcript: context = input + cache_creation + cache_read.
    _write(tmp_path / "proj" / "sess-abc.jsonl", [
        _turn("m1", "2026-09-21T13:00:00Z", input=10, cc=100, cr=1000, output=5),
        _turn("m2", "2026-09-21T13:01:00Z", input=10, cc=0, cr=2000, output=7),
        _turn("m3", "2026-09-21T13:02:00Z", input=10, cc=0, cr=4000, output=9),
    ])
    state = {}
    claude.scan([tmp_path], state, L(d=13))
    rec = state["context"]["sess-abc"]
    assert rec["project"] == "proj"
    assert [t["context"] for t in rec["turns"]] == [1110, 2010, 4010]
    assert [t["output"] for t in rec["turns"]] == [5, 7, 9]
    assert [t["model"] for t in rec["turns"]] == ["claude-sonnet-4"] * 3
    assert [t["kind"] for t in rec["turns"]] == ["interactive"] * 3


def test_sessions_are_keyed_by_transcript_file_name(tmp_path):
    _write(tmp_path / "proj" / "aaaa.jsonl", [_turn("m1", "2026-09-21T13:00:00Z")])
    _write(tmp_path / "proj" / "bbbb.jsonl", [_turn("m2", "2026-09-21T13:00:00Z")])
    state = {}
    claude.scan([tmp_path], state, L(d=13))
    assert sorted(context.sessions(state)) == ["aaaa", "bbbb"]


def test_context_ledger_keeps_newest_500_turns_and_50_sessions():
    over_turns = claude.CTX_TURNS_KEEP + 2
    state = {"context": {
        # "big" carries the newest last turn so it survives session eviction
        "big": {"project": "p", "turns": [
            {"ts": f"2026-09-23T{i // 60:02d}:{i % 60:02d}:00", "model": "m",
             "context": i, "output": 0, "kind": "interactive"}
            for i in range(over_turns)]},
    }}
    for i in range(claude.CTX_SESSIONS_KEEP + 2):
        state["context"][f"s{i:02d}"] = {"project": "p", "turns": [
            {"ts": f"2026-09-22T{i // 24:02d}:{i % 24:02d}:00", "model": "m",
             "context": 1, "output": 0, "kind": "interactive"}]}
    claude.scan([], state, L(d=13))
    rec = state["context"]["big"]
    assert len(rec["turns"]) == claude.CTX_TURNS_KEEP
    assert rec["turns"][0]["context"] == 2           # the two oldest turns fell off
    assert len(state["context"]) == claude.CTX_SESSIONS_KEEP
    assert "s00" not in state["context"]           # the oldest sessions fell off


def test_subagent_session_links_to_its_parent(tmp_path):
    _write(tmp_path / "proj" / "sess-p.jsonl", [_turn("m1", "2026-09-21T13:00:00Z")])
    _write(tmp_path / "proj" / "sess-p" / "subagents" / "agent-x1.jsonl",
           [_turn("m2", "2026-09-21T13:01:00Z")])
    state = {}
    claude.scan([tmp_path], state, L(d=13))
    assert state["context"]["agent-x1"]["parent"] == "sess-p"
    assert state["context"]["agent-x1"]["parent_confidence"] == "linked"
    rows = {r["session"]: r for r in context.session_rows(state)}
    assert rows["sess-p"]["children"] == ["agent-x1"]
    assert rows["sess-p"]["children_input"] == rows["agent-x1"]["input"]


# ---- the read side ------------------------------------------------------------

def test_session_rows_rollup(tmp_path):
    _write(tmp_path / "proj" / "sess-abc.jsonl", [
        _turn("m1", "2026-09-21T13:00:00Z", input=10, cc=100, cr=1000, output=5),
        _turn("m2", "2026-09-21T13:01:00Z", input=10, cc=0, cr=2000, output=7),
        _turn("m3", "2026-09-21T13:02:00Z", input=10, cc=0, cr=4000, output=9),
    ])
    state = {}
    claude.scan([tmp_path], state, L(d=13))
    rows = context.session_rows(state)
    assert len(rows) == 1
    r = rows[0]
    assert r["session"] == "sess-abc" and r["turns"] == 3
    assert r["context"] == 4010 and r["input"] == 1110 + 2010 + 4010
    assert r["output"] == 21 and r["over_above"] == 0
    assert context.session_rows(state, above=2000)[0]["over_above"] == 2


def test_latest_by_project_picks_the_newest_session(tmp_path):
    state = _state()
    latest = context.latest_by_project(state)
    assert latest["p"] == {"session": "b", "context": 2000,
                           "model": "claude-sonnet-4", "ts": "2026-09-21T11:00:00"}
    assert latest["q"]["session"] == "c"
    out = tmp_path / context.LATEST_NAME
    context.write_latest(out, state)
    side = json.loads(out.read_text(encoding="utf-8"))
    assert {k: v for k, v in side.items() if ":" not in k} == latest


def test_render_marks_soft_and_hard_and_splits_beats():
    def row(session, ctx, kind="interactive", step=""):
        return {"session": session, "project": "p", "parent": "", "work": "",
                "parent_confidence": "", "model": "m", "turns": 2, "context": ctx,
                "input": ctx * 2, "output": 10, "over_above": 0, "kind": kind,
                "step": step, "first_ts": "", "last_ts": "",
                "children": [], "children_input": 0}
    out = context.render([row("s1", 190000), row("s2", 130000), row("s3", 1000),
                          row("b1", 500, kind="loop")])
    assert "OVER HARD" in out and "over soft" in out
    assert "beats: 1k" in out
    assert context.render([]) == ("no context records yet - the ledger fills as "
                                  "transcripts are scanned")


def test_smart_ceilings_need_min_samples():
    turns = [{"ts": "t", "model": "claude-sonnet-4", "context": c,
              "kind": "interactive"} for c in (1000, 2000, 3000)]
    state = {"context": {"s": {"project": "p", "turns": turns}}}
    ceilings = context.smart_ceilings(state)
    # p50 = 2000, x1.5 headroom
    assert ceilings == {("claude-sonnet-4", "interactive"): 3000}
    state["context"]["s"]["turns"] = turns[:2]     # under SMART_MIN_SAMPLES
    assert context.smart_ceilings(state) == {}


def test_fmt_tokens():
    assert context.fmt_tokens(999) == "999"
    assert context.fmt_tokens(187000) == "187k"
    assert context.fmt_tokens(130429026) == "130.4M"
    assert context.fmt_tokens(2 * 10**9) == "2.0B"


def test_tokens_by_work_joins_spawn_records_for_flat_headless_runs():
    """A `claude -p` run's flat transcript self-buckets as session:<own id>; its
    agents.jsonl spawn record's work_id (the directive slug the launcher
    recorded) supplies the chargeback key instead. A transcript that already
    knows its work keeps it - the spawn record only fills a self-bucket."""
    state = {"context": {
        "sess-headless": {"project": "p", "work": "session:sess-headless",
             "turns": [{"ts": "t", "model": "claude-sonnet-4", "context": 7000,
                        "output": 1, "kind": "dispatched"}]},
        "sess-dispatched": {"project": "p", "work": "r-phase-1",
             "turns": [{"ts": "t", "model": "claude-sonnet-4", "context": 5000,
                        "output": 1, "kind": "dispatched"}]},
    }}
    registry = {"sess-headless": {"work_id": "r-phase-1"}}
    out = context.tokens_by_work(state, registry=registry)
    assert out == {"r-phase-1": 12000}
    # a transcript's own non-self work key wins over the spawn record
    registry = {"sess-dispatched": {"work_id": "other-work"}}
    out = context.tokens_by_work(state, registry=registry)
    assert out["r-phase-1"] == 5000 and out["session:sess-headless"] == 7000
    # a subagent's session:<parent> work key is not a self-bucket either
    state["context"]["agent-x1"] = {"project": "p", "parent": "sess-dispatched",
         "work": "session:sess-dispatched",
         "turns": [{"ts": "t", "model": "claude-sonnet-4", "context": 100,
                    "output": 1, "kind": "dispatched"}]}
    out = context.tokens_by_work(
        state, registry={"agent-x1": {"work_id": "smuggled"}})
    assert out["session:sess-dispatched"] == 100 and "smuggled" not in out


# ---- transcript reads for the nudge / resume brief -----------------------------

def test_session_turns_pairs_user_and_assistant_text(tmp_path):
    _write(tmp_path / "s.jsonl", [
        _msg("user", "fix the bug"),
        _msg("assistant", "done"),
        # a tool_result user row carries no text; the open pair stays open
        json.dumps({"type": "user", "message": {"content": [
            {"type": "tool_result", "content": "ok"}]}}),
        _msg("user", "and the test"),
        _msg("assistant", "side", isSidechain=True),   # sidechain rows are skipped
        _msg("assistant", "tested"),
    ])
    assert claude.session_turns(tmp_path / "s.jsonl") == [
        ("fix the bug", "done"), ("and the test", "tested")]
    assert claude.session_turns(tmp_path / "missing.jsonl") == []


def test_session_turns_caps_at_the_limit(tmp_path):
    _write(tmp_path / "s.jsonl", sum(
        [[_msg("user", f"q{i}"), _msg("assistant", f"a{i}")] for i in range(12)],
        []))
    pairs = claude.session_turns(tmp_path / "s.jsonl")
    assert len(pairs) == 10 and pairs[0] == ("q2", "a2") and pairs[-1] == ("q11", "a11")


def test_transcript_context_sums_deduped_usage(tmp_path):
    _write(tmp_path / "s.jsonl", [
        _turn("m1", "2026-09-21T13:00:00Z", input=10, cc=100, cr=1000),
        _turn("m1", "2026-09-21T13:00:00Z", input=10, cc=100, cr=1000),  # dup msg id
        _turn("m2", "2026-09-21T13:01:00Z", input=5, cc=0, cr=500),
        _msg("user", "hi"),
    ])
    assert claude.transcript_context(tmp_path / "s.jsonl") == 1110 + 505
    assert claude.transcript_context(tmp_path / "missing.jsonl") == 0


def test_project_slug():
    assert claude.project_slug("C:\\Github\\AgentFlow") == "C--Github-AgentFlow"
    assert claude.project_slug("/home/u/re agent") == "-home-u-re-agent"


def test_latest_by_project_ignores_subagent_stems_and_sidecar_keys_sessions(tmp_path):
    state = _state()
    state["context"]["agent-zz"] = {
        "project": "p", "parent": "b", "work": "",
        "turns": [{"ts": "2026-09-21T23:00:00", "model": "claude-haiku-4",
                   "context": 99, "output": 1, "kind": "dispatched"}]}
    assert context.latest_by_project(state)["p"]["session"] == "b"
    out = tmp_path / context.LATEST_NAME
    context.write_latest(out, state)
    side = json.loads(out.read_text(encoding="utf-8"))
    assert side["session:a"]["context"] == 1000 and side["session:b"]["context"] == 2000
    assert "session:agent-zz" not in side


def test_write_latest_keeps_window_fields_for_the_same_session(tmp_path):
    """The statusline's window/used_pct/win_ts ride along on the refresh's
    rewrite for the same session, and vanish when the session is gone
    (Context_Hook_Real_Window (1))."""
    import json as _j
    out = tmp_path / context.LATEST_NAME
    context.write_latest(out, _state())
    side = _j.loads(out.read_text())
    side["session:a"]["window"] = 1000000
    side["session:a"]["used_pct"] = 31.0
    side["session:a"]["win_ts"] = "2026-10-04T12:00:00"
    side["p"]["window"] = 999           # project row for session b (newest ts)
    side["p"]["used_pct"] = 9.0
    side["p"]["win_ts"] = "t0"
    out.write_text(_j.dumps(side))
    context.write_latest(out, _state())
    side = _j.loads(out.read_text())
    assert side["session:a"]["window"] == 1000000    # same session: kept
    assert side["session:a"]["used_pct"] == 31.0
    assert "window" not in side["session:b"]         # never had any
    # project row p still names session b -> its fields carried too
    assert side["p"]["window"] == 999
    # a session that leaves the file takes its fields with it
    state = _state()
    state["context"].pop("a")
    side["session:a"]["window"] = 5
    out.write_text(_j.dumps(side))
    context.write_latest(out, state)
    side = _j.loads(out.read_text())
    assert "session:a" not in side                   # gone: nothing to keep
