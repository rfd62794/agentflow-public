"""The optional `## Touches` declaration parser (Touches_And_Size_Lint) —
one repo-relative path or glob per line, `None` when the section is absent."""

from directive_queue_mcp import touches

DOC = """# D

## Touches

packages/loop/agentflow_loop/tick.py
# a comment line inside the section

- packages/queue/directive_queue_mcp/service.py
`docs/directives/X.md`
packages\\windows\\style.py

## Scope

packages/ignored/by_section_end.py
"""


def test_parse_returns_the_declared_paths_in_order():
    assert touches.parse(DOC) == [
        "packages/loop/agentflow_loop/tick.py",
        "packages/queue/directive_queue_mcp/service.py",
        "docs/directives/X.md",
        "packages/windows/style.py"]


def test_parse_is_none_when_the_section_is_absent():
    assert touches.parse("# D\n\nTouches `a/b.py` only in prose.\n") is None
    assert touches.parse("") is None
    assert touches.parse(None) is None


def test_parse_stops_at_the_queue_block_anchor():
    text = ("# D\n\n## Touches\n\npackages/a.py\n\n"
            "<!-- queue:start -->\n\n| Field | Value |\n"
            "|---|---|\n| Status | Review |\n\n<!-- queue:end -->\n")
    assert touches.parse(text) == ["packages/a.py"]


def test_parse_ignores_fenced_example_content():
    text = ("# D\n\n## Touches\n\npackages/a.py\n\n"
            "```\npackages/example_only.py\n```\n\n## End\n")
    assert touches.parse(text) == ["packages/a.py"]


def test_covers_globs_and_plain_entries():
    declared = ["packages/queue/**", "docs/guide.md"]
    assert touches.covers(declared, "packages/queue/a/b.py")
    assert touches.covers(declared, "docs/guide.md")
    assert not touches.covers(declared, "packages/loop/x.py")
    assert not touches.covers(declared, "docs/guide.md.bak")
    assert not touches.covers(None, "packages/queue/a.py")
    assert not touches.covers([], "packages/queue/a.py")
    assert touches.covers(declared, "docs\\guide.md")   # path arg normalised
