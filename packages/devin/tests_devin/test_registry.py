from pathlib import Path


def test_sessions_for_filters_by_working_directory(fake_sessions_db):
    from devin_cli_mcp import registry

    fake_sessions_db.add_session("a", r"C:\wt\one", 100)
    fake_sessions_db.add_session("b", r"C:\wt\two", 200)
    found = registry.sessions_for(Path(r"C:\wt\one"))
    assert [s.id for s in found] == ["a"]


def test_sessions_are_newest_activity_first(fake_sessions_db):
    from devin_cli_mcp import registry

    fake_sessions_db.add_session("old", r"C:\wt", 100)
    fake_sessions_db.add_session("new", r"C:\wt", 500)
    assert [s.id for s in registry.sessions_for(Path(r"C:\wt"))] == ["new", "old"]


def test_cost_is_read_from_metadata(fake_sessions_db):
    from devin_cli_mcp import registry

    fake_sessions_db.add_session("a", r"C:\wt", 100, credits=7, acu=1.5)
    session = registry.session("a")
    assert session.credits == 7
    assert session.acu == 1.5


def test_token_rollup_is_read_from_response_dimensions(fake_sessions_db):
    """The token totals beside total_credit_cost in sessions.metadata - the
    fields eval usd_marginal pricing reads."""
    from devin_cli_mcp import registry

    fake_sessions_db.add_session("a", r"C:\wt", 100,
                                 tokens={"input_tokens": 15_423_792,
                                         "output_tokens": 1_221_867,
                                         "cached_input_tokens": 381_031_500,
                                         "agent_messages": 3281})
    session = registry.session("a")
    assert session.input_tokens == 15_423_792
    assert session.output_tokens == 1_221_867
    assert session.cached_input_tokens == 381_031_500
    fake_sessions_db.add_session("b", r"C:\wt\two", 200)
    found = registry.sessions_for(Path(r"C:\wt"))
    assert [s.input_tokens for s in found] == [15_423_792]


def test_a_session_without_the_rollup_reads_zero_tokens(fake_sessions_db):
    from devin_cli_mcp import registry

    fake_sessions_db.add_session("a", r"C:\wt", 100)
    session = registry.session("a")
    assert (session.input_tokens, session.output_tokens,
            session.cached_input_tokens) == (0.0, 0.0, 0.0)


def test_a_session_with_unreadable_metadata_still_loads(fake_sessions_db):
    from devin_cli_mcp import registry
    import sqlite3

    fake_sessions_db.add_session("a", r"C:\wt", 100)
    con = sqlite3.connect(fake_sessions_db.path)
    con.execute("UPDATE sessions SET metadata = '{bad' WHERE id = 'a'")
    con.commit()
    con.close()
    session = registry.session("a")
    assert session.credits == 0.0


def test_refusals_carry_the_exact_refused_command(fake_sessions_db):
    from devin_cli_mcp import registry

    fake_sessions_db.add_session("a", r"C:\wt", 100)
    fake_sessions_db.add_refusal("a", 10, "for p in /c/Python314/python; do $p -V; done")
    found = registry.refusals("a")
    assert len(found) == 1
    assert "for p in" in found[0].command
    assert "Rejected" in found[0].reason


def test_no_refusals_on_a_clean_session(fake_sessions_db):
    from devin_cli_mcp import registry

    fake_sessions_db.add_session("a", r"C:\wt", 100)
    fake_sessions_db.add_turn("a", 1, {"role": "assistant", "content": "all good"})
    assert registry.refusals("a") == []


def test_turn_count_counts_nodes(fake_sessions_db):
    from devin_cli_mcp import registry

    fake_sessions_db.add_session("a", r"C:\wt", 100)
    fake_sessions_db.add_turn("a", 1, {"role": "assistant", "content": "x"})
    fake_sessions_db.add_turn("a", 2, {"role": "assistant", "content": "y"})
    assert registry.turn_count("a") == 2


def test_a_missing_database_yields_nothing_rather_than_raising(tmp_path, monkeypatch):
    import importlib

    monkeypatch.setenv("DH_SESSIONS_DB", str(tmp_path / "nope.db"))
    from devin_cli_mcp import config, registry

    importlib.reload(config)
    importlib.reload(registry)
    assert registry.sessions_for(tmp_path) == []
    assert registry.session("a") is None


