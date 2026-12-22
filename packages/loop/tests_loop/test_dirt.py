"""Repo_Dirt_Classifier: fixture git repos classify to the right type, tag
and verdict - the report names every dirty checkout, clean ones stay silent.

The fixtures are real `git init` repos under tmp_path (same style as
tests_queue's conftest): the classifier shells out to git, so a fake is no
test. mtimes are aged with os.utime where a stale verdict matters - a fresh
file reads `active` by design.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import dirt, dirt_report


def _git(repo: Path, *args) -> str:
    r = subprocess.run(["git", "-C", str(repo), *map(str, args)],
                       capture_output=True, text=True)
    assert r.returncode == 0, f"git {' '.join(map(str, args))}: {r.stderr}"
    return r.stdout


def _write(repo: Path, rel: str, text: str) -> Path:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _commit_all(repo: Path, msg: str = "c") -> None:
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t",
         "commit", "-m", msg)


def _age(path: Path, days: float = 2.0) -> None:
    """Push a path's mtime back - fresh dirt reads `active`, so every stale
    verdict test ages the file first."""
    ts = time.time() - days * 86400
    os.utime(path, (ts, ts))


QUEUE_BLOCK = """<!-- queue:start -->
## Queue

| Field | Value |
|---|---|
| Status | Queued |
| Assigned to | devin |
| Branch | directive/foo |
| Base branch | main |

**Status log**
- queued
<!-- queue:end -->
"""

DIRECTIVE = "# Foo\n\nBody text outside the block.\n\n" + QUEUE_BLOCK + "\nEnd.\n"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A real git repo on `main` with one committed file."""
    repo = tmp_path / "RepoA"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _write(repo, "src/tool.py", "def tool():\n    return 1\n")
    _commit_all(repo)
    return repo


def _classify(repo: Path):
    return dirt.classify_repo(repo, runs=lambda: {}, alive=lambda rec: False)


def test_dirt_clean_repo_reports_nothing(repo: Path):
    assert _classify(repo) is None
    assert dirt.state_tags(repo) == frozenset()


def test_dirty_tracked_source_is_agent_code_commit_candidate(repo: Path):
    path = _write(repo, "src/tool.py", "def tool():\n    return 2\n")
    _age(path)
    row = _classify(repo)
    assert row.dirt_type == "agent-code"
    assert row.verdict == "commit-candidate"
    assert "src/tool.py" in row.evidence
    assert "dirty" in row.tags


def test_dirty_fresh_mtime_is_active(repo: Path):
    _write(repo, "src/tool.py", "def tool():\n    return 2\n")
    row = _classify(repo)
    assert row.dirt_type == "agent-code"
    assert row.verdict == "active"
    assert "fresh" in row.evidence


def test_dirty_change_already_on_another_branch_is_redundant(repo: Path):
    _git(repo, "checkout", "-b", "feature")
    _write(repo, "src/tool.py", "def tool():\n    return 99\n")
    _commit_all(repo, "feature work")
    _git(repo, "checkout", "main")
    path = _write(repo, "src/tool.py", "def tool():\n    return 99\n")
    _age(path)
    row = _classify(repo)
    assert row.dirt_type == "agent-code"
    assert row.verdict == "redundant"
    assert "already on a ref" in row.evidence


def test_dirty_change_already_on_origin_main_is_redundant(repo: Path):
    """The resolve-before-abandon check: a change present on origin/main is
    redundant, never a commit-candidate."""
    _write(repo, "src/tool.py", "def tool():\n    return 99\n")
    _commit_all(repo, "landed work")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(repo, "reset", "--soft", "HEAD~1")
    for rel in ("src/tool.py",):
        _age(repo / rel)
    row = _classify(repo)
    assert row.verdict == "redundant"


def test_dirt_queue_churn_new_transition_is_commit_candidate(repo: Path):
    _write(repo, "docs/directives/Foo.md", DIRECTIVE)
    _commit_all(repo)
    path = _write(repo, "docs/directives/Foo.md",
                  DIRECTIVE.replace("| Status | Queued |",
                                    "| Status | In progress |"))
    _age(path)
    row = _classify(repo)
    assert row.dirt_type == "queue-churn"
    assert row.verdict == "commit-candidate"


