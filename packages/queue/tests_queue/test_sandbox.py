from pathlib import Path

from directive_queue_mcp import config, sandbox


DIRECTIVE = """\
# Some directive

## Scope

Do the thing.

## Sandbox needs

- Exec(git rev-parse)
- `Exec(git worktree list)`
- mcp__directive-queue__get_directive_status

## Rules

- none
"""


def test_parse_needs_extracts_the_bullet_rules():
    needs = sandbox.parse_needs(DIRECTIVE)
    assert needs.rules == [
        "Exec(git rev-parse)",
        "Exec(git worktree list)",
        "mcp__directive-queue__get_directive_status",
    ]
    assert needs.malformed == []


def test_parse_needs_stops_at_the_next_heading():
    text = "## Sandbox needs\n\n- Exec(git rev-parse)\n\n## Rules\n\n- Exec(not collected)\n"
    assert sandbox.parse_needs(text).rules == ["Exec(git rev-parse)"]


def test_parse_needs_tolerates_an_absent_section():
    needs = sandbox.parse_needs("# A directive\n\n## Scope\n\n- nothing declared\n")
    assert needs.rules == [] and needs.malformed == []


def test_parse_needs_heading_is_case_insensitive():
    needs = sandbox.parse_needs("## sandbox NEEDS\n\n- Exec(git rev-parse)\n")
    assert needs.rules == ["Exec(git rev-parse)"]


def test_parse_needs_flags_malformed_entries():
    text = (
        "## Sandbox needs\n\n"
        "- Exec(git rev-parse)\n"
        "- git rev-parse\n"          # missing the Exec() wrapper
        "- Exec()\n"                  # empty prefix
        "- mcp__directive-queue__\n"  # no tool name
    )
    needs = sandbox.parse_needs(text)
    assert needs.rules == ["Exec(git rev-parse)"]
    assert needs.malformed == ["git rev-parse", "Exec()", "mcp__directive-queue__"]


def test_parse_needs_ignores_prose_lines_inside_the_section():
    text = "## Sandbox needs\n\nOnly listing what the run needs:\n\n- Exec(git rev-parse)\n"
    needs = sandbox.parse_needs(text)
    assert needs.rules == ["Exec(git rev-parse)"] and needs.malformed == []


def test_parse_needs_folds_a_trailing_star_into_the_prefix():
    """`Exec(... *)` reads as "any subcommand" but Devin's Exec rules are
    literal prefixes — the prefix alone already grants it (Model_Inventory,
    2026-09-23)."""
    text = "## Sandbox needs\n\n- Exec(uv run agentflow models *)\n"
    needs = sandbox.parse_needs(text)
    assert needs.rules == ["Exec(uv run agentflow models)"]
    assert needs.malformed == []


def test_parse_needs_reports_an_inner_star_as_malformed():
    """A `*` that is not the trailing token is not foldable — the entry is
    malformed, not a rule that matches nothing."""
    text = "## Sandbox needs\n\n- Exec(uv run * refresh)\n"
    needs = sandbox.parse_needs(text)
    assert needs.rules == []
    assert needs.malformed == ["Exec(uv run * refresh)"]


def test_parse_needs_leaves_plain_prefixes_alone():
    """The fold must not touch a normal entry."""
    text = "## Sandbox needs\n\n- Exec(uv run agentflow models)\n"
    needs = sandbox.parse_needs(text)
    assert needs.rules == ["Exec(uv run agentflow models)"]
    assert needs.malformed == []


def test_parse_needs_extracts_a_declared_read_root():
    text = "## Sandbox needs\n\n- Read(C:\\Users\\bob\\AppData\\Local\\Temp\\devin.exe-overflows)\n"
    needs = sandbox.parse_needs(text)
    assert needs.rules == ["Read(C:\\Users\\bob\\AppData\\Local\\Temp\\devin.exe-overflows)"]
    assert needs.malformed == []


def test_parse_needs_rejects_an_empty_read_path_as_malformed():
    needs = sandbox.parse_needs("## Sandbox needs\n\n- Read()\n")
    assert needs.rules == []
    assert needs.malformed == ["Read()"]


def test_parse_needs_never_accepts_a_write_grant():
    """A declared need may only ever widen what a run can READ - the only write
    grant is the run's own worktree, set by write_devin_config, never by a
    directive."""
    needs = sandbox.parse_needs("## Sandbox needs\n\n- Write(C:\\somewhere)\n")
    assert needs.rules == []
    assert needs.malformed == ["Write(C:\\somewhere)"]


def test_validate_accepts_a_narrow_read_root():
    assert sandbox.validate(["Read(C:\\Users\\bob\\AppData\\Local\\Temp\\devin.exe-overflows)"]) == []


def test_validate_refuses_a_whole_drive_as_a_read_root():
    for rule in ("Read(C:\\)", "Read(C:/)", "Read(C:)", "Read(D:\\)"):
        problems = sandbox.validate([rule])
        assert problems, f"{rule} should be refused"
        assert "drive" in problems[0]


def test_validate_refuses_the_user_profile_root_as_a_read_root(monkeypatch):
    monkeypatch.setenv("USERPROFILE", "C:\\Users\\bob")
    for rule in ("Read(C:\\Users\\bob)", "Read(C:\\Users\\bob\\)"):
        problems = sandbox.validate([rule])
        assert problems, f"{rule} should be refused"
        assert "profile" in problems[0]
    # A subdirectory of the profile is fine - only the root itself is too broad.
    assert sandbox.validate(["Read(C:\\Users\\bob\\scratch)"]) == []


def test_validate_read_root_still_honours_a_deny_entry():
    problems = sandbox.validate(["Read(C:\\blocked)"], allow=[],
                                deny=["Read(C:\\blocked)"])
    assert problems and "deny" in problems[0]


def test_validate_accepts_narrow_read_only_prefixes():
    assert sandbox.validate(["Exec(git worktree list)", "Exec(git merge-base)"]) == []


def test_validate_accepts_mcp_rules():
    assert sandbox.validate(["mcp__directive-queue__get_directive_status"]) == []


