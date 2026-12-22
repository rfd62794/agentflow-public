"""Tests for the briefing reference checker (directive 3d).

One test per problem kind, a clean briefing that passes, the 6-char hash
prefix rule, and a demonstration test whose printed output the report pastes.
"""

from __future__ import annotations

from datetime import datetime, timezone

from agentflow_agents.onboarder_facts import scan_facts
from agentflow_agents.onboarder_git import CommitRow
from agentflow_agents.onboarder_refcheck import check, format_result


class FakeGit:
    """GitReader fake: canned answers, logs every show() path it is asked for."""

    def __init__(self, tree=(), blobs=None, commits=(), files=()):
        self.tree = list(tree)
        self.blobs = dict(blobs or {})
        self.commits = list(commits)
        self.files = list(files)
        self.shown: list[str] = []

    def ls_tree(self, ref: str) -> list[str]:
        return list(self.tree)

    def show(self, ref: str, path: str) -> bytes:
        self.shown.append(path)
        return self.blobs[path]

    def log(self, ref: str) -> list[CommitRow]:
        return list(self.commits)

    def log_files(self, ref: str, limit: int) -> list[tuple[str, list[str]]]:
        return self.files[:limit]


HASH1 = "deadbeefcafef00d111122223333444455556666"
HASH2 = "aa11bb22cc33dd44ee55ff660011223344556677"
COMMITS = [
    CommitRow(HASH1, "2026-10-20T00:00:00+00:00", "Robert", "latest work"),
    CommitRow(HASH2, "2026-09-01T00:00:00+00:00", "Robert", "earlier work"),
]
TREE = ["main.py", "README.md", "pkg/mod.py", "data/mock-inbox.json"]
BLOBS = {
    "main.py": b"line one\nline two\n",
    "README.md": b"# x\n",
    "pkg/mod.py": b"a = 1\nb = 2\nc = 3\n",
    "data/mock-inbox.json": b"{}\n",
}
NOW = datetime(2026, 10, 24, tzinfo=timezone.utc)


def make_git() -> FakeGit:
    return FakeGit(tree=TREE, blobs=BLOBS, commits=COMMITS)


def make_facts():
    return scan_facts(make_git(), "Demo", now=NOW)


def kinds(result):
    return [p.kind for p in result.problems]


def test_clean_briefing_passes():
    briefing = (
        "# Demo briefing\n"
        "\n"
        "- The entry point is main.py [found: main.py:1]\n"
        "* mod.py exists [found: pkg/mod.py]\n"
        "1. The latest commit was recent [found: deadbeef]\n"
        "- The project is quiet [inferred: last human commit 2026-10-20]\n"
        "- Unknown: whether the test command runs\n"
        "\n"
        "```\n"
        "- inside a fence, not a claim [found: nope]\n"
        "```\n"
        "\n"
        "A heading and a plain paragraph are not claims either.\n"
    )
    result = check(briefing, make_facts(), make_git(), "main")
    assert result.ok
    assert result.problems == []


def test_untagged_claim_is_rejected():
    r = check("- main.py is the entry point\n", make_facts(), make_git(), "main")
    assert kinds(r) == ["untagged"]
    assert r.problems[0].line_no == 1
    assert not r.ok


def test_unresolved_path():
    r = check("- x [found: src/missing.py]\n", make_facts(), make_git(), "main")
    assert kinds(r) == ["unresolved_path"]


def test_unresolved_line_zero_and_past_end():
    r = check(
        "- a [found: pkg/mod.py:0]\n- b [found: pkg/mod.py:99]\n",
        make_facts(), make_git(), "main",
    )
    assert kinds(r) == ["unresolved_line", "unresolved_line"]
    assert [p.line_no for p in r.problems] == [1, 2]


def test_unresolved_hash_not_in_log():
    r = check("- x [found: 1234abc]\n", make_facts(), make_git(), "main")
    assert kinds(r) == ["unresolved_hash"]


