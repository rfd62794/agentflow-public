from devin_cli_mcp.session_title import format_title


def test_title_is_repo_dot_directive():
    assert (
        format_title("AgentFlow", "Disposable_Run_Directive")
        == "AgentFlow · Disposable Run"
    )


def test_title_without_directive_suffix_keeps_the_whole_stem():
    assert format_title("Repo", "Some_Task") == "Repo · Some Task"


def test_title_strips_only_a_trailing_directive_suffix():
    assert (
        format_title("Repo", "Directive_Work_Directive") == "Repo · Directive Work"
    )


def test_title_is_capped_at_eighty_chars():
    stem = (
        "A_Very_Long_Directive_Stem_That_Goes_On_And_On_And_On_"
        "And_On_And_On_And_On_Directive"
    )
    title = format_title("AgentFlow", stem)
    assert len(title) <= 80
    assert title.startswith("AgentFlow · ")
    assert title.endswith("…")