def test_validate_rejects_bare_interpreters_and_package_managers():
    for rule in ("Exec(uv)", "Exec(python)", "Exec(find)", "Exec(npm)", "Exec(git)"):
        problems = sandbox.validate([rule])
        assert problems, f"{rule} should be refused"
        assert rule in problems[0]


def test_validate_rejects_uv_run_python_dash_c():
    for rule in ("Exec(uv run python -c)", "Exec(uv run)", "Exec(uv run python)",
                 "Exec(uv run --extra dev python -c)", "Exec(python -c)"):
        assert sandbox.validate([rule]), f"{rule} should be refused"


def test_validate_allows_contained_uv_run_and_module_forms():
    assert sandbox.validate(["Exec(uv run pytest)",
                             "Exec(uv run --extra dev python -m pytest)"]) == []


def test_validate_rejects_a_deny_overlap():
    for rule in ("Exec(git push)", "Exec(git push origin)", "Exec(rm)",
                 "Exec(Remove-Item)", "Exec(git merge)", "Exec(git reset --hard)"):
        problems = sandbox.validate([rule])
        assert problems, f"{rule} should be refused"
        assert "deny" in problems[0]


def test_validate_deny_match_is_token_wise_not_string_wise():
    # `git merge-base` starts with the string "git merge" but is not the denied
    # `git merge` — a deny check that were string-prefix would refuse it.
    assert sandbox.validate(["Exec(git merge-base)"]) == []


def test_validate_rejects_every_git_push_need():
    """Push rights come only from the per-run branch grant, never a declared
    need. The push denies are deliberately disjoint from directive/* - that is
    where runner._push_grant writes the run's own-branch literal - so
    Exec(git push origin directive/) matched no deny and passed validation,
    then write_devin_config appended it verbatim: a prefix grant over EVERY
    directive branch's push (review round 1, 2026-09-23).
    """
    for rule in ("Exec(git push)",
                 "Exec(git push origin main)",
                 "Exec(git push origin directive/)",
                 "Exec(git push origin directive/other-run)",
                 "Exec(git push -u origin directive/other-run)",
                 "Exec(git  push origin main)"):   # double space normalises away
        problems = sandbox.validate([rule])
        assert problems, f"{rule} should be refused"
    problems = sandbox.validate(["Exec(git push origin directive/)"])
    assert "per-run branch grant" in problems[0]


def test_validate_still_accepts_needs_that_are_not_push():
    assert sandbox.validate(["Exec(npm run build)", "Exec(git worktree list)",
                             "mcp__directive-queue__get_directive_status"]) == []


def test_validate_rejects_git_global_option_forms():
    """`git --git-dir=.git push` put `push` out of every deny's reach (round 2)."""
    for rule in ("Exec(git --git-dir=.git push origin x)", "Exec(git --work-tree=. commit)",
                 "Exec(git --namespace=x push)", "Exec(git -P log)"):
        assert sandbox.validate([rule]), rule
    assert sandbox.validate(["Exec(git log)"]) == []


# --- ported coverage from the sandbox-declaration branch --------------------
# The branch's tests were class methods; these are the same behaviours as flat
# functions. None of the names collided with an existing main test.


def test_absent_section_is_empty_not_an_error():
    needs = sandbox.parse_needs("# A directive\n\n## Scope\n\n- nothing declared\n")
    assert needs.rules == [] and needs.malformed == []


def test_extracts_the_bullet_list():
    text = "## Sandbox needs\n\n- Exec(git rev-parse)\n- mcp__a__b\n"
    needs = sandbox.parse_needs(text)
    assert needs.rules == ["Exec(git rev-parse)", "mcp__a__b"]
    assert needs.malformed == []


def test_heading_is_case_insensitive():
    needs = sandbox.parse_needs("## SANDBOX NEEDS\n\n- Exec(git rev-parse)\n")
    assert needs.rules == ["Exec(git rev-parse)"]


def test_stops_at_the_next_heading():
    text = "## Sandbox needs\n\n- Exec(git rev-parse)\n\n## Next\n\n- Exec(rm)\n"
    needs = sandbox.parse_needs(text)
    assert needs.rules == ["Exec(git rev-parse)"]


def test_backtick_wrapped_entries_parse():
    text = "## Sandbox needs\n\n- `Exec(git rev-parse)`\n- `mcp__a__b`\n"
    needs = sandbox.parse_needs(text)
    assert needs.rules == ["Exec(git rev-parse)", "mcp__a__b"]


def test_prose_lines_inside_the_section_are_ignored():
    text = ("## Sandbox needs\n\nDeclare what the run needs:\n\n"
            "- Exec(git rev-parse)\n\nMore prose.\n")
    needs = sandbox.parse_needs(text)
    assert needs.rules == ["Exec(git rev-parse)"] and needs.malformed == []


def test_malformed_entries_are_reported_not_dropped():
    needs = sandbox.parse_needs("## Sandbox needs\n\n- git rev-parse\n- Exec()\n")
    assert needs.rules == []
    assert needs.malformed == ["git rev-parse", "Exec()"]


def test_an_unbulleted_rule_line_is_malformed_not_invisible():
    """A rule-looking line missing its `- ` marker is reported, not dropped."""
    text = "## Sandbox needs\n\nExec(git rev-parse)\nmcp__a__b\n"
    needs = sandbox.parse_needs(text)
    assert needs.rules == []
    assert needs.malformed == ["Exec(git rev-parse)", "mcp__a__b"]


def test_a_section_inside_a_code_fence_declares_nothing():
    fenced = "# Doc\n\n```\n## Sandbox needs\n\n- Exec(git rev-parse)\n```\n"
    needs = sandbox.parse_needs(fenced)
    assert needs.rules == [] and needs.malformed == []
    inside = "## Sandbox needs\n\n- Exec(git status)\n\n```\n- Exec(git push)\n```\n"
    needs = sandbox.parse_needs(inside)
    assert needs.rules == ["Exec(git status)"] and needs.malformed == []


