"""discover_repos: scratch clones of a sibling that are not registered repos,
an unusable index (fail open), and unreadable entries."""

from pathlib import Path

import pytest

from directive_queue_mcp import scanner
from directive_queue_mcp.scanner import (
    discover_repos,
    discover_repos_report,
    registered_repo_index,
    summarize_findings,
)

# The real Agents/REPOS.md shape: a prose preamble, `##` sections, a header and
# separator row per table, backticked first column, and a row wrapped onto
# continuation lines.
REPOS_MD = """\
# Repo Index

One-line orientation for every project under `C:\\Github`.

## Group B

| Repo | What it is |
|---|---|
| `Text_Extract_Tool` | Python text-extraction tool. |
| `Sample_Pipeline` | Data pipeline: a stage state machine
  and a cloud job. |
| `ExampleMCP` | Example MCP server. |

## Other

| Repo | What it is |
|---|---|
| `LocalOnly` | has only a local remote |
"""


def _repo(root: Path, name: str, remotes: dict | None = None) -> Path:
    path = root / name
    (path / ".git").mkdir(parents=True)
    lines = []
    for rname, url in (remotes or {}).items():
        lines += [f'[remote "{rname}"]', f"\turl = {url}"]
    (path / ".git" / "config").write_text("\n".join(lines), encoding="utf-8")
    return path


def _index(root: Path, text: str = REPOS_MD, *, newline: str | None = None) -> None:
    (root / "Agents").mkdir(exist_ok=True)
    with open(root / "Agents" / "REPOS.md", "w", encoding="utf-8", newline=newline) as fh:
        fh.write(text)


def _names(repos):
    return [p.name for p in repos]


@pytest.fixture
def ws(tmp_path):
    _index(tmp_path)
    _repo(tmp_path, "ExampleMCP", {"origin": "git@github.com:acct/ExampleMCP.git"})
    return tmp_path


# ------------------------------------------------------------- the index parse

def test_index_parses_the_real_repos_md_format(tmp_path):
    names, problem = registered_repo_index(_ws_with(tmp_path, REPOS_MD))
    assert problem is None
    assert names == {"text_extract_tool", "sample_pipeline", "examplemcp", "localonly"}


def test_index_parse_tolerates_crlf_bom_bold_and_bare_names(tmp_path):
    text = ("\ufeff| Repo | What |\r\n|---|---|\r\n| **Bold_Name** | x |\r\n"
            "| `Tick` | x |\r\n| Plain-Name | x |\r\n")
    _index(tmp_path, text, newline="")
    names, problem = registered_repo_index(tmp_path)
    assert problem is None and names == {"bold_name", "tick", "plain-name"}


def test_index_parse_takes_every_name_in_the_first_cell(tmp_path):
    text = "\n".join([
        "| Repo | What |", "|---|---|",
        "| `A` / `B` | two names |",
        "| `Legacy_Repo` (old) | note after the name |",
        "| `C`, `D` and `E` | list |",
        "| **Bold** (note) | bold with trailing text |",
        "| Plain trailing text | bare |",
        "| `Only` | x | `NotAName` |",
    ])
    names, problem = registered_repo_index(_ws_with(tmp_path, text))
    assert problem is None
    assert names == {"a", "b", "legacy_repo", "c", "d", "e", "bold", "plain", "only"}


def _ws_with(root, text):
    _index(root, text)
    return root


@pytest.mark.parametrize("text, problem", [
    ("", "no repo rows"),
    ("garbled \x00\x01 not a table\nrepo list: a, b, c\n", "no repo rows"),
    ("| Repo | What |\n|---|---|\n", "no repo rows"),
])
def test_empty_or_garbled_index_is_unusable(tmp_path, text, problem):
    assert registered_repo_index(_ws_with(tmp_path, text)) == (frozenset(), problem)


def test_missing_index_is_unusable(tmp_path):
    assert registered_repo_index(tmp_path) == (frozenset(), "missing")


def test_unreadable_index_is_unusable(tmp_path, monkeypatch):
    _index(tmp_path)
    real = Path.read_text

    def read_text(self, *a, **k):
        if self.name == "REPOS.md":
            raise PermissionError("denied")
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", read_text)
    assert registered_repo_index(tmp_path) == (frozenset(), "unreadable (PermissionError)")


# ----------------------------------------------- fail open on an unusable index

