from pathlib import Path

from directive_queue_mcp.scanner import (
    dir_size,
    discover_directive_files,
    discover_repos,
    is_scratch,
    parse_directive,
    queue_name,
    refill_candidates,
    repo_root,
    scan_workspace,
    scratch_dirs,
    scratch_line,
)

DIRECTIVE_WITH_HEADER = """\
# Some Repo — Example Directive

## §5 Quick Reference

| Key | Value |
|---|---|
| Status | Queued |
| Assigned to | Devin |
| Test baseline | 42 |
"""

DIRECTIVE_NO_HEADER_PARTIAL = """\
# Some Repo — Older Directive

## Completion Criteria

- [x] Step one done
- [x] Step two done
- [ ] Step three not done
"""

DIRECTIVE_NO_HEADER_DONE = """\
# Some Repo — Finished Directive

- [x] Everything done
- [x] Also this
"""

DIRECTIVE_NO_SIGNAL_AT_ALL = """\
# Some Repo — Ancient Directive, No Checklist, No Header

Just prose. Completion evidence lives in a separate completion report
this scanner never looks at.
"""

DIRECTIVE_TEMPLATE_PLACEHOLDER = """\
# Some Repo — Unfilled

| Status | {{Drafted | Queued | In Progress | Done}} |
| Assigned to | {{name, or "unassigned"}} |
"""


def _write(tmp_path: Path, repo: str, filename: str, content: str) -> Path:
    directives_dir = tmp_path / repo / "docs" / "directives"
    directives_dir.mkdir(parents=True, exist_ok=True)
    (tmp_path / repo / ".git").mkdir(parents=True, exist_ok=True)
    path = directives_dir / filename
    path.parent.mkdir(parents=True, exist_ok=True)   # 'rebuild/X.md' fixtures
    path.write_text(content, encoding="utf-8")
    return path


def _write_toplevel(tmp_path: Path, repo: str, filename: str,
                    content: str) -> Path:
    directives_dir = tmp_path / repo / "directives"
    directives_dir.mkdir(parents=True, exist_ok=True)
    (tmp_path / repo / ".git").mkdir(parents=True, exist_ok=True)
    path = directives_dir / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def test_discover_directive_files_finds_top_level_directives_dir(tmp_path):
    path = _write_toplevel(tmp_path, "Gateway", "002-slack.md",
                           DIRECTIVE_WITH_HEADER)
    files = discover_directive_files(tmp_path / "Gateway")
    assert files == [path]


def test_top_level_directives_union_and_naming(tmp_path):
    docs_path = _write(tmp_path, "Both", "a.md", DIRECTIVE_WITH_HEADER)
    top_path = _write_toplevel(tmp_path, "Both", "b.md", DIRECTIVE_WITH_HEADER)
    files = discover_directive_files(tmp_path / "Both")
    assert set(files) == {docs_path, top_path}
    assert queue_name(top_path) == "b.md"
    assert repo_root(top_path) == tmp_path / "Both"


def test_discover_repos_only_finds_git_dirs(tmp_path):
    _write(tmp_path, "RealRepo", "Directive-001.md", DIRECTIVE_WITH_HEADER)
    (tmp_path / "NotARepo").mkdir()
    repos = discover_repos(tmp_path)
    assert [p.name for p in repos] == ["RealRepo"]


def test_discover_repos_skips_verify_clone_by_name(tmp_path):
    _write(tmp_path, "RealRepo", "d.md", DIRECTIVE_WITH_HEADER)
    _write(tmp_path, "agentflow-verify-abc", "d.md", DIRECTIVE_WITH_HEADER)
    repos = discover_repos(tmp_path)
    assert [p.name for p in repos] == ["RealRepo"]


