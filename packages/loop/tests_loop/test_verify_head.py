"""verify_head: canonical-first resolution of the branch tip verify tests.

The Tower's 2026-10-11 bug was a resolution bug: `--remote origin` pointed
verify at the mirror's stale ref while the real head lived on the canonical
remote. resolve() answers which remote carries the branch; expected_for()
answers what the queue row recorded as its head - when the two disagree the
run refuses, because a stored verify report must describe the commit the PR
will merge.
"""

from types import SimpleNamespace

from agentflow_loop import verify_head

SHA_A = "a" * 40
SHA_B = "b" * 40


def _git(mapping):
    """A git seam answering `ls-remote --heads <remote> <branch>` from
    {remote: {branch: sha}}; anything else exits 1."""
    def git(repo, *args):
        if args[:2] == ("ls-remote", "--heads"):
            remote, branch = args[2], args[3]
            sha = mapping.get(remote, {}).get(branch)
            return (0, f"{sha}\trefs/heads/{branch}\n") if sha else (0, "")
        return 1, "unsupported"
    return git


def test_the_canonical_remote_wins_over_origin():
    res = verify_head.resolve(
        "/repo", "feat", remotes=["upstream", "origin"], expected_sha=None,
        git=_git({"upstream": {"feat": SHA_A}, "origin": {"feat": SHA_B}}))
    assert (res.remote, res.sha) == ("upstream", SHA_A)


def test_the_first_remote_carrying_the_branch_wins():
    """feat lives only on origin: the canonical lookup misses, origin answers."""
    res = verify_head.resolve(
        "/repo", "feat", remotes=["upstream", "origin"], expected_sha=None,
        git=_git({"origin": {"feat": SHA_B}}))
    assert (res.remote, res.sha) == ("origin", SHA_B)


def test_a_remote_that_cannot_answer_is_skipped_not_fatal():
    def git(repo, *args):
        if args[2] == "upstream":
            return 1, "could not resolve host"
        return 0, f"{SHA_B}\trefs/heads/feat\n"
    res = verify_head.resolve(
        "/repo", "feat", remotes=["upstream", "origin"], expected_sha=None,
        git=git)
    assert res.remote == "origin" and res.sha == SHA_B


def test_no_remote_carrying_the_branch_is_an_empty_resolution():
    res = verify_head.resolve(
        "/repo", "gone", remotes=["upstream", "origin"], expected_sha=None,
        git=_git({"origin": {"feat": SHA_B}}))
    assert (res.remote, res.sha, res.matches_expected) == ("", "", None)


def test_a_resolved_head_that_is_not_the_expected_head_names_both_shas():
    res = verify_head.resolve(
        "/repo", "feat", remotes=["origin"], expected_sha=SHA_B,
        git=_git({"origin": {"feat": SHA_A}}))
    assert res.matches_expected is False
    assert res.note == (f"branch feat on origin is {SHA_A[:7]}, "
                        f"PR/row head is {SHA_B[:7]}")


def test_a_matching_expected_head_is_a_match_and_a_prefix_counts():
    res = verify_head.resolve(
        "/repo", "feat", remotes=["origin"], expected_sha=SHA_A[:12],
        git=_git({"origin": {"feat": SHA_A}}))
    assert res.matches_expected is True and res.note == ""


def test_no_expected_sha_leaves_matches_unknown():
    res = verify_head.resolve(
        "/repo", "feat", remotes=["origin"], expected_sha=None,
        git=_git({"origin": {"feat": SHA_A}}))
    assert res.matches_expected is None


def test_order_prefers_canonical_then_preferred_then_origin(tmp_path, monkeypatch):
    monkeypatch.setattr("directive_queue_mcp.config.canonical_remote_name",
                        lambda root, repo: "upstream")
    assert verify_head.order(tmp_path, "origin") == ["upstream", "origin"]
    assert verify_head.order(tmp_path, "mirror") == ["upstream", "mirror", "origin"]
    monkeypatch.setattr("directive_queue_mcp.config.canonical_remote_name",
                        lambda root, repo: None)
    assert verify_head.order(tmp_path, "upstream") == ["upstream", "origin"]


def test_expected_for_reads_the_rows_recorded_head(tmp_path):
    head = "c" * 40
    text = ("# D\n\n<!-- queue:start -->\n## Queue\n\n| Field | Value |\n|---|---|\n"
            "| Status | Review |\n| Assigned to | devin |\n| Branch | feat |\n"
            "| Base branch | main |\n| Head commit | " + head + " |\n"
            "| Head remote | upstream |\n\n**Status log**\n"
            "- t0 · t · none -> Queued\n<!-- queue:end -->\n")
    path = tmp_path / "D.md"
    path.write_text(text, encoding="utf-8")
    d = SimpleNamespace(repo="work", branch="feat", has_queue_block=True, path=path)
    repo = tmp_path / "work"
    scan = lambda root: [d]                                              # noqa: E731
    assert verify_head.expected_for(repo, "feat", scan=scan) == head
    assert verify_head.expected_for(repo, "other", scan=scan) is None
    assert verify_head.expected_for(repo, "feat", scan=lambda root: []) is None
    assert verify_head.expected_for(tmp_path / "elsewhere", "feat", scan=scan) is None


def test_expected_for_is_none_on_a_scan_error_or_a_row_without_a_head(tmp_path):
    path = tmp_path / "D.md"
    path.write_text("# D\n", encoding="utf-8")                  # no queue block parsed
    d = SimpleNamespace(repo="work", branch="feat", has_queue_block=True, path=path)
    scan = lambda root: [d]                                              # noqa: E731
    assert verify_head.expected_for(tmp_path / "work", "feat", scan=scan) is None
    boom = lambda root: 1 / 0                                            # noqa: E731
    assert verify_head.expected_for(tmp_path / "work", "feat", scan=boom) is None