@pytest.mark.parametrize("how", ["missing", "unreadable", "empty", "garbled"])
def test_unusable_index_skips_nothing_on_the_unregistered_rule(tmp_path, monkeypatch, how):
    sibling = _repo(tmp_path, "ExampleMCP", {"origin": "git@github.com:a/C.git"})
    _repo(tmp_path, "examplemcp-verify-probe", {"origin": str(sibling)})
    if how == "unreadable":
        _index(tmp_path)
        real = Path.read_text
        monkeypatch.setattr(Path, "read_text", lambda self, *a, **k: (_ for _ in ()).throw(
            PermissionError("denied")) if self.name == "REPOS.md" else real(self, *a, **k))
    elif how == "empty":
        _index(tmp_path, "")
    elif how == "garbled":
        _index(tmp_path, "\x00\x01 nothing here")
    repos, findings = discover_repos_report(tmp_path)
    assert _names(repos) == ["ExampleMCP", "examplemcp-verify-probe"]
    assert len(findings) == 1 and findings[0].startswith("Agents/REPOS.md: index unusable (")
    assert summarize_findings(findings).startswith("scan: repo index unusable (")


# ------------------------------------------------- the unregistered clone rule

def test_clone_of_a_sibling_is_skipped_with_a_finding(ws):
    _repo(ws, "examplemcp-verify-probe", {"origin": str(ws / "ExampleMCP")})
    repos, findings = discover_repos_report(ws)
    assert _names(repos) == ["ExampleMCP"]
    assert findings == ["examplemcp-verify-probe: unregistered checkout"]
    assert _names(discover_repos(ws)) == ["ExampleMCP"]


@pytest.mark.parametrize("url", ["{root}/ExampleMCP", "{root}\\ExampleMCP\\.git",
                                 "file:///{root}/ExampleMCP", "../ExampleMCP"])
def test_clone_url_shapes_that_point_at_a_sibling(ws, url):
    _repo(ws, "scratch-x", {"origin": url.format(root=str(ws).replace("\\", "/"))})
    assert _names(discover_repos(ws)) == ["ExampleMCP"]


@pytest.mark.parametrize("url", [
    "C:/elsewhere/mirror.git",                        # bare mirror outside the workspace
    "\\\\server\\share\\Repo.git",                    # UNC share (never touched)
    "//server/share/Repo.git",
    "{root}/NotACheckout",                            # inside, but not a checkout
    "{root}/scratch-x",                               # itself
    "https://github.com/a/R.git", "git@gitlab.com:a/R.git", "ssh://git@host/a/R.git",
])
def test_remotes_that_are_not_a_sibling_clone_keep_the_repo(ws, url):
    (ws / "NotACheckout").mkdir()
    _repo(ws, "scratch-x", {"origin": url.format(root=str(ws).replace("\\", "/"))})
    assert _names(discover_repos(ws)) == ["ExampleMCP", "scratch-x"]


def test_one_outside_remote_keeps_a_repo_with_a_sibling_remote(ws):
    _repo(ws, "Mixed", {"origin": str(ws / "ExampleMCP"), "backup": "C:/mirrors/Mixed.git"})
    assert "Mixed" in _names(discover_repos(ws))


def test_no_remote_gitfile_and_unreadable_config_keep_the_repo(ws):
    _repo(ws, "FreshInit")
    (ws / "SubmoduleLike").mkdir()
    (ws / "SubmoduleLike" / ".git").write_text("gitdir: ../.git/modules/x", encoding="utf-8")
    assert _names(discover_repos(ws)) == ["ExampleMCP", "FreshInit", "SubmoduleLike"]


def test_an_indexed_repo_with_a_sibling_remote_is_still_scanned(ws):
    _repo(ws, "LocalOnly", {"origin": str(ws / "ExampleMCP")})        # listed in REPOS_MD
    assert "LocalOnly" in _names(discover_repos(ws))


def test_a_directives_folder_does_not_save_a_scratch_clone(ws):
    """A keep-rule on docs/directives was rejected: a clone carries its
    source's directives, so it would keep exactly the clones we mean to skip."""
    clone = _repo(ws, "examplemcp-verify-probe", {"origin": str(ws / "ExampleMCP")})
    (clone / "docs" / "directives").mkdir(parents=True)
    (clone / "docs" / "directives" / "d.md").write_text("# d\n", encoding="utf-8")
    assert _names(discover_repos(ws)) == ["ExampleMCP"]


