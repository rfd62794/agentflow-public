"""docs/children.json: a repo declares its child projects; the swarm addresses
them as `Repo/child-id`. Missing or malformed means no children, never an
error; `path_for` prefers `docs_path` so a child's docs can live away from its
code folder.
"""

import json
from pathlib import Path

import pytest

from agentflow_board import children


def _write(root: Path, text: str) -> Path:
    docs = root / "docs"
    docs.mkdir(parents=True, exist_ok=True)
    (docs / "children.json").write_text(text, encoding="utf-8")
    return root


def test_missing_file_returns_empty(tmp_path):
    assert children.load(tmp_path) == ()


def test_malformed_json_returns_empty(tmp_path):
    _write(tmp_path, "not json")
    assert children.load(tmp_path) == ()
    _write(tmp_path, "{}")
    assert children.load(tmp_path) == ()


def test_load_parses_optional_docs_path_and_sorts_by_id(tmp_path):
    _write(tmp_path, """[
        {"id": "bravo", "path": "games/bravo", "label": "Bravo"},
        {"id": "alpha", "path": "games/alpha", "label": "Alpha", "docs_path": "docs/demos/alpha"}
    ]""")
    loaded = children.load(tmp_path)
    assert len(loaded) == 2
    assert loaded[0].id == "alpha"
    assert loaded[0].docs_path == "docs/demos/alpha"
    assert loaded[1].id == "bravo"
    assert loaded[1].docs_path is None


def test_docs_path_takes_precedence_for_path_for(tmp_path):
    _write(tmp_path, """[
        {"id": "alpha", "path": "games/alpha", "label": "Alpha", "docs_path": "docs/demos/alpha"}
    ]""")
    assert children.path_for(tmp_path, "alpha") == Path("docs/demos/alpha")


def test_path_for_falls_back_to_path(tmp_path):
    _write(tmp_path, """[
        {"id": "bravo", "path": "games/bravo", "label": "Bravo"}
    ]""")
    assert children.path_for(tmp_path, "bravo") == Path("games/bravo")


def test_path_for_unknown_child_raises_keyerror(tmp_path):
    _write(tmp_path, "[]")
    with pytest.raises(KeyError):
        children.path_for(tmp_path, "missing")


def test_resolve_plain_repo(tmp_path):
    assert children.resolve("AgentFlow") == ("AgentFlow", None)


def test_resolve_repo_child_roundtrip(tmp_path):
    assert children.resolve("AgentFlow/alpha") == ("AgentFlow", "alpha")


def test_resolve_rejects_extra_slashes():
    with pytest.raises(ValueError):
        children.resolve("AgentFlow/alpha/extra")
    with pytest.raises(ValueError):
        children.resolve("AgentFlow//alpha")
    with pytest.raises(ValueError):
        children.resolve("/alpha")


def write(tmp_path, data, name: str = "Repo") -> Path:
    root = tmp_path / name
    docs = root / "docs"
    docs.mkdir(parents=True)
    path = docs / "children.json"
    path.write_bytes(json.dumps(data).encode("utf-8"))
    return root


def test_a_missing_file_is_no_children(tmp_path):
    assert children.load(tmp_path) == ()


def test_a_valid_file_loads_sorted_by_id(tmp_path):
    root = write(tmp_path, [
        {"id": "shoal", "path": "ts/src/games/shoal", "label": "Shoal"},
        {"id": "dissonance", "path": "games/dissonance", "label": "Dissonance",
         "docs_path": "docs/demos/dissonance"},
    ])
    loaded = children.load(root)
    assert [c.id for c in loaded] == ["dissonance", "shoal"]
    assert loaded[0].label == "Dissonance"
    assert loaded[0].docs_path == "docs/demos/dissonance"
    assert loaded[1].docs_path is None


def test_an_empty_list_is_no_children(tmp_path):
    assert children.load(write(tmp_path, [])) == ()


@pytest.mark.parametrize("data", [
    "not a list",
    [{"id": "shoal"}],                                   # no path
    [{"id": "", "path": "p", "label": "x"}],             # empty id
    [{"id": "shoal", "path": "p", "docs_path": 3}],      # docs_path not a string
    ["shoal"],                                           # entry not a mapping
])
def test_a_malformed_file_is_no_children_not_an_error(tmp_path, data):
    assert children.load(write(tmp_path, data)) == ()


def test_an_unreadable_file_is_no_children(tmp_path):
    root = tmp_path / "Repo"
    (root / "docs").mkdir(parents=True)
    (root / "docs" / "children.json").write_bytes(b"\xff\xfe not json")
    assert children.load(root) == ()


def test_resolve_splits_repo_and_child():
    assert children.resolve("Repo") == ("Repo", None)
    assert children.resolve("Repo/shoal") == ("Repo", "shoal")


def test_resolve_round_trips():
    for address in ("RFDGameStudio/dissonance", "Repo"):
        repo, child = children.resolve(address)
        assert child is None and repo == address \
            or f"{repo}/{child}" == address


@pytest.mark.parametrize("address", ["Repo/shoal/extra", "Repo/", "/shoal", ""])
def test_resolve_rejects_bad_addresses(address):
    with pytest.raises(ValueError):
        children.resolve(address)


def test_path_for_prefers_docs_path(tmp_path):
    root = write(tmp_path, [
        {"id": "dissonance", "path": "games/dissonance", "label": "Dissonance",
         "docs_path": "docs/demos/dissonance"},
        {"id": "shoal", "path": "ts/src/games/shoal", "label": "Shoal"},
    ])
    assert children.path_for(root, "dissonance") == Path("docs/demos/dissonance")
    assert children.path_for(root, "shoal") == Path("ts/src/games/shoal")


def test_path_for_never_requires_the_path_to_exist(tmp_path):
    root = write(tmp_path, [{"id": "shoal", "path": "ts/src/games/shoal",
                             "label": "Shoal"}])
    p = children.path_for(root, "shoal")
    assert p == Path("ts/src/games/shoal") and not (root / p).exists()


def test_path_for_unknown_child_raises(tmp_path):
    root = write(tmp_path, [{"id": "shoal", "path": "p", "label": "Shoal"}])
    with pytest.raises(KeyError):
        children.path_for(root, "nope")


def test_load_accepts_the_object_shape(tmp_path):
    root = write(tmp_path, {"version": 1, "children": [
        {"id": "a", "path": "p/a", "label": "A"},
    ]})
    loaded = children.load(root)
    assert len(loaded) == 1
    assert loaded[0].id == "a" and loaded[0].path == "p/a"


@pytest.mark.parametrize("data", [
    {"children": "x"},                       # children not a list
    {"version": 1},                          # no children key
])
def test_load_object_shape_with_bad_children_is_empty(tmp_path, data):
    assert children.load(write(tmp_path, data)) == ()


def test_verify_field_optional(tmp_path):
    root = write(tmp_path, [
        {"id": "a", "path": "p/a", "label": "A"},
        {"id": "b", "path": "p/b", "label": "B", "verify": "uv run x"},
    ])
    loaded = {c.id: c for c in children.load(root)}
    assert loaded["a"].verify is None
    assert loaded["b"].verify == "uv run x"
    bad = write(tmp_path, [{"id": "a", "path": "p", "label": "A", "verify": 3}],
                name="Repo2")
    assert children.load(bad) == ()
