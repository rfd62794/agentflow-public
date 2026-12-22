import io
import json
import sys

from agentflow_budget import statusline


PAYLOAD = {
    "rate_limits": {
        "five_hour": {"used_percentage": 42, "resets_at": 1738425600},
        "seven_day": {"used_percentage": 61, "resets_at": 1738857600},
    },
    "context_window": {"used_percentage": 31},
    "session_id": "x",
    "model": {"id": "claude-opus-5-5"},
}


def _run(monkeypatch, tmp_path, payload):
    monkeypatch.setattr("sys.stdin", io.StringIO(payload))
    monkeypatch.setenv("AGENTFLOW_STATE_DIR", str(tmp_path / "state"))
    statusline.main()


def _lines(tmp_path):
    p = tmp_path / "state" / "plan-usage.jsonl"
    return p.read_text(encoding="utf-8").splitlines() if p.exists() else []


def test_appends_a_snapshot_and_prints_the_bar(tmp_path, monkeypatch, capsys):
    _run(monkeypatch, tmp_path, json.dumps(PAYLOAD))
    out = capsys.readouterr().out.strip()
    assert "5h 42% →" in out and "7d 61% →" in out and "ctx 31%" in out
    lines = _lines(tmp_path)
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["session_id"] == "x" and entry["model"] == "claude-opus-5-5"
    assert entry["five_hour"] == {"pct": 42, "resets_at": 1738425600}
    assert entry["seven_day"] == {"pct": 61, "resets_at": 1738857600}


def test_appends_only_when_a_window_changes(tmp_path, monkeypatch, capsys):
    _run(monkeypatch, tmp_path, json.dumps(PAYLOAD))
    _run(monkeypatch, tmp_path, json.dumps(PAYLOAD))          # identical: no line
    changed = json.loads(json.dumps(PAYLOAD))
    changed["rate_limits"]["seven_day"]["used_percentage"] = 62
    _run(monkeypatch, tmp_path, json.dumps(changed))
    assert len(_lines(tmp_path)) == 2
    assert json.loads(_lines(tmp_path)[1])["seven_day"]["pct"] == 62


def test_no_rate_limits_prints_ctx_and_writes_nothing(tmp_path, monkeypatch, capsys):
    _run(monkeypatch, tmp_path, json.dumps({"context_window": {"used_percentage": 31}}))
    assert capsys.readouterr().out.strip() == "ctx 31%"
    assert _lines(tmp_path) == []


def test_garbage_stdin_never_raises(tmp_path, monkeypatch, capsys):
    _run(monkeypatch, tmp_path, "this is not json {")
    capsys.readouterr()
    _run(monkeypatch, tmp_path, "")
    _run(monkeypatch, tmp_path, json.dumps([1, 2, 3]))
    _run(monkeypatch, tmp_path, json.dumps({"rate_limits": "nope"}))
    assert _lines(tmp_path) == []


def test_cli_entry_returns_zero(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(PAYLOAD)))
    monkeypatch.setenv("AGENTFLOW_STATE_DIR", str(tmp_path / "state"))
    assert statusline.cli() == 0


def test_bar_shows_each_window_with_its_own_reset(tmp_path, monkeypatch, capsys):
    payload = {
        "rate_limits": {
            "five_hour": {"used_percentage": 57, "resets_at": 1790352000},
            "seven_day": {"used_percentage": 59, "resets_at": 1790424000},
        },
    }
    _run(monkeypatch, tmp_path, json.dumps(payload))
    out = capsys.readouterr().out.strip()
    try:
        # Under -s the captured print below is echoed to the real console
        # stream at fixture teardown; a cp1252 console cannot encode "→".
        sys.__stdout__.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    print(out)
    assert "5h 57% → " in out and "7d 59% → " in out
    fh_reset = out.split("5h 57% → ", 1)[1].split(" · ", 1)[0]
    sd_reset = out.split("7d 59% → ", 1)[1].split(" · ", 1)[0]
    assert fh_reset != sd_reset


def test_bar_with_one_window_shows_only_that_window(tmp_path, monkeypatch, capsys):
    payload = {
        "rate_limits": {
            "seven_day": {"used_percentage": 59, "resets_at": 1790424000},
        },
    }
    _run(monkeypatch, tmp_path, json.dumps(payload))
    out = capsys.readouterr().out.strip()
    assert "7d" in out and "5h" not in out