def test_the_queue_block_is_not_parsed_as_needs():
    text = (
        "## Sandbox needs\n\n- Exec(git rev-parse)\n\n"
        "<!-- queue:start -->\n## Queue\n\n"
        "| Status | In progress |\n\n"
        "**Status log**\n- 2026-09-23 · devin · ran Exec(git push)\n"
        "<!-- queue:end -->\n"
    )
    needs = sandbox.parse_needs(text)
    assert needs.rules == ["Exec(git rev-parse)"]
    assert needs.malformed == []


def test_a_prose_mention_of_the_queue_marker_does_not_hide_a_real_command():
    """2026-09-27: `_commands_in` strips the queue block before scanning for commands
    (`_QUEUE_BLOCK_RE.sub("", text)`). Unanchored, that regex used to match from a
    prose mention of the marker (e.g. quoted in backticks) all the way to the real end
    marker - stripping out real content, including a real shell-fenced command sitting
    in between, so the sandbox gate never saw it. Anchoring means only the real block
    (which never contains a shell fence) is cut."""
    text = (
        "# Directive\n\n"
        "The queue block is delimited by `<!-- queue:start -->`/`<!-- queue:end -->`.\n\n"
        "```\ngit push origin main\n```\n\n"
        "<!-- queue:start -->\n## Queue\n\n| Status | In progress |\n<!-- queue:end -->\n"
    )
    assert sandbox.git_commands(text) == ["git push origin main"]


def test_an_explicit_none_declaration_declares_nothing():
    text = "## Sandbox needs\n\n- none\n- N/A\n- no-op\n"
    needs = sandbox.parse_needs(text)
    assert needs.rules == [] and needs.malformed == []


def test_rejects_a_bare_package_manager():
    for rule in ("Exec(pip)", "Exec(npm)", "Exec(cargo)"):
        assert sandbox.validate([rule], allow=[], deny=[]), rule


def test_rejects_python_c_access():
    assert sandbox.validate(["Exec(python -c print(1))"], allow=[], deny=[])


def test_rejects_a_deny_overlap():
    problems = sandbox.validate(["Exec(git merge)"], allow=[],
                                deny=["Exec(git merge)"])
    assert problems and "deny" in problems[0]


def test_rejects_what_would_grant_a_denied_family():
    # Refused by the ported families alone — no rules-file entries needed.
    for rule in ("Exec(Invoke-WebRequest https://x)", "Exec(Remove-Item x)",
                 "Exec(Stop-Process now)", "Exec(Set-Content f x)",
                 "Exec(git stash list)", "Exec(git worktree add x)",
                 "Exec(cargo publish)", "Exec(go install x)",
                 "Exec(dotnet nuget push)"):
        assert sandbox.validate([rule], allow=[], deny=[]), rule
    # First-token denies from the real rules file refuse too.
    for rule in ("Exec(rm -rf build)", "Exec(curl https://x)"):
        assert sandbox.validate([rule]), rule


def test_accepts_the_narrow_reads():
    assert sandbox.validate(["Exec(git status)", "Exec(git diff)",
                             "Exec(git merge-base)"]) == []


def test_accepts_an_already_allowed_rule():
    """A rule the global allow list already grants is accepted as-is."""
    assert sandbox.validate(["Exec(git worktree list)"],
                            allow=["Exec(git worktree)"], deny=[]) == []
    assert sandbox.validate(["mcp__a__b"], allow=["mcp__a__b"], deny=[]) == []


def test_accepts_a_named_tool_run_and_an_mcp_tool():
    assert sandbox.validate(["Exec(uv run pytest)",
                             "mcp__rfd-memory__memory_get"]) == []


def test_uses_the_supplied_rule_sets():
    """The injected sets, not devin_rules.json, decide: git push is refused by
    the real config's push check but a supplied allow covers it, and a supplied
    deny refuses what the real config grants."""
    assert sandbox.validate(["Exec(git push)"],
                            allow=["Exec(git push)"], deny=[]) == []
    assert sandbox.validate(["Exec(git status)"],
                            allow=[], deny=["Exec(git status)"])


def test_a_new_deny_is_read_at_call_time(monkeypatch):
    """validate() loads the rules on every call, so an edit applies to the very
    next dispatch without a server restart."""
    monkeypatch.setattr(sandbox.config, "load_devin_rules",
                        lambda: ((), ("Exec(git status)",)))
    assert sandbox.validate(["Exec(git status)"])


def test_declared_prefix_broader_than_a_deny_is_refused():
    """`Exec(foo)` opens a space containing the denied `Exec(foo bar)` — the
    match is bidirectional, like the deny_exec loop's."""
    problems = sandbox.validate(["Exec(foo)"], allow=[], deny=["Exec(foo bar)"])
    assert problems and "deny" in problems[0]


# ---- the approve-time git gate ---------------------------------------------------------------

ALLOW = ("Exec(git status)", "Exec(git add)", "Exec(git commit)", "Exec(git log)")
DENY = ("Exec(git merge)", "Exec(git push origin main)", "Exec(git commit --amend)")
SALVAGE = """# Salvage

Pick the three commits onto your branch:

```
git cherry-pick 7c4a7196
git add . && git commit -m "salvage"
```

If any conflicts: run `git cherry-pick --abort` immediately.
Then run `git log -1 --oneline` and push with `git push -u origin directive/x`.
"""


def test_git_commands_are_shell_fences_and_spans_after_run():
    assert sandbox.git_commands(SALVAGE) == [
        "git cherry-pick 7c4a7196", "git add .", 'git commit -m "salvage"',
        "git cherry-pick --abort", "git log -1 --oneline"]


def test_described_negated_queue_and_needs_git_is_not_a_command():
    text = """# Auto update

1. **Fast-forward only.** `git merge --ff-only origin/main` refuses by itself.
- Never run `git rebase` here; do not run `git reset` either.

```python
subprocess.run(["git", "pull"])   # git pull in code is the product, not the run
```

## Sandbox needs

- Exec(git cherry-pick)

<!-- queue:start -->
| log | run `git merge` |
<!-- queue:end -->
"""
    assert sandbox.git_commands(text) == []


