from directive_queue_mcp import runner, shell_rules


def _prompt(tmp_path, **kw):
    return runner.build_prompt(
        tmp_path / "d.md", "DemoRepo", "d.md", "directive/demo-d", tmp_path / "wt", **kw
    )


def test_shell_rules_block_returns_the_constant():
    assert shell_rules.shell_rules_block() is shell_rules.SHELL_RULES
    assert shell_rules.SHELL_RULES.startswith(
        "SHELL RULES (these override any earlier advice in this prompt):"
    )


def test_shell_rules_is_last_rule_in_prompt(tmp_path):
    """Last position wins on recency: the block must sit after every earlier
    rule, or the PROBE_RULE advice it overrides stays the freshest word."""
    prompt = _prompt(tmp_path)
    assert shell_rules.SHELL_RULES in prompt
    last = prompt.index(shell_rules.SHELL_RULES)
    for rule in (runner.ONE_COMMAND_RULE, runner.NO_SERVERS_RULE,
                 runner.ENVIRONMENT_FACTS, runner.PROBE_RULE,
                 runner.TEST_RUNNER_RULE, runner.SUBTASKS_RULE,
                 runner.SCRATCH_RULE, runner.SERIAL_ON_RISK_RULE):
        assert prompt.index(rule) < last
    # The devin append (push sentence + granted surface) comes after the rule
    # list; the block still outranks every rule it contradicts.
    devin_prompt = _prompt(tmp_path, agent="devin")
    assert shell_rules.SHELL_RULES in devin_prompt


def test_shell_rules_names_every_banned_form(tmp_path):
    text = shell_rules.SHELL_RULES
    for token in (";", "&&", "||", "|", ">", ">>", "2>", "2>$null",
                  "cd <path> &&", "Read", "Glob", "Grep",
                  "ls", "dir", "Get-ChildItem", "cat", "Get-Content",
                  "Select-String", "findstr", "head", "tail",
                  "Get-Process", "tasklist", "ps", "kill", "pid",
                  "python -c"):
        assert token in text, token
    # The 2026-10-03 death shapes are named literally.
    prompt = _prompt(tmp_path)
    assert "2>$null" in prompt
    assert "Get-ChildItem" in prompt
    assert "supersedes" in text


def test_branchless_prompt_has_no_shell_rules(tmp_path):
    prompt = runner.build_prompt(tmp_path / "d.md", "DemoRepo", "d.md", None, tmp_path)
    assert "SHELL RULES" not in prompt
