"""scratch_clones: index parsing, remote reads, sibling-clone proof, summary line."""

import os
from pathlib import Path

import pytest

from directive_queue_mcp.scratch_clones import (
    _local_path_of,
    git_remote_urls,
    is_clone_of_workspace_sibling,
    registered_repo_index,
    summarize_findings,
    unregistered_checkout,
)

INDEX_MD = """\
# Repo Index

| Repo | What it is |
|---|---|
| `Alpha` | backticked |
| **Beta** | bold bare |
| Gamma (note) | bare with note |
| `Delta` / `Epsilon` | several names |
| `Zeta` (note) | trailing note |
| ALPHA | same name, other case |
| `:-:` | separator-like, dropped |
| Project | header-like, dropped |
"""


def _index(root: Path, text: str) -> None:
    (root / "Agents").mkdir(exist_ok=True)
    (root / "Agents" / "REPOS.md").write_text(text, encoding="utf-8")


def _repo(root: Path, name: str, config: str | None = None) -> Path:
    path = root / name
    (path / ".git").mkdir(parents=True)
    if config is not None:
        (path / ".git" / "config").write_text(config, encoding="utf-8")
    return path


def _remote(url: str) -> str:
    return f'[core]\n\tbare = false\n[remote "origin"]\n\turl = {url}\n'


def _workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    (ws / "Alpha" / ".git").mkdir(parents=True)
    (ws / "Scratch" / ".git").mkdir(parents=True)
    (ws / "Plain").mkdir()
    return ws


def test_index_missing(tmp_path):
    assert registered_repo_index(tmp_path) == (frozenset(), "missing")


def test_index_without_repo_rows(tmp_path):
    _index(tmp_path, "# Repo Index\n\nJust prose.\n\n| Repo | What |\n|---|---|\n")
    assert registered_repo_index(tmp_path) == (frozenset(), "no repo rows")


def test_index_names_in_every_cell_form(tmp_path):
    _index(tmp_path, INDEX_MD)
    names, problem = registered_repo_index(tmp_path)
    assert names == frozenset({"alpha", "beta", "gamma", "delta", "epsilon", "zeta"})
    assert problem is None


def test_index_bom_is_stripped(tmp_path):
    (tmp_path / "Agents").mkdir()
    (tmp_path / "Agents" / "REPOS.md").write_bytes(b"\xef\xbb\xbf| `Alpha` | x |\n")
    assert registered_repo_index(tmp_path) == (frozenset({"alpha"}), None)


def test_index_unreadable_when_path_is_a_directory(tmp_path):
    (tmp_path / "Agents" / "REPOS.md").mkdir(parents=True)
    names, problem = registered_repo_index(tmp_path)
    assert names == frozenset()
    assert problem.startswith("unreadable (") and problem.endswith(")")


def test_remote_urls_only_from_remote_section_url_keys(tmp_path):
    config = (
        "[core]\n\turl = https://example.invalid/core\n"
        '[remote "origin"]\n\turl = https://example.invalid/a.git\n'
        "\tfetch = +refs/heads/*:refs/remotes/origin/*\n"
        '[REMOTE "up"]\n\turlbase = https://example.invalid/ignored\n'
        "\tURL = https://example.invalid/b.git\n"
        '[branch "main"]\n\tremote = origin\n'
        '[remote "empty"]\n\turl =\n'
    )
    repo = _repo(tmp_path, "Repo", config)
    assert git_remote_urls(repo) == [
        "https://example.invalid/a.git",
        "https://example.invalid/b.git",
    ]


def test_remote_urls_empty_for_config_without_remotes(tmp_path):
    assert git_remote_urls(_repo(tmp_path, "Bare", "[core]\n\tbare = false\n")) == []


def test_remote_urls_none_when_config_unreadable(tmp_path):
    gitfile = tmp_path / "GitFile"
    gitfile.mkdir()
    (gitfile / ".git").write_text("gitdir: ../elsewhere\n", encoding="utf-8")
    assert git_remote_urls(gitfile) is None
    assert git_remote_urls(tmp_path / "Nothing") is None


def test_local_path_rejects_unc_and_network_urls(tmp_path):
    base = tmp_path / "Me"
    assert _local_path_of("\\\\server\\share\\Alpha", base) is None
    assert _local_path_of("//server/share/Alpha", base) is None
    assert _local_path_of("https://github.com/rfd62794/Alpha.git", base) is None
    assert _local_path_of("git@github.com:rfd62794/Alpha.git", base) is None
    assert _local_path_of("Alpha/sub", base) is None


def test_local_path_resolves_relative_against_base(tmp_path):
    base = tmp_path / "ws" / "Me"
    expect = os.path.normcase(os.path.normpath(str(tmp_path / "ws" / "Alpha")))
    assert _local_path_of("../Alpha", base) == expect


@pytest.mark.windows_only(reason="drive-letter, MSYS and file:///C: remotes only name a folder "
                           "under Windows path rules (normpath turns \\ into a separator, "
                           "normcase folds the drive letter)")
def test_local_path_normalises_drive_msys_and_file_urls(tmp_path):
    expect = os.path.normcase(os.path.normpath("C:/GitHub/Alpha"))
    assert _local_path_of("C:\\GitHub\\Alpha", tmp_path) == expect
    assert _local_path_of("/c/GitHub/Alpha", tmp_path) == expect
    assert _local_path_of("file:///C:/GitHub/Alpha", tmp_path) == expect


