"""repoman_child.resolve_context: `Repo/child` -> the child's working context
(RepoMan_Child_Context_Directive, 2026-10-12). Hermetic - every repo is a
tmp_path dir carrying its own docs/children.json; nothing touches a live
checkout.
"""

import json
from pathlib import Path

import pytest

from agentflow_loop import repoman_child

CHILDREN = [
    {"id": "shoal", "path": "ts/src/games/shoal", "label": "Shoal"},
    {"id": "dissonance", "path": "games/dissonance", "label": "Dissonance",
     "docs_path": "docs/demos/dissonance", "verify": "uv run check dissonance"},
]


def _repo(workspace: Path, data, name: str = "Repo") -> Path:
    """A repo under the workspace carrying docs/children.json with `data`."""
    docs = workspace / name / "docs"
    docs.mkdir(parents=True)
    (docs / "children.json").write_text(json.dumps(data), encoding="utf-8")
    return workspace / name


def test_bare_repo_returns_none(tmp_path):
    _repo(tmp_path, CHILDREN)
    assert repoman_child.resolve_context(tmp_path, "Repo") is None


def test_docs_path_drives_docs_dir_and_scope(tmp_path):
    _repo(tmp_path, CHILDREN)
    ctx = repoman_child.resolve_context(tmp_path, "Repo/dissonance")
    assert ctx.repo == "Repo" and ctx.child == "dissonance"
    assert ctx.docs_dir == "docs/demos/dissonance"
    assert ctx.scope_paths == ("games/dissonance", "docs/demos/dissonance")


def test_no_docs_path_means_docs_dir_is_path(tmp_path):
    _repo(tmp_path, CHILDREN)
    ctx = repoman_child.resolve_context(tmp_path, "Repo/shoal")
    assert ctx.docs_dir == "ts/src/games/shoal"
    assert ctx.scope_paths == ("ts/src/games/shoal",)


def test_direction_and_roadmap_probe_disk(tmp_path):
    root = _repo(tmp_path, CHILDREN)
    docs = root / "docs" / "demos" / "dissonance"
    docs.mkdir(parents=True)
    (docs / "DIRECTION.md").write_text("# dir\n", encoding="utf-8")
    ctx = repoman_child.resolve_context(tmp_path, "Repo/dissonance")
    assert ctx.direction_path == "docs/demos/dissonance/DIRECTION.md"
    assert ctx.roadmap_path is None


def test_unknown_child_keyerror_lists_known_ids(tmp_path):
    _repo(tmp_path, CHILDREN)
    with pytest.raises(KeyError) as exc:
        repoman_child.resolve_context(tmp_path, "Repo/missing")
    assert "missing" in str(exc.value)
    assert "shoal" in str(exc.value) and "dissonance" in str(exc.value)


def test_repo_without_children_json_raises_keyerror(tmp_path):
    (tmp_path / "Repo").mkdir()
    with pytest.raises(KeyError):
        repoman_child.resolve_context(tmp_path, "Repo/shoal")


@pytest.mark.parametrize("address", ["Repo/a/b", "Repo/"])
def test_bad_address_raises_valueerror(tmp_path, address):
    _repo(tmp_path, CHILDREN)
    with pytest.raises(ValueError):
        repoman_child.resolve_context(tmp_path, address)


def test_verify_cmd_flows_from_the_file(tmp_path):
    _repo(tmp_path, CHILDREN)
    assert repoman_child.resolve_context(tmp_path, "Repo/dissonance").verify_cmd \
        == "uv run check dissonance"
    assert repoman_child.resolve_context(tmp_path, "Repo/shoal").verify_cmd is None


def test_object_shape_resolves_the_same_as_list_shape(tmp_path):
    _repo(tmp_path, {"version": 1, "children": CHILDREN})
    ctx = repoman_child.resolve_context(tmp_path, "Repo/dissonance")
    assert ctx.docs_dir == "docs/demos/dissonance"
    assert ctx.scope_paths == ("games/dissonance", "docs/demos/dissonance")
    assert ctx.verify_cmd == "uv run check dissonance"
