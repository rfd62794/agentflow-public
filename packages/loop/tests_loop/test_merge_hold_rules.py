"""merge_hold_rules: the diff-aware split of the rules hold, and the
documentation carve-out of the deploy/publish/visual defer paths.

The two 2026-10-10 false positives this exists for: RFD_Memory_MCP #11 held
on a one-line "verified 2026-10-10, 153 passed" AGENTS.md note, and
RFD_IT_Services_Site #14 deferred on a deploy/ROLLOUT.md status table.
"""

from agentflow_loop import merge_hold_rules, merge_ready

LABEL = merge_hold_rules.RULES_LABEL

NOTE_DIFF = """\
diff --git a/AGENTS.md b/AGENTS.md
index 1111111..2222222 100644
--- a/AGENTS.md
+++ b/AGENTS.md
@@ -40,3 +40,4 @@
 - **Tests move with code.**
+- verified 2026-10-10, 153 passed
"""

GRANT_CALL_DIFF = """\
diff --git a/AGENTS.md b/AGENTS.md
index 1111111..2222222 100644
--- a/AGENTS.md
+++ b/AGENTS.md
@@ -40,3 +40,4 @@
 - **Tests move with code.**
+- Read(packages/loop/agentflow_loop/merge_defer.py)
"""

GRANT_BULLET_DIFF = """\
diff --git a/RULES.md b/RULES.md
index 1111111..2222222 100644
--- a/RULES.md
+++ b/RULES.md
@@ -10,3 +10,4 @@
 - run tests first
+- allow Exec(agentflow status) for the beat
"""

GRANT_WORD_DIFF = """\
diff --git a/docs/COLLABORATION.md b/docs/COLLABORATION.md
index 1111111..2222222 100644
--- a/docs/COLLABORATION.md
+++ b/docs/COLLABORATION.md
@@ -5,3 +5,4 @@
   merge rules.
+- the allow-list lives in the repo, not the prompt
"""

OTHER_DIFF = """\
diff --git a/src/x.py b/src/x.py
index 1111111..2222222 100644
--- a/src/x.py
+++ b/src/x.py
@@ -1,1 +1,2 @@
 x = 1
+y = 2
"""

X_SECTION = """\
diff --git a/src/x.py b/src/x.py
index 3333333..4444444 100644
--- a/src/x.py
+++ b/src/x.py
@@ -1,2 +1,1 @@
 x = 1
-y = 2
"""

DELETE_FILE_DIFF = """\
diff --git a/RULES.md b/RULES.md
index 1111111..0000000 100644
--- a/RULES.md
+++ /dev/null
@@ -1,2 +0,0 @@
-old rule
-another rule
"""


def _removal_diff(path: str) -> str:
    return f"""\
diff --git a/{path} b/{path}
index 1111111..2222222 100644
--- a/{path}
+++ b/{path}
@@ -10,4 +10,3 @@
 - run tests first
-- never merge without asking
 - keep notes short
"""


def test_a_markdown_prose_note_does_not_hold():
    assert merge_hold_rules.soft_hold(LABEL, ["AGENTS.md"], NOTE_DIFF) is None
    assert merge_ready.hold_reason(["AGENTS.md"], diff=NOTE_DIFF) is None


def test_a_grant_shaped_added_line_still_holds_with_the_old_reason_text():
    for path, diff in (("AGENTS.md", GRANT_CALL_DIFF),
                       ("RULES.md", GRANT_BULLET_DIFF),
                       ("docs/COLLABORATION.md", GRANT_WORD_DIFF)):
        assert merge_ready.hold_reason([path], diff=diff) == \
            f"touches {LABEL}: {path}", path


def test_the_machine_rule_files_always_hold():
    assert merge_ready.hold_reason(["packages/queue/devin_rules.json"]) == \
        f"touches {LABEL}: packages/queue/devin_rules.json"
    assert merge_ready.hold_reason(
        ["packages/queue/directive_queue_mcp/sandbox.py"]) == \
        f"touches {LABEL}: packages/queue/directive_queue_mcp/sandbox.py"


def test_a_markdown_file_absent_from_the_diff_still_holds():
    """The diff covers another file but not AGENTS.md's section: a truncated
    diff can no more prove grammar-free than a missing one can."""
    reason = merge_ready.hold_reason(["AGENTS.md"], diff=OTHER_DIFF)
    assert reason == f"touches {LABEL}: AGENTS.md"


def test_a_missing_diff_means_a_markdown_hold_stands():
    assert merge_ready.hold_reason(["AGENTS.md"], diff="") == \
        f"touches {LABEL}: AGENTS.md"


def test_deploy_and_publish_docs_are_not_deploy_paths():
    assert merge_hold_rules.deploy_hits(["deploy/ROLLOUT.md"]) == []
    assert merge_hold_rules.deploy_hits(["docs/publish-notes.txt"]) == []
    assert merge_hold_rules.deploy_hits(["game/scene/readme.rst"]) == []
    assert merge_hold_rules.deploy_hits(["deploy/run.sh"]) == ["deploy/run.sh"]
    assert merge_hold_rules.deploy_hits(["publish.ps1"]) == ["publish.ps1"]
    assert merge_hold_rules.deploy_hits(["assets/logo.png"]) == ["assets/logo.png"]