def test_dirt_queue_churn_identical_rewrite_is_redundant(repo: Path):
    """A block rewrite whose parsed state equals HEAD's - row respacing and
    an extra blank line - re-writes committed state and reads redundant."""
    _write(repo, "docs/directives/Foo.md", DIRECTIVE)
    _commit_all(repo)
    path = _write(repo, "docs/directives/Foo.md",
                  DIRECTIVE.replace("| Status | Queued |", "| Status |Queued|")
                           .replace("**Status log**", "**Status log**\n"))
    _age(path)
    row = _classify(repo)
    assert row.dirt_type == "queue-churn"
    assert row.verdict == "redundant"


def test_dirt_directive_body_edit_is_mixed_not_churn(repo: Path):
    _write(repo, "docs/directives/Foo.md", DIRECTIVE)
    _commit_all(repo)
    path = _write(repo, "docs/directives/Foo.md",
                  DIRECTIVE.replace("Body text outside the block.",
                                    "Rewritten body text."))
    _age(path)
    row = _classify(repo)
    assert row.dirt_type == "mixed"
    assert row.verdict == "needs-human"


def test_dirt_mixed_source_and_docs_is_mixed(repo: Path):
    _write(repo, "docs/n.md", "x\n")
    _commit_all(repo)
    a = _write(repo, "src/tool.py", "def tool():\n    return 2\n")
    b = _write(repo, "docs/n.md", "y\n")
    _age(a)
    _age(b)
    row = _classify(repo)
    assert row.dirt_type == "mixed"
    assert row.verdict == "needs-human"


def test_dirt_untracked_only_is_scratch(repo: Path):
    path = repo / ".claude"
    path.mkdir()
    (path / "note.txt").write_text("x", encoding="utf-8")
    _age(path)
    _age(path / "note.txt")
    row = _classify(repo)
    assert row.dirt_type == "scratch"
    assert row.verdict == "needs-human"
    assert "untracked" in row.evidence


def test_dirt_env_path_is_needs_human_even_when_fresh(repo: Path):
    _write(repo, ".env", "TOKEN=x\n")
    row = _classify(repo)
    assert row.verdict == "needs-human"
    assert "secret-looking" in row.evidence


def test_dirt_mid_rebase_tag(repo: Path):
    (repo / ".git" / "rebase-merge").mkdir()
    path = _write(repo, "src/tool.py", "def tool():\n    return 2\n")
    _age(path)
    row = _classify(repo)
    assert "mid-rebase" in row.tags
    assert row.verdict == "needs-human"


def test_dirt_mid_rebase_clean_tree_still_reports(repo: Path):
    (repo / ".git" / "rebase-merge").mkdir()
    row = _classify(repo)
    assert row is not None
    assert row.dirt_type == "clean"
    assert "mid-rebase" in row.tags


def test_dirt_diverged_tag(repo: Path):
    _git(repo, "checkout", "-b", "other")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t",
         "commit", "--allow-empty", "-m", "other")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(repo, "checkout", "main")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t",
         "commit", "--allow-empty", "-m", "local")
    _git(repo, "remote", "add", "origin", str(repo.parent / "fake-remote"))
    _git(repo, "branch", "--set-upstream-to=origin/main")
    path = _write(repo, "src/tool.py", "def tool():\n    return 2\n")
    _age(path)
    row = _classify(repo)
    assert "diverged" in row.tags
    assert "ahead 1/behind 1" in row.evidence


def test_dirt_unreachable_path(tmp_path: Path):
    row = _classify(tmp_path / "no-such-repo")
    assert row.tags == ("unreachable",)
    assert row.verdict == "needs-human"


def test_dirt_report_names_each_dirty_repo(tmp_path: Path):
    clean = tmp_path / "Clean"
    clean.mkdir()
    _git(clean, "init", "-b", "main")
    _write(clean, "a.py", "x = 1\n")
    _commit_all(clean)
    dirty_repo = tmp_path / "Dirty"
    dirty_repo.mkdir()
    _git(dirty_repo, "init", "-b", "main")
    _write(dirty_repo, "a.py", "x = 1\n")
    _commit_all(dirty_repo)
    path = _write(dirty_repo, "a.py", "x = 2\n")
    _age(path)
    lines = dirt_report.report_lines(SimpleNamespace(),
                                   repos=[clean, dirty_repo],
                                   runs=lambda: {}, alive=lambda rec: False)
    named = [ln for ln in lines if ln.startswith("dirt: Dirty")]
    assert len(named) == 1
    assert "agent-code" in named[0] and "commit-candidate" in named[0]
    assert not any(ln.startswith("dirt: Clean") for ln in lines)
    assert lines[-1].startswith("dirt: 1 of 2")