def test_sibling_clone_when_every_remote_is_a_checkout_in_workspace(tmp_path):
    ws = _workspace(tmp_path)
    scratch = ws / "Scratch"
    alpha = str(ws / "Alpha")
    assert is_clone_of_workspace_sibling([alpha], scratch, ws) is True
    assert is_clone_of_workspace_sibling([alpha.replace("\\", "/")], scratch, ws) is True
    assert is_clone_of_workspace_sibling(["../Alpha"], scratch, ws) is True
    assert is_clone_of_workspace_sibling([alpha, str(ws / "Alpha" / "sub")], scratch, ws) is True
    assert is_clone_of_workspace_sibling([alpha, "https://example.invalid/x.git"], scratch, ws) is False


def test_sibling_clone_rejects_empty_and_unproven_remotes(tmp_path):
    ws = _workspace(tmp_path)
    scratch = ws / "Scratch"
    outside = tmp_path / "elsewhere" / "Alpha"
    (outside / ".git").mkdir(parents=True)
    lookalike = tmp_path / "ws2" / "Alpha"
    (lookalike / ".git").mkdir(parents=True)
    assert is_clone_of_workspace_sibling([], scratch, ws) is False
    assert is_clone_of_workspace_sibling([str(ws / "Plain")], scratch, ws) is False
    assert is_clone_of_workspace_sibling([str(ws / "Missing")], scratch, ws) is False
    assert is_clone_of_workspace_sibling([str(scratch)], scratch, ws) is False
    assert is_clone_of_workspace_sibling([str(outside)], scratch, ws) is False
    assert is_clone_of_workspace_sibling([str(lookalike)], scratch, ws) is False
    assert is_clone_of_workspace_sibling([str(ws)], scratch, ws) is False
    assert is_clone_of_workspace_sibling(["\\\\server\\share\\Alpha"], scratch, ws) is False


def test_unregistered_checkout_fires_only_on_positive_proof(tmp_path):
    ws = _workspace(tmp_path)
    scratch = ws / "Scratch"
    (scratch / ".git" / "config").write_text(_remote(str(ws / "Alpha")), encoding="utf-8")
    assert unregistered_checkout(scratch, [], ws) is True
    assert unregistered_checkout(scratch, ["scratch"], ws) is False
    assert unregistered_checkout(scratch, [], ws, index_ok=False) is False


def test_unregistered_checkout_keeps_repos_without_proof(tmp_path):
    ws = _workspace(tmp_path)
    scratch = ws / "Scratch"
    cfg = scratch / ".git" / "config"
    cfg.write_text(_remote("https://example.invalid/Alpha.git"), encoding="utf-8")
    assert unregistered_checkout(scratch, [], ws) is False
    cfg.write_text(
        _remote(str(ws / "Alpha")) + '[remote "up"]\n\turl = https://example.invalid/x.git\n',
        encoding="utf-8",
    )
    assert unregistered_checkout(scratch, [], ws) is False
    cfg.write_text("[core]\n\tbare = false\n", encoding="utf-8")
    assert unregistered_checkout(scratch, [], ws) is False
    fresh = _repo(ws, "Fresh")
    assert unregistered_checkout(fresh, [], ws) is False
    gitfile = ws / "GitFile"
    gitfile.mkdir()
    (gitfile / ".git").write_text("gitdir: ../elsewhere\n", encoding="utf-8")
    assert unregistered_checkout(gitfile, [], ws) is False


def test_summarize_empty_and_unregistered_plural():
    assert summarize_findings([]) == ""
    assert summarize_findings(["x: unregistered checkout"]) == (
        "scan: skipped 1 unregistered checkout: x"
    )
    assert summarize_findings([
        "b: unregistered checkout",
        "a: unregistered checkout",
        "a: unregistered checkout",
    ]) == "scan: skipped 2 unregistered checkouts: a, b"


def test_summarize_truncates_names_to_three():
    four = [f"{n}: unregistered checkout" for n in "abcd"]
    assert summarize_findings(four) == "scan: skipped 4 unregistered checkouts: a, b, c, ..."
    unread = [f"{n}: unreadable (PermissionError)" for n in "wxyz"]
    assert summarize_findings(unread) == "scan: 4 unreadable: w, x, y, ..."
    three = [f"{n}: unreadable (OSError)" for n in "pqr"]
    assert summarize_findings(three) == "scan: 3 unreadable: p, q, r"


def test_summarize_index_and_other_findings():
    assert summarize_findings(["Agents/REPOS.md: index unusable missing"]) == (
        "scan: repo index unusable missing"
    )
    assert summarize_findings(["Agents/REPOS.md: something"]) == "scan: repo index unusable"
    assert summarize_findings(["x: weird"]) == "scan: x: weird"
    assert summarize_findings(["bare"]) == "scan: bare"


def test_summarize_orders_unregistered_then_unreadable_then_other():
    findings = [
        "z: weird",
        "b: unreadable (OSError)",
        "a: unregistered checkout",
        "Agents/REPOS.md: index unusable missing",
    ]
    assert summarize_findings(findings) == (
        "scan: skipped 1 unregistered checkout: a; 1 unreadable: b; "
        "repo index unusable missing; z: weird"
    )
