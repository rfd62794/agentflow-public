"""Cloud_Status_Hold_Counter_Directive: the hold/refusal ledger and the
consecutive-hold suffix on `agentflow cloud status`, over a tmp state_dir."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from agentflow_loop import ledgers
from agentflow_loop.cloud_agents import holds

T0 = datetime(2026, 12, 4, 22, 0, 0).astimezone()


def _settings(tmp_path):
    return SimpleNamespace(state_dir=tmp_path / "state")


def _at(minutes):
    return T0 + timedelta(minutes=minutes)


def test_hold_hold_allow_counts_two_then_resets(tmp_path):
    s = _settings(tmp_path)
    holds.record(s, "claude", "hold", "claude cloud mode off", now=_at(0))
    holds.record(s, "claude", "hold", "claude cloud mode off", now=_at(5))
    count, since = holds.streak(s, "claude")
    assert count == 2 and since == _at(0).isoformat(timespec="seconds")
    utc = _at(0).astimezone(UTC).strftime("%Y-%m-%dT%H:%MZ")
    assert holds.suffix(s, "claude") == f" (2 consecutive since {utc})"
    holds.clear(s, "claude", now=_at(10))
    assert holds.streak(s, "claude") == (0, None)
    assert holds.suffix(s, "claude") == ""
    # a new hold after the allow starts a fresh streak
    holds.record(s, "claude", "hold", "claude cloud mode off", now=_at(15))
    assert holds.streak(s, "claude")[0] == 1


def test_refused_launch_extends_the_streak(tmp_path):
    s = _settings(tmp_path)
    holds.record(s, "devin", "hold", "kill file present", now=_at(0))
    holds.record(s, "devin", "refused", "cloud launch failed: quota", now=_at(1))
    assert holds.streak(s, "devin")[0] == 2


def test_allow_is_never_a_ledger_row_and_providers_are_separate(tmp_path):
    s = _settings(tmp_path)
    assert holds.record(s, "devin", "allow", "") is None
    holds.record(s, "devin", "hold", "devin live 2/2", now=_at(0))
    assert holds.streak(s, "claude") == (0, None)
    holds.clear(s, "claude", now=_at(1))          # no claude streak: no write
    assert not (tmp_path / "state" / holds.CLEAR_FILE).exists()
    rows, bad = ledgers.read(s.state_dir, holds.LEDGER)
    assert bad == 0 and [r["verdict"] for r in rows] == ["hold"]
    assert rows[0]["provider"] == "devin" and rows[0]["reason"] == "devin live 2/2"
    assert rows[0]["v"] == 1


def test_ledger_is_registered_with_rotation():
    entry = ledgers.ledger(holds.LEDGER)
    assert entry.relpath == holds.RELPATH
    assert entry.retention_days == 30
    assert 0 < entry.max_bytes < ledgers.SIZE_WARN


def test_no_state_dir_and_unreadable_clear_file_never_raise(tmp_path):
    none = SimpleNamespace(state_dir=None)
    assert holds.record(none, "devin", "hold", "x") is None
    assert holds.streak(none, "devin") == (0, None)
    holds.clear(none, "devin")
    s = _settings(tmp_path)
    holds.record(s, "devin", "hold", "x", now=_at(0))
    clear = tmp_path / "state" / holds.CLEAR_FILE
    clear.write_text("{not json", encoding="utf-8")
    assert holds.streak(s, "devin")[0] == 1
    holds.clear(s, "devin", now=_at(1))
    assert json.loads(clear.read_text(encoding="utf-8"))["devin"]
    assert holds.streak(s, "devin") == (0, None)


def test_cloud_status_appends_the_streak_to_the_hold_line(tmp_path, monkeypatch, capsys):
    from agentflow_loop.cli_commands import cloud
    from agentflow_loop.cloud_agents import lane
    toml = tmp_path / "agentflow.toml"
    toml.write_text("[cloud_agents]\nenabled = true\n", encoding="utf-8")
    settings = SimpleNamespace(state_dir=tmp_path / "state",
                               dispatch_logs=tmp_path / "logs", source=toml,
                               name="test", protected=frozenset())
    monkeypatch.setattr("agentflow_loop.cli_commands._shared.load_settings",
                        lambda: settings)
    monkeypatch.setattr(lane, "evaluate", lambda provider, cfg, seams: lane.Verdict(
        allow=provider == "devin", dry_run=False,
        reasons=() if provider == "devin" else ("claude cloud mode off",)))
    monkeypatch.setattr("agentflow_loop.cloud_agents.pulse_line.line",
                        lambda *_a, **_k: "cloud: test")
    assert cloud.dispatch(SimpleNamespace(cloud_cmd="status")) == 0
    assert cloud.dispatch(SimpleNamespace(cloud_cmd="status")) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "cloud: test"
    hold_lines = [line for line in out if line.startswith("claude: hold")]
    assert hold_lines[0].startswith("claude: hold (1 consecutive since ")
    assert hold_lines[1].startswith("claude: hold (2 consecutive since ")
    assert "  claude cloud mode off" in out
    assert "devin: allow" in out


def test_dispatch_launch_note_refusal_records_and_never_raises(tmp_path, monkeypatch):
    from agentflow_loop.cloud_agents import dispatch_launch
    s = _settings(tmp_path)
    dispatch_launch.note_refusal(s, "cloud launch failed: boom")
    rows, _ = ledgers.read(s.state_dir, holds.LEDGER)
    assert rows[-1]["verdict"] == "refused" and rows[-1]["provider"] == "devin"

    def _boom(*_a, **_k):
        raise RuntimeError("disk gone")
    monkeypatch.setattr(ledgers, "append", _boom)
    dispatch_launch.note_refusal(s, "x")          # swallowed


def test_refused_then_allow_resets_and_same_second_refusal_counts(tmp_path):
    s = _settings(tmp_path)
    holds.record(s, "devin", "refused", "admission refused: kill file", now=_at(0))
    holds.clear(s, "devin", now=_at(1))
    assert holds.streak(s, "devin") == (0, None)
    holds.record(s, "devin", "refused", "again", now=_at(1))   # same second as the clear
    assert holds.streak(s, "devin")[0] == 1


# --- Cloud_Status_Streak_Clear_Directive ------------------------------------

def _status_env(tmp_path, monkeypatch, allow):
    from agentflow_loop.cloud_agents import lane
    toml = tmp_path / "agentflow.toml"
    toml.write_text("[cloud_agents]\nenabled = true\n", encoding="utf-8")
    settings = SimpleNamespace(state_dir=tmp_path / "state",
                               dispatch_logs=tmp_path / "logs", source=toml,
                               name="test", protected=frozenset())
    monkeypatch.setattr("agentflow_loop.cli_commands._shared.load_settings",
                        lambda: settings)
    monkeypatch.setattr(lane, "evaluate", lambda provider, cfg, seams: lane.Verdict(
        allow=allow(provider), dry_run=False,
        reasons=() if allow(provider) else ("held",)))
    monkeypatch.setattr("agentflow_loop.cloud_agents.pulse_line.line",
                        lambda *_a, **_k: "cloud: test")
    return settings


def test_status_allow_keeps_a_refusal_streak_and_shows_it(tmp_path, monkeypatch, capsys):
    from agentflow_loop.cli_commands import cloud
    s = _status_env(tmp_path, monkeypatch, lambda p: True)
    holds.record(s, "devin", "refused", "cloud launch failed: HTTP 500", now=_at(0))
    holds.record(s, "devin", "refused", "no canonical remote for x", now=_at(1))
    assert cloud.dispatch(SimpleNamespace(cloud_cmd="status")) == 0
    assert cloud.dispatch(SimpleNamespace(cloud_cmd="status")) == 0
    assert holds.streak(s, "devin")[0] == 2               # looking cleared nothing
    out = capsys.readouterr().out.splitlines()
    devin = [line for line in out if line.startswith("devin: allow")]
    assert len(devin) == 2 and all("(2 consecutive since " in d for d in devin)
    assert "  last refused: no canonical remote for x" in out
    assert "claude: allow" in out                         # no claude streak: bare
    holds.record(s, "devin", "refused", "cloud launch failed: again", now=_at(2))
    assert holds.streak(s, "devin")[0] == 3


def test_status_allow_still_ends_a_hold_only_streak(tmp_path, monkeypatch, capsys):
    from agentflow_loop.cli_commands import cloud
    state = {"allow": False}
    s = _status_env(tmp_path, monkeypatch, lambda p: state["allow"])
    cloud.dispatch(SimpleNamespace(cloud_cmd="status"))
    cloud.dispatch(SimpleNamespace(cloud_cmd="status"))
    assert holds.streak(s, "claude")[0] == 2
    state["allow"] = True
    cloud.dispatch(SimpleNamespace(cloud_cmd="status"))
    assert holds.streak(s, "claude") == (0, None)
    assert holds.streak(s, "devin") == (0, None)
    assert "devin: allow" in capsys.readouterr().out.splitlines()


def test_clear_holds_ignores_a_mixed_streak_but_a_launch_clears_it(tmp_path):
    s = _settings(tmp_path)
    holds.record(s, "devin", "hold", "kill file present", now=_at(0))
    holds.record(s, "devin", "refused", "cloud launch failed: quota", now=_at(1))
    holds.clear_holds(s, "devin", now=_at(2))
    assert holds.streak(s, "devin")[0] == 2
    holds.clear(s, "devin", now=_at(3))                   # a session started
    assert holds.streak(s, "devin") == (0, None)


def test_refusal_before_a_clear_in_the_same_second_is_cleared(tmp_path):
    s = _settings(tmp_path)
    holds.record(s, "devin", "refused", "cloud launch failed: a", now=_at(0))
    holds.record(s, "devin", "refused", "cloud launch failed: b", now=_at(1))
    holds.clear(s, "devin", now=_at(1))                   # same second, after b
    assert holds.streak(s, "devin") == (0, None)
    holds.record(s, "devin", "refused", "after", now=_at(1))   # same second, after
    assert holds.streak(s, "devin") == (1, _at(1).isoformat(timespec="seconds"))
    mark = json.loads((tmp_path / "state" / holds.CLEAR_FILE).read_text(encoding="utf-8"))
    assert mark["devin"] == {"ts": _at(1).isoformat(timespec="seconds"), "seen": 1}


def test_a_1358_string_mark_still_reads(tmp_path):
    s = _settings(tmp_path)
    holds.record(s, "devin", "hold", "x", now=_at(0))
    holds.record(s, "devin", "hold", "y", now=_at(2))
    clear = tmp_path / "state" / holds.CLEAR_FILE
    clear.write_text(json.dumps({"devin": _at(1).isoformat(timespec="seconds")}),
                     encoding="utf-8")
    assert holds.streak(s, "devin")[0] == 1