def test_discover_repos_never_stats_git_in_a_verify_clone(tmp_path, monkeypatch):
    """Disposable verify clones are excluded by name before any `.git` probe:
    a Windows-permissioned leftover must not kill the whole workspace scan."""
    _write(tmp_path, "RealRepo", "d.md", DIRECTIVE_WITH_HEADER)
    clone = tmp_path / "agentflow-verify-denied"
    clone.mkdir()
    real_exists = Path.exists

    def guarded_exists(self):
        if self == clone / ".git":
            raise PermissionError("denied")
        return real_exists(self)

    monkeypatch.setattr(Path, "exists", guarded_exists)
    assert [p.name for p in discover_repos(tmp_path)] == ["RealRepo"]


def test_discover_repos_skips_folder_with_janitor_lease(tmp_path):
    _write(tmp_path, "Scratch", "d.md", DIRECTIVE_WITH_HEADER)
    (tmp_path / "Scratch.janitor.json").write_text(
        '{"pid": 1, "started": 0}', encoding="utf-8"
    )
    assert discover_repos(tmp_path) == []


def test_discover_repos_keeps_folder_without_janitor_lease(tmp_path):
    _write(tmp_path, "Scratch2", "d.md", DIRECTIVE_WITH_HEADER)
    repos = discover_repos(tmp_path)
    assert [p.name for p in repos] == ["Scratch2"]


def test_discover_repos_keeps_a_repo_named_agentflow(tmp_path):
    """The prefix is `agentflow-verify-`, not `agentflow` — the real
    AgentFlow repo must still be discovered."""
    _write(tmp_path, "AgentFlow", "d.md", DIRECTIVE_WITH_HEADER)
    repos = discover_repos(tmp_path)
    assert [p.name for p in repos] == ["AgentFlow"]


def _git_file_repo(tmp_path, name, gitdir):
    repo = tmp_path / name
    (repo / "docs" / "directives").mkdir(parents=True)
    (repo / ".git").write_text(f"gitdir: {gitdir}\n", encoding="utf-8")
    (repo / "docs" / "directives" / "d.md").write_text(DIRECTIVE_WITH_HEADER, encoding="utf-8")


def test_discover_repos_skips_linked_worktrees(tmp_path):
    """A `.git` FILE pointing at <main>/.git/worktrees/<name> is a linked
    worktree: its directive copies would double-count the main repo's rows. A
    normal repo, a plain `.git` dir and a submodule-style `.git` file stay."""
    _write(tmp_path, "RealRepo", "d.md", DIRECTIVE_WITH_HEADER)
    main = (tmp_path / "RealRepo").as_posix()
    _git_file_repo(tmp_path, "RealRepo_wt", f"{main}/.git/worktrees/RealRepo_wt")
    _git_file_repo(tmp_path, "WinWt", main.replace("/", "\\") + r"\.git\worktrees\WinWt")
    _git_file_repo(tmp_path, "SubRepo", "../Parent/.git/modules/SubRepo")
    assert [p.name for p in discover_repos(tmp_path)] == ["RealRepo", "SubRepo"]
    assert "RealRepo_wt" not in [p.name for p in discover_repos(tmp_path, ignore=[])]


def test_discover_repos_keeps_a_worktree_whose_main_checkout_is_outside(tmp_path):
    """The only checkout of a repo in this workspace being a linked worktree
    (main lives elsewhere) must not drop the repo from the scan."""
    ws = tmp_path / "ws"
    ws.mkdir()
    _git_file_repo(ws, "OnlyWt", "C:/Elsewhere/OnlyRepo/.git/worktrees/OnlyWt")
    assert [p.name for p in discover_repos(ws)] == ["OnlyWt"]


