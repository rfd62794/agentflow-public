"""repoman_child_doctor.child_checks and its repoman_runbook_checks wiring
(RepoMan_Child_Doctor_Directive, 2026-10-12). Hermetic: every repo is a
tmp_path dir carrying its own docs/children.json; nothing touches a live
checkout or the real grants file.
"""

import json
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import doctor, repoman_child_doctor, repoman_runbook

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


def _repo(root: Path, name="DemoRepo", children=None) -> Path:
    """A master repo under root carrying the runbook files and, when
    `children` is given, docs/children.json declaring those ids - each with
    docs_path docs/demos/<id>, the master-repo convention."""
    repo = root / name
    docs = repo / "docs"
    docs.mkdir(parents=True, exist_ok=True)
    for f in ("REPOMAN.md", "DIRECTION.md", "ROADMAP.md"):
        (docs / f).write_text("# x\n", encoding="utf-8")
    if children is not None:
        data = [{"id": cid, "path": f"src/{cid}", "label": cid,
                 "docs_path": f"docs/demos/{cid}"} for cid in children]
        (docs / "children.json").write_text(json.dumps(data), encoding="utf-8")
    return repo


def _demo(repo: Path, cid: str, files=("DIRECTION.md", "ROADMAP.md")):
    """docs/demos/<cid>/ holding the given orientation files."""
    d = repo / "docs" / "demos" / cid
    d.mkdir(parents=True, exist_ok=True)
    for name in files:
        (d / name).write_text("# x\n", encoding="utf-8")


def _checks(ws):
    return repoman_runbook.repoman_runbook_checks(SimpleNamespace(workspace=ws))


def test_repo_without_children_json_adds_no_rows(tmp_path, monkeypatch):
    ws = _config(tmp_path, monkeypatch, GRANT)
    _repo(ws)
    assert _checks(ws) == [
        (True, "repoman-runbook: DemoRepo has the runbook files")]


def test_warn_row_names_only_the_missing_files(tmp_path, monkeypatch):
    ws = _config(tmp_path, monkeypatch, GRANT)
    repo = _repo(ws, children=["alpha", "beta"])
    _demo(repo, "alpha")
    _demo(repo, "beta", files=("DIRECTION.md",))
    rows = _checks(ws)
    assert rows[1:] == [
        (False, "repoman-runbook: DemoRepo/beta lacks ROADMAP.md")]
    assert "DIRECTION.md" not in rows[1][1]


def test_more_than_eight_lacking_collapses_to_one_row(tmp_path, monkeypatch):
    ws = _config(tmp_path, monkeypatch, GRANT)
    _repo(ws, children=[f"c{i:02d}" for i in range(1, 11)])
    fails = [m for ok, m in _checks(ws) if not ok]
    assert fails == ["repoman-runbook: DemoRepo: 10 of 10 children lack "
                     "DIRECTION.md/ROADMAP.md (first: c01, c02, c03, c04, c05)"]


def test_clean_master_prints_one_ok_row(tmp_path, monkeypatch):
    ws = _config(tmp_path, monkeypatch, GRANT)
    repo = _repo(ws, children=["alpha", "beta"])
    _demo(repo, "alpha")
    _demo(repo, "beta")
    rows = _checks(ws)
    assert all(ok for ok, _ in rows)
    assert rows[-1] == (True, "repoman-runbook: DemoRepo children all have "
                              "DIRECTION.md and ROADMAP.md")


def test_direction_folder_without_a_child_is_drift(tmp_path, monkeypatch):
    ws = _config(tmp_path, monkeypatch, GRANT)
    repo = _repo(ws, children=["alpha"])
    _demo(repo, "alpha")
    _demo(repo, "ghost", files=("DIRECTION.md",))
    fails = [m for ok, m in _checks(ws) if not ok]
    assert fails == ["repoman-runbook: DemoRepo: docs/demos/ghost/DIRECTION.md "
                     "has no entry in docs/children.json"]


def test_every_failing_row_maps_to_warn_severity(tmp_path):
    demo = _repo(tmp_path, children=["lone"])
    _demo(demo, "lone", files=("DIRECTION.md",))       # a per-child row
    _demo(demo, "ghost", files=("DIRECTION.md",))      # a drift row
    _repo(tmp_path, name="OtherRepo",
          children=[f"c{i:02d}" for i in range(1, 11)])  # a collapsed row
    rows = repoman_child_doctor.child_checks(tmp_path, ["DemoRepo", "OtherRepo"])
    fails = [m for ok, m in rows if not ok]
    assert any("lone" in m and "lacks" in m for m in fails)
    assert any("10 of 10 children lack" in m for m in fails)
    assert any("no entry in docs/children.json" in m for m in fails)
    assert all(doctor.severity(False, m) == "warn" for m in fails)


def test_malformed_children_json_adds_no_rows(tmp_path, monkeypatch):
    ws = _config(tmp_path, monkeypatch, GRANT)
    repo = _repo(ws)
    (repo / "docs" / "children.json").write_text("{ not json", encoding="utf-8")
    assert _checks(ws) == [
        (True, "repoman-runbook: DemoRepo has the runbook files")]


def test_a_repo_with_no_grant_gets_no_child_rows(tmp_path, monkeypatch):
    ws = _config(tmp_path, monkeypatch,
                 GRANT.replace('"DemoRepo"', '"GrantedRepo"'))
    _repo(ws, name="GrantedRepo")
    _repo(ws, children=["alpha"])                    # DemoRepo is ungranted
    assert _checks(ws) == [
        (True, "repoman-runbook: GrantedRepo has the runbook files")]


def test_twelve_child_fixture_rows(tmp_path):
    repo = _repo(tmp_path, children=[f"demo{i:02d}" for i in range(1, 13)])
    for i in range(1, 11):
        _demo(repo, f"demo{i:02d}")
    _demo(repo, "demo11", files=("DIRECTION.md",))
    _demo(repo, "ghost", files=("DIRECTION.md",))
    assert repoman_child_doctor.child_checks(tmp_path, ["DemoRepo"]) == [
        (False, "repoman-runbook: DemoRepo/demo11 lacks ROADMAP.md"),
        (False, "repoman-runbook: DemoRepo/demo12 lacks "
                "DIRECTION.md, ROADMAP.md"),
        (False, "repoman-runbook: DemoRepo: docs/demos/ghost/DIRECTION.md "
                "has no entry in docs/children.json"),
    ]