def test_dirt_doctor_checks_replay_the_record(tmp_path: Path):
    rec = {"at": "2026-11-17T10:00:00", "dirty": 2, "partial": False,
           "repos": {
               "Foo": {"type": "agent-code", "verdict": "commit-candidate",
                       "tags": ["dirty"], "path": "x", "evidence": "why one"},
               "Bar": {"type": "scratch", "verdict": "active",
                       "tags": ["dirty"], "path": "y", "evidence": "why two"},
           }}
    (tmp_path / "levels.json").write_text(json.dumps({"dirt": rec}),
                                          encoding="utf-8")
    rows = dirt_report.doctor_checks(SimpleNamespace(state_dir=tmp_path))
    by_name = {line.split()[1]: (ok, line) for ok, line in rows}
    assert by_name["Foo"] == (False, "dirt: Foo agent-code commit-candidate why one")
    assert by_name["Bar"] == (True, "dirt: Bar scratch active why two")


def test_dirt_doctor_checks_empty_without_record(tmp_path: Path):
    assert dirt_report.doctor_checks(SimpleNamespace(state_dir=tmp_path)) == []


def test_dirt_scan_partial_marks_itself(tmp_path: Path):
    """A spent budget cuts the scan honestly: a negative budget is already
    over before the first repo, so the break is deterministic on any timer."""
    rows, meta = dirt.scan(SimpleNamespace(), budget_s=-1.0,
                           repos=[tmp_path / "A", tmp_path / "B"],
                           runs=lambda: {}, alive=lambda rec: False)
    assert meta["partial"] is True
    assert meta["checked"] == 0
    assert rows == []


def test_dirt_scan_summary_shape(tmp_path: Path, repo: Path):
    path = _write(repo, "src/tool.py", "def tool():\n    return 2\n")
    _age(path)
    rec = dirt_report.scan_summary(SimpleNamespace(), now=None,
                                   repos=[repo], budget_s=None,
                                   runs=lambda: {}, alive=lambda rec2: False)
    assert rec["dirty"] == 1
    assert rec["repos"]["RepoA"]["type"] == "agent-code"
    assert rec["repos"]["RepoA"]["verdict"] == "commit-candidate"
    assert rec["partial"] is False


def test_dirt_state_tags_vocabulary(repo: Path):
    _write(repo, "src/tool.py", "def tool():\n    return 2\n")
    assert dirt.state_tags(repo) == frozenset({"dirty"})
    assert dirt.state_tags(repo.parent / "gone") == frozenset({"unreachable"})


# --- Review fixes (PR #1108): landed means AT A TIP, scans never write, UTF-8
# both sides, precise mid-operation tags, scan-level doctor rows.

def test_dirt_uncommitted_revert_is_not_redundant(repo: Path):
    """v1 -> v2 committed, worktree back to v1: v1's blob is in history but no
    tip holds it - discarding the revert would lose it, so never redundant."""
    _write(repo, "src/tool.py", "def tool():\n    return 2\n")
    _commit_all(repo, "v2")
    path = _write(repo, "src/tool.py", "def tool():\n    return 1\n")
    _age(path)
    row = _classify(repo)
    assert row.dirt_type == "agent-code"
    assert row.verdict == "commit-candidate"


def test_dirt_staged_rename_is_not_redundant(repo: Path):
    """`git mv` keeps the blob, so a blob-anywhere check called it landed; a
    rename is new tree state and never redundant."""
    _git(repo, "mv", "src/tool.py", "src/renamed.py")
    _age(repo / "src" / "renamed.py")
    row = _classify(repo)
    assert row.verdict == "commit-candidate"
    assert "src/renamed.py" in row.evidence


def _clone_with_origin(tmp_path: Path, repo: Path) -> Path:
    clone = tmp_path / "Clone"
    subprocess.run(["git", "clone", "-q", str(repo), str(clone)], check=True,
                   capture_output=True)
    return clone


def test_dirt_deleting_a_branch_added_file_is_not_redundant(tmp_path: Path, repo: Path):
    """A feature branch added new.py; deleting it in the worktree is not
    'landed' just because main/origin/main never had it."""
    clone = _clone_with_origin(tmp_path, repo)
    _git(clone, "checkout", "-q", "-b", "feature")
    _write(clone, "src/new.py", "NEW = 1\n")
    _commit_all(clone, "add new")
    (clone / "src" / "new.py").unlink()
    row = _classify(clone)
    assert row.dirt_type == "agent-code"
    assert row.verdict == "commit-candidate"
    assert "src/new.py" in row.evidence


