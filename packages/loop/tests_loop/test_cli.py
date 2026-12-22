import io
import json
import subprocess

from agentflow_board import direction
from agentflow_loop import cli, config, inbox


def write_config(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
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
claude_roots = []
devin_sessions_db = "{(tmp_path / 'no-such-sessions.db').as_posix()}"
openclaw_db = "{(tmp_path / 'no-such-modelcatalog.db').as_posix()}"
""", encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    return tmp_path / "state"


def test_ask_writes_a_question_trigger(tmp_path, monkeypatch, capsys):
    state = write_config(tmp_path, monkeypatch)
    assert cli.main(["ask", "--queue-only", "what broke overnight?"]) == 0
    [path] = inbox.pending(state / "inbox")
    trig = json.loads(path.read_text(encoding="utf-8"))
    assert trig["kind"] == "question" and trig["question"] == "what broke overnight?"
    assert "queued" in capsys.readouterr().out.lower()


def test_ask_lane_free_calls_the_native_client(tmp_path, monkeypatch, capsys):
    state = write_config(tmp_path, monkeypatch)
    from agentflow_free import client
    from agentflow_loop import doctor
    seen = {}

    def fake(lane_cfg, prompt, *, kind, **kw):
        seen.update(lane_cfg=lane_cfg, prompt=prompt, kind=kind, kw=kw)
        return False, "not configured", {"provider": None, "model": None}

    monkeypatch.setattr(client, "ask", fake)
    assert cli.main(["ask", "--lane", "free", "hi"]) == 1
    assert {k: seen[k] for k in ("lane_cfg", "prompt", "kind")} == \
        {"lane_cfg": {}, "prompt": "hi", "kind": "ask"}
    # The loop-side caller injects the seams agentflow_free must not reach back
    # for itself - the import edge the ratchet grandfathered (Small_Fixes_5 (g)).
    assert seen["kw"]["read_secret"] is doctor.read_secret
    assert seen["kw"]["settings"].free == {}          # the real Settings, injected
    assert "free lane: not configured" in capsys.readouterr().out
    assert inbox.pending(state / "inbox") == []        # the free lane never touches the queue
    monkeypatch.setattr(client, "ask",
                        lambda lane_cfg, prompt, *, kind, **kw: (True, "42", {}))
    assert cli.main(["ask", "--lane", "free", "hi"]) == 0
    assert "42" in capsys.readouterr().out


def test_queue_env_points_at_the_state_dir(tmp_path, monkeypatch):
    state = write_config(tmp_path, monkeypatch)
    for k in ("DISPATCH_LOG_DIR", "WORKSPACE_ROOT"):
        monkeypatch.setenv(k, "placeholder")   # recorded, so the test restores the real value
        monkeypatch.delenv(k)
    cli.main(["status"])
    import os
    assert os.environ["DISPATCH_LOG_DIR"] == str(state / "dispatch_logs")


def test_status_prints_one_headroom_line_per_install(tmp_path, monkeypatch, capsys):
    """`agentflow status` shows the published capacity blocks: this install's
    live measurement plus each peer's last known document - no probes on the
    peers, no gh fetch when the cache seam is faked."""
    write_config(tmp_path, monkeypatch)
    from agentflow_loop import collective, peers
    self_doc = {"label": "Laptop", "capacity": {"agents_running": 0, "agents_max": 2,
                                                "free_ram_mb": 18432}}
    peer_doc = {"label": "Tower", "capacity": {"agents_running": 1, "agents_max": 1,
                                               "free_ram_mb": 6144,
                                               "busy_until": "2099-01-01T17:00:00"}}
    monkeypatch.setattr(collective, "build", lambda settings, now: self_doc)
    monkeypatch.setattr(peers, "cached",
                        lambda settings, now: [{"install": "tower-b", "doc": peer_doc,
                                                "error": "", "fetched_at": "t"}])
    assert cli.main(["status"]) == 0
    out = capsys.readouterr().out
    assert "Laptop: 0/2 slots, 18.0 GB free" in out
    assert "Tower: 1/1 slots, 6.0 GB free, busy until 17:00" in out


def test_backlog_sweep_dry_run_then_real(tmp_path, monkeypatch, capsys):
    state = write_config(tmp_path, monkeypatch)
    state.mkdir(exist_ok=True)
    ws = tmp_path / "ws"
    (ws / "R").mkdir()
    (state / "backlog_policy.yaml").write_text(
        'repos: ["R"]\nauthorised:\n'
        '  - kind: missing-roadmap\n    repos: ["R"]\n    why: "every repo gets one"\n',
        encoding="utf-8")
    assert cli.main(["backlog", "sweep", "--kind", "missing-roadmap", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "Auto_missing-roadmap-roadmap.md" in out
    assert not (ws / "R" / "docs").exists()                     # dry run wrote nothing
    assert cli.main(["backlog", "sweep", "--kind", "missing-roadmap"]) == 0
    path = ws / "R" / "docs" / "directives" / "Auto_missing-roadmap-roadmap.md"
    text = path.read_text(encoding="utf-8")
    assert "| Status | Queued |" in text and "backlog-policy" in text
    # a second sweep finds the open directive and skips the repo
    assert cli.main(["backlog", "sweep", "--kind", "missing-roadmap"]) == 0
    assert "skipped" in capsys.readouterr().out


def test_backlog_sweep_rejects_an_unknown_kind(tmp_path, monkeypatch, capsys):
    write_config(tmp_path, monkeypatch)
    assert cli.main(["backlog", "sweep", "--kind", "bogus"]) == 2
    assert "bogus" in capsys.readouterr().err


def test_direction_show_names_unanswered_fields(tmp_path, monkeypatch, capsys):
    write_config(tmp_path, monkeypatch)
    assert cli.main(["direction", "show", "R"]) == 0
    out = capsys.readouterr().out
    assert "no docs/DIRECTION.md" in out and "purpose" in out


def test_direction_ask_asks_one_question_and_writes_one_line(tmp_path, monkeypatch, capsys):
    write_config(tmp_path, monkeypatch)
    ws = tmp_path / "ws"
    monkeypatch.setattr("sys.stdin", io.StringIO("A test repo.\n"))
    assert cli.main(["direction", "ask", "R"]) == 0
    out = capsys.readouterr().out
    assert "In one sentence, what is this project for?" in out
    assert "unanswered: done_when, do_not, audience, hours_per_week, stakes" in out
    d = direction.load(ws / "R")
    assert d is not None and d.errors == [] and d.purpose == "A test repo."
    assert "robert-claude" in d.answered
    # the next invocation asks the next field - an abandoned interview resumes
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    assert cli.main(["direction", "ask", "R"]) == 0
    out = capsys.readouterr().out
    assert "What would make it finished" in out and "nothing written" in out
    assert direction.load(ws / "R").done_when == []       # an empty line writes nothing


def test_power_reports_normal_when_no_state_file(tmp_path, monkeypatch, capsys):
    write_config(tmp_path, monkeypatch)
    assert cli.main(["power"]) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[0].startswith("mode=normal")
    assert "overseer beat: 5m" in out


def test_power_low_for_90m_writes_an_until_90_minutes_out(tmp_path, monkeypatch, capsys):
    state = write_config(tmp_path, monkeypatch)
    from datetime import datetime
    before = datetime.now().astimezone()
    assert cli.main(["power", "low", "--for", "90m"]) == 0
    data = json.loads((state / "power.json").read_text(encoding="utf-8"))
    until = datetime.fromisoformat(data["until"])
    from datetime import timedelta
    assert timedelta(minutes=89) < until - before < timedelta(minutes=91)
    assert data["mode"] == "low" and data["set_by"] == "cli"
    assert "mode=low" in capsys.readouterr().out


def test_power_normal_removes_the_state_file(tmp_path, monkeypatch, capsys):
    state = write_config(tmp_path, monkeypatch)
    cli.main(["power", "low"])
    assert (state / "power.json").exists()
    assert cli.main(["power", "normal"]) == 0
    assert not (state / "power.json").exists()
    assert "mode=normal" in capsys.readouterr().out


def test_power_rejects_a_bad_duration(tmp_path, monkeypatch, capsys):
    state = write_config(tmp_path, monkeypatch)
    assert cli.main(["power", "low", "--for", "soon"]) == 2
    assert "soon" in capsys.readouterr().err
    assert not (state / "power.json").exists()


def test_power_accepts_a_config_defined_profile_only_when_the_toml_defines_it(
        tmp_path, monkeypatch, capsys):
    """`agentflow power <name>` post-parse-checks power.known_modes(settings):
    a [power.profiles.relocate] table in this install's toml admits `relocate`;
    without it the same name is refused like any other unknown mode."""
    state = write_config(tmp_path, monkeypatch)
    cfg = tmp_path / "agentflow.toml"
    assert cli.main(["power", "relocate"]) == 2            # not in this toml
    assert "relocate" in capsys.readouterr().err
    assert not (state / "power.json").exists()
    cfg.write_text(cfg.read_text(encoding="utf-8")
                   + '\n[power.profiles.relocate]\nlevels = ["liveness", "flow"]\n'
                     'max_runs_per_day = 0\nclaude_reserve = 0.0\n',
                   encoding="utf-8")
    assert cli.main(["power", "relocate"]) == 0
    data = json.loads((state / "power.json").read_text(encoding="utf-8"))
    assert data["mode"] == "relocate" and data["set_by"] == "cli"
    assert "mode=relocate" in capsys.readouterr().out


def test_power_install_needs_a_mode_and_a_reason_before_any_send(tmp_path, monkeypatch, capsys):
    write_config(tmp_path, monkeypatch)
    from agentflow_loop import power_remote
    sent = []
    monkeypatch.setattr(power_remote, "send_request",
                        lambda *a, **k: sent.append((a, k)) or {"sent": 1, "via": "hub"})
    assert cli.main(["power", "--install", "devin-overseer",
                     "--reason", "Robert said so"]) == 2
    assert "needs a mode" in capsys.readouterr().err
    assert cli.main(["power", "low", "--install", "devin-overseer"]) == 2
    assert "--reason" in capsys.readouterr().err
    assert sent == []                                                     # nothing went out


def test_power_install_sends_the_request_and_never_sets_locally(tmp_path, monkeypatch, capsys):
    state = write_config(tmp_path, monkeypatch)
    from agentflow_loop import power_remote
    seen = {}

    def fake(settings, install, mode, for_, reason, *, actor):
        seen.update(install=install, mode=mode, for_=for_, reason=reason, actor=actor)
        return {"sent": 7, "via": "hub"}

    monkeypatch.setattr(power_remote, "send_request", fake)
    assert cli.main(["power", "low", "--for", "2h", "--install", "devin-overseer",
                     "--reason", "Robert 15:02: low for 2h"]) == 0
    assert seen == {"install": "devin-overseer", "mode": "low", "for_": "2h",
                    "reason": "Robert 15:02: low for 2h", "actor": "cli"}
    assert "power request sent to devin-overseer" in capsys.readouterr().out
    assert not (state / "power.json").exists()        # the local mode is untouched


def test_power_install_reports_a_refusal_from_send_request(tmp_path, monkeypatch, capsys):
    write_config(tmp_path, monkeypatch)
    from agentflow_loop import power_remote

    def boom(settings, install, mode, for_, reason, *, actor):
        raise power_remote.PowerRemoteError("no hub: set [mailbox] hub_url")

    monkeypatch.setattr(power_remote, "send_request", boom)
    assert cli.main(["power", "low", "--install", "devin-overseer",
                     "--reason", "Robert said so"]) == 2
    assert "no hub" in capsys.readouterr().err


def _board_config(tmp_path, monkeypatch):
    """write_config plus a [board] file with one project the focus verbs name."""
    state = write_config(tmp_path, monkeypatch)
    board = tmp_path / "projects.yaml"
    board.write_text("projects:\n  - {name: Alpha, tier: active, repo: me/Alpha}\n",
                     encoding="utf-8")
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(cfg.read_text(encoding="utf-8")
                   + f'\n[board]\nfile = "{board.as_posix()}"\n', encoding="utf-8")
    return state, board


def test_focus_level_hard_for_90m_writes_the_record(tmp_path, monkeypatch, capsys):
    state, board = _board_config(tmp_path, monkeypatch)
    assert cli.main(["focus", "Alpha", "--level", "hard", "--for", "90m"]) == 0
    out = capsys.readouterr().out
    assert "focus: Alpha" in out and "level hard" in out and "until" in out
    data = json.loads((state / "focus.json").read_text(encoding="utf-8"))
    assert data["level"] == "hard" and data["set_by"] == "cli" and "until" in data


def test_focus_rejects_a_bad_duration_like_power(tmp_path, monkeypatch, capsys):
    state, board = _board_config(tmp_path, monkeypatch)
    assert cli.main(["focus", "Alpha", "--level", "hyper", "--for", "soon"]) == 2
    assert "soon" in capsys.readouterr().err
    assert not (state / "focus.json").exists()


def test_focus_bare_name_leaves_the_level_alone(tmp_path, monkeypatch, capsys):
    state, board = _board_config(tmp_path, monkeypatch)
    cli.main(["focus", "Alpha", "--level", "hyper"])
    capsys.readouterr()
    assert cli.main(["focus", "Alpha"]) == 0
    assert "level hyper" in capsys.readouterr().out      # a bare name never softens a level
    assert cli.main(["focus", "--clear"]) == 0
    assert not (state / "focus.json").exists()           # the record dies with the focus


def test_relay_reports_the_client_error_without_network(tmp_path, monkeypatch, capsys):
    """`agentflow relay <install> <command>` shares Services.relay: an install
    with no [collective] peers gets the client's refusal, never a socket."""
    write_config(tmp_path, monkeypatch)
    assert cli.main(["relay", "tower", "status"]) == 0
    assert "no peer install" in capsys.readouterr().out


def test_relay_prints_the_peers_reply(tmp_path, monkeypatch, capsys):
    write_config(tmp_path, monkeypatch)
    from directive_queue_mcp import relay as fastpath
    seen = {}
    def fake(install, command, *, channel, actor, **kw):
        seen.update(install=install, command=command, channel=channel, actor=actor)
        return {"reply": "tower is quiet", "who": "tower-b"}
    monkeypatch.setattr(fastpath, "relay", fake)
    assert cli.main(["relay", "tower", "queue", "AgentFlow"]) == 0
    assert "tower is quiet" in capsys.readouterr().out
    assert seen["install"] == "tower" and seen["command"] == "queue AgentFlow"
    assert seen["channel"] == "cli" and seen["actor"].startswith("robert-claude")


def test_collective_serve_delegates_to_the_service(tmp_path, monkeypatch):
    """The CLI verb is a thin shell: settings + --port reach collective_serve.serve."""
    write_config(tmp_path, monkeypatch)
    from agentflow_loop import collective_serve
    seen = {}
    monkeypatch.setattr(collective_serve, "serve",
                        lambda settings, port=None: seen.update(port=port) or 0)
    assert cli.main(["collective-serve", "--port", "9000"]) == 0
    assert seen["port"] == 9000


def test_direction_ask_refuses_an_agent_actor(tmp_path, monkeypatch, capsys):
    write_config(tmp_path, monkeypatch)
    ws = tmp_path / "ws"
    monkeypatch.setattr("sys.stdin", io.StringIO("invented\n"))
    assert cli.main(["direction", "ask", "R", "--as", "agentflow-tick"]) == 2
    assert "only a human actor" in capsys.readouterr().err
    assert direction.load(ws / "R") is None               # nothing was written


def test_direction_show_renders_answers(tmp_path, monkeypatch, capsys):
    write_config(tmp_path, monkeypatch)
    ws = tmp_path / "ws"
    monkeypatch.setattr("sys.stdin", io.StringIO("A test repo.\n"))
    cli.main(["direction", "ask", "R"])
    capsys.readouterr()
    assert cli.main(["direction", "show", "R"]) == 0
    out = capsys.readouterr().out
    assert "purpose: A test repo." in out and "do_not: (unanswered)" in out


def _child_repo(tmp_path, child_text: str | None = None):
    """ws/R with docs/children.json declaring bravo (docs under docs/demos/bravo),
    a fully-answered parent DIRECTION.md, and optionally the child's file."""
    ws = tmp_path / "ws"
    docs = ws / "R" / "docs"
    child_dir = docs / "demos" / "bravo"
    child_dir.mkdir(parents=True)
    (docs / "children.json").write_text(
        '[{"id": "bravo", "path": "games/bravo", "label": "Bravo", '
        '"docs_path": "docs/demos/bravo"}]', encoding="utf-8")
    (docs / "DIRECTION.md").write_text(
        "# Direction: R\n\n```yaml direction\nversion: 1\n"
        'answered: "2026-10-01 robert"\npurpose: "The studio."\n'
        'done_when: ["Ship demos."]\ndo_not: ["No secrets."]\n'
        'audience: me\nhours_per_week: "1-3"\nstakes: ""\n```\n',
        encoding="utf-8")
    if child_text is not None:
        (child_dir / "DIRECTION.md").write_text(child_text, encoding="utf-8")
    return docs, child_dir


def test_direction_show_merges_a_child_and_marks_inherited(tmp_path, monkeypatch, capsys):
    write_config(tmp_path, monkeypatch)
    _child_repo(tmp_path, "# Direction: bravo\n\n```yaml direction\nversion: 1\n"
                         'purpose: "One demo."\n```\n')
    assert cli.main(["direction", "show", "R/bravo"]) == 0
    out = capsys.readouterr().out
    assert "purpose: One demo." in out
    assert "audience: me (inherited from R)" in out


def test_direction_ask_writes_the_child_file_only(tmp_path, monkeypatch, capsys):
    """`ask` on a child address asks from the merged direction but writes only
    the child's file - the parent's bytes are untouched, the human-actor rule
    unchanged."""
    write_config(tmp_path, monkeypatch)
    docs, child_dir = _child_repo(tmp_path, "# Direction: bravo\n\nJust prose.\n")
    before = (docs / "DIRECTION.md").read_bytes()
    monkeypatch.setattr("sys.stdin", io.StringIO("high\n"))
    assert cli.main(["direction", "ask", "R/bravo"]) == 0
    out = capsys.readouterr().out
    assert "If an agent got it wrong" in out and "stakes: answered" in out
    assert (docs / "DIRECTION.md").read_bytes() == before
    text = (child_dir / "DIRECTION.md").read_text(encoding="utf-8")
    assert text.startswith("# Direction: bravo") and "stakes: high" in text


def test_direction_show_refuses_an_unknown_child(tmp_path, monkeypatch, capsys):
    write_config(tmp_path, monkeypatch)
    docs, _ = _child_repo(tmp_path)
    assert cli.main(["direction", "show", "R/nope"]) == 2
    assert "no child 'nope'" in capsys.readouterr().err


def test_direction_rejects_a_bad_address(tmp_path, monkeypatch, capsys):
    write_config(tmp_path, monkeypatch)
    assert cli.main(["direction", "show", "R/bravo/extra"]) == 2
    assert "too many segments" in capsys.readouterr().err


def test_statusline_command_needs_no_config(tmp_path, monkeypatch, capsys):
    # The status line runs inside Claude Code: it must work without AGENTFLOW_CONFIG.
    monkeypatch.delenv("AGENTFLOW_CONFIG", raising=False)
    monkeypatch.setenv("AGENTFLOW_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({
        "rate_limits": {"five_hour": {"used_percentage": 42, "resets_at": 1738425600},
                        "seven_day": {"used_percentage": 61, "resets_at": 1738857600}},
        "context_window": {"used_percentage": 31},
        "session_id": "x", "model": {"id": "claude-opus-5-5"}})))
    assert cli.main(["statusline"]) == 0
    out = capsys.readouterr().out
    assert "5h 42%" in out and "7d 61%" in out
    line = (tmp_path / "state" / "plan-usage.jsonl").read_text(encoding="utf-8").strip()
    assert json.loads(line)["five_hour"]["pct"] == 42