def test_refused_git_names_denied_and_unlisted_commands():
    got = sandbox.refused_git(SALVAGE + "\nThen run `git merge origin/main`.\n",
                              allow=ALLOW, deny=DENY)
    assert got == ["`git cherry-pick 7c4a7196` is not on the Devin allow list",
                   "`git cherry-pick --abort` is not on the Devin allow list",
                   "`git merge origin/main` matches deny rule Exec(git merge)"]


def test_a_declared_need_and_a_branch_push_pass_a_deny_matching_push_does_not():
    text = SALVAGE + "\n## Sandbox needs\n\n- Exec(git cherry-pick)\n"
    assert sandbox.refused_git(text, allow=ALLOW, deny=DENY) == []
    assert sandbox.refused_git("Run `git push origin main`.\n", allow=ALLOW, deny=DENY) == [
        "`git push origin main` matches deny rule Exec(git push origin main)"]


def test_the_real_rules_refuse_cherry_pick():
    assert sandbox.refused_git("```\ngit cherry-pick abc\n```\n")
    assert sandbox.refused_git("Run `git status`, then run `git add .`.\n") == []


# ---- the generalized approve-time command gate --------------------------------------------


def test_declared_commands_extracts_non_git_commands_too():
    text = "Run `python -c \"print(1)\"`.\n"
    assert sandbox.declared_commands(text) == ["python -c \"print(1)\""]


def test_declared_commands_ignores_negated_and_fenced_code():
    text = """# Steps
Never run `pip install`.
```python
subprocess.run(["npm", "install"])
```
Run `uv run pytest`.
"""
    assert sandbox.declared_commands(text) == ["uv run pytest"]


def test_refused_commands_catches_non_git_ungranted_commands():
    text = "Run `python -c \"import pandas\"`.\n"
    got = sandbox.refused_commands(text, allow=ALLOW, deny=DENY)
    assert any("python -c" in reason and "not on the Devin allow list" in reason for reason in got)


def test_refused_commands_still_catches_git_denies():
    got = sandbox.refused_commands(SALVAGE + "\nThen run `git merge origin/main`.\n",
                                    allow=ALLOW, deny=DENY)
    assert "`git merge origin/main` matches deny rule Exec(git merge)" in got


def test_refused_commands_honours_declared_needs_for_non_git():
    text = "## Sandbox needs\n\n- Exec(uv run foo)\n\nRun `uv run foo`.\n"
    assert sandbox.refused_commands(text, allow=ALLOW, deny=DENY) == []


# ---- approve-gate false positives: text that is not a command ----------------------------


def test_bare_fences_holding_json_or_log_text_are_not_commands():
    """Untagged/console/text fences hold expected output, schemas and pasted logs,
    not shell. The general gate must not lint them - the 2026-09-25 review sweep
    refused 38 of 172 real directives on exactly this (Budget_Core's schema fence,
    Zero_Windows_Skips' pytest tail, Quickstart_Docs' link line)."""
    text = """# Steps

Check the output looks like:

```
{"status": "ok", "items": []}
2026-09-25 10:18 INFO beat finished: 3035 passed
FAILED test_x - assert 1 == 2
```

```console
$ npm test
```
"""
    assert sandbox.declared_commands(text) == []
    assert sandbox.refused_commands(text, allow=ALLOW, deny=DENY) == []


def test_a_comment_line_inside_a_powershell_fence_is_not_a_command():
    text = "```powershell\n# tail the dispatch log first\nGet-Content -Tail 5 log.txt\n```\n"
    assert sandbox.declared_commands(text) == ["Get-Content -Tail 5 log.txt"]


def test_a_powershell_assignment_is_not_a_command():
    """`$start = Get-Date` must not lose its `$` to the prompt strip - `start =`
    then matches the Exec(start) deny rule and a clean directive is refused."""
    text = "```powershell\n$start = Get-Date\n$log = 'x.txt'\n```\n"
    assert sandbox.declared_commands(text) == []
    assert sandbox.refused_commands(text, allow=ALLOW, deny=DENY) == []


def test_git_commands_keeps_its_looser_fence_set():
    """The git-only gate still reads untagged fences - a `git` line inside a ```
    block is worth linting even when the block holds mixed output."""
    text = "```\ngit cherry-pick abc\n3035 passed\n```\n"
    assert sandbox.git_commands(text) == ["git cherry-pick abc"]
    assert sandbox.declared_commands(text) == []


def test_manual_steps_sections_are_not_the_runs_commands():
    """A `## Robert's manual steps (NOT Devin's)` section is what a human does -
    the gate must not lint it, and the skip ends at the next same-or-higher
    heading (2026-09-25 amendment: Rfd_Publish_Tool was refused on the Tower for
    a literal command inside exactly such a section)."""
    text = """# Steps

Run `git status`.

## 6. Robert's manual steps (NOT Devin's)

Robert runs `python -c "import pandas"` by hand.

### detail still inside the skipped section

Run `pip install anything`.

## 7. Back to the run

Run `git status` again.
"""
    assert sandbox.declared_commands(text) == ["git status"]
    assert sandbox.refused_commands(text, allow=ALLOW, deny=DENY) == []


def test_a_chat_address_span_is_not_a_command():
    """`@devin hello` is this workspace's own chat-address form
    (Watch_Group_Chat_Directive.md §2.1), never a shell command - a directive
    that shows it as a worked example after a trigger word used to be refused
    as an ungranted command."""
    text = "To hand work to Devin, run `@devin pick up the queued directive`.\n"
    assert sandbox.declared_commands(text) == []
    assert sandbox.refused_commands(text, allow=ALLOW, deny=DENY) == []


def test_a_real_command_in_the_same_span_position_still_refuses():
    """The @-exclusion keys on the span's first token only - a real deny-listed
    command in the identical run/execute position is still a command."""
    text = "Then run `git merge origin/main`.\n"
    assert sandbox.declared_commands(text) == ["git merge origin/main"]
    assert sandbox.refused_commands(text, allow=ALLOW, deny=DENY) == [
        "`git merge origin/main` matches deny rule Exec(git merge)"]


