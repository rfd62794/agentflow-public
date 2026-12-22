"""scanner_nodirs: the no-directives signature (repo + docs mtime), and the
cache file's load/save with missing, corrupt and unwritable inputs."""

import os
from pathlib import Path

import pytest

from directive_queue_mcp.scanner_nodirs import load_cache, nodirs_signature, save_cache

REPO_NS = 1_700_000_000_000_000_000
DOCS_NS = 1_700_000_100_000_000_000
DOCS_NS_MOVED = 1_700_000_200_000_000_000


def _set_mtime(path: Path, ns: int) -> None:
    os.utime(path, ns=(ns, ns))


def test_signature_missing_repo_is_none(tmp_path):
    assert nodirs_signature(tmp_path / "absent") is None


def test_signature_repo_without_docs_is_repo_mtime(tmp_path):
    repo = tmp_path / "Repo"
    repo.mkdir()
    _set_mtime(repo, REPO_NS)
    assert nodirs_signature(repo) == REPO_NS


def test_signature_adds_docs_mtime(tmp_path):
    repo = tmp_path / "Repo"
    (repo / "docs").mkdir(parents=True)
    _set_mtime(repo / "docs", DOCS_NS)
    _set_mtime(repo, REPO_NS)
    assert nodirs_signature(repo) == 3_400_000_100_000_000_000


def test_signature_moves_when_docs_mtime_moves(tmp_path):
    repo = tmp_path / "Repo"
    (repo / "docs").mkdir(parents=True)
    _set_mtime(repo, REPO_NS)
    _set_mtime(repo / "docs", DOCS_NS)
    before = nodirs_signature(repo)
    _set_mtime(repo / "docs", DOCS_NS_MOVED)
    after = nodirs_signature(repo)
    assert before == 3_400_000_100_000_000_000
    assert after == 3_400_000_200_000_000_000
    assert after != before


def test_signature_docs_that_is_a_file_still_counted(tmp_path):
    repo = tmp_path / "Repo"
    repo.mkdir()
    (repo / "docs").write_text("not a dir", encoding="utf-8")
    _set_mtime(repo / "docs", DOCS_NS)
    _set_mtime(repo, REPO_NS)
    assert nodirs_signature(repo) == 3_400_000_100_000_000_000


def test_load_cache_none_path_is_empty():
    assert load_cache(None) == {}


def test_load_cache_missing_file_is_empty(tmp_path):
    assert load_cache(tmp_path / "scanner-nodirs.json") == {}


def test_load_cache_reads_dict(tmp_path):
    path = tmp_path / "scanner-nodirs.json"
    path.write_text('{"Repo": 42}', encoding="utf-8")
    assert load_cache(path) == {"Repo": 42}


@pytest.mark.parametrize("text", ["[1, 2]", '"text"', "42", "null"])
def test_load_cache_non_dict_json_is_empty(tmp_path, text):
    path = tmp_path / "scanner-nodirs.json"
    path.write_text(text, encoding="utf-8")
    assert load_cache(path) == {}


def test_load_cache_corrupt_json_is_empty(tmp_path):
    path = tmp_path / "scanner-nodirs.json"
    path.write_text('{"Repo": ', encoding="utf-8")
    assert load_cache(path) == {}


def test_load_cache_invalid_utf8_is_empty(tmp_path):
    path = tmp_path / "scanner-nodirs.json"
    path.write_bytes(b'{"Repo": "\xff\xfe"}')
    assert load_cache(path) == {}


def test_load_cache_directory_path_is_empty(tmp_path):
    assert load_cache(tmp_path) == {}


def test_save_cache_none_path_is_noop(tmp_path):
    assert save_cache(None, {"Repo": 1}) is None
    assert list(tmp_path.iterdir()) == []


def test_save_cache_writes_sorted_indented_json(tmp_path):
    path = tmp_path / "state" / "scanner-nodirs.json"
    save_cache(path, {"b": {"sig": 2}, "a": 1})
    assert path.read_text(encoding="utf-8") == (
        '{\n "a": 1,\n "b": {\n  "sig": 2\n }\n}\n'
    )


def test_save_cache_round_trips_through_load(tmp_path):
    path = tmp_path / "scanner-nodirs.json"
    save_cache(path, {"Repo": 3_400_000_100_000_000_000})
    assert load_cache(path) == {"Repo": 3_400_000_100_000_000_000}


def test_save_cache_replaces_existing_and_leaves_no_tmp(tmp_path):
    path = tmp_path / "scanner-nodirs.json"
    save_cache(path, {"Repo": 1})
    save_cache(path, {"Other": 2})
    assert load_cache(path) == {"Other": 2}
    assert not (tmp_path / "scanner-nodirs.tmp").exists()


def test_save_cache_unwritable_parent_is_swallowed(tmp_path):
    blocker = tmp_path / "state"
    blocker.write_text("a file, not a dir", encoding="utf-8")
    path = blocker / "scanner-nodirs.json"
    assert save_cache(path, {"Repo": 1}) is None
    assert blocker.read_text(encoding="utf-8") == "a file, not a dir"


def test_save_cache_non_serialisable_raises_and_writes_nothing(tmp_path):
    path = tmp_path / "scanner-nodirs.json"
    with pytest.raises(TypeError):
        save_cache(path, {"Repo": object()})
    assert not path.exists()