def test_a_refused_write_is_described_not_reported_as_unknown(fake_sessions_db):
    """Observed on a real run: 4 of 5 refusals were `write` calls carrying
    file_path, not exec calls carrying command. An extractor that only reads
    arguments.command reports those as unknown, and a recovery nudge built from
    them tells the agent nothing."""
    from devin_cli_mcp import registry

    fake_sessions_db.add_session("a", r"C:\wt", 100)
    fake_sessions_db.add_write_refusal("a", 10, r"C:\Users\x\AppData\Local\Temp\helper.py")
    found = registry.refusals("a")
    assert len(found) == 1
    assert found[0].tool == "write"
    assert "helper.py" in (found[0].target or "")
    assert "helper.py" in found[0].describe()


def test_a_refused_exec_still_carries_its_command(fake_sessions_db):
    from devin_cli_mcp import registry

    fake_sessions_db.add_session("a", r"C:\wt", 100)
    fake_sessions_db.add_refusal("a", 10, "rm scripts/_helper.py")
    found = registry.refusals("a")
    assert found[0].tool == "exec"
    assert found[0].command == "rm scripts/_helper.py"
    assert "rm scripts/_helper.py" in found[0].describe()


def test_describe_never_returns_an_empty_string(fake_sessions_db):
    """detect and recover both put describe() in front of a human; it must always
    say something, even for a tool shape we have never seen."""
    from devin_cli_mcp import registry

    failure = registry.ToolFailure(tool_call_id="i", reason="Rejected", command=None)
    assert failure.describe().strip()


def _record(tmp_path, **over):
    from devin_cli_mcp import runs

    fields = dict(session_id="s1", repo="R", directive="D.md", worktree=str(tmp_path),
                  branch="b", model=None, pid=1, started="s", state="refused",
                  last_activity="s")
    fields.update(over)
    return runs.RunRecord(**fields)


def test_refused_for_returns_one_line_per_refusal(tmp_path, monkeypatch):
    from devin_cli_mcp import registry, runs

    seen = []
    monkeypatch.setattr(runs, "for_directive", lambda repo, directive: _record(tmp_path))
    monkeypatch.setattr(registry, "refusals", lambda sid: seen.append(sid) or [
        registry.ToolFailure(tool_call_id="i", reason="Rejected",
                             command="uv pip install x", tool="exec"),
        registry.ToolFailure(tool_call_id="j", reason="Rejected",
                             command=None, tool="write", target=r"C:\t\helper.py"),
    ])
    assert registry.refused_for("R", "D.md") == [
        "exec uv pip install x: Rejected",
        r"write C:\t\helper.py: Rejected",
    ]
    assert seen == ["s1"]     # refusals are read from the record's own session


def test_refused_for_is_empty_without_a_run_record(monkeypatch):
    from devin_cli_mcp import registry, runs

    monkeypatch.setattr(runs, "for_directive", lambda repo, directive: None)
    assert registry.refused_for("R", "D.md") == []


def test_refused_for_is_empty_when_the_run_store_raises(monkeypatch):
    from devin_cli_mcp import registry, runs

    def boom(repo, directive):
        raise RuntimeError("runs dir unreadable")

    monkeypatch.setattr(runs, "for_directive", boom)
    assert registry.refused_for("R", "D.md") == []


def test_refused_for_trims_a_long_reason(tmp_path, monkeypatch):
    from devin_cli_mcp import registry, runs

    monkeypatch.setattr(runs, "for_directive", lambda repo, directive: _record(tmp_path))
    monkeypatch.setattr(registry, "refusals", lambda sid: [
        registry.ToolFailure(tool_call_id="i", reason="R" * 200,
                             command="rm x", tool="exec"),
    ])
    assert registry.refused_for("R", "D.md") == [f"exec rm x: {'R' * 120}"]


def test_refusal_lines_renders_one_line_per_refusal(fake_sessions_db):
    from devin_cli_mcp import registry

    fake_sessions_db.add_session("a", r"C:\wt", 100)
    fake_sessions_db.add_refusal("a", 10, "git log --oneline && git branch -a")
    assert registry.refusal_lines("a") == [
        "exec git log --oneline && git branch -a: Rejected"]


def test_refusal_lines_never_raises(monkeypatch):
    from devin_cli_mcp import registry

    def boom(session_id):
        raise RuntimeError("sessions.db unreadable")

    monkeypatch.setattr(registry, "refusals", boom)
    assert registry.refusal_lines("x") == []