def test_discover_repos_keeps_a_unc_worktree_and_never_touches_the_filesystem(
        tmp_path, monkeypatch):
    """A UNC gitdir would open an SMB connection (NTLM leak) if resolved or
    stat'ed: it is kept as "main checkout not in the workspace", untouched."""
    from pathlib import Path
    ws = tmp_path / "ws"
    ws.mkdir()
    _git_file_repo(ws, "UncWt", "\\\\host\\share\\repo/.git/worktrees/x")
    _git_file_repo(ws, "UncWt2", "//host/share/repo/.git/worktrees/y")
    real_resolve, real_is_dir = Path.resolve, Path.is_dir

    def guard(real):
        def inner(self, *a, **k):
            if "host" in str(self):
                raise AssertionError(f"touched UNC path {self}")
            return real(self, *a, **k)
        return inner

    monkeypatch.setattr(Path, "resolve", guard(real_resolve))
    monkeypatch.setattr(Path, "is_dir", guard(real_is_dir))
    assert [p.name for p in discover_repos(ws)] == ["UncWt", "UncWt2"]


def test_discover_directive_files_finds_md_only(tmp_path):
    directives_dir = _write(tmp_path, "Repo", "Directive-001.md", DIRECTIVE_WITH_HEADER).parent
    (directives_dir / "notes.txt").write_text("not a directive")
    files = discover_directive_files(tmp_path / "Repo")
    assert [f.name for f in files] == ["Directive-001.md"]


def test_discover_directive_files_excludes_template(tmp_path):
    """TEMPLATE.md is the unfilled scaffold copy, never a real directive —
    scanning it in produced a bogus Queued entry on 2026-09-22 (agentflow-tick
    added a queue block to ExampleReportingToolkit's TEMPLATE.md)."""
    directives_dir = _write(tmp_path, "Repo", "Directive-001.md", DIRECTIVE_WITH_HEADER).parent
    (directives_dir / "TEMPLATE.md").write_text(DIRECTIVE_WITH_HEADER, encoding="utf-8")
    files = discover_directive_files(tmp_path / "Repo")
    assert [f.name for f in files] == ["Directive-001.md"]


def test_parse_directive_prefers_explicit_status_header(tmp_path):
    path = _write(tmp_path, "Repo", "d.md", DIRECTIVE_WITH_HEADER)
    info = parse_directive("Repo", path)
    assert info.explicit_status == "Queued"
    assert info.assigned_to == "Devin"
    assert info.status == "Queued"
    assert info.is_actionable is True


def test_checklist_counts_are_still_exposed_but_dont_drive_status(tmp_path):
    """Checklist counts are informational (see scanner.py's docstring on
    is_actionable for why: this workspace's directives are specs whose
    boxes are never checked off retroactively, done or not — a
    partially-checked directive is not more "in progress" than a
    zero-checked one)."""
    path = _write(tmp_path, "Repo", "d.md", DIRECTIVE_NO_HEADER_PARTIAL)
    info = parse_directive("Repo", path)
    assert info.explicit_status is None
    assert info.checked_count == 2
    assert info.unchecked_count == 1
    assert info.is_actionable is False
    assert "predates Status convention" in info.status


BOLD_LABEL_STATUS_DIRECTIVE = """\
# SvcHostConfig-style Directive

**Status:** Draft — awaiting Robert's review before assignment to Devin
**Assigned to:** Devin
"""

BOLD_LABEL_SUPERSEDED_DIRECTIVE = """\
# Some Repo — Old Directive

**Status:** Superseded by Directive 030
"""


def test_bold_label_status_format_is_recognized(tmp_path):
    """SvcHostConfig uses '**Status:** value' on its own line, not a
    table row — a real, pre-existing convention this scanner must
    support rather than dictating table-row syntax to every repo."""
    path = _write(tmp_path, "Repo", "d.md", BOLD_LABEL_STATUS_DIRECTIVE)
    info = parse_directive("Repo", path)
    assert info.explicit_status == "Draft — awaiting Robert's review before assignment to Devin"
    assert info.assigned_to == "Devin"
    assert info.is_actionable is True


def test_superseded_is_treated_as_done(tmp_path):
    path = _write(tmp_path, "Repo", "d.md", BOLD_LABEL_SUPERSEDED_DIRECTIVE)
    info = parse_directive("Repo", path)
    assert info.is_actionable is False