# ---------------------------------------------------------- the prefix rule

def test_prefix_rule_hits_a_real_agentflow_verify_name_unless_indexed(tmp_path):
    """Pre-existing risk: the agentflow-verify- prefix alone used to hide a real
    repo that happened to carry it. An index listing now exempts it; the
    janitor lease is still honoured."""
    _index(tmp_path)
    _repo(tmp_path, "agentflow-verify-tools", {"origin": "https://github.com/a/avt.git"})
    assert discover_repos(tmp_path) == []
    _index(tmp_path, REPOS_MD + "| `agentflow-verify-tools` | real |\n")
    assert _names(discover_repos(tmp_path)) == ["agentflow-verify-tools"]
    (tmp_path / "agentflow-verify-tools.janitor.json").write_text("{}", encoding="utf-8")
    assert discover_repos(tmp_path) == []


def test_real_repo_with_verify_inside_its_name_is_scanned(ws):
    _repo(ws, "id-verify-service", {"origin": "git@github.com:a/ids.git"})
    assert "id-verify-service" in _names(discover_repos(ws))


def test_leading_verify_dash_is_still_scratch_by_name_pre_existing(ws):
    """Pre-existing (is_scratch, unchanged here): any name STARTING `verify-`
    is scratch even with a real GitHub remote, and the index does not exempt it."""
    _repo(ws, "Verify-Tool", {"origin": "https://github.com/a/Verify-Tool.git"})
    assert "Verify-Tool" not in _names(discover_repos(ws))


# ------------------------------------------------------------ unreadable probes

def test_unreadable_git_probe_is_a_finding_and_the_scan_completes(ws, monkeypatch):
    bad = _repo(ws, "locked-clone")
    real_exists = Path.exists

    def exists(self):
        if self == bad / ".git":
            raise PermissionError("denied")
        return real_exists(self)

    monkeypatch.setattr(Path, "exists", exists)
    repos, findings = discover_repos_report(ws)
    assert _names(repos) == ["ExampleMCP"]
    assert findings == ["locked-clone: unreadable (PermissionError)"]
    assert summarize_findings(findings) == "scan: 1 unreadable: locked-clone"


def test_unreadable_lease_probe_is_a_finding_not_a_crash(ws, monkeypatch):
    bad = _repo(ws, "agentflow-verify-locked")
    _index(ws, REPOS_MD + "| `agentflow-verify-locked` | x |\n")      # reaches the lease probe
    real_exists = Path.exists

    def exists(self):
        if self.name == f"{bad.name}.janitor.json":
            raise PermissionError("denied")
        return real_exists(self)

    monkeypatch.setattr(Path, "exists", exists)
    repos, findings = discover_repos_report(ws)
    assert _names(repos) == ["ExampleMCP"]
    assert findings == ["agentflow-verify-locked: unreadable (PermissionError)"]


def test_unreadable_is_dir_probe_is_a_finding(ws, monkeypatch):
    bad = ws / "weird"
    bad.mkdir()
    real_is_dir = Path.is_dir

    def is_dir(self):
        if self == bad:
            raise PermissionError("denied")
        return real_is_dir(self)

    monkeypatch.setattr(Path, "is_dir", is_dir)
    repos, findings = discover_repos_report(ws)
    assert _names(repos) == ["ExampleMCP"]
    assert findings == ["weird: unreadable (PermissionError)"]


def test_summary_line_names_the_index_problem():
    assert summarize_findings(["Agents/REPOS.md: index unusable (missing)"]) ==         "scan: repo index unusable (missing)"


def test_summary_line_names_both_kinds():
    line = summarize_findings(["a: unregistered checkout", "b: unreadable (PermissionError)"])
    assert line == "scan: skipped 1 unregistered checkout: a; 1 unreadable: b"
    assert summarize_findings([]) == ""


def test_findings_are_logged_once_per_process(ws, caplog):
    scanner._REPORTED.clear()
    _repo(ws, "x-verify-probe", {"origin": str(ws / "ExampleMCP")})
    with caplog.at_level("WARNING", logger=scanner.__name__):
        discover_repos(ws)
        discover_repos(ws)
    assert len([r for r in caplog.records if "x-verify-probe" in r.getMessage()]) == 1