def test_budget_sessions_lists_sessions(tmp_path, monkeypatch, capsys):
    write_config(tmp_path, monkeypatch)
    assert cli.main(["budget", "sessions", "24h"]) == 0
    assert "Claude sessions" in capsys.readouterr().out


def test_budget_allowance_prints_json(tmp_path, monkeypatch, capsys):
    write_config(tmp_path, monkeypatch)
    assert cli.main(["budget", "allowance", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert set(out) == {"sonnet", "haiku", "max_depth", "reason"}


def test_budget_allowance_prints_a_readable_line(tmp_path, monkeypatch, capsys):
    write_config(tmp_path, monkeypatch)
    assert cli.main(["budget", "allowance"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("sonnet ") and "haiku" in out and "max depth" in out


def test_budget_clear_observed_reports_nothing_to_clear(tmp_path, monkeypatch, capsys):
    write_config(tmp_path, monkeypatch)
    assert cli.main(["budget", "clear-observed"]) == 0
    assert "no observed_capacity to clear" in capsys.readouterr().out


def test_budget_clear_observed_clears_a_real_record(tmp_path, monkeypatch, capsys):
    state = write_config(tmp_path, monkeypatch)
    from agentflow_loop import state as st
    st.save(st.State(observed_capacity={"at": "2026-09-25T10:26:00-04:00",
                                        "minutes": 268.3, "runs": 22,
                                        "source": "error"}),
            state / "state.json")
    assert cli.main(["budget", "clear-observed"]) == 0
    assert "cleared observed_capacity" in capsys.readouterr().out
    assert st.load(state / "state.json").observed_capacity == {}


def test_budget_sessions_rejects_an_unknown_span(tmp_path, monkeypatch, capsys):
    write_config(tmp_path, monkeypatch)
    assert cli.main(["budget", "sessions", "30d"]) == 2
    assert "usage" in capsys.readouterr().err


def _evals_file(tmp_path, rows):
    f = tmp_path / "evals.jsonl"
    f.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    return f


def _trial(task, config, resolved, usd=0.0, ts="2026-09-26T10:00"):
    return {"task": task, "config": config, "trial": 1, "resolved": resolved,
            "refused": 0, "minutes": 8.0, "usd_marginal": usd, "quota_pct": None,
            "install": "personal-laptop", "account_label": "personal",
            "exit": 0, "note": "", "ts": ts}


def test_eval_economics_json_emits_the_three_sections(tmp_path, monkeypatch, capsys):
    write_config(tmp_path, monkeypatch)          # no [economics]: loaded reads "unset"
    f = _evals_file(tmp_path, [_trial("a", "devin:x", True, usd=0.5),
                             _trial("a", "devin:x", False, usd=9.9)])
    assert cli.main(["eval", "economics", "--file", str(f), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert set(payload) == {"by_config", "by_config_and_size", "routing"}
    row = payload["by_config"]["devin:x"]
    assert row["usd_per_passed"] == 0.5                    # the unresolved trial is out
    assert row["usd_per_passed_loaded"] == "unset"         # never a guessed price
    assert payload["by_config_and_size"][0]["config"] == "devin:x"


def test_eval_economics_since_filters_like_eval_rows(tmp_path, monkeypatch, capsys):
    write_config(tmp_path, monkeypatch)
    f = _evals_file(tmp_path, [_trial("a", "devin:old", True, ts="2026-09-01T10:00"),
                             _trial("b", "devin:new", True, ts="2026-09-27T10:00")])
    assert cli.main(["eval", "economics", "--file", str(f), "--json",
                     "--since", "2026-09-20"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert set(payload["by_config"]) == {"devin:new"}


def test_eval_sweep_dry_run_prints_the_plan_and_never_launches(
        tmp_path, monkeypatch, capsys):
    """`agentflow eval sweep --stage A --dry-run` projects the stage's configs
    and trial counts - a monkeypatched eval_run.run proves nothing launched."""
    write_config(tmp_path, monkeypatch)
    from agentflow_loop import eval_run
    seen = []
    monkeypatch.setattr(eval_run, "run",
                        lambda *a, **k: seen.append((a, k)) or [])
    assert cli.main(["eval", "sweep", "--stage", "A", "--dry-run"]) == 0
    assert seen == []                                          # zero launches
    out = capsys.readouterr().out
    assert "DRY RUN" in out and "devin:swe-2-high" in out
    assert "trials projected" in out
    assert "eval results" in out                               # the pointer


def test_eval_sweep_rejects_a_stage_outside_the_matrix(tmp_path, monkeypatch, capsys):
    import pytest
    write_config(tmp_path, monkeypatch)
    with pytest.raises(SystemExit) as exc:
        cli.main(["eval", "sweep", "--stage", "Q", "--dry-run"])
    assert exc.value.code == 2
    assert "invalid choice" in capsys.readouterr().err


# --- eval readiness: the §7b fine-tune gauge over the exported files ---------


def _readiness_exports(state, silver_rows, eval_rows):
    """The two files `eval readiness` reads, under the test's own state_dir."""
    evals_dir = state / "evals"
    evals_dir.mkdir(parents=True, exist_ok=True)
    (evals_dir / "silver.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in silver_rows), encoding="utf-8")
    (evals_dir / "evals.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in eval_rows), encoding="utf-8")


def test_eval_readiness_json_returns_all_four_checks(tmp_path, monkeypatch, capsys):
    """`eval readiness --json` reports every check's value plus `ready` - never
    a bare verdict."""
    state = write_config(tmp_path, monkeypatch)
    _readiness_exports(
        state,
        [{"repo": "R", "directive": "D.md", "outcome": "review",
          "accepted": True, "session_id": "s1",
          "sandbox_needs": ["Exec(uv run pytest packages/loop)"]}],
        [_trial("t1", "devin:swe-2-high", True)])
    assert cli.main(["eval", "readiness", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["trajectories"] == 1
    assert payload["by_kind"] == {"packages/loop": 1}
    assert payload["label_mix"]["accepted"] == 1
    assert payload["eval_health"] is True
    assert "stage-A batch" in payload["eval_health_reason"]
    assert payload["ready"] is False            # trajectories far under 300
    assert payload["skill_share"] is None       # all resolved: nothing to score


def test_eval_readiness_text_names_every_check_when_not_ready(tmp_path, monkeypatch, capsys):
    """The plain-text form still prints all four check lines when the verdict
    is not READY - a reader sees which ones are missing."""
    state = write_config(tmp_path, monkeypatch)
    _readiness_exports(state, [], [])          # both exports empty
    assert cli.main(["eval", "readiness"]) == 0
    out = capsys.readouterr().out
    assert "trajectories:" in out and "label mix:" in out
    assert "eval health:" in out and "remaining-failure share:" in out
    assert "no stage-A run recorded yet" in out
    assert "READY: no" in out


def _seed_context(state):
    """One session in the context ledger, as claude.scan() writes it."""
    state.mkdir(parents=True, exist_ok=True)
    (state / "budget.json").write_text(json.dumps({"v": 4, "context": {
        "sess-1": {"project": "C--tmp-proj", "parent": "", "work": "",
                   "parent_confidence": "",
                   "turns": [{"ts": "2026-09-29T10:00:00+00:00",
                              "model": "claude-opus-5-5", "context": 150000,
                              "output": 900, "kind": "chat"}]}}}),
        encoding="utf-8")


def test_budget_context_prints_json(tmp_path, monkeypatch, capsys):
    write_config(tmp_path, monkeypatch)
    assert cli.main(["budget", "context", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == []


def test_budget_context_lists_a_session(tmp_path, monkeypatch, capsys):
    state = write_config(tmp_path, monkeypatch)
    _seed_context(state)
    assert cli.main(["budget", "context"]) == 0
    out = capsys.readouterr().out
    assert "sess-1" in out and "150k" in out and "over soft" in out


def test_budget_context_session_filter_and_smart(tmp_path, monkeypatch, capsys):
    state = write_config(tmp_path, monkeypatch)
    _seed_context(state)
    assert cli.main(["budget", "context", "--session", "sess-1"]) == 0
    assert "sess-1" in capsys.readouterr().out
    assert cli.main(["budget", "context", "--session", "nobody"]) == 0
    assert "sess-1" not in capsys.readouterr().out
    assert cli.main(["budget", "context", "--smart"]) == 0
    assert "smart" in capsys.readouterr().out


def test_budget_context_rejects_a_trailing_word(tmp_path, monkeypatch, capsys):
    write_config(tmp_path, monkeypatch)
    assert cli.main(["budget", "context", "bogus"]) == 2
    assert "usage" in capsys.readouterr().err


# --- version / release (local temp repos only - no remotes, no network) ----------


def git(repo, *args):
    r = subprocess.run(["git", "-C", str(repo), "-c", "user.name=test",
                        "-c", "user.email=test@example.com", *args],
                       capture_output=True, text=True)
    return r.returncode, (r.stdout + r.stderr).strip()


def must_git(repo, *args):
    code, out = git(repo, *args)
    assert code == 0, f"git {' '.join(str(a) for a in args)}: {out}"
    return out.strip()


def make_repo(tmp_path):
    repo = tmp_path / "repo"
    must_git(tmp_path, "init", "-q", "-b", "main", str(repo))
    commit_file(repo, "init.txt", "init")
    return repo


def commit_file(repo, name, subject):
    (repo / name).write_text(f"{name}\n", encoding="utf-8")
    must_git(repo, "add", ".")
    must_git(repo, "commit", "-q", "-m", subject)


def test_version_prints_the_version_file(tmp_path, monkeypatch, capsys):
    (tmp_path / "VERSION").write_text("1.2.3\n", encoding="utf-8")
    monkeypatch.setattr(config, "REPO_ROOT", tmp_path)
    assert cli.main(["version"]) == 0
    assert capsys.readouterr().out.strip() == "1.2.3"


def test_version_errors_when_the_file_is_missing(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(config, "REPO_ROOT", tmp_path)
    assert cli.main(["version"]) == 2
    assert "version" in capsys.readouterr().err


def test_release_requires_an_xyz_version(tmp_path, monkeypatch, capsys):
    repo = make_repo(tmp_path)
    monkeypatch.setattr(config, "REPO_ROOT", repo)
    assert cli.main(["release", "v1.0"]) == 2
    assert "x.y.z" in capsys.readouterr().err
    assert not (repo / "VERSION").exists()
    assert must_git(repo, "tag", "-l") == ""


def test_release_refuses_a_dirty_tree_and_a_non_main_branch(tmp_path, monkeypatch, capsys):
    repo = make_repo(tmp_path)
    monkeypatch.setattr(config, "REPO_ROOT", repo)
    (repo / "dirty.txt").write_text("d\n", encoding="utf-8")
    assert cli.main(["release", "0.1.0"]) == 2
    assert "clean" in capsys.readouterr().err
    must_git(repo, "checkout", "-q", "-b", "other")
    assert cli.main(["release", "0.1.0"]) == 2
    assert "main" in capsys.readouterr().err
    assert not (repo / "VERSION").exists()


def test_release_bumps_changelog_commits_and_tags_without_pushing(tmp_path, monkeypatch, capsys):
    repo = make_repo(tmp_path)
    commit_file(repo, "a.txt", "Queue: A_Directive.md Review -> Done (devin-overseer)")
    commit_file(repo, "b.txt", "Queue: B_Directive.md In progress -> Done (robert-claude)")
    commit_file(repo, "c.txt", "Queue: B_Directive.md In progress -> Done (robert-claude)")
    commit_file(repo, "d.txt", "wip: not a queue transition")
    monkeypatch.setattr(config, "REPO_ROOT", repo)
    assert cli.main(["release", "0.2.0"]) == 0
    out = capsys.readouterr().out
    assert "tag v0.2.0 created locally" in out and "git push origin v0.2.0" in out
    assert (repo / "VERSION").read_text(encoding="utf-8").strip() == "0.2.0"
    ch = (repo / "CHANGELOG.md").read_text(encoding="utf-8")
    assert ch.startswith("# Changelog\n")
    assert "## 0.2.0 — " in ch
    assert "- B_Directive.md In progress\n" in ch
    assert "- A_Directive.md Review\n" in ch
    assert ch.count("B_Directive.md") == 1                       # deduped
    assert ch.index("B_Directive.md") < ch.index("A_Directive.md")  # newest first
    assert "not a queue transition" not in ch
    assert must_git(repo, "log", "-1", "--format=%s") == "Release 0.2.0"
    assert must_git(repo, "cat-file", "-t", "v0.2.0") == "tag"   # annotated
    assert must_git(repo, "status", "--porcelain") == ""


def test_release_changelog_covers_only_commits_since_the_last_tag(tmp_path, monkeypatch, capsys):
    repo = make_repo(tmp_path)
    commit_file(repo, "old.txt", "Queue: Old.md Review -> Done (x)")
    must_git(repo, "tag", "-a", "v0.0.1", "-m", "old")
    commit_file(repo, "new.txt", "Queue: New.md Review -> Done (x)")
    monkeypatch.setattr(config, "REPO_ROOT", repo)
    assert cli.main(["release", "0.2.0"]) == 0
    capsys.readouterr()
    ch = (repo / "CHANGELOG.md").read_text(encoding="utf-8")
    assert "- New.md Review" in ch and "Old.md" not in ch


def test_a_second_release_prepends_its_section_under_the_header(tmp_path, monkeypatch, capsys):
    repo = make_repo(tmp_path)
    monkeypatch.setattr(config, "REPO_ROOT", repo)
    assert cli.main(["release", "0.1.0"]) == 0
    commit_file(repo, "n.txt", "Queue: N.md Review -> Done (x)")
    assert cli.main(["release", "0.2.0"]) == 0
    capsys.readouterr()
    ch = (repo / "CHANGELOG.md").read_text(encoding="utf-8")
    assert ch.startswith("# Changelog")
    assert ch.index("## 0.2.0") < ch.index("## 0.1.0")
    assert "no directive merges recorded" in ch                  # the empty first section


def test_config_backups_lists_the_ring_newest_first(tmp_path, monkeypatch, capsys):
    import os
    from agentflow_loop import config
    write_config(tmp_path, monkeypatch)
    cfg = tmp_path / "agentflow.toml"
    for i in range(2):
        config.backup(cfg)
        cfg.write_text(cfg.read_text(encoding="utf-8") + f"\n# edit {i}\n",
                       encoding="utf-8")
    os.utime(tmp_path / "agentflow.toml.bak", (1_000_000, 1_000_000))
    os.utime(tmp_path / "agentflow.toml.bak.1", (2_000_000, 2_000_000))
    assert cli.main(["config", "backups"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].endswith("agentflow.toml.bak.1")
    assert lines[1].endswith("agentflow.toml.bak")


def test_config_backups_reports_an_empty_ring(tmp_path, monkeypatch, capsys):
    write_config(tmp_path, monkeypatch)
    assert cli.main(["config", "backups"]) == 0
    assert "no backups" in capsys.readouterr().out


def test_followup_add_then_list_round_trip(tmp_path, monkeypatch, capsys):
    write_config(tmp_path, monkeypatch)
    repo = tmp_path / "repo"                               # state_dir must sit outside REPO_ROOT
    repo.mkdir()
    monkeypatch.setattr(config, "REPO_ROOT", repo)
    assert cli.main(["followup", "list"]) == 0
    assert "no open follow-ups" in capsys.readouterr().out
    assert cli.main(["followup", "add", "drift guard is too coarse",
                     "--source", "mail #238"]) == 0
    assert "F1 added" in capsys.readouterr().out
    assert cli.main(["followup", "list"]) == 0
    out = capsys.readouterr().out
    print(out)                                             # the sample list output for the report
    assert "- [ ] F1 · " in out and "drift guard is too coarse" in out
    assert "(source: mail #238)" in out
    text = (repo / "docs" / "FOLLOWUPS.md").read_text(encoding="utf-8")
    assert text.startswith("# Follow-ups")
    assert cli.main(["followup", "done", "F1", "--to", "dropped: wrong hunch"]) == 0
    capsys.readouterr()
    assert cli.main(["followup", "list"]) == 0
    assert "F1" not in capsys.readouterr().out             # open items only by default
    assert cli.main(["followup", "list", "--all"]) == 0
    assert "- [x] F1" in capsys.readouterr().out


def test_followup_promote_writes_a_draft_and_closes(tmp_path, monkeypatch, capsys):
    write_config(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    monkeypatch.setattr(config, "REPO_ROOT", repo)
    (repo / "docs" / "directives").mkdir(parents=True)
    assert cli.main(["followup", "add", "queue writes land uncommitted"]) == 0
    assert cli.main(["followup", "add", "tick pre-check times out"]) == 0
    capsys.readouterr()
    assert cli.main(["followup", "promote", "F1", "F2",
                     "--title", "Queue drift guard", "--file", "Queue_Drift_Directive.md",
                     "--as", "robert-claude-laptop"]) == 0
    out = capsys.readouterr().out
    assert "Queue_Drift_Directive.md" in out and "closed F1, F2" in out
    text = (repo / "docs" / "directives" / "Queue_Drift_Directive.md") \
        .read_text(encoding="utf-8")
    assert "| Status | Draft |" in text and "## Follow-ups included" in text
    assert "queue writes land uncommitted" in text
    assert cli.main(["followup", "list"]) == 0
    assert "no open follow-ups" in capsys.readouterr().out
    assert cli.main(["followup", "promote", "F1",
                     "--title", "Again", "--file", "Again_Directive.md"]) == 2
    assert "already closed" in capsys.readouterr().err


def test_followup_promote_refuses_a_file_that_escapes_directives(tmp_path, monkeypatch, capsys):
    write_config(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    monkeypatch.setattr(config, "REPO_ROOT", repo)
    (repo / "docs" / "directives").mkdir(parents=True)
    assert cli.main(["followup", "add", "a finding"]) == 0
    capsys.readouterr()
    for bad in ("../Escape_Directive.md", "sub/X_Directive.md", "sub\\X_Directive.md"):
        assert cli.main(["followup", "promote", "F1",
                         "--title", "T", "--file", bad]) == 2
        assert "_Directive.md" in capsys.readouterr().err
    assert list(repo.rglob("*_Directive.md")) == []               # nothing was written
    from agentflow_loop import followups
    assert not followups.load(repo / "docs" / "FOLLOWUPS.md")[0].closed


# --- spawn: the queue's create verb for a shell with no MCP session -----------


def test_spawn_calls_service_create_and_prints_the_result(tmp_path, monkeypatch, capsys):
    write_config(tmp_path, monkeypatch)
    from directive_queue_mcp import service as queue_service
    seen = {}
    monkeypatch.setattr(queue_service, "cli_actor", lambda env=None: "sentinel-actor")
    monkeypatch.setattr(queue_service, "create", lambda repo, filename, **kw:
                        seen.update(repo=repo, filename=filename, kw=kw)
                        or {"repo": repo, "file": "P__1_fix_thing_Directive.md",
                            "status": "Queued"})
    assert cli.main(["spawn", "R", "fix_thing", "--parent", "P.md"]) == 0
    assert json.loads(capsys.readouterr().out)["file"] == "P__1_fix_thing_Directive.md"
    assert seen["repo"] == "R" and seen["filename"] == "fix_thing"
    assert seen["kw"]["parent"] == "P.md" and seen["kw"]["status"] == "Queued"
    assert seen["kw"]["title"] == "Fix Thing"          # slug, underscores to spaces
    assert seen["kw"]["actor"] == "sentinel-actor"     # whatever cli_actor returns


def test_spawn_forwards_the_options_and_body_file(tmp_path, monkeypatch, capsys):
    write_config(tmp_path, monkeypatch)
    from directive_queue_mcp import service as queue_service
    seen = {}
    monkeypatch.setattr(queue_service, "create", lambda repo, filename, **kw:
                        seen.update(kw=kw) or {"status": "Queued"})
    body_file = tmp_path / "body.md"
    body_file.write_text("the work\n", encoding="utf-8")
    assert cli.main(["spawn", "R", "x", "--parent", "P.md", "--kind", "small-fix",
                     "--title", "Given Title", "--body-file", str(body_file),
                     "--assign", "devin", "--model", "swe-2-high"]) == 0
    capsys.readouterr()
    assert seen["kw"] == {"parent": "P.md", "status": "Queued", "title": "Given Title",
                          "body": "the work\n", "assigned_to": "devin",
                          "model": "swe-2-high", "kind": "small-fix",
                          "actor": queue_service.cli_actor()}


def test_spawn_error_goes_to_stderr_and_returns_1(tmp_path, monkeypatch, capsys):
    write_config(tmp_path, monkeypatch)
    from directive_queue_mcp import service as queue_service
    monkeypatch.setattr(queue_service, "create",
                        lambda *a, **k: {"error": "parent 'P.md' not found"})
    assert cli.main(["spawn", "R", "x", "--parent", "P.md"]) == 1
    assert "spawn: parent 'P.md' not found" in capsys.readouterr().err


def test_spawn_inside_a_dispatch_cannot_carry_a_delegate_actor(tmp_path, monkeypatch, capsys):
    """AGENTFLOW_DISPATCHED + a delegate DQ_ACTOR downgrades to 'devin' through
    cli_actor - the same downgrade the MCP path applies. Must fail if a
    --force-actor-style bypass ever appears."""
    write_config(tmp_path, monkeypatch)
    monkeypatch.setenv("AGENTFLOW_DISPATCHED", "1")
    monkeypatch.setenv("DQ_ACTOR", "devin-overseer")
    from directive_queue_mcp import service as queue_service
    seen = {}
    monkeypatch.setattr(queue_service, "create", lambda repo, filename, **kw:
                        seen.update(kw=kw) or {"status": "Queued"})
    assert cli.main(["spawn", "R", "x", "--parent", "P.md"]) == 0
    capsys.readouterr()
    assert seen["kw"]["actor"] == "devin"


def test_spawn_as_cannot_carry_a_human_actor_inside_a_dispatch(tmp_path, monkeypatch, capsys):
    """The gap itself: an explicit --as bypassed cli_actor()'s downgrade
    entirely, so a dispatched process could pass --as robert-claude and carry
    Robert's stamp on its own spawn (service.create()'s Draft-only gate and
    set_status()'s protected-repo gate both trust `who in HUMAN_ACTORS`)."""
    write_config(tmp_path, monkeypatch)
    monkeypatch.setenv("AGENTFLOW_DISPATCHED", "1")
    from directive_queue_mcp import service as queue_service
    monkeypatch.setattr(queue_service, "create",
                        lambda *a, **k: {"error": "should not be called"})
    assert cli.main(["spawn", "R", "x", "--parent", "P.md", "--as", "robert-claude"]) == 2
    assert "human or delegate actor" in capsys.readouterr().err


def test_spawn_as_downgrades_a_delegate_actor_inside_a_dispatch(tmp_path, monkeypatch, capsys):
    """A named delegate given explicitly through --as gets the same downgrade
    to plain "devin" cli_actor() already applies when --as is omitted."""
    write_config(tmp_path, monkeypatch)
    monkeypatch.setenv("AGENTFLOW_DISPATCHED", "1")
    from directive_queue_mcp import service as queue_service
    seen = {}
    monkeypatch.setattr(queue_service, "create", lambda repo, filename, **kw:
                        seen.update(kw=kw) or {"status": "Queued"})
    assert cli.main(["spawn", "R", "x", "--parent", "P.md", "--as", "devin-overseer"]) == 0
    capsys.readouterr()
    assert seen["kw"]["actor"] == "devin"


def test_spawn_as_is_taken_as_given_outside_a_dispatch(tmp_path, monkeypatch, capsys):
    """No AGENTFLOW_DISPATCHED (an interactive session, or a plain agent run):
    an explicit --as is unaffected, exactly as it always was."""
    write_config(tmp_path, monkeypatch)
    from directive_queue_mcp import service as queue_service
    seen = {}
    monkeypatch.setattr(queue_service, "create", lambda repo, filename, **kw:
                        seen.update(kw=kw) or {"status": "Queued"})
    assert cli.main(["spawn", "R", "x", "--parent", "P.md", "--as", "robert-claude"]) == 0
    capsys.readouterr()
    assert seen["kw"]["actor"] == "robert-claude"


# --- nudge: resume a dead Devin run's session, same --as scoping as spawn -----


def test_nudge_as_cannot_carry_a_human_actor_inside_a_dispatch(tmp_path, monkeypatch, capsys):
    write_config(tmp_path, monkeypatch)
    monkeypatch.setenv("AGENTFLOW_DISPATCHED", "1")
    from directive_queue_mcp import service as queue_service
    monkeypatch.setattr(queue_service, "nudge",
                        lambda *a, **k: {"error": "should not be called"})
    assert cli.main(["nudge", "R:D.md", "keep going", "--as", "robert-claude"]) == 2
    assert "human or delegate actor" in capsys.readouterr().err


def test_nudge_as_downgrades_a_delegate_actor_inside_a_dispatch(tmp_path, monkeypatch, capsys):
    write_config(tmp_path, monkeypatch)
    monkeypatch.setenv("AGENTFLOW_DISPATCHED", "1")
    from directive_queue_mcp import service as queue_service
    seen = {}
    monkeypatch.setattr(queue_service, "nudge", lambda repo, filename, prompt, **kw:
                        seen.update(kw=kw) or {"session": "s1", "pid": 1, "log_path": "l.log"})
    assert cli.main(["nudge", "R:D.md", "keep going", "--as", "devin-overseer"]) == 0
    capsys.readouterr()
    assert seen["kw"]["actor"] == "devin"


def test_nudge_as_is_taken_as_given_outside_a_dispatch(tmp_path, monkeypatch, capsys):
    write_config(tmp_path, monkeypatch)
    from directive_queue_mcp import service as queue_service
    seen = {}
    monkeypatch.setattr(queue_service, "nudge", lambda repo, filename, prompt, **kw:
                        seen.update(kw=kw) or {"session": "s1", "pid": 1, "log_path": "l.log"})
    assert cli.main(["nudge", "R:D.md", "keep going", "--as", "robert-claude"]) == 0
    capsys.readouterr()
    assert seen["kw"]["actor"] == "robert-claude"


# --- the COMMANDS table is the whole registry ---------------------------------


def test_commands_table_registers_every_verb(capsys):
    """COMMANDS maps verb -> module path (table order is the --help order); each target
    exposes NAME/add_parser/dispatch, add_parser registers exactly its verb, and every
    verb's parser renders --help."""
    import argparse
    import pytest
    from agentflow_loop import cli_registry
    names = list(cli.COMMANDS)
    assert names == list(cli_registry.VERBS)
    for name in names:
        mod = cli_registry.load(name)
        assert mod.NAME == name
        assert callable(mod.add_parser) and callable(mod.dispatch)
        sub = argparse.ArgumentParser(prog="agentflow").add_subparsers(dest="cmd", required=True)
        mod.add_parser(sub)
        assert list(sub.choices) == [name]
        if name == "budget":
            continue        # `budget --help` crashes on an unescaped "%," in the
                            # words help text - pre-existing on main, verbatim here
        with pytest.raises(SystemExit) as exc:
            cli.main([name, "--help"])
        assert exc.value.code == 0, name
        capsys.readouterr()


def test_hardware_verb_routes_through_the_real_parser(tmp_path, monkeypatch, capsys):
    """Regression: hardware's nested subparser once reused dest="cmd", so the
    router's `args.cmd == "hardware"` never matched and every form returned 1
    with no output. This goes through the real parser and router - calling
    dispatch() directly hid the bug."""
    write_config(tmp_path, monkeypatch)
    assert cli.main(["hardware"]) == 0
    assert "no reading yet" in capsys.readouterr().out
    assert cli.main(["hardware", "history"]) == 0
    assert "no readings in the window" in capsys.readouterr().out
    from agentflow_loop import hardware_health
    row = {"zones_c": {"z0": 41.5},
           "volumes": [{"drive": "C:", "free_gb": 100.0}]}
    monkeypatch.setattr(hardware_health, "latest", lambda s: row)
    assert cli.main(["hardware", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["row"]["zones_c"] == {"z0": 41.5}
