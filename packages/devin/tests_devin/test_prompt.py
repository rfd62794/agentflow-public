from pathlib import Path, PureWindowsPath

from devin_cli_mcp import prompt


def test_prompt_names_the_directive_the_worktree_and_the_branch():
    text = prompt.build(
        directive_path=Path(r"C:\GitHub\Repo\docs\directives\Thing.md"),
        repo="Repo",
        filename="Thing.md",
        branch="directive/repo-thing",
        workdir=PureWindowsPath(r"C:\GitHub\.worktrees\Repo--thing"),
    )
    assert r"C:\GitHub\Repo\docs\directives\Thing.md" in text
    assert "directive/repo-thing" in text
    assert r"C:\GitHub\.worktrees\Repo--thing" in text
    assert "set_directive_status" in text
    assert "Review" in text
    assert "Only Robert marks work Done." in text


def test_prompt_does_not_restate_the_rules_file(monkeypatch):
    text = prompt.build(
        directive_path=Path("d.md"), repo="R", filename="d.md",
        branch="b", workdir=Path("w"),
    )
    assert "heredoc" not in text, "the shell contract belongs in rules.py, not the prompt"


def test_write_puts_the_prompt_in_a_file(tmp_path, monkeypatch):
    monkeypatch.setattr(prompt.config, "PROMPTS_DIR", tmp_path)
    path = prompt.write("hello", "fixed-spoonbill")
    assert path.parent == tmp_path
    assert path.read_text(encoding="utf-8") == "hello"


def test_prompt_opens_with_the_session_title():
    text = prompt.build(
        directive_path=PureWindowsPath(r"C:\GitHub\Repo\docs\directives\Thing_Directive.md"),
        repo="Repo",
        filename="Thing_Directive.md",
        branch="directive/repo-thing",
        workdir=PureWindowsPath(r"C:\GitHub\.worktrees\Repo--thing"),
    )
    first, rest = text.split("\n", 1)
    assert first == "Repo · Thing"
    assert rest.startswith("You are working on the directive at")


def test_prompt_body_after_the_title_is_unchanged():
    text = prompt.build(
        directive_path=Path("d.md"), repo="R", filename="d.md",
        branch="b", workdir=Path("w"),
    )
    expected_body = (
        "You are working on the directive at d.md (repo R). "
        "Read it in full and follow it exactly; its scope, rules and completion "
        "criteria are not suggestions. "
        "Work only in w, which is a git worktree on branch b. "
        "Commit your work to b with clear messages. "
        "When finished, call the directive-queue tool set_directive_status("
        "repo='R', filename='d.md', status='Review', "
        "expected_status='In progress', branch='b'). "
        "If you cannot finish, call set_directive_status with status='Blocked', "
        "expected_status='In progress', and a one-line reason in note. "
        "Only Robert marks work Done."
    )
    assert text == f"R · d\n{expected_body}"
