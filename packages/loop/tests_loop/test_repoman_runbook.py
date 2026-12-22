"""docs/REPOMAN.md + repoman_runbook.py + `agentflow repoman-brief` + the
repoman-runbook doctor row (RepoMan_Role_Runbook_Directive, 2026-10-11)."""

from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import cli, doctor, repoman_runbook
from directive_queue_mcp import repoman_grants

REPO_ROOT = Path(__file__).resolve().parents[3]

GRANT = ('[[repoman_grant]]\n'
         'actor = "devin-laptop-repoman"\n'
         'repo = "DemoRepo"\n'
         'actions = ["draft", "queue"]\n'
         'granted_at = "2026-10-11"\n'
         'granted_by = "robert-claude-laptop"\n')


def _config(tmp_path, monkeypatch, section="") -> Path:
    """A minimal agentflow.toml with a tmp workspace, plus any extra section."""
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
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
{section}""", encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    return ws


def _repo(root: Path, docs=("REPOMAN.md", "DIRECTION.md", "ROADMAP.md"),
          root_files=()) -> Path:
    repo = root / "DemoRepo"
    (repo / "docs").mkdir(parents=True, exist_ok=True)
    for name in docs:
        (repo / "docs" / name).write_text("# x\n", encoding="utf-8")
    for name in root_files:
        (repo / name).write_text("# x\n", encoding="utf-8")
    return repo


def test_missing_all_present(tmp_path):
    repo = _repo(tmp_path)
    assert repoman_runbook.missing(repo) == []


def test_missing_accepts_root_level_direction(tmp_path):
    repo = _repo(tmp_path, docs=("REPOMAN.md",),
                 root_files=("DIRECTION.md", "ROADMAP.md"))
    assert repoman_runbook.missing(repo) == []


def test_missing_names_the_absent_file(tmp_path):
    repo = _repo(tmp_path, docs=("REPOMAN.md", "DIRECTION.md"))
    assert repoman_runbook.missing(repo) == ["docs/ROADMAP.md"]


def test_brief_assembles_persona_runbook_repo_block_and_first_move(tmp_path):
    repo = _repo(tmp_path)
    grant = repoman_grants.Grant(actor="devin-laptop-repoman", repo="DemoRepo",
                                 actions=("draft", "queue"),
                                 granted_at="2026-10-11",
                                 granted_by="robert-claude-laptop")
    out = repoman_runbook.brief(repo, "PERSONA TEXT", "RUNBOOK TEXT", grant)
    assert "PERSONA TEXT" in out and "RUNBOOK TEXT" in out
    assert "draft" in out and "queue" in out
    assert "uv run agentflow claim-draft" in out
    assert "docs/REPOMAN.md" in out


def test_brief_names_a_wildcard_grant_as_all_repos(tmp_path):
    repo = _repo(tmp_path)
    grant = repoman_grants.Grant(actor="devin-laptop-repoman", repo="*",
                                 actions=("draft", "queue"),
                                 granted_at="2026-10-14",
                                 granted_by="robert-claude-laptop")
    out = repoman_runbook.brief(repo, "PERSONA TEXT", "RUNBOOK TEXT", grant)
    assert "on all repos" in out and "on *" not in out


def test_cli_brief_uses_the_wildcard_grant_for_any_repo(tmp_path, monkeypatch, capsys):
    ws = _config(tmp_path, monkeypatch, GRANT.replace('"DemoRepo"', '"*"'))
    _repo(ws)
    assert cli.main(["repoman-brief", "DemoRepo"]) == 0
    out = capsys.readouterr().out
    assert "may draft, queue on all repos" in out


def test_checks_wildcard_grant_is_one_ok_row_without_a_repo_probe(tmp_path, monkeypatch):
    ws = _config(tmp_path, monkeypatch, GRANT.replace('"DemoRepo"', '"*"'))
    rows = repoman_runbook.repoman_runbook_checks(SimpleNamespace(workspace=ws))
    assert len(rows) == 1 and rows[0][0] is True and "all repos granted" in rows[0][1]


def test_cli_refuses_a_protected_repo(tmp_path, monkeypatch, capsys):
    _config(tmp_path, monkeypatch,
            section='[repos]\nprotected = ["ProtectedApp"]')
    assert cli.main(["repoman-brief", "ProtectedApp"]) == 2
    assert "protected" in capsys.readouterr().err


def test_cli_refuses_an_unknown_repo(tmp_path, monkeypatch, capsys):
    _config(tmp_path, monkeypatch)
    assert cli.main(["repoman-brief", "NoSuchRepo"]) == 2
    assert "no repo" in capsys.readouterr().err


def test_cli_prints_the_brief(tmp_path, monkeypatch, capsys):
    ws = _config(tmp_path, monkeypatch)
    _repo(ws)
    assert cli.main(["repoman-brief", "DemoRepo"]) == 0
    out = capsys.readouterr().out
    assert "You are RepoMan" in out            # the persona's resolved text
    assert "## Directive checklist" in out     # AgentFlow's docs/REPOMAN.md
    assert "## Your repo" in out
    assert "claim-draft" in out


def test_checks_warn_for_a_granted_repo_missing_files(tmp_path, monkeypatch):
    ws = _config(tmp_path, monkeypatch, GRANT)
    _repo(ws, docs=("DIRECTION.md",))          # lacks REPOMAN.md + ROADMAP.md
    st = SimpleNamespace(workspace=ws)
    rows = repoman_runbook.repoman_runbook_checks(st)
    fails = [m for ok, m in rows if not ok]
    assert fails == ["repoman-runbook: DemoRepo is granted but lacks "
                     "docs/REPOMAN.md, docs/ROADMAP.md"]
    assert doctor.severity(False, fails[0]) == "warn"


def test_checks_ok_with_no_grants(tmp_path, monkeypatch):
    ws = _config(tmp_path, monkeypatch)
    rows = repoman_runbook.repoman_runbook_checks(SimpleNamespace(workspace=ws))
    assert rows == [(True, "repoman-runbook: no repos granted")]


def test_checks_survive_a_malformed_grant_file(tmp_path, monkeypatch):
    ws = _config(tmp_path, monkeypatch, GRANT + "oops = 1\n")   # unknown key
    rows = repoman_runbook.repoman_runbook_checks(SimpleNamespace(workspace=ws))
    assert len(rows) == 1 and rows[0][0] is True
    assert "unreadable" in rows[0][1]


def test_runbook_has_every_required_section():
    text = (REPO_ROOT / "docs" / "REPOMAN.md").read_text(encoding="utf-8")
    assert len(text.splitlines()) < 150
    for heading in ("## Inputs", "## Branch, never main",
                    "## Claim before authoring", "## Directive checklist",
                    "## Run the gates", "## Hand off", "## Robert only"):
        assert heading in text, heading
