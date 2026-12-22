"""The dispatch preflight (directive_queue_mcp.preflight): what a directive's
own text proves a run's sandbox will refuse, checked in _dispatch before any
worktree exists. Pure text in -> need strings out; allow/deny are injected
like test_sandbox's so no fixture reads the live rules file."""

from directive_queue_mcp import preflight, queue_block, sandbox


ALLOW = ("Exec(git status)", "Exec(git add)", "Exec(git commit)",
         "Exec(uv run pytest)", "Exec(uv run python -m pytest)")
DENY = ("Exec(git merge)", "Exec(git push origin main)")
REMEDY = ", declare Exec(<prefix>) under ## Sandbox needs or rewrite the step"
REPO = "DemoRepo"


def _needs(text):
    return preflight.needs(text, repo=REPO, allow=ALLOW, deny=DENY)


# ---- commands ----------------------------------------------------------------

def test_a_clean_directive_returns_no_needs():
    text = "# Phase\n\nRun `git status`, then `uv run pytest`.\n"
    assert _needs(text) == []


def test_a_refused_command_in_a_tagged_fence_is_a_need():
    text = "```bash\nvagrant up dev\n```\n"
    assert _needs(text) == [
        "`vagrant up dev` is not on the Devin allow list" + REMEDY]


def test_a_deny_matched_command_names_the_deny_rule():
    text = "Then run `git merge origin/main`.\n"
    assert _needs(text) == [
        "`git merge origin/main` matches deny rule Exec(git merge)" + REMEDY]


# ---- Verification/Tests fences in ANY tag ------------------------------------

def test_an_untagged_verification_fence_is_the_gap_preflight_closes():
    """refused_commands reads only tagged shell fences - untagged/console/text
    fences are output far more often than commands - so the approve-time gate
    cannot see the section a run executes last. Preflight re-checks those
    lines as bash."""
    text = "# P\n\n## Verification\n\n```\nvagrant up dev\n```\n"
    assert sandbox.refused_commands(text, allow=ALLOW, deny=DENY) == []
    assert _needs(text) == [
        "`vagrant up dev` is not on the Devin allow list" + REMEDY]


def test_a_non_shell_tagged_verification_fence_is_checked_too():
    """A `text` fence under Tests is commands all the same - the tag only
    decided the general sweep would skip it."""
    text = "## Tests\n\n```text\nvagrant up dev\n```\n"
    assert _needs(text) == [
        "`vagrant up dev` is not on the Devin allow list" + REMEDY]


def test_an_untagged_fence_outside_verification_stays_output():
    """Only fences under Verification/Tests get the second pass - an untagged
    block elsewhere stays output, exactly the split refused_commands draws."""
    text = "# P\n\nExpected output:\n\n```\nvagrant up dev\n```\n"
    assert _needs(text) == []


def test_the_section_ends_at_the_next_same_or_higher_heading():
    text = ("## Verification\n\n### unit\n\n```\nvagrant up dev\n```\n"
            "## Notes\n\n```\nvagrant destroy dev\n```\n")
    assert _needs(text) == [
        "`vagrant up dev` is not on the Devin allow list" + REMEDY]


def test_an_allowed_verification_command_is_clear():
    text = "## Verification\n\n```\nuv run pytest -q tests\n```\n"
    assert _needs(text) == []


def test_a_declared_exec_need_covers_the_verification_command():
    """The declaration the author wrote still counts on the second pass - a
    Verification command the directive declared Exec() for is not a finding."""
    text = ("## Sandbox needs\n\n- Exec(vagrant up)\n\n"
            "## Verification\n\n```\nvagrant up dev\n```\n")
    assert _needs(text) == []


def test_a_denied_command_inside_verification_is_still_denied():
    text = "## Verification\n\n```\ngit push origin main\n```\n"
    assert _needs(text) == [
        "`git push origin main` matches deny rule Exec(git push origin main)"
        + REMEDY]


# ---- cross-repo paths ---------------------------------------------------------

def test_an_undeclared_cross_repo_path_needs_a_read_grant():
    text = "Diff the fix against C:/Github/OtherRepo/docs/spec.md first.\n"
    assert _needs(text) == ["Read(C:/Github/OtherRepo/**)"]


def test_a_declared_read_grant_covers_the_path():
    for rule in ("Read(C:/Github/OtherRepo/**)", "Read(C:/Github/OtherRepo)",
                 "Read(C:\\Github\\OtherRepo)"):
        text = (f"## Sandbox needs\n\n- {rule}\n\n"
                "Diff the fix against C:/Github/OtherRepo/docs/spec.md.\n")
        assert _needs(text) == [], rule


def test_the_directives_own_repo_and_own_worktree_are_clear():
    text = ("Open C:/Github/DemoRepo/docs/x.md and "
            "C:/Github/.worktrees/DemoRepo--fix/out.txt.\n")
    assert _needs(text) == []


def test_another_repos_worktree_is_a_cross_repo_read():
    text = "Read C:/Github/.worktrees/OtherRepo--fix/out.txt first.\n"
    assert _needs(text) == ["Read(C:/Github/.worktrees/OtherRepo--fix/**)"]


def test_a_backslash_path_emits_the_canonical_form():
    text = "Compare C:\\Github\\OtherRepo\\docs\\x.md first.\n"
    assert _needs(text) == ["Read(C:/Github/OtherRepo/**)"]


def test_repeated_mentions_of_one_repo_emit_one_need():
    text = ("See C:/Github/OtherRepo/a.py and D:/Github/OtherRepo/b.py; "
            "also C:\\Github\\OtherRepo\\c.py.\n")
    assert _needs(text) == ["Read(C:/Github/OtherRepo/**)",
                            "Read(D:/Github/OtherRepo/**)"]


def test_the_queue_block_is_not_prose():
    """A path inside the queue block is a status-log record, not a step -
    the scan ignores it exactly like every other queue-block reader."""
    block = queue_block.render(queue_block.QueueState(
        "Approved", "devin", log=("dispatcher · see C:/Github/OtherRepo/x.md",)))
    assert _needs("# P\n\n" + block + "\n") == []


def test_findings_report_commands_first_then_reads():
    text = "Run `vagrant up dev`. Diff C:/Github/OtherRepo/x.md.\n"
    assert _needs(text) == [
        "`vagrant up dev` is not on the Devin allow list" + REMEDY,
        "Read(C:/Github/OtherRepo/**)"]