def test_implemented_past_tense_is_done_but_bare_imperative_is_not(tmp_path):
    """Real SvcHostConfig directives use both phrasings for the same
    bare word — only the past-tense form is a safe done-signal."""
    done_content = "# D\n\n**Status:** Implemented and verified on Test_001\n"
    not_done_content = "# D\n\n**Status:** Approved — implement immediately\n"
    done_info = parse_directive("Repo", _write(tmp_path, "Repo1", "d.md", done_content))
    not_done_info = parse_directive("Repo", _write(tmp_path, "Repo2", "d.md", not_done_content))
    assert done_info.is_actionable is False
    assert not_done_info.is_actionable is True


def test_status_matching_is_substring_not_exact(tmp_path):
    """Real directives phrase 'done' variably — confirmed against a
    real Svc_Dashboard directive using 'Completed and deployed'."""
    content = DIRECTIVE_WITH_HEADER.replace("| Status | Queued |", "| Status | Completed and deployed |")
    path = _write(tmp_path, "Repo", "d.md", content)
    info = parse_directive("Repo", path)
    assert info.is_actionable is False


def test_fully_checked_directive_without_header_is_not_actionable(tmp_path):
    path = _write(tmp_path, "Repo", "d.md", DIRECTIVE_NO_HEADER_DONE)
    info = parse_directive("Repo", path)
    assert info.is_actionable is False


def test_no_signal_at_all_is_not_flagged_actionable(tmp_path):
    """Silence (no header, no checklist) must not default to 'pending' —
    a workspace with hundreds of finished historical directives that
    track completion elsewhere would otherwise look entirely on fire."""
    path = _write(tmp_path, "Repo", "d.md", DIRECTIVE_NO_SIGNAL_AT_ALL)
    info = parse_directive("Repo", path)
    assert info.explicit_status is None
    assert info.checklist_total == 0
    assert info.is_actionable is False
    assert "predates Status convention" in info.status


def test_unfilled_template_placeholders_are_not_treated_as_real_values(tmp_path):
    path = _write(tmp_path, "Repo", "d.md", DIRECTIVE_TEMPLATE_PLACEHOLDER)
    info = parse_directive("Repo", path)
    assert info.explicit_status is None
    assert info.assigned_to is None


def test_scan_workspace_across_multiple_repos(tmp_path):
    _write(tmp_path, "RepoA", "a.md", DIRECTIVE_WITH_HEADER)
    _write(tmp_path, "RepoB", "b.md", DIRECTIVE_NO_HEADER_DONE)
    results = scan_workspace(tmp_path)
    assert {r.repo for r in results} == {"RepoA", "RepoB"}
    assert len(results) == 2


from directive_queue_mcp import queue_block as qb


def test_queue_block_wins_over_legacy_row(tmp_path):
    repo = tmp_path / "Repo"
    (repo / "docs" / "directives").mkdir(parents=True)
    text = DIRECTIVE_WITH_HEADER + "\n" + qb.render(qb.QueueState("Review", "claude", "directive/x")) + "\n"
    path = repo / "docs" / "directives" / "d.md"
    path.write_text(text, encoding="utf-8")
    info = parse_directive("Repo", path)
    assert info.has_queue_block
    assert info.explicit_status == "Review"
    assert info.assigned_to == "claude"
    assert info.branch == "directive/x"
    assert info.queue_label == "Review"
    assert info.is_actionable


def test_queue_block_done_is_not_actionable(tmp_path):
    path = tmp_path / "d.md"
    path.write_text("# T\n\n" + qb.render(qb.QueueState("Done")) + "\n", encoding="utf-8")
    assert not parse_directive("Repo", path).is_actionable