def test_an_at_address_further_into_a_command_still_counts():
    # `git push @remote` keeps its first token - the exclusion is first-token
    # only and must not swallow a real command that merely contains an @.
    text = "Run `git push origin main`.\n"
    assert sandbox.declared_commands(text) == ["git push origin main"]


def test_a_run_span_wrapped_onto_the_next_line_still_counts():
    """"Also run\n`cmd`" - a hard wrap puts the trigger at the previous line's
    end and the span leads its own line; the command used to escape the gate
    entirely (~7 directives' ungrantable self-lint steps, 2026-10 mail #1579)."""
    text = ("Green throughout; report the counts. Targeted tests only: a full suite is\n"
            "not required for review. Also run\n"
            "`AGENTFLOW_CONFIG=C:/GitHub/AgentFlow/agentflow.toml uv run agentflow lint docs/directives/X.md`\n"
            "(0 errors).\n")
    assert sandbox.declared_commands(text) == [
        "AGENTFLOW_CONFIG=C:/GitHub/AgentFlow/agentflow.toml uv run agentflow lint docs/directives/X.md"]
    assert sandbox.refused_commands(text, allow=ALLOW, deny=DENY) == [
        "`AGENTFLOW_CONFIG=C:/GitHub/AgentFlow/agentflow.toml uv run agentflow lint docs/directives/X.md`"
        " is not on the Devin allow list"]


def test_a_wrapped_run_span_still_reaches_the_git_gate():
    """The wrapped-line fix feeds git_commands too - a deny-listed git command
    split across a wrap is refused, not just extracted."""
    text = "Then run\n`git merge origin/main`.\n"
    assert sandbox.git_commands(text) == ["git merge origin/main"]
    assert sandbox.refused_git(text, allow=ALLOW, deny=DENY) == [
        "`git merge origin/main` matches deny rule Exec(git merge)"]


def test_a_negated_or_heading_previous_line_is_not_a_wrap_trigger():
    """Look-back only fires on a real trigger line - "Never run" and a heading
    ending in "run" do not pull the next line's span into the gate."""
    text = "Never run\n`git merge origin/main`.\n\n## How to run\n`git status ok`.\n"
    assert sandbox.declared_commands(text) == []
    assert sandbox.git_commands(text) == []


def test_a_blank_line_ends_the_wrap_scope():
    """A paragraph break ends the trigger's reach - the span is its own
    paragraph, not the wrapped tail of an instruction."""
    text = "Also run\n\n`git merge origin/main`.\n"
    assert sandbox.declared_commands(text) == []


def test_a_second_span_after_a_connector_is_still_the_runs_command():
    """"run `a` and `b`" - the trigger's scope carries across the connector;
    the `git merge origin/main` boilerplate hid deny-listed commands here
    (2026-10 mail #1579, class 2)."""
    text = "Before you push, run `git fetch origin` and `git merge origin/main`.\n"
    assert sandbox.declared_commands(text) == ["git fetch origin", "git merge origin/main"]
    assert sandbox.refused_commands(text, allow=ALLOW + ("Exec(git fetch)",), deny=DENY) == [
        "`git merge origin/main` matches deny rule Exec(git merge)"]


def test_a_negation_in_an_earlier_sentence_does_not_hide_a_run_command():
    """2026-10 mail #3582: a single "not" anywhere used to skip the WHOLE line,
    so "If that has not landed ... run `git fetch origin` and `git merge
    origin/main`" escaped the gate - Free_Provider_Routing's Queued row would
    have refusal-died on dispatch. The check is now scoped to the sentence
    carrying the span's trigger, and the deny-listed second span is seen."""
    text = ("If main has not moved since you branched, build the rest and say so. "
            "Before you start, run `git fetch origin` and `git merge origin/main`.\n")
    assert sandbox.declared_commands(text) == ["git fetch origin", "git merge origin/main"]
    assert sandbox.refused_commands(text, allow=ALLOW + ("Exec(git fetch)",), deny=DENY) == [
        "`git merge origin/main` matches deny rule Exec(git merge)"]


def test_a_negation_in_the_same_sentence_still_hides_the_command():
    """Control for the sentence scope: "Never run `x`." keeps its span out of
    the gate - the sentence carrying the trigger is the negated one."""
    text = "Never run `git clean -fdx`.\n"
    assert sandbox.declared_commands(text) == []
    assert sandbox.refused_commands(text, allow=ALLOW, deny=DENY) == []


def test_a_non_connector_gap_ends_the_triggers_scope():
    """The scope is the connector alone - once the sentence moves on, later
    spans describe again."""
    text = "Run `git fetch origin` and push with `git push -u origin directive/x`.\n"
    assert sandbox.declared_commands(text) == ["git fetch origin"]


def test_a_code_span_wrapped_across_two_lines_still_extracts():
    """"run `git rev-list --count\nHEAD..origin/main`" - the span itself wraps:
    the opener line has no close and the closer line no open, so the per-line
    span regex matched neither and the command inside escaped the gate
    (Verify_Result_Cache's commit-count check, mail #1607). The pair is folded
    onto one line before scanning."""
    text = "Then run `git rev-list --count\nHEAD..origin/main` and report the count.\n"
    assert sandbox.declared_commands(text) == ["git rev-list --count HEAD..origin/main"]
    assert sandbox.git_commands(text) == ["git rev-list --count HEAD..origin/main"]
    # an unlisted wrapped span reaches the refusal gate, not just extraction
    refused = sandbox.refused_git(text, allow=ALLOW, deny=DENY)
    assert refused == ["`git rev-list --count HEAD..origin/main` is not on the Devin allow list"]


def test_a_span_opener_with_no_close_on_the_next_line_stays_dead():
    """Only a next-line close folds: a dangling opener whose next line has no
    backtick is the same miss as before, not a swallowed paragraph - and a
    heading is never a span's continuation."""
    text = "Run `git fetch origin\n"
    text += "some prose with no close.\n"
    assert sandbox.declared_commands(text) == []
    text = "Run `git fetch origin\n## A heading\n"
    assert sandbox.declared_commands(text) == []