def test_a_removed_line_in_a_policy_file_holds_on_every_target():
    """Deleting a deny/rule bullet adds no grant grammar - and still holds:
    which removal matters is Robert's call, not a regex's."""
    for path in ("RULES.md", "AGENTS.md", "CLAUDE.md", "docs/COLLABORATION.md"):
        diff = _removal_diff(path)
        assert merge_hold_rules.soft_hold(LABEL, [path], diff) == \
            f"touches {LABEL}: {path}", path
        assert merge_ready.hold_reason([path], diff=diff) == \
            f"touches {LABEL}: {path}", path


def test_a_removal_in_a_non_policy_file_does_not_hold():
    diff = _removal_diff("src/x.py")
    assert merge_hold_rules.soft_hold(LABEL, ["src/x.py"], diff) is None
    assert merge_ready.hold_reason(["src/x.py"], diff=diff) is None


def test_the_next_files_header_is_not_a_removal_in_the_policy_section():
    """Section tracking resets at `diff --git` / `--- `: an AGENTS.md section
    whose own lines are a prose addition must not hold on the next file's
    `--- a/src/x.py` header or its removed lines."""
    assert merge_ready.hold_reason(
        ["AGENTS.md"], diff=NOTE_DIFF + X_SECTION) is None


def test_a_removal_in_a_multi_file_diff_is_attributed_to_its_own_file():
    reason = merge_ready.hold_reason(
        ["AGENTS.md", "src/x.py"], diff=_removal_diff("AGENTS.md") + X_SECTION)
    assert reason == f"touches {LABEL}: AGENTS.md"


def test_a_deleted_policy_file_still_holds():
    assert merge_ready.hold_reason(["RULES.md"], diff=DELETE_FILE_DIFF) == \
        f"touches {LABEL}: RULES.md"


# --- header-shaped CONTENT lines inside a hunk (the `--- x` / `+++ x` bypass) --
# A removed line whose own text begins "-- " diffs as "--- x"; an added line
# beginning "++ " diffs as "+++ x". Inside a hunk those are content, never
# file headers: mistaking them must neither reset the section (the removals
# after them would be ignored) nor repoint `current` onto another file.

DASH_DASH_REMOVAL_DIFF = """\
diff --git a/RULES.md b/RULES.md
index 1111111..2222222 100644
--- a/RULES.md
+++ b/RULES.md
@@ -10,5 +10,4 @@
 - run tests first
--- a note shaped like a file header
 - keep notes short
-Never push without asking
"""

PLUS_PLUS_ADDITION_DIFF = """\
diff --git a/RULES.md b/RULES.md
index 1111111..2222222 100644
--- a/RULES.md
+++ b/RULES.md
@@ -10,4 +10,4 @@
 - run tests first
+++ src/x.py
-Never push without asking
"""

FOREIGN_PLUS_PLUS_DIFF = """\
diff --git a/src/x.py b/src/x.py
index 1111111..2222222 100644
--- a/src/x.py
+++ b/src/x.py
@@ -1,1 +1,2 @@
 x = 1
+++ b/RULES.md
"""


def test_a_removed_dash_dash_line_inside_a_hunk_does_not_lose_the_hold():
    """The '--- x' content line must not reset the section: it is itself a
    removal, and the '-Never push' after it still counts."""
    assert merge_hold_rules.soft_hold(LABEL, ["RULES.md"], DASH_DASH_REMOVAL_DIFF) == \
        f"touches {LABEL}: RULES.md"
    assert merge_ready.hold_reason(["RULES.md"], diff=DASH_DASH_REMOVAL_DIFF) == \
        f"touches {LABEL}: RULES.md"


def test_an_added_plus_plus_line_inside_a_hunk_does_not_repoint_the_section():
    """The sibling shape: '+++ x' content must not repoint `current` onto
    another file - the removal after it still holds."""
    assert merge_hold_rules.soft_hold(LABEL, ["RULES.md"], PLUS_PLUS_ADDITION_DIFF) == \
        f"touches {LABEL}: RULES.md"
    assert merge_ready.hold_reason(["RULES.md"], diff=PLUS_PLUS_ADDITION_DIFF) == \
        f"touches {LABEL}: RULES.md"


def test_a_plus_plus_path_line_in_another_hunk_does_not_mark_the_target_seen():
    """'+++ b/RULES.md' as added content inside src/x.py's hunk is not
    RULES.md's own file header - a target the diff never really sectioned
    stays unseen, and unseen still holds."""
    assert merge_ready.hold_reason(["RULES.md"], diff=FOREIGN_PLUS_PLUS_DIFF) == \
        f"touches {LABEL}: RULES.md"
