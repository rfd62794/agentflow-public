import json

import pytest


@pytest.fixture
def runs_dir(tmp_path, monkeypatch):
    import importlib

    monkeypatch.setenv("DH_RUNS_DIR", str(tmp_path / "runs"))
    from devin_cli_mcp import config, runs

    importlib.reload(config)
    importlib.reload(runs)
    return tmp_path / "runs"


def _record(**over):
    from devin_cli_mcp import runs

    fields = dict(
        session_id="fixed-spoonbill", repo="PhantomArbiter", directive="Thing.md",
        worktree=r"C:\wt", branch="directive/thing", model="swe-2-high", pid=7388,
        started="2026-09-19T18:50:30", state="running",
        last_activity="2026-09-19T18:51:00", turns=3, resumes=0,
    )
    fields.update(over)
    return runs.RunRecord(**fields)


def test_save_then_load_round_trips(runs_dir):
    from devin_cli_mcp import runs

    runs.save(_record())
    loaded = runs.load("fixed-spoonbill")
    assert loaded.repo == "PhantomArbiter"
    assert loaded.pid == 7388
    assert loaded.verification is None


def test_save_is_atomic_and_leaves_no_temp_files(runs_dir):
    from devin_cli_mcp import runs

    runs.save(_record())
    assert [p.name for p in runs_dir.iterdir()] == ["fixed-spoonbill.json"]


def test_a_partial_write_is_never_visible(runs_dir, monkeypatch):
    from devin_cli_mcp import runs

    runs.save(_record())
    original = runs_dir / "fixed-spoonbill.json"
    payload = json.loads(original.read_text(encoding="utf-8"))
    assert payload["session_id"] == "fixed-spoonbill"


def test_a_record_written_before_refusals_seen_still_loads(runs_dir):
    """Run files from before refusals_seen existed have no such key; the
    dataclass default must cover them."""
    from devin_cli_mcp import runs

    data = _record().to_dict()
    del data["refusals_seen"]
    assert runs.RunRecord.from_dict(data).refusals_seen == 0


def test_a_record_written_before_late_binding_still_loads(runs_dir):
    """Run files from before late session binding existed have neither key;
    the dataclass defaults must cover them."""
    from devin_cli_mcp import runs

    data = _record().to_dict()
    del data["pre_launch_sessions"]
    del data["slug"]
    loaded = runs.RunRecord.from_dict(data)
    assert loaded.pre_launch_sessions == []
    assert loaded.slug == ""


def test_a_record_written_before_agent_id_still_loads(runs_dir):
    """Run files from before the queue-minted join key existed have no such
    key; the dataclass default must cover them."""
    from devin_cli_mcp import runs

    data = _record().to_dict()
    del data["agent_id"]
    assert runs.RunRecord.from_dict(data).agent_id is None


def test_the_agent_id_round_trips(runs_dir):
    """service._dispatch stores the run's spawn_env ulid so silver's
    agent_id -> RunRecord -> session_id join resolves by key, not time."""
    from devin_cli_mcp import runs

    runs.save(_record(agent_id="01TESTULID"))
    assert runs.load("fixed-spoonbill").agent_id == "01TESTULID"


def test_rename_rekeys_the_run_file(runs_dir):
    """A record saved under its provisional slug is re-keyed under the real
    session id, leaving exactly one file per run."""
    from devin_cli_mcp import runs

    record = _record(session_id="r-d", slug="r-d")
    runs.save(record)
    record.session_id = "real-session"
    runs.rename("r-d", record)
    assert runs.load("r-d") is None
    assert runs.load("real-session").session_id == "real-session"


def test_load_returns_none_for_an_unknown_session(runs_dir):
    from devin_cli_mcp import runs

    assert runs.load("nope") is None


def test_a_corrupt_record_is_skipped_not_fatal(runs_dir):
    from devin_cli_mcp import runs

    runs.save(_record())
    (runs_dir / "broken.json").write_text("{not json", encoding="utf-8")
    assert [r.session_id for r in runs.all_records()] == ["fixed-spoonbill"]


def test_for_directive_returns_the_most_recent_run(runs_dir):
    from devin_cli_mcp import runs

    runs.save(_record(session_id="old", started="2026-09-19T10:00:00"))
    runs.save(_record(session_id="new", started="2026-09-19T12:00:00"))
    assert runs.for_directive("PhantomArbiter", "Thing.md").session_id == "new"


def test_an_unknown_state_is_rejected(runs_dir):
    from devin_cli_mcp import runs

    with pytest.raises(ValueError):
        runs.save(_record(state="vibes"))


def test_a_run_that_died_holding_work_round_trips(runs_dir):
    """work_uncommitted: the process is gone but the worktree holds finished work;
    the record names the files so they are never invisible."""
    from devin_cli_mcp import runs

    runs.save(
        _record(
            state="work_uncommitted",
            uncommitted=["docs/superpowers/reports/analysis.md", "src/new.py"],
        )
    )
    loaded = runs.load("fixed-spoonbill")
    assert loaded.state == "work_uncommitted"
    assert loaded.uncommitted == ["docs/superpowers/reports/analysis.md", "src/new.py"]