def test_legacy_status_gets_legacy_label(tmp_path):
    path = tmp_path / "d.md"
    path.write_text("# T\n\n| Status | Ready for implementation |\n", encoding="utf-8")
    info = parse_directive("Repo", path)
    assert not info.has_queue_block
    assert info.queue_label == "Queued (legacy)"


# --- refill_candidates: intent in DIRECTION.md + no active directive = a Draft stub ---

import os

from directive_queue_mcp import config


DIRECTION_WITH_STEPS = """\
# Demo — Direction

## Purpose

A thing.

## Next steps (in priority order)

1. Ship the refill pass
2. Then another thing

## Do not

Nothing.
"""

DIRECTION_TEMPLATE_ONLY = """\
# Demo — Direction

## Next steps (in priority order)

1. {{Concrete, directive-sized next step — small enough for one dispatch}}
2. {{...}}
3. {{...}}

{{Link existing Draft/Queued directives where they cover a step.
When the list empties, this project is done or needs fresh direction —
either is a deliberate state, neither should spawn work by itself.}}
"""

DONE_BLOCK = "# D\n\n" + qb.render(qb.QueueState("Done")) + "\n"


def _direction(tmp_path: Path, repo: str, content: str = DIRECTION_WITH_STEPS) -> Path:
    root = tmp_path / repo
    docs = root / "docs"
    docs.mkdir(parents=True, exist_ok=True)
    (root / ".git").mkdir(exist_ok=True)
    (docs / "DIRECTION.md").write_text(content, encoding="utf-8")
    return root


def test_refill_lists_a_repo_with_intent_and_no_active_directive(tmp_path):
    _direction(tmp_path, "Repo")
    _write(tmp_path, "Repo", "old.md", DONE_BLOCK)
    found = refill_candidates(tmp_path)
    assert [c.repo for c in found] == ["Repo"]
    assert found[0].excerpt == "Ship the refill pass"
    assert found[0].phase == ""
    assert found[0].direction == tmp_path / "Repo" / "docs" / "DIRECTION.md"


def test_refill_still_lists_a_repo_with_no_directives_dir(tmp_path):
    _direction(tmp_path, "Repo")
    assert [c.repo for c in refill_candidates(tmp_path)] == ["Repo"]


def test_refill_skips_a_repo_with_an_active_directive(tmp_path):
    _direction(tmp_path, "Repo")
    _write(tmp_path, "Repo", "d.md", DIRECTIVE_WITH_HEADER)     # | Status | Queued |
    assert refill_candidates(tmp_path) == []


def test_refill_treats_review_and_blocked_as_active_too(tmp_path):
    """An item awaiting Robert's Done or a requeue is still open work - the repo
    is covered, so no refill stub on top of it."""
    _direction(tmp_path, "Repo")
    _write(tmp_path, "Repo", "r.md", "# D\n\n" + qb.render(qb.QueueState("Review")))
    _write(tmp_path, "Repo", "b.md", "# D\n\n" + qb.render(qb.QueueState("Blocked")))
    assert refill_candidates(tmp_path) == []


def test_refill_skips_empty_and_template_next_steps(tmp_path):
    _direction(tmp_path, "Templated", DIRECTION_TEMPLATE_ONLY)
    _direction(tmp_path, "Empty", "# D\n\n## Next steps\n\n\n## Do not\n")
    _direction(tmp_path, "MarkersOnly", "# D\n\n## Next steps\n\n1. \n- \n")
    assert refill_candidates(tmp_path) == []


def test_refill_never_lists_a_protected_repo(tmp_path, monkeypatch):
    _direction(tmp_path, "SecretRepo")
    monkeypatch.setattr(config, "PROTECTED_REPOS", frozenset({"SecretRepo"}))
    assert refill_candidates(tmp_path) == []
    # Callers can also widen the exclusion without touching config.
    monkeypatch.setattr(config, "PROTECTED_REPOS", frozenset())
    assert refill_candidates(tmp_path, protected={"SecretRepo"}) == []


