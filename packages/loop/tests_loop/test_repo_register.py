"""`agentflow repo add` / repo_register: one declarative act registers a repo -
and refuses one with no verify command (Repo_Registration_Command_Directive)."""

import yaml
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import cli, repo_register


def manifest(**kw) -> repo_register.RepoManifest:
    base = dict(name="NewRepo", suite="uv run pytest -q")
    base.update(kw)
    return repo_register.RepoManifest(**base)


def test_validate_refusals():
    """Each refusal names the field that failed - the reason alone says what to fix."""
    v = repo_register.validate
    assert v(manifest(), protected=frozenset()) == []
    assert any("suite" in r for r in v(manifest(suite="  "), protected=frozenset()))
    assert any("protected" in r for r in v(manifest(name="ProtectedLists"),
                                           protected=frozenset({"ProtectedLists"})))
    assert any("tier" in r for r in v(manifest(tier="bogus"), protected=frozenset()))
    assert any("sandbox" in r for r in v(manifest(sandbox_needs=("rm -rf /",)),
                                         protected=frozenset()))
    # Well-formed needs - Exec(...) and mcp__<server>__<tool> - pass validation.
    assert v(manifest(sandbox_needs=("Exec(uv run pytest)", "mcp__a__b")),
             protected=frozenset()) == []


def _config(tmp_path, monkeypatch) -> Path:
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
""", encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    return tmp_path / "state"


def test_add_merges_policy(tmp_path, monkeypatch, capsys):
    """`repo add` merges into an existing backlog_policy.yaml - comments and the
    other repo's entries are untouched (ruamel round-trip, the board convention)."""
    state = _config(tmp_path, monkeypatch)
    state.mkdir()
    policy = state / "backlog_policy.yaml"
    policy.write_text(
        '# the install approval file - keep this comment\n'
        'repos:\n  - OtherRepo\n'
        'authorised: []\n'
        'quality:\n'
        '  checks:\n'
        '    OtherRepo:\n'
        '      suite: "npm test"   # the other repo row stays\n'
        '      coverage: "npm run cov"\n',
        encoding="utf-8")
    (tmp_path / "ws" / "NewRepo" / "docs").mkdir(parents=True)
    (tmp_path / "ws" / "NewRepo" / "docs" / "DIRECTION.md").write_text("# D\n",
                                                                     encoding="utf-8")
    assert cli.main(["repo", "add", "NewRepo", "--suite", "uv run pytest -q",
                     "--coverage", "70"]) == 0
    text = policy.read_text(encoding="utf-8")
    assert "# the install approval file" in text
    assert 'suite: "npm test"' in text
    data = yaml.safe_load(text)
    assert set(data["repos"]) == {"OtherRepo", "NewRepo"}
    assert data["quality"]["checks"]["OtherRepo"]["suite"] == "npm test"
    assert data["quality"]["checks"]["OtherRepo"]["coverage"] == "npm run cov"
    assert data["quality"]["checks"]["NewRepo"]["suite"] == "uv run pytest -q"
    assert data["quality"]["coverage"]["NewRepo"] == 70
    out = capsys.readouterr().out
    assert "docs/DIRECTION.md: present" in out and "docs/ROADMAP.md: missing" in out


def test_add_refuses_with_reasons_and_exit_2(tmp_path, monkeypatch, capsys):
    state = _config(tmp_path, monkeypatch)
    state.mkdir()
    policy = state / "backlog_policy.yaml"
    policy.write_text("repos: []\nauthorised: []\n", encoding="utf-8")
    assert cli.main(["repo", "add", "NewRepo", "--suite", " "]) == 2
    err = capsys.readouterr().err
    assert "refused" in err and "suite" in err
    # nothing was merged: the policy is unchanged
    assert yaml.safe_load(policy.read_text(encoding="utf-8"))["repos"] == []


def test_dry_run_writes_nothing(tmp_path, monkeypatch, capsys):
    state = _config(tmp_path, monkeypatch)
    state.mkdir()
    policy = state / "backlog_policy.yaml"
    policy.write_text("repos: []\nauthorised: []\n", encoding="utf-8")
    before = policy.read_text(encoding="utf-8")
    assert cli.main(["repo", "add", "NewRepo", "--suite", "uv run pytest",
                     "--dry-run"]) == 0
    assert policy.read_text(encoding="utf-8") == before
    out = capsys.readouterr().out
    assert "quality.checks.NewRepo.suite" in out and "dry-run" in out
    # and when the file does not exist a dry run still creates nothing
    policy.unlink()
    assert cli.main(["repo", "add", "NewRepo", "--suite", "uv run pytest",
                     "--dry-run"]) == 0
    assert not policy.exists()


def test_doctor_unregistered_finding(tmp_path):
    """doctor's repo-unregistered row: a repo with live directive rows and no
    declared suite is named; a protected repo is never named."""
    from agentflow_loop import doctor
    ws = tmp_path / "ws"
    for name in ("LiveRepo", "PolicyRepo", "ProtectedRepo", "DoneRepo"):
        directives = ws / name / "docs" / "directives"
        directives.mkdir(parents=True)
        (ws / name / ".git").mkdir()
    for name in ("LiveRepo", "PolicyRepo", "ProtectedRepo"):
        (ws / name / "docs" / "directives" / "d.md").write_text(
            "# T\n\n| Status | Queued |\n", encoding="utf-8")
    (ws / "DoneRepo" / "docs" / "directives" / "d.md").write_text(
        "# T\n\n| Status | Done |\n", encoding="utf-8")
    policy = tmp_path / "policy.yaml"
    policy.write_text('repos: [PolicyRepo]\nquality:\n  checks:\n'
                      '    PolicyRepo:\n      suite: "x"\n', encoding="utf-8")
    st = SimpleNamespace(workspace=ws, protected=frozenset({"ProtectedRepo"}),
                         backlog_policy=policy)
    rows = doctor.repo_registration_checks(st)
    fails = [m for ok, m in rows if not ok]
    assert any("LiveRepo" in m for m in fails)
    assert not any("PolicyRepo" in m or "ProtectedRepo" in m or "DoneRepo" in m
                   for m in fails)
    assert doctor.severity(False, fails[0]) == "warn"
