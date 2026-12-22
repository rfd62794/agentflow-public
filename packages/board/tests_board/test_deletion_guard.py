"""The mass-deletion thresholds and the counters behind them.

3812 of 3823 is the RFDGameStudio wipe that merged as PR #10; the negatives are
a small repo being reshaped (under 200 files) and a big refactor (under half).
"""

import json
from pathlib import Path

from agentflow_board import deletion_guard as dg


def test_the_thresholds():
    assert dg.deletion_ratio(3823, 3812) == 3812 / 3823
    assert dg.deletion_ratio(0, 0) == 0.0
    assert dg.is_mass_deletion(3823, 3812) is True
    assert dg.is_mass_deletion(200, 150) is False        # 75% but under 200 files
    assert dg.is_mass_deletion(3823, 300) is False       # 200+ files but under half
    assert dg.is_mass_deletion(400, 200) is False        # exactly half is not over
    assert dg.is_mass_deletion(399, 200) is True         # 200 files, over half


def test_the_note_names_count_and_ratio():
    assert dg.note(3823, 3812) == "mass deletion: 3812 of 3823 files (99.7%)"


def test_branch_counts_runs_diff_filter_d_then_ls_tree():
    calls = []

    def git(repo_path, *args):
        calls.append(args)
        if args[0] == "diff":
            return 0, "a.py\nb/c.py\n"
        if args[0] == "ls-tree":
            return 0, "a.py\nb/c.py\nkeep.py\n"
        return 1, ""

    assert dg.branch_counts(Path("/r"), "main", "feat/x", git) == (3, 2)
    assert calls == [("diff", "--name-only", "--diff-filter=D", "main...feat/x"),
                     ("ls-tree", "-r", "--name-only", "main")]


def test_branch_counts_is_none_when_either_call_fails():
    assert dg.branch_counts(Path("/r"), "main", "b", lambda *a: (128, "fatal")) is None

    def git(repo_path, *args):
        return (0, "x.py\n") if args[0] == "diff" else (128, "fatal")

    assert dg.branch_counts(Path("/r"), "main", "b", git) is None


def test_deleted_in_patch_counts_deleted_file_headers():
    patch = ("diff --git a/a.py b/a.py\ndeleted file mode 100644\n"
             "--- a/a.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-x = 1\n"
             "diff --git a/b.py b/b.py\nindex 111..222 100644\n"
             "--- a/b.py\n+++ b/b.py\n@@ -1 +1 @@\n-old\n+new\n"
             "diff --git a/c.py b/c.py\ndeleted file mode 100755\n--- a/c.py\n+++ /dev/null\n")
    assert dg.deleted_in_patch(patch) == 2
    assert dg.deleted_in_patch("") == 0


def test_tree_size_counts_every_entry_but_directories():
    raw = json.dumps({"sha": "x", "truncated": False,
                      "tree": [{"type": "blob"}, {"type": "tree"},
                               {"type": "blob"}, {"type": "commit"}]})
    assert dg.tree_size(raw) == 3
    assert dg.tree_size("{broken") is None
    assert dg.tree_size("{}") is None
    assert dg.tree_size('{"tree": "not a list"}') is None