def test_refill_skips_board_inactive_repos(tmp_path):
    _direction(tmp_path, "Repo")
    assert refill_candidates(tmp_path, inactive={"Repo"}) == []


def test_refill_suggested_phase_is_max_plus_one(tmp_path):
    _direction(tmp_path, "Repo")
    _write(tmp_path, "Repo", "Phase033_Older.md", DONE_BLOCK)
    _write(tmp_path, "Repo", "row.md", "# D\n\n| Phase | 040 |\n" + DONE_BLOCK)
    _write(tmp_path, "Repo", "label.md", "# D\n\nPhase: 39 done already.\n" + DONE_BLOCK)
    assert refill_candidates(tmp_path)[0].phase == "041"


def test_refill_phase_is_empty_when_nothing_is_numbered(tmp_path):
    _direction(tmp_path, "Repo")
    _write(tmp_path, "Repo", "unnumbered.md", DONE_BLOCK)
    assert refill_candidates(tmp_path)[0].phase == ""


def test_refill_phase_convention_follows_the_newest_done(tmp_path):
    _direction(tmp_path, "Repo")
    phased = _write(tmp_path, "Repo", "Phase033_Older.md", DONE_BLOCK)
    plain = _write(tmp_path, "Repo", "Done_Other.md", DONE_BLOCK)
    os.utime(phased, (1000, 1000))
    os.utime(plain, (2000, 2000))          # newest Done has no PhaseNNN_ name
    assert refill_candidates(tmp_path)[0].phase_convention is False
    os.utime(phased, (3000, 3000))         # now the PhaseNNN_ file is the newest Done
    assert refill_candidates(tmp_path)[0].phase_convention is True


def test_refill_excerpt_strips_list_markers_and_truncates_nothing_short(tmp_path):
    _direction(tmp_path, "Repo", "# D\n\n## Next steps\n\n-  Fix the flaky pulse check\n")
    assert refill_candidates(tmp_path)[0].excerpt == "Fix the flaky pulse check"


# --- is_scratch / the discovery filter (Repo_Registration_Command_Directive) ---

def test_is_scratch_covers_each_audit_shape_and_the_ignore_list():
    """The shapes the 2026-10-10 audit named, case-insensitive; plain repo names pass."""
    for name in ("rfd-merge-a", "RFD-MERGE-B", "PrivyBot-backup", "x-backup-old",
                 "_PrivyBot-dup-review-x", "_backups", ".backups", "verify-pr496"):
        assert is_scratch(name)
    assert is_scratch("OddName", ignore=["OddName"])
    for name in ("AgentFlow", "RFDGameStudio", "verify", "mybackup", "backup-repo"):
        assert not is_scratch(name)


def test_discovery_skips_scratch(tmp_path):
    """Every scratch shape is skipped even when it carries a .git dir; a real
    repo name still surfaces."""
    for name in ("rfd-merge-x1", "PrivyBot-backup", "PrivyBot-backup-2026",
                 "_backups", ".backups", "verify-pr496"):
        _write(tmp_path, name, "d.md", DIRECTIVE_WITH_HEADER)
    _write(tmp_path, "RealRepo", "d.md", DIRECTIVE_WITH_HEADER)
    assert [p.name for p in discover_repos(tmp_path)] == ["RealRepo"]


def test_discovery_ignore_list_is_honoured(tmp_path, monkeypatch):
    """[install] discovery_ignore marks extra names scratch - via the explicit
    kwarg and via AGENTFLOW_CONFIG when the kwarg is left at None."""
    _write(tmp_path, "RealRepo", "d.md", DIRECTIVE_WITH_HEADER)
    _write(tmp_path, "ScratchRepo", "d.md", DIRECTIVE_WITH_HEADER)
    assert [p.name for p in discover_repos(tmp_path, ignore=["ScratchRepo"])] == ["RealRepo"]
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[install]\ndiscovery_ignore = ["ScratchRepo"]\n', encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    assert [p.name for p in discover_repos(tmp_path)] == ["RealRepo"]