#: Directives the gate still flags after the false-positive fixes, each checked
#: by hand (2026-09-25). Three justified classes:
#:  - a genuinely ungranted command the directive DOES tell a run to execute -
#:    the gate working as designed (`uv run agentflow statusline` really was
#:    refused live on 2026-09-23; `tailscale up`, `uv run agentflow doctor`,
#:    `agentflow verify`, `agentflow setup` are likewise off the allow list);
#:  - authored script content inside a tagged fence (a .ps1/.bat/hook being
#:    written by the run, not typed by it) - a known residual;
#:  - a `run`/`execute`-adjacent code span that mentions a command rather than
#:    instructing it (quoted doctor output, a Python signature, an arithmetic
#:    expectation) - prose the extractor cannot tell from a real step.
#: A directive outside this set failing the gate is a NEW false positive:
#: justify it here or fix the scanner.
_JUSTIFIED_REFUSALS = frozenset({
    "Agent_Wiring_Repairs_Directive.md",   # "`_dispatch` would run `openclaw agent`" - describes code
    "Arch_Ratchet_Directive.md",           # `exit $LASTEXITCODE` inside the authored check.ps1 fence
    "Cloud_Watcher_Directive.md",          # `agentflow verify` instructions - genuinely ungranted
    "Dispatch_Hygiene_Directive.md",       # `git merge` mentions - the directive discusses the deny rule itself
    "Doctor_Findings_Data_Directive.md",   # quoted doctor fix-it text: "run `agentflow setup` again"
    "Free_Lane_Client_Directive.md",       # `2955 + (new test count)` after "this run:" - arithmetic
    "Head_Remote_Recorded_Directive.md",   # "`is_commit_merged` ... run `merge-base --is-ancestor`" - describes code
    "Live_Checkout_Guard_Directive.md",    # authored git hook script inside a ```bash fence
    "Overseer_Terminal_Directive.md",      # authored .ps1/.bat scripts inside tagged fences
    "Plan_Limit_Tracking_Directive.md",    # `uv run agentflow statusline` - genuinely ungranted
    "Self_Propel_Defaults_2_Directive.md", # `git -C ... merge-base --is-ancestor` step - genuinely ungranted
    "Setup_Wizard_Directive.md",           # `agentflow setup` - genuinely ungranted (needs declares the `uv run` form)
    "Smart_Loop_Timers_Directive.md",      # `agentflow verify` - genuinely ungranted
    "Specialist_Scheduled_Jobs_Directive.md",  # `seams.run_command(...)` - a Python signature, not shell
    "Tailnet_OAuth_Join_Directive.md",     # `tailscale up ...` - genuinely ungranted
    "Tower_Audit_Board_Install_Directive.md",  # `uv run agentflow doctor` - genuinely ungranted
    "Tower_Install_Live_Config_Directive.md",  # `uv run agentflow doctor` - genuinely ungranted
    "Unattended_Devin_Refusals_Directive.md",  # "tells a run to run `python -c ...`" - a mention
    # 2026-10 mail #1607: _join_wrapped_spans folds a code span that opens on one
    # line and closes on the next back together, surfacing commands the per-line
    # regex mis-paired away. Both live rows, verified by hand.
    "Cloud_Rejoin_Bootstrap_Directive.md",     # Approved; `tailscale up` surfaced by the wrap join - genuinely ungranted
    "Directive_Draft_Claims_Directive.md",     # Queued; quoted loop.md wording "run `agentflow claim-draft <Name>_Directive.md`" - a mention
    # 2026-10 mail #1579: the widened trigger scope (wrapped lines, `and`-joined
    # spans) now reaches text the live rows were told to keep. Every entry below
    # is a terminal row (Done, or merged-and-left per Robert) that can never
    # dispatch again - the pin documents the flag, it does not hide a live one.
    "Defender_Exclusions_Doctor_Directive.md",  # merged; Robert said leave - wrapped self-lint + `and`-joined merge boilerplate
    "Lint_Cited_Path_Root_Directive.md",       # Done; wrapped `AGENTFLOW_CONFIG=... lint` self-check
    # 2026-10-15 (landed via #889): cites `uv run agentflow janitor --kinds
    # scratch_dirs` + a docs/scratch-janitor.md pointer (the runbook Part B of
    # the directive itself creates - not on disk yet) - both are prose
    # instructions to the reader, not run commands.
    "Review_Worktree_Reaper_Directive.md",
    "Lint_New_Warnings_Only_Directive.md",     # Done; `and`-joined merge boilerplate + wrapped self-lint
    "Mark_Done_Note_Directive.md",             # Done; wrapped self-lint
    "Review_Pile_Drain_Directive.md",          # Done; wrapped self-lint
    "Fastpath_Operability_Directive.md",       # Done; quoted doctor output "...or run `agentflow fastpath rotate`" - a mention
    "Go_Setup_Tool_Directive.md",              # Done; "if absent, run `winget install...`" describes the Go tool's internals
    "Merge_Sweep_Pulse_Directive.md",          # Done; "waiting for Robert to type `gh pr merge`" - historical narrative
    "Multi_Remote_Checks_Directive.md",        # Done; "Then run `git(repo_root, "remote", "-v")`" - a Python call signature, not shell
    "Free_Outcome_Loop_Close_Directive.md",    # Done; `and`-joined merge boilerplate - refused at HEAD already; the pin was missed when the row landed
    # 2026-10 mail #3582: the negation skip moved from whole-line to sentence
    # scope, so a "not" in an earlier sentence no longer hides a later
    # "run `cmd`" instruction. These Done/terminal rows newly flag.
    "Event_Wake_Overseers_Directive.md",       # Done; `agentflow wake check` instruction - genuinely ungranted
    "Free_Promotion_Gate_Directive.md",        # Done; `and`-joined `git merge` boilerplate surfaced once negation is sentence-scoped
    "Free_Shadow_Reviewer_Directive.md",       # Done; same `and`-joined `git merge` boilerplate
    "Rfd_Publish_Tool_Directive.md",           # Done; `agentflow publish --reconcile` - genuinely ungranted
    "Secrets_Set_Command_Directive.md",        # Done; wrapped `AGENTFLOW_CONFIG=... lint` self-check now extracted
    "TUI_B2_Numbered_Queue_And_Keys_Directive.md",  # Done; `approve N` chat key - a mention
    # 2026-10-11 main-red sweep: two more rows verified by hand against their
    # directive text (same classes the pins above document).
    "Caps_Evidence_Report_Directive.md",       # Done; "run `agentflow caps report` once merged" - a Follow-ups note, and genuinely ungranted (refused live on its own run)
    "Help_Menu_By_Intent_Directive.md",        # Queued; `uv run agentflow <verb> --help` instruction - genuinely ungranted; `run `help --list`` is a test-spec mention
    # 2026-10-13 main-red repair: describes the probe the code will run, not a step for the agent.
    "Verify_Lane_Xdist_Probe_Directive.md",    # Review; `<same uv prefix> python -c "import xdist"` - describes the verify-lane probe code, not an instruction to the run
    # 2026-11-08 main-red repair: Queued on main with prose, no shell step.
    "Verify_Lane_Only_Target_Directive.md",    # Queued; "A hand-run `agentflow verify` writes only evidence/..." (Why section) - a mention explaining the gap, not an instruction; the run itself is granted `Exec(uv run agentflow verify-lane --help)`
    # 2026-11-19 main-red repair: merged via Robert override; `agentflow verify
    # cloud-ingest` is the subcommand P2.4 of the directive itself creates -
    # spec prose, not an instruction; `safe: false` is a JSON field mention.
    "AgentFlow_Cloud_Verify_Routing_Directive.md",
    # 2026-11-29 main-red repair: `rfd_publish.reconcile_main(..., dry_run=True)`
    # appears in spec prose naming the call the new pulse step will make - the
    # same directive's NOT-do list says a person applies it, never the run.
    "Review_To_Merged_Pipeline_Gaps_Directive.md",
    # `agentflow branch-audit AgentFlow` is a real Verification step in that
    # directive and genuinely outside the dispatch allow list in its bare form.
    "Branch_Standard_Tooling_Directive.md",
    # 2026-12-10 main-red repair: `agentflow verify cloud g0 plan` is the
    # subcommand that directive itself builds (spec and completion criteria) -
    # genuinely outside the dispatch allow list in its bare form.
    "G0_Verify_Lane_Backend_Directive.md",
})


