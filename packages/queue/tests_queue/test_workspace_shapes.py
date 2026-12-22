from pathlib import Path

from directive_queue_mcp import config
from directive_queue_mcp.workspace_shapes import (
    _is_linked_worktree,
    _resolved_ignore,
    is_scratch,
)


def _git_file(path: Path, text: str) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / ".git").write_text(text, encoding="utf-8")
    return path


def test_scratch_prefix_and_dot_shapes_match():
    for name in ("rfd-merge-x1", "verify-pr496", "_backups", ".backups",
                 ".worktrees", ".claude"):
        assert is_scratch(name) is True


def test_scratch_match_is_case_insensitive():
    assert is_scratch("RFD-Merge-X1") is True
    assert is_scratch("VERIFY-PR1") is True
    assert is_scratch("PrivyBot-BACKUP") is True


def test_scratch_backup_suffix_and_infix_match():
    assert is_scratch("PrivyBot-backup") is True
    assert is_scratch("PrivyBot-backup-2026") is True
    assert is_scratch("my-backup-tool") is True


def test_real_and_near_miss_names_are_not_scratch():
    for name in ("RealRepo", "AgentFlow", "backupper", "my_backup",
                 "rfd-merge", "verify", "", "Repo-verify"):
        assert is_scratch(name) is False


def test_scratch_ignore_list_is_exact_and_case_sensitive():
    assert is_scratch("ScratchRepo", ignore=["ScratchRepo"]) is True
    assert is_scratch("scratchrepo", ignore=["ScratchRepo"]) is False
    assert is_scratch("ScratchRepo-x", ignore=["ScratchRepo"]) is False


def test_scratch_ignore_accepts_any_iterable():
    assert is_scratch("Extra", ignore=iter(["Extra"])) is True
    assert is_scratch("Extra", ignore=("Other",)) is False


def test_resolved_ignore_explicit_list_wins_over_config(tmp_path, monkeypatch):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[install]\ndiscovery_ignore = ["FromConfig"]\n', encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    assert _resolved_ignore(["A", "B"]) == ("A", "B")
    assert _resolved_ignore([]) == ()
    assert _resolved_ignore(iter(["C"])) == ("C",)


def test_resolved_ignore_none_reads_config_per_call(tmp_path, monkeypatch):
    cfg = tmp_path / "agentflow.toml"
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    assert _resolved_ignore(None) == ()
    cfg.write_text('[install]\ndiscovery_ignore = ["ScratchRepo", "", "Other"]\n',
                   encoding="utf-8")
    assert _resolved_ignore(None) == ("ScratchRepo", "Other")
    cfg.write_text('[install]\ndiscovery_ignore = "NotAList"\n', encoding="utf-8")
    assert _resolved_ignore(None) == ()
    cfg.write_text("[install\n", encoding="utf-8")
    assert _resolved_ignore(None) == ()


def test_resolved_ignore_swallows_config_errors(monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("bad config")
    monkeypatch.setattr(config, "discovery_ignore", boom)
    assert _resolved_ignore(None) == ()


def test_linked_worktree_detected_without_workspace_root(tmp_path):
    wt = _git_file(tmp_path / "wt", "gitdir: C:/Github/Main/.git/worktrees/wt\n")
    assert _is_linked_worktree(wt) is True
    loose = _git_file(tmp_path / "loose", "gitdir: /repo/worktrees/x\n")
    assert _is_linked_worktree(loose) is True


def test_dot_git_dir_and_missing_paths_are_not_worktrees(tmp_path):
    repo = tmp_path / "Repo"
    (repo / ".git").mkdir(parents=True)
    assert _is_linked_worktree(repo) is False
    (tmp_path / "Plain").mkdir()
    assert _is_linked_worktree(tmp_path / "Plain") is False
    assert _is_linked_worktree(tmp_path / "does-not-exist") is False


def test_submodule_gitfile_is_not_a_worktree(tmp_path):
    sub = _git_file(tmp_path / "Sub", "gitdir: ../Main/.git/modules/Sub\n")
    assert _is_linked_worktree(sub) is False


def test_malformed_gitfile_is_not_a_worktree(tmp_path):
    texts = ("", "\n", "no colon here\n", "gitdir:\n")
    for index, text in enumerate(texts):
        assert _is_linked_worktree(_git_file(tmp_path / f"c{index}", text)) is False


def test_duplicate_worktree_skipped_when_main_is_direct_child(tmp_path):
    ws = tmp_path / "ws"
    main = ws / "Main"
    main.mkdir(parents=True)
    target = (main / ".git" / "worktrees" / "wt").as_posix()
    wt = _git_file(ws / ".worktrees" / "wt", f"gitdir: {target}\n")
    assert _is_linked_worktree(wt, ws) is True


def test_worktree_kept_when_main_checkout_dir_is_missing(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    target = (ws / "Gone" / ".git" / "worktrees" / "wt").as_posix()
    wt = _git_file(ws / "wt", f"gitdir: {target}\n")
    assert _is_linked_worktree(wt, ws) is False


def test_worktree_kept_when_main_checkout_is_outside_workspace(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    elsewhere = tmp_path / "elsewhere" / "Main"
    elsewhere.mkdir(parents=True)
    wt = _git_file(ws / "wt",
                   f"gitdir: {(elsewhere / '.git' / 'worktrees' / 'wt').as_posix()}\n")
    assert _is_linked_worktree(wt, ws) is False
    nested = ws / "Sub" / "Main"
    nested.mkdir(parents=True)
    wt2 = _git_file(ws / "wt2",
                    f"gitdir: {(nested / '.git' / 'worktrees' / 'wt2').as_posix()}\n")
    assert _is_linked_worktree(wt2, ws) is False


def test_unc_target_is_kept_when_workspace_root_given(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    texts = ("gitdir: \\\\server\\share\\Main\\.git\\worktrees\\wt\n",
             "gitdir: //server/share/Main/.git/worktrees/wt\n")
    for index, text in enumerate(texts):
        wt = _git_file(ws / f"unc{index}", text)
        assert _is_linked_worktree(wt, ws) is False
        assert _is_linked_worktree(wt) is True


def test_worktree_without_git_admin_segment_is_kept(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    wt = _git_file(ws / "wt", "gitdir: /repo/worktrees/wt\n")
    assert _is_linked_worktree(wt, ws) is True