def test_scratch_line_reports_names_count_and_size(tmp_path):
    """The doctor's workspace-scratch-dirs line: skipped names, a count and
    their total size; .worktrees and .claude - the harness's own dirs - are
    skipped by discovery but never reported as clutter."""
    (tmp_path / "rfd-merge-x").mkdir()
    (tmp_path / "rfd-merge-x" / "f.bin").write_bytes(b"x" * 100)
    (tmp_path / "_backups").mkdir()
    (tmp_path / ".worktrees").mkdir()
    (tmp_path / ".claude").mkdir()
    (tmp_path / "RealRepo").mkdir()
    line = scratch_line(tmp_path)
    assert [p.name for p in scratch_dirs(tmp_path)] == ["_backups", "rfd-merge-x"]
    assert line.startswith("workspace-scratch-dirs: 2 dirs")
    assert "rfd-merge-x" in line and "_backups" in line
    assert ".worktrees" not in line and ".claude" not in line and "RealRepo" not in line
    assert dir_size(tmp_path / "rfd-merge-x") == 100
    empty = tmp_path / "empty_ws"
    empty.mkdir()
    assert scratch_line(empty) is None


# --- subdirectories of docs/directives/ (the rebuild/ basename collision) ----


def test_discover_directive_files_recurses_into_subdirectories(tmp_path):
    """Repos keep archive/rebuild/history subdirs of directives; a twin under
    one is a real queue row, invisible to the old top-level glob."""
    _write(tmp_path, "Repo", "Top.md", DIRECTIVE_WITH_HEADER)
    _write(tmp_path, "Repo", "rebuild/Top.md", DIRECTIVE_WITH_HEADER)
    _write(tmp_path, "Repo", "archive/nested/Deep.md", DIRECTIVE_WITH_HEADER)
    files = discover_directive_files(tmp_path / "Repo")
    assert sorted(queue_name(f) for f in files) == [
        "Top.md", "archive/nested/Deep.md", "rebuild/Top.md"]
    assert sorted(f.name for f in files) == ["Deep.md", "Top.md", "Top.md"]


def test_recursion_still_excludes_template(tmp_path):
    directives_dir = _write(tmp_path, "Repo", "Top.md", DIRECTIVE_WITH_HEADER).parent
    sub = directives_dir / "rebuild"
    sub.mkdir()
    (sub / "TEMPLATE.md").write_text(DIRECTIVE_WITH_HEADER, encoding="utf-8")
    assert [f.name for f in discover_directive_files(tmp_path / "Repo")] == ["Top.md"]


def test_queue_name_is_the_path_beneath_docs_directives(tmp_path):
    """The queue's row key: identical to the basename for top-level files (so
    every existing record still matches), the subdir path otherwise, and the
    basename for anything outside a directives/ tree."""
    top = _write(tmp_path, "Repo", "Foo.md", DIRECTIVE_WITH_HEADER)
    sub = _write(tmp_path, "Repo", "rebuild/Foo.md", DIRECTIVE_WITH_HEADER)
    assert queue_name(top) == "Foo.md"
    assert queue_name(sub) == "rebuild/Foo.md"
    assert queue_name(tmp_path / "elsewhere" / "Bar.md") == "Bar.md"


def test_subdir_rows_scan_as_distinct_infos_with_queue_names(tmp_path):
    top = _write(tmp_path, "Repo", "Twin.md", DIRECTIVE_WITH_HEADER)
    sub = _write(tmp_path, "Repo", "rebuild/Twin.md", DIRECTIVE_WITH_HEADER)
    infos = {i.path: i for i in scan_workspace(tmp_path)}
    assert infos[top].queue_name == "Twin.md"
    assert infos[sub].queue_name == "rebuild/Twin.md"


