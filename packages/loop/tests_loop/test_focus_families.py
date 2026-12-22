"""Focus repo families: comma lists, configured names, adjustment and the hard hold."""

import json
from datetime import datetime
from types import SimpleNamespace

from agentflow_board import model
from agentflow_loop import attention_focus, board as loop_board, cli, config, focus_state
from directive_queue_mcp import focus_gate

NOW = datetime(2026, 12, 10, 12, 0).astimezone()


def write_install(tmp_path, monkeypatch, extra_config=""):
    ws = tmp_path / "ws"
    ws.mkdir()
    state = tmp_path / "state"
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(f"""
[install]
name = "t"
workspace = "{ws.as_posix()}"
state_dir = "{state.as_posix()}"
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
""" + extra_config, encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    board = tmp_path / "projects.yaml"
    board.write_text("projects:\n"
                     "  - {name: Alpha, tier: active, repo: me/Alpha}\n"
                     "  - {name: Beta, tier: active, repo: me/Beta}\n"
                     "  - {name: Other, tier: active, repo: me/Other}\n",
                     encoding="utf-8")
    cfg.write_text(cfg.read_text(encoding="utf-8")
                   + f'\n[board]\nfile = "{board.as_posix()}"\n', encoding="utf-8")
    return state, cfg, board


def test_focus_comma_list_stores_every_member(tmp_path, monkeypatch, capsys):
    write_install(tmp_path, monkeypatch)
    assert cli.main(["focus", "Alpha,Beta"]) == 0
    out = capsys.readouterr().out
    assert "focus: Alpha, Beta" in out
    board = model.Board.load(tmp_path / "projects.yaml")
    assert focus_state.family_names(board) == ("Alpha", "Beta")
    assert loop_board.focus_repos(config.load()) == {"Alpha", "Beta"}


def test_focus_comma_list_reports_every_unknown_name(tmp_path, monkeypatch, capsys):
    board_path = write_install(tmp_path, monkeypatch)[2]
    before = board_path.read_text(encoding="utf-8")
    assert cli.main(["focus", "Alpha,Nope,Missing"]) == 2
    err = capsys.readouterr().err
    assert "no project called 'Nope' on the board" in err
    assert "no project called 'Missing' on the board" in err
    assert board_path.read_text(encoding="utf-8") == before


def test_focus_named_family_resolves_from_agentflow_toml(tmp_path, monkeypatch, capsys):
    write_install(tmp_path, monkeypatch,
                  extra_config='\n[focus.families]\nwork = ["Alpha", "Beta"]\n')
    assert cli.main(["focus", "work"]) == 0
    assert "focus: Alpha, Beta" in capsys.readouterr().out
    assert cli.main(["focus", "missing-family"]) == 2
    assert "no project called 'missing-family' on the board" in capsys.readouterr().err


def test_focus_add_remove_and_list_preserve_level_and_expiry(tmp_path, monkeypatch, capsys):
    state, _cfg, _board = write_install(tmp_path, monkeypatch)
    assert cli.main(["focus", "Alpha", "--level", "hard", "--for", "2h"]) == 0
    record = (state / "focus.json").read_text(encoding="utf-8")
    capsys.readouterr()

    assert cli.main(["focus", "--add", "Beta"]) == 0
    assert (state / "focus.json").read_text(encoding="utf-8") == record
    assert cli.main(["focus", "--remove", "Alpha"]) == 0
    assert (state / "focus.json").read_text(encoding="utf-8") == record
    assert json.loads(record)["level"] == "hard"

    capsys.readouterr()
    assert cli.main(["focus", "--list"]) == 0
    out = capsys.readouterr().out
    assert "family: Beta" in out
    assert "level hard" in out and "until" in out

    assert cli.main(["focus", "--clear"]) == 0
    board = model.Board.load(tmp_path / "projects.yaml")
    assert board.focus is None and board.setting("focus_family") is None


def test_hard_focus_holds_a_non_family_repo_but_not_a_member(tmp_path, monkeypatch, capsys):
    write_install(tmp_path, monkeypatch)
    assert cli.main(["focus", "Alpha,Beta", "--level", "hard"]) == 0
    capsys.readouterr()
    settings = config.load()
    seams = SimpleNamespace(peer_docs=lambda _settings, _now: [])
    held = focus_gate._focus_hold("Other", settings, NOW, seams)
    assert held is not None and held.startswith("outside focus")
    assert focus_gate._focus_hold("Alpha", settings, NOW, seams) is None
    assert focus_gate._focus_hold("Beta", settings, NOW, seams) is None


def test_attention_collapse_reads_multiple_family_members():
    rows = [{"repo": "Other"}, {"repo": "Beta"}, {"repo": "Alpha"}]
    kept, line = attention_focus.collapse(rows, lambda row: row["repo"], "Alpha,Beta")
    assert [row["repo"] for row in kept] == ["Beta", "Alpha"]
    assert line == attention_focus.COLLAPSED.format(n=1)


def test_published_family_label_and_followed_comma_names_resolve(tmp_path, monkeypatch):
    state, _cfg, board_path = write_install(tmp_path, monkeypatch)
    board = model.Board.load(board_path)
    assert focus_state.family_repos(board, ("Alpha,Beta",)) == {"Alpha", "Beta"}
    focus_state.set_family(board, ("Alpha", "Beta"))
    board.save()
    settings = SimpleNamespace(state_dir=state, board_file=board_path)
    assert focus_state.published(settings, NOW)["project"] == "Alpha,Beta"
