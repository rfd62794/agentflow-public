from directive_queue_mcp import config, granted


def test_every_allow_exec_prefix_appears_in_the_rendered_surface():
    allow, _ = config.load_devin_rules()
    text = granted.granted_surface(list(allow))
    for rule in allow:
        if rule.startswith("Exec("):
            assert rule[len("Exec("):-1] in text
        else:
            assert rule in text


def test_read_rules_render_as_the_read_bucket():
    text = granted.granted_surface(["Exec(git status)", "Read(C:/state)",
                                    "Read(C:/state/**)"])
    assert "read:" in text
    assert "C:/state" in text and "C:/state/**" in text
    assert "ENDS the run" in text


def test_extra_allow_appends_and_dedupes():
    text = granted.granted_surface(["Exec(git status)"], ["Exec(git status)", "Exec(uv run foo)"])
    assert text.count("Exec(git status)") == 0     # inner text only, not the wrapper
    assert "uv run foo" in text


def test_empty_allow_still_has_the_stop_here_sentence():
    text = granted.granted_surface([])
    assert "ENDS the run" in text


def test_mcp_rules_are_listed_as_call_targets():
    text = granted.granted_surface(["mcp__directive-queue__set_directive_status"])
    assert "call: mcp__directive-queue__set_directive_status" in text


def test_extra_allow_is_labeled_as_declared_grants():
    text = granted.granted_surface([], ["Exec(uv run extra)"])
    assert "this directive's own declared grants" in text
    assert "uv run extra" in text