def test_dirt_deletion_already_done_upstream_is_redundant(tmp_path: Path, repo: Path):
    """origin/main deleted the file after this checkout forked: the local
    deletion re-does landed work."""
    _write(repo, "src/old.py", "OLD = 1\n")
    _commit_all(repo, "add old")
    clone = _clone_with_origin(tmp_path, repo)
    _git(repo, "rm", "-q", "src/old.py")
    _commit_all(repo, "drop old")
    _git(clone, "fetch", "-q")
    (clone / "src" / "old.py").unlink()
    row = _classify(clone)
    assert row.verdict == "redundant"


def test_dirt_scan_never_writes_to_the_checkout(repo: Path):
    """No index refresh, no index.lock, no ref/stash movement: a plain `git
    status` would rewrite .git/index here (tool.py's stat info is stale)."""
    _write(repo, "src/other.py", "x = 1\n")
    _commit_all(repo)
    later = time.time() + 2                           # past the index's 1s stamp, no wait
    os.utime(repo / "src" / "tool.py", (later, later))  # same content, new stat
    _age(_write(repo, "src/other.py", "x = 2\n"))
    index = repo / ".git" / "index"
    before = (index.read_bytes(), index.stat().st_mtime_ns,
              _git(repo, "rev-parse", "HEAD"), _git(repo, "stash", "list"))
    rows, _meta = dirt.scan(SimpleNamespace(), repos=[repo],
                            runs=lambda: {}, alive=lambda rec: False)
    assert rows and rows[0].dirt_type == "agent-code"
    assert dirt.state_tags(repo) == frozenset({"dirty"})
    after = (index.read_bytes(), index.stat().st_mtime_ns,
             _git(repo, "rev-parse", "HEAD"), _git(repo, "stash", "list"))
    assert after == before
    assert not (repo / ".git" / "index.lock").exists()


def test_dirt_non_ascii_directive_under_a_cp1252_locale(repo: Path, monkeypatch):
    """Windows decodes text=True output as cp1252: UTF-8 'Á' (0xC3 0x81) then
    raises, and other characters mojibake against the UTF-8 file read. The
    wrapper reproduces that locale for any call that does not pin utf-8."""
    text = DIRECTIVE.replace("Body text", "Body Á → résumé — text")
    _write(repo, "docs/directives/Foo.md", text)
    _commit_all(repo)
    path = _write(repo, "docs/directives/Foo.md",
                  text.replace("| Status | Queued |", "| Status |Queued|"))
    _age(path)
    real = subprocess.run

    def cp1252_run(*a, **kw):
        if kw.get("text"):
            kw.setdefault("encoding", "cp1252")
        return real(*a, **kw)

    monkeypatch.setattr(subprocess, "run", cp1252_run)
    row = _classify(repo)
    assert row.dirt_type == "queue-churn"
    assert row.verdict == "redundant"


@pytest.mark.parametrize("marker, tag", [("MERGE_HEAD", "mid-merge"),
                                         ("CHERRY_PICK_HEAD", "mid-cherry-pick")])
def test_dirt_mid_merge_and_cherry_pick_tags(repo: Path, marker: str, tag: str):
    """The report names the precise operation; state_tags keeps the flush
    vocabulary, where all three read mid-rebase."""
    head = _git(repo, "rev-parse", "HEAD").strip()
    (repo / ".git" / marker).write_text(head + "\n", encoding="utf-8")
    _age(_write(repo, "src/tool.py", "def tool():\n    return 2\n"))
    row = _classify(repo)
    assert tag in row.tags
    assert row.verdict == "needs-human"
    assert "mid-rebase" in dirt.state_tags(repo)


def test_dirt_scan_level_doctor_rows_are_not_repo_ids(tmp_path: Path):
    from agentflow_loop import doctor
    repos = {f"R{i:02d}": {"type": "scratch", "verdict": "needs-human"}
             for i in range(dirt_report.ROW_CAP + 2)}
    (tmp_path / "levels.json").write_text(json.dumps({"dirt": {
        "repos": repos, "partial": True, "checked": 3, "total": 9}}),
        encoding="utf-8")
    rows = dirt_report.doctor_checks(SimpleNamespace(state_dir=tmp_path))
    ids = {doctor._classify(line, 1)[0] for _ok, line in rows[-2:]}
    assert ids == {"dirt_watch"}