def test_bar_window_without_reset_has_no_arrow(tmp_path, monkeypatch, capsys):
    payload = {
        "rate_limits": {
            "five_hour": {"used_percentage": 57},
        },
    }
    _run(monkeypatch, tmp_path, json.dumps(payload))
    out = capsys.readouterr().out.strip()
    assert "5h 57%" in out and "→" not in out


def test_bar_shows_max_while_a_boost_is_live(tmp_path, monkeypatch, capsys):
    """The install's power mode rides the bar: power.json is read directly, an
    expired record shows nothing."""
    from datetime import datetime, timedelta
    state = tmp_path / "state"
    state.mkdir()
    until = (datetime.now().astimezone() + timedelta(hours=2)).isoformat()
    (state / "power.json").write_text(json.dumps(
        {"mode": "max", "set_by": "cli", "until": until}), encoding="utf-8")
    _run(monkeypatch, tmp_path, json.dumps({"context_window": {"used_percentage": 31}}))
    out = capsys.readouterr().out.strip()
    assert "MAX" in out and "ctx 31%" in out
    (state / "power.json").write_text(json.dumps(
        {"mode": "max", "set_by": "cli",
         "until": (datetime.now().astimezone() - timedelta(hours=1)).isoformat()}),
        encoding="utf-8")
    _run(monkeypatch, tmp_path, json.dumps({"context_window": {"used_percentage": 31}}))
    assert "MAX" not in capsys.readouterr().out.strip()   # an expired boost is normal


def _ctx_config(tmp_path, monkeypatch, soft=120000, hard=180000):
    """AGENTFLOW_CONFIG with a [context] block, so the bar's thresholds are the
    test's own rather than whatever the install's agentflow.toml says."""
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(f"[context]\nsession_soft = {soft}\nsession_hard = {hard}\n",
                   encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))


def _latest(state_dir, cwd, context):
    """A context-latest.json naming cwd's project slug, as spend.refresh writes."""
    from agentflow_budget import claude
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "context-latest.json").write_text(json.dumps(
        {claude.project_slug(cwd): {"session": "s1", "context": context,
                                    "model": "claude-opus-5-5", "ts": "t"}}),
        encoding="utf-8")


def test_ctx_block_shows_the_ledgers_number_not_the_payloads(tmp_path, monkeypatch, capsys):
    _ctx_config(tmp_path, monkeypatch)
    cwd = str(tmp_path / "proj")
    _latest(tmp_path / "state", cwd, 50000)
    _run(monkeypatch, tmp_path, json.dumps(dict(PAYLOAD, cwd=cwd)))
    out = capsys.readouterr().out
    assert "ctx 50k" in out and "ctx 31%" not in out


def test_ctx_block_colours_past_soft_and_hard(tmp_path, monkeypatch, capsys):
    _ctx_config(tmp_path, monkeypatch)
    cwd = str(tmp_path / "proj")
    for tokens, ansi in ((50000, "ctx 50k"), (150000, "\x1b[33mctx 150k"),
                         (190000, "\x1b[31mctx 190k")):
        _latest(tmp_path / "state", cwd, tokens)
        _run(monkeypatch, tmp_path, json.dumps({"cwd": cwd}))
        assert ansi in capsys.readouterr().out


def test_ctx_block_falls_back_to_the_payload_percentage(tmp_path, monkeypatch, capsys):
    _ctx_config(tmp_path, monkeypatch)
    cwd = str(tmp_path / "proj")
    _latest(tmp_path / "state", str(tmp_path / "other"), 90000)   # a different project
    _run(monkeypatch, tmp_path, json.dumps(dict(PAYLOAD, cwd=cwd)))
    assert "ctx 31%" in capsys.readouterr().out
    (tmp_path / "state" / "context-latest.json").unlink()         # no sidecar at all
    _run(monkeypatch, tmp_path, json.dumps(dict(PAYLOAD, cwd=cwd)))
    assert "ctx 31%" in capsys.readouterr().out