def test_hash_prefix_of_only_six_chars_is_unresolved():
    """`deadbe` prefixes HASH1 but a found hash needs at least 7 characters."""
    r = check("- x [found: deadbe]\n", make_facts(), make_git(), "main")
    assert kinds(r) == ["unresolved_hash"]


def test_found_hash_prefix_resolves():
    r = check("- x [found: deadbeefca]\n", make_facts(), make_git(), "main")
    assert r.ok


def test_skipped_path_is_rejected_without_being_read():
    git = make_git()
    r = check("- x [found: data/mock-inbox.json]\n", make_facts(), git, "main")
    assert kinds(r) == ["skipped_path"]
    assert "data/mock-inbox.json" not in git.shown


def test_empty_inferred_basis():
    r = check("- x [inferred: ]\n", make_facts(), make_git(), "main")
    assert kinds(r) == ["empty_inferred"]


def test_malformed_tags():
    briefing = (
        "- tag not at end [found: pkg/mod.py] trailing\n"
        "- missing colon [found pkg/mod.py]\n"
        "- empty ref [found: ]\n"
        "- two tags [found: pkg/mod.py] [inferred: because]\n"
    )
    r = check(briefing, make_facts(), make_git(), "main")
    assert kinds(r) == ["malformed_tag"] * 4


def test_unknown_lines_need_no_tag():
    r = check(
        "- Unknown\n* Unknown: whether tests pass\n1. Unknown: the license\n",
        make_facts(), make_git(), "main",
    )
    assert r.ok


def test_one_problem_of_any_kind_rejects_the_whole_draft():
    briefing = (
        "- good [found: main.py]\n"
        "- bad [found: nope.py]\n"
        "- also good [inferred: from the log]\n"
    )
    r = check(briefing, make_facts(), make_git(), "main")
    assert not r.ok
    assert len(r.problems) == 1
    assert r.problems[0].kind == "unresolved_path"
    assert format_result(r).startswith("line 2: unresolved_path:")


def test_format_result_renders_one_line_per_problem(capsys):
    """Prints the checker's output on a clean and a broken briefing for the
    directive's report."""
    clean = "- main.py exists [found: main.py]\n- Unknown: test state\n"
    broken = (
        "# Demo\n"
        "- entry point is main.py [found: main.py:1]\n"
        "- uses a database [found: data/mock-inbox.json]\n"
        "- last touched recently\n"
        "- quiet lately [inferred: newest human commit 2026-10-20]\n"
    )
    ok_result = check(clean, make_facts(), make_git(), "main")
    bad_result = check(broken, make_facts(), make_git(), "main")
    assert ok_result.ok
    assert format_result(ok_result) == ""
    assert kinds(bad_result) == ["skipped_path", "untagged"]
    print("CLEAN:", format_result(ok_result) or "(no problems)")
    print("BROKEN:")
    print(format_result(bad_result))


def test_unknown_exemption_is_exact_first_word_only():
    r = check("- Unknown: no entry point\n", make_facts(), make_git(), "main")
    assert r.ok
    r = check("- Unknownly stuff\n", make_facts(), make_git(), "main")
    assert kinds(r) == ["untagged"]
    r = check("- Unknownly stuff [found: nope.py]\n",
              make_facts(), make_git(), "main")
    assert kinds(r) == ["unresolved_path"]
    r = check("- Unknown x [found: nope.py]\n", make_facts(), make_git(), "main")
    assert kinds(r) == ["unresolved_path"]


def test_unknown_lines_with_oddly_cased_or_spaced_tags_are_checked():
    for line in ("- Unknown [FOUND: nope.py]", "- Unknown [ found: nope.py]",
                 "- Unknown [Inferred: x]"):
        r = check(line + "\n", make_facts(), make_git(), "main")
        assert kinds(r) == ["malformed_tag"], line
