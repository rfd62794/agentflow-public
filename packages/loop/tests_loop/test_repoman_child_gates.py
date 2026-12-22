"""repoman_child_gates tests: a hand-built ChildContext and inline directive
texts for the pure gates (no git, no files), then the `--child` CLI path
through repoman_check.dispatch on a tmp checkout carrying a children.json,
with gather stubbed exactly as test_repoman_gates.py does. The child=None
identity lives in test_repoman_gates.py itself."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from agentflow_loop import repoman_child_gates as cg
from agentflow_loop.repoman_child import ChildContext
from tests_loop.test_repoman_gates import _directive, _hits, _state


def _ctx(child="shoal", path="ts/src/games/shoal"):
    return ChildContext(repo="RFDGameStudio", child=child,
                        docs_dir=f"docs/demos/{child}",
                        scope_paths=(path, f"docs/demos/{child}"),
                        verify_cmd=None, direction_path=None,
                        roadmap_path=None)


_CTX = _ctx()
_OTHERS = (("brewfield", ("ts/src/games/brewfield",)),
           ("world_conquest", ("ts/src/games/world_conquest",)))


# --- child-filename ------------------------------------------------------------


@pytest.mark.parametrize("child_id,filename,ok", [
    ("shoal", "Shoal_Tide_Pools_Directive.md", True),
    ("shoal", "shoal_tide_pools_directive.md", True),
    ("shoal", "RepoMan_Tide_Pools_Directive.md", False),
    ("shoal", "ShoalX_Directive.md", False),
    ("shoal", "Shoal.md", False),
    ("world_conquest", "World_Conquest_Map_Directive.md", True),
    ("world_conquest", "WorldConquest_Map_Directive.md", True),
    ("world_conquest", "world-conquest_map_Directive.md", True),
    ("world_conquest", "World_Domination_Directive.md", False),
    ("brewfield", "Brewfield_Harvest_Directive.md", True),
])
def test_child_filename_slug_prefix(child_id, filename, ok):
    ctx = _ctx(child_id, f"ts/src/games/{child_id}")
    text = _directive(prose=f"1. Edit `ts/src/games/{child_id}/x.ts`.")
    hits = _hits(cg.child_gates(ctx, _OTHERS, filename, text),
                 "child-filename")
    assert bool(hits) == (not ok)
    for gate in hits:
        assert gate.severity == "error"


# --- child-scope gates ---------------------------------------------------------


def test_child_scope_foreign_names_the_other_child():
    text = _directive(prose="1. Edit `ts/src/games/brewfield/x.ts`.")
    gates = cg.child_gates(_CTX, _OTHERS, "Shoal_X_Directive.md", text)
    foreign = _hits(gates, "child-scope-foreign")
    assert foreign and foreign[0].severity == "error"
    assert "brewfield" in foreign[0].message
    assert "master" in foreign[0].message
    # nothing in its own scope either, so missing fires alongside
    assert _hits(gates, "child-scope-missing")


def test_own_scope_path_alone_gives_no_finding():
    text = _directive(prose="1. Edit `ts/src/games/shoal/x.ts` and "
                            "`docs/demos/shoal/ROADMAP.md`.")
    assert cg.child_gates(_CTX, _OTHERS, "Shoal_X_Directive.md", text) == []


def test_shared_path_warns_child_scope_outside_only():
    text = _directive(prose="1. Edit `ts/src/games/shoal/x.ts` and "
                            "`packages/engine/x.py`.")
    gates = cg.child_gates(_CTX, _OTHERS, "Shoal_X_Directive.md", text)
    assert [g.code for g in gates] == ["child-scope-outside"]
    assert gates[0].severity == "warn"
    assert "packages/engine/x.py" in gates[0].message


def test_no_scope_path_warns_child_scope_missing():
    text = _directive(prose="1. A thing with no paths.")
    gates = cg.child_gates(_CTX, _OTHERS, "Shoal_X_Directive.md", text)
    assert [g.code for g in gates] == ["child-scope-missing"]
    assert gates[0].severity == "warn"


def test_sandbox_needs_read_edit_entries_are_scope_paths():
    needs = ("Read(ts/src/games/brewfield/x.py), "
             "Edit(ts/src/games/shoal/y.py)")
    text = _directive(prose="1. Edit `ts/src/games/shoal/x.ts`.", needs=needs)
    gates = cg.child_gates(_CTX, _OTHERS, "Shoal_X_Directive.md", text)
    assert [g.code for g in gates] == ["child-scope-foreign"]
    assert "brewfield" in gates[0].message


# --- CLI -----------------------------------------------------------------------


_CHILDREN = [
    {"id": "shoal", "path": "ts/src/games/shoal", "label": "Shoal"},
    {"id": "brewfield", "path": "ts/src/games/brewfield", "label": "Brewfield"},
]


def _repo(tmp_path, name="RFDGameStudio"):
    repo = tmp_path / name
    (repo / ".git").mkdir(parents=True, exist_ok=True)
    (repo / "docs" / "directives").mkdir(parents=True, exist_ok=True)
    (repo / "docs" / "children.json").write_text(
        json.dumps(_CHILDREN), encoding="utf-8")
    return repo


def _dispatch(repo, monkeypatch, name, text, *, state=None, **extra):
    """repoman_check.dispatch on a children.json checkout, gather stubbed."""
    from agentflow_loop import repoman_gates_facts
    from agentflow_loop.cli_commands import repoman_check
    (repo / "docs" / "directives" / name).write_text(text, encoding="utf-8")
    monkeypatch.setattr(repoman_gates_facts, "gather",
                        lambda repo, run=None: state or _state())
    args = SimpleNamespace(repo=str(repo), files=[name], all_new=False,
                           measured_count=None, json_out=False, child=None)
    args.__dict__.update(extra)
    return repoman_check.dispatch(args)


def test_cli_child_conforming_batch_exits_0(tmp_path, monkeypatch, capsys):
    repo = _repo(tmp_path)
    name = "Shoal_Tide_Pools_Directive.md"
    state = _state(main_files=frozenset(
        {f"docs/directives/{name}", "tests/test_x.py"}))
    code = _dispatch(repo, monkeypatch, name,
                     _directive(prose="1. Edit `ts/src/games/shoal/x.ts`."),
                     state=state, child="shoal")
    out = capsys.readouterr().out
    assert code == 0 and "child-" not in out


def test_cli_child_violations_exit_1(tmp_path, monkeypatch, capsys):
    repo = _repo(tmp_path)
    name = "RepoMan_Tide_Pools_Directive.md"
    state = _state(main_files=frozenset(
        {f"docs/directives/{name}", "tests/test_x.py"}))
    code = _dispatch(repo, monkeypatch, name,
                     _directive(prose="1. Edit `ts/src/games/brewfield/x.ts`."),
                     state=state, child="shoal")
    out = capsys.readouterr().out
    assert code == 1
    assert "child-filename" in out and "child-scope-foreign" in out


def test_cli_child_unknown_exits_2_naming_known_ids(tmp_path, monkeypatch,
                                                   capsys):
    repo = _repo(tmp_path)
    code = _dispatch(repo, monkeypatch, "Shoal_X_Directive.md", _directive(),
                     child="nosuch")
    err = capsys.readouterr().err
    assert code == 2
    assert "nosuch" in err and "shoal" in err and "brewfield" in err


def test_cli_child_json_carries_the_gate_codes(tmp_path, monkeypatch, capsys):
    repo = _repo(tmp_path)
    name = "RepoMan_Tide_Pools_Directive.md"
    state = _state(main_files=frozenset(
        {f"docs/directives/{name}", "tests/test_x.py"}))
    code = _dispatch(repo, monkeypatch, name,
                     _directive(prose="1. Edit `ts/src/games/shoal/x.ts`."),
                     state=state, child="shoal", json_out=True)
    out = json.loads(capsys.readouterr().out)
    assert code == 1
    assert "child-filename" in {g["code"] for g in out["gates"]}


def test_cli_child_resolves_through_the_master_checkout(tmp_path,
                                                        monkeypatch):
    """A `<Repo>--<branch>` worktree names its child through the master's own
    dir: the worktree holds the batch, the sibling master's docs/children.json
    holds the children."""
    _repo(tmp_path)                                  # tmp_path/RFDGameStudio
    worktree = tmp_path / "RFDGameStudio--feat"
    (worktree / ".git").mkdir(parents=True)
    (worktree / "docs" / "directives").mkdir(parents=True)
    name = "RepoMan_Tide_Pools_Directive.md"
    state = _state(main_files=frozenset(
        {f"docs/directives/{name}", "tests/test_x.py"}))
    code = _dispatch(worktree, monkeypatch, name, _directive(),
                     state=state, child="shoal")
    assert code == 1            # the child resolved and child-filename fired