def test_every_directive_in_docs_directives_passes_the_command_gate():
    """The approve gate lints real directives, not fixtures: sweep every file in
    this checkout's docs/directives/ so a NEW false positive fails here instead
    of holding a real approval at dispatch time. Today's flagged set is pinned
    in _JUSTIFIED_REFUSALS - each entry verified by hand 2026-09-25."""
    root = Path(__file__).resolve().parents[3]
    directives = sorted((root / "docs" / "directives").glob("*.md"))
    assert directives, "no directives found - the sweep would assert nothing"
    refused = {}
    for path in directives:
        reasons = sandbox.refused_commands(path.read_text(encoding="utf-8", errors="replace"))
        if reasons:
            refused[path.name] = reasons
    unexpected = {k: v for k, v in refused.items() if k not in _JUSTIFIED_REFUSALS}
    assert not unexpected, f"newly refused directives: {unexpected}"


# --- Copy()/Download() needs (safe-inbound-files spec, S2) ---------------------
# copy_roots/download_hosts are injected like allow/deny everywhere else;
# the config-read path is exercised separately at the bottom.


def test_parse_needs_extracts_copy_and_download_rules():
    text = ("## Sandbox needs\n\n"
            "- Copy(C:/Users/bob/Downloads/foo.zip)\n"
            "- Download(https://github.com/org/repo/releases/v1/asset.zip)\n")
    needs = sandbox.parse_needs(text)
    assert needs.rules == ["Copy(C:/Users/bob/Downloads/foo.zip)",
                           "Download(https://github.com/org/repo/releases/v1/asset.zip)"]
    assert needs.malformed == []


def test_parse_needs_reports_empty_copy_and_download_bodies_as_malformed():
    needs = sandbox.parse_needs("## Sandbox needs\n\n- Copy()\n- Download()\n")
    assert needs.rules == []
    assert needs.malformed == ["Copy()", "Download()"]


def test_parse_needs_reports_an_unbulleted_copy_line_as_malformed():
    """Same rule as Exec: a rule-looking line with no `- ` marker is reported,
    not silently dropped."""
    text = "## Sandbox needs\n\nCopy(C:/Users/bob/Downloads/foo.zip)\n"
    needs = sandbox.parse_needs(text)
    assert needs.rules == []
    assert needs.malformed == ["Copy(C:/Users/bob/Downloads/foo.zip)"]


def test_validate_accepts_a_copy_path_under_a_copy_roots_entry():
    assert sandbox.validate(["Copy(C:/Users/bob/Downloads/foo.zip)"],
                            copy_roots=["C:/Users/bob/Downloads"],
                            download_hosts=[]) == []


def test_validate_accepts_a_copy_path_equal_to_the_root_itself():
    assert sandbox.validate(["Copy(C:/Users/bob/Downloads)"],
                            copy_roots=["C:/Users/bob/Downloads"],
                            download_hosts=[]) == []


def test_validate_copy_containment_is_separator_and_case_insensitive():
    assert sandbox.validate([r"Copy(C:\Users\bob\downloads\FOO.zip)"],
                            copy_roots=["C:/Users/bob/Downloads"],
                            download_hosts=[]) == []


def test_validate_refuses_a_copy_path_outside_every_copy_root():
    problems = sandbox.validate(["Copy(C:/Users/bob/Documents/foo.zip)"],
                                copy_roots=["C:/Users/bob/Downloads"],
                                download_hosts=[])
    assert problems and "copy_roots" in problems[0]


def test_validate_refuses_a_copy_path_whose_string_prefix_only_matches():
    """C:/Users/bob/Downloads2 shares the string prefix but not the path - the
    containment test is on path parts, not characters."""
    problems = sandbox.validate(["Copy(C:/Users/bob/Downloads2/foo.zip)"],
                                copy_roots=["C:/Users/bob/Downloads"],
                                download_hosts=[])
    assert problems and "copy_roots" in problems[0]