def test_ctx_block_prefers_the_payloads_session_id(tmp_path, monkeypatch, capsys):
    _ctx_config(tmp_path, monkeypatch)
    from agentflow_budget import claude
    cwd = str(tmp_path / "proj")
    (tmp_path / "state").mkdir(parents=True, exist_ok=True)
    (tmp_path / "state" / "context-latest.json").write_text(json.dumps({
        claude.project_slug(cwd): {"session": "other", "context": 150000, "ts": "t2"},
        "session:mine": {"session": "mine", "context": 50000, "ts": "t1"}}),
        encoding="utf-8")
    _run(monkeypatch, tmp_path, json.dumps({"cwd": cwd, "session_id": "mine"}))
    assert "ctx 50k" in capsys.readouterr().out
    _run(monkeypatch, tmp_path, json.dumps({"cwd": cwd, "session_id": "unknown-id"}))
    assert "ctx 150k" in capsys.readouterr().out


def _canary_checkout(tmp_path, monkeypatch):
    root = tmp_path / "checkout"
    root.mkdir()
    (root / "agentflow.toml").write_text(
        '[install]\nname = "leak-canary"\nstate_dir = "' + (tmp_path / "leak").as_posix() + '"\n',
        encoding="utf-8")
    monkeypatch.setattr(statusline, "REPO_ROOT", root)


def test_the_bar_never_reads_the_checkouts_config_under_the_test_default(tmp_path, monkeypatch):
    """Canary (Test_Config_Hermetic): the root conftest points AGENTFLOW_CONFIG at a missing
    file. A set-but-unreadable path is "no config" - the checkout's own agentflow.toml
    (the developer's real install) must not be read in its place."""
    _canary_checkout(tmp_path, monkeypatch)
    monkeypatch.delenv("AGENTFLOW_STATE_DIR", raising=False)
    assert statusline._config() == {}
    assert statusline._state_dir() is None


def test_the_bar_still_falls_back_to_the_checkout_when_the_variable_is_unset(tmp_path, monkeypatch):
    """Outside tests, unset still means the checkout's own file - config.load's rule."""
    _canary_checkout(tmp_path, monkeypatch)
    monkeypatch.delenv("AGENTFLOW_CONFIG", raising=False)
    assert statusline._config()["install"]["name"] == "leak-canary"


def test_statusline_persists_real_window(tmp_path, monkeypatch, capsys):
    """The payload's window lands on the session's own sidecar record
    (Context_Hook_Real_Window (1)) - the nudge can then talk percentages."""
    import json as _j
    state = tmp_path / "state"
    state.mkdir()
    (state / "context-latest.json").write_text(_j.dumps({
        "session:x": {"session": "x", "context": 242000, "model": "m", "ts": "t"},
        "proj": {"session": "y", "context": 100, "model": "m", "ts": "t"}}))
    payload = dict(PAYLOAD, context_window={"used_percentage": 31,
                                            "context_window_size": 1000000})
    _run(monkeypatch, tmp_path, _j.dumps(payload))
    latest = _j.loads((state / "context-latest.json").read_text())
    rec = latest["session:x"]
    assert rec["window"] == 1000000 and rec["used_pct"] == 31.0
    assert rec["win_ts"]                                     # stamped
    assert "window" not in latest["proj"]                    # only the session's row
    # a payload without the size still leaves used_pct for the derive path
    _run(monkeypatch, tmp_path, _j.dumps(PAYLOAD))
    latest = _j.loads((state / "context-latest.json").read_text())
    assert latest["session:x"]["used_pct"] == 31.0


def test_ctx_block_shows_the_pct_when_the_window_is_known(tmp_path, monkeypatch, capsys):
    import json as _j
    from datetime import datetime
    _ctx_config(tmp_path, monkeypatch)
    cwd = str(tmp_path / "proj")
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    from agentflow_budget import claude
    (state / "context-latest.json").write_text(_j.dumps({
        claude.project_slug(cwd): {"session": "s1", "context": 850000,
                                   "model": "m", "ts": "t", "window": 1000000,
                                   "win_ts": datetime.now().astimezone()
                                   .isoformat(timespec="seconds")}}))
    _run(monkeypatch, tmp_path, _j.dumps({"cwd": cwd}))
    assert "ctx 850k 85%" in capsys.readouterr().out          # red at 85% >= 80
    (state / "context-latest.json").write_text(_j.dumps({
        claude.project_slug(cwd): {"session": "s1", "context": 242000,
                                   "model": "m", "ts": "t", "window": 1000000,
                                   "win_ts": datetime.now().astimezone()
                                   .isoformat(timespec="seconds")}}))
    _run(monkeypatch, tmp_path, _j.dumps({"cwd": cwd}))
    out = capsys.readouterr().out
    assert "ctx 242k 24%" in out and "\x1b[3" not in out      # 24%: plain, not yellow
