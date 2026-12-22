from devin_cli_mcp import rules


def test_writes_an_always_on_rule_into_the_worktree(tmp_path):
    path = rules.write_rules(tmp_path)
    assert path == tmp_path / ".windsurf" / "rules" / "devin-harness.md"
    text = path.read_text(encoding="utf-8")
    assert "one at a time" in text
    assert "heredoc" in text


def test_never_overwrites_a_rule_the_repo_owns(tmp_path):
    other = tmp_path / ".windsurf" / "rules" / "project.md"
    other.parent.mkdir(parents=True)
    other.write_text("the repo's own rule", encoding="utf-8")
    rules.write_rules(tmp_path)
    assert other.read_text(encoding="utf-8") == "the repo's own rule"


def test_is_idempotent(tmp_path):
    first = rules.write_rules(tmp_path).read_text(encoding="utf-8")
    second = rules.write_rules(tmp_path).read_text(encoding="utf-8")
    assert first == second