def test_validate_refuses_a_copy_path_with_a_dotdot_segment():
    problems = sandbox.validate(["Copy(C:/Users/bob/Downloads/../Documents/foo.zip)"],
                                copy_roots=["C:/Users/bob"],
                                download_hosts=[])
    assert problems and "'..'" in problems[0]


def test_validate_refuses_bare_drive_and_unc_roots_as_copy_targets():
    for rule in ("Copy(C:/)", "Copy(C:\\)", "Copy(//server/share)"):
        problems = sandbox.validate([rule],
                                    copy_roots=["C:/", "//server/share"],
                                    download_hosts=[])
        assert problems, f"{rule} should be refused"


def test_validate_accepts_a_download_to_an_allowed_https_host():
    assert sandbox.validate(
        ["Download(https://github.com/org/repo/releases/v1/asset.zip)"],
        copy_roots=[], download_hosts=["github.com"]) == []


def test_validate_download_host_matching_is_exact_not_suffix():
    """`github.com` in download_hosts must not also grant `notgithub.com` or
    `github.com.evil.example` - the host compares whole."""
    for url in ("https://notgithub.com/x.zip",
                "https://github.com.evil.example/x.zip"):
        problems = sandbox.validate([f"Download({url})"],
                                    copy_roots=[], download_hosts=["github.com"])
        assert problems and "download_hosts" in problems[0], url


def test_validate_refuses_a_non_https_download():
    problems = sandbox.validate(["Download(http://github.com/org/asset.zip)"],
                                copy_roots=[], download_hosts=["github.com"])
    assert problems and "https" in problems[0]


def test_validate_refuses_every_download_when_no_hosts_are_configured():
    """Fail-closed: an install with no [sandbox] table grants nothing."""
    problems = sandbox.validate(["Download(https://github.com/x.zip)"],
                                copy_roots=[], download_hosts=[])
    assert problems and "download_hosts" in problems[0]


def test_validate_reads_the_sandbox_table_at_call_time(tmp_path, monkeypatch):
    """With no injection, validate() reads [sandbox] from AGENTFLOW_CONFIG per
    call - an edit to copy_roots applies to the very next approve."""
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[sandbox]\ncopy_roots = ["C:/intake"]\n'
                   'download_hosts = ["itch.io"]\ninbox_max_mb = 5\n',
                   encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    assert config.sandbox_settings() == (["C:/intake"], ["itch.io"], 5)
    assert sandbox.validate(["Copy(C:/intake/a.zip)",
                             "Download(https://itch.io/a.zip)"]) == []


def test_sandbox_settings_default_to_empty_and_200_when_unconfigured(tmp_path, monkeypatch):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[install]\nname = "x"\n', encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    assert config.sandbox_settings() == ([], [], 200)
    monkeypatch.delenv("AGENTFLOW_CONFIG")
    assert config.sandbox_settings() == ([], [], 200)


def test_a_dispatched_run_never_gets_a_merge_grant():
    """The Devin merge rule's dispatched pin: no allow entry grants a PR merge
    or `agentflow merge`, a directive declaring either in `## Sandbox needs` is
    refused by validate(), and the local `git merge` deny stays put. The
    delegated overseer's `Exec(uv run agentflow)` grant comes from
    OVERSEER_EXTRA_ALLOW, not this file - and `agentflow merge` itself refuses
    AGENTFLOW_DISPATCHED runs (merge_identity), so a missing allow entry is
    not the only thing standing between a dispatched run and a merge."""
    allow, deny = config.load_devin_rules()
    assert not any("pr merge" in entry.lower() for entry in allow)
    assert not any("agentflow merge" in entry.lower() for entry in allow)
    assert sandbox.validate(["Exec(uv run agentflow merge)"])
    assert sandbox.validate(["Exec(gh pr merge)"])
    assert any("git merge" in entry.lower() for entry in deny)


# ---- git rm stays denied outright (step 3 narrowing reverted 2026-10-08) ----


def _exec_verdict(allow, deny, command: str) -> str:
    """The CLI's own rule semantics: case-insensitive command-prefix match,
    deny always wins over allow, no match means refused."""
    def prefixes(rules):
        return [r[len("Exec("):-1].lower() for r in rules if r.startswith("Exec(")]
    cmd = command.lower()
    if any(cmd.startswith(p) for p in prefixes(deny)):
        return "denied"
    if any(cmd.startswith(p) for p in prefixes(allow)):
        return "allowed"
    return "refused"


# Prefix rules only see the leading arguments, so a narrowed `git rm` cannot
# express flags after the path, quoted globs, `-- .` or `:/`. Every form stays
# denied until an argument-parsing matcher exists.
_GIT_RM_FORMS = (
    "git rm tracked.txt", "git rm -- tracked.txt", "git rm x -f",
    "git rm x --force", "git rm -q -f x", "git rm dir -r", 'git rm "*"',
    "git rm '*.py'", "git rm src/*", "git rm -- .", "git rm :/",
    "git rm -rq dir", "git rm -r dir", "git rm -rf dir", "git rm .", "git rm *",
    "git rm --ignore-unmatch x",
)


def test_every_git_rm_form_is_denied():
    allow, deny = config.load_devin_rules()
    assert "Exec(git rm)" in deny
    assert not any(r.startswith("Exec(git rm") for r in allow)
    for cmd in _GIT_RM_FORMS:
        assert _exec_verdict(allow, deny, cmd) == "denied", cmd


def test_every_git_rm_form_is_refused_by_the_token_matcher():
    allow, deny = config.load_devin_rules()
    for cmd in _GIT_RM_FORMS:
        assert sandbox._prefix_hit(cmd.lower().split(), deny) == "Exec(git rm)", cmd
        assert sandbox._refused_reasons([cmd], allow, deny, ""), cmd
    # git clean is untouched.
    assert "Exec(git clean)" in deny
    assert _exec_verdict(allow, deny, "git clean -fd") == "denied"