def test_repo_root_walks_past_a_directives_subdir(tmp_path):
    """The self-commit root is the same checkout however deep the row sits -
    rebuild/Foo.md's repo root is Foo.md's, not docs/."""
    top = _write(tmp_path, "Repo", "Foo.md", DIRECTIVE_WITH_HEADER)
    sub = _write(tmp_path, "Repo", "rebuild/Foo.md", DIRECTIVE_WITH_HEADER)
    assert repo_root(top) == tmp_path / "Repo"
    assert repo_root(sub) == tmp_path / "Repo"


# --- WP6: one scan per pass + the no-directives mtime cache -----------------------


def test_memoized_scan_computes_once_per_workspace(tmp_path, monkeypatch):
    """Every caller in a pass shares one walk: the second call for the same
    root returns the memo instead of rescanning ~50 repos."""
    from directive_queue_mcp import scanner
    calls = []
    monkeypatch.setattr(scanner, "scan_workspace",
                        lambda root: calls.append(Path(root)) or [])
    scan = scanner.memoized_scan()
    other = tmp_path / "other"
    scan(tmp_path), scan(tmp_path), scan(other), scan(tmp_path)
    assert calls == [tmp_path, other]


def test_scan_workspace_skips_a_repo_marked_no_directives(tmp_path, monkeypatch):
    """A repo classified no-directives keeps that verdict while its mtime
    signature stands - the scan never re-asks for its directive files."""
    import json as _json
    from directive_queue_mcp import scanner
    repo = tmp_path / "EmptyRepo"
    (repo / ".git").mkdir(parents=True)
    cache = tmp_path / "state" / "scanner-nodirs.json"
    monkeypatch.setattr(scanner, "_nodirs_cache_path", lambda: cache)
    assert scanner.scan_workspace(tmp_path) == []      # first pass classifies it
    assert str(repo) in _json.loads(cache.read_text(encoding="utf-8"))

    real_discover = scanner.discover_directive_files

    def boom(_p):
        raise AssertionError("rescanned a cached no-directives repo")

    monkeypatch.setattr(scanner, "discover_directive_files", boom)
    assert scanner.scan_workspace(tmp_path) == []      # unchanged marker: skipped
    # a repo gaining docs/directives changes its signature and scans again
    monkeypatch.setattr(scanner, "discover_directive_files", real_discover)
    _write(tmp_path, "EmptyRepo", "New.md", DIRECTIVE_WITH_HEADER)
    assert [d.path.name for d in scanner.scan_workspace(tmp_path)] == ["New.md"]
    assert str(repo) not in _json.loads(cache.read_text(encoding="utf-8"))


def test_a_repo_holding_a_directives_dir_is_never_cached(tmp_path, monkeypatch):
    """The stale-signature hole (2026-11-09 review): an empty docs/directives/
    means 'no files' today, but a file added inside bumps only that dir's
    mtime - a parent-mtime signature can never see it. A repo with a
    directives dir is therefore never marked no-directives and never skipped,
    and a stale mark from its dirless days is dropped."""
    import json as _json
    from directive_queue_mcp import scanner
    repo = tmp_path / "ShellRepo"
    (repo / ".git").mkdir(parents=True)
    (repo / "docs" / "directives").mkdir(parents=True)      # empty: files []
    cache = tmp_path / "state" / "scanner-nodirs.json"
    monkeypatch.setattr(scanner, "_nodirs_cache_path", lambda: cache)
    # even a stale mark is ignored and dropped while the dir stands
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(_json.dumps({str(repo): 123}), encoding="utf-8")
    assert scanner.scan_workspace(tmp_path) == []
    assert str(repo) not in _json.loads(cache.read_text(encoding="utf-8"))
    # a directive appearing inside the existing dir is seen on the next pass
    _write(tmp_path, "ShellRepo", "New.md", DIRECTIVE_WITH_HEADER)
    assert [d.path.name for d in scanner.scan_workspace(tmp_path)] == ["New.md"]
