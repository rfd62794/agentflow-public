"""repoman_gates_facts tests: the only module allowed to run git, proven two
ways - an injected `run` answering with canned porcelain/branch/ls-tree
output (no repo on disk), and one real `git init` repo per the directive's
own requirement (on-main and uncommitted-live end to end)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import repoman_gates_facts as facts
from agentflow_loop import repoman_gates as rg


def _fake_run(outputs: dict):
    """A `subprocess.run` stand-in: keyed on the args after `git -C <repo>`;
    unknown args answer success-empty, matching the gather's degrade rule."""
    calls = []

    def run(cmd, **kw):
        calls.append(tuple(cmd))
        code, out = outputs.get(tuple(cmd[3:]), (0, ""))
        return SimpleNamespace(returncode=code, stdout=out, stderr="")

    return run, calls


SHA_MAIN, SHA_LIVE, SHA_FOO, SHA_PR = ("a" * 40, "b" * 40, "c" * 40, "d" * 40)


def _batch_stream(*blobs) -> bytes:
    """A `cat-file --batch` reply: "<sha> blob <size>\\n<payload>\\n" each."""
    return b"".join(f"{sha} blob {len(payload)}\n".encode() + payload + b"\n"
                    for sha, payload in blobs)


_OUTPUTS = {
    ("rev-parse", "--abbrev-ref", "HEAD"): (0, "directive/demo\n"),
    # A linked worktree's own branch is directive/demo, but the first record
    # is the main worktree (git guarantees that ordering): the queue line.
    ("worktree", "list", "--porcelain"): (0,
        "worktree C:/ws/DemoRepo\n"
        "HEAD " + SHA_MAIN + "\n"
        "branch refs/heads/dev\n"
        "\n"
        "worktree C:/ws/.worktrees/DemoRepo--directive-demo\n"
        "HEAD " + SHA_FOO + "\n"
        "branch refs/heads/directive/demo\n"),
    ("--no-optional-locks", "status", "--porcelain"):
        (0, "?? docs/directives/Foo_Directive.md\n"),
    ("rev-parse", "--verify", "--quiet", "origin/main"): (0, SHA_MAIN + "\n"),
    ("ls-tree", "-r", "-z", "--name-only", "origin/main"):
        (0, "tests/test_x.py\0docs/directives/Live_Directive.md\0"),
    ("branch", "-r"): (0, "  origin/main\n  origin/feature-x\n"
                          "  origin/pr/42\n  origin/HEAD -> origin/main\n"),
    ("ls-tree", "-r", "-z", "origin/main", "--", "docs/directives/"):
        (0, f"100644 blob {SHA_LIVE}\tdocs/directives/Live_Directive.md\0"),
    ("ls-tree", "-r", "-z", "origin/feature-x", "--", "docs/directives/"):
        (0, f"100644 blob {SHA_FOO}\tdocs/directives/Foo_Directive.md\0"),
    ("ls-tree", "-r", "-z", "origin/pr/42", "--", "docs/directives/"):
        (0, f"100644 blob {SHA_PR}\tdocs/directives/Pr_Directive.md\0"),
    # every unseen blob arrives in one batch reply, in first-seen order
    ("cat-file", "--batch"): (0, _batch_stream(
        (SHA_LIVE, b"# Live directive\n"),
        (SHA_FOO, b"# Foo directive\n"),
        (SHA_PR, b"# PR directive\n"))),
    ("rev-parse", "--git-dir"): (0, ".git\n"),
    ("rev-parse", "--git-common-dir"): (0, ".git\n"),
    ("show", "origin/main:pyproject.toml"):
        (0, "[dependency-groups]\ndev = [\"pytest\"]\n"),
    ("show", "origin/main:docs/baseline-red.txt"): (0, "ruff check --fix\n"),
}


def test_gather_collects_every_fact(tmp_path):
    run, calls = _fake_run(_OUTPUTS)
    state = facts.gather(tmp_path / "DemoRepo", run=run)
    assert state.branch == "directive/demo"
    assert state.porcelain == ("?? docs/directives/Foo_Directive.md",)
    assert state.main_files == frozenset(
        {"tests/test_x.py", "docs/directives/Live_Directive.md"})
    assert state.remote_files["origin/feature-x"] == frozenset(
        {"docs/directives/Foo_Directive.md"})
    # a pull-shaped ref is open-PR evidence, not a remote branch
    assert "origin/pr/42" in state.open_pr_files
    assert "origin/pr/42" not in state.remote_files
    assert state.live_titles[
        "origin/feature-x:docs/directives/Foo_Directive.md"] \
        == "# Foo directive"
    assert state.is_isolated_worktree is False  # .git == common dir
    assert state.pyproject_text.startswith("[dependency-groups]")
    assert state.baseline_red_text == "ruff check --fix\n"
    assert state.origin_main_sha == SHA_MAIN
    assert state.queue_ref == "origin/dev"


def test_gather_never_runs_a_forbidden_verb(tmp_path):
    run, calls = _fake_run(_OUTPUTS)
    facts.gather(tmp_path / "DemoRepo", run=run)
    # the verb is each call's first non-option arg (`--no-optional-locks
    # status` reports "status")
    verbs = {next(a for a in c[3:] if not a.startswith("-")) for c in calls}
    assert verbs <= {"rev-parse", "status", "ls-tree", "branch", "show",
                     "cat-file", "worktree"}
    assert not verbs & {"push", "checkout", "reset", "clean", "add", "fetch"}


def test_status_takes_no_optional_locks(tmp_path):
    """`git status` refreshes the index under index.lock - strictly read-only
    means passing --no-optional-locks."""
    run, calls = _fake_run(_OUTPUTS)
    facts.gather(tmp_path / "DemoRepo", run=run)
    assert ("git", "-C", str(tmp_path / "DemoRepo"),
            "--no-optional-locks", "status", "--porcelain") in calls


def test_git_forces_utf8_decoding(tmp_path):
    """git writes UTF-8 bytes; a cp1252 decode raises or mojibakes - 4 of 539
    titles came back empty on Windows and duplicate-live-directive silently
    skipped those files. _git must pin encoding/errors."""
    seen = {}

    def run(cmd, **kw):
        seen.update(kw)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    facts._git(tmp_path, run, "status", "--porcelain")
    assert seen.get("encoding") == "utf-8" and seen.get("errors") == "replace"


def test_blob_titles_parses_a_batch_reply_and_tolerates_missing(tmp_path):
    blob = "# Über Café Directive\n\nbody\n".encode("utf-8")
    stream = _batch_stream((SHA_FOO, blob)) + f"{SHA_PR} missing\n".encode()
    run, calls = _fake_run({("cat-file", "--batch"): (0, stream)})
    titles = facts._blob_titles(tmp_path, run, [SHA_FOO, SHA_PR])
    assert titles == {SHA_FOO: "# Über Café Directive", SHA_PR: ""}
    # one batched call feeds git the shas on stdin - not one show per blob
    assert calls == [
        ("git", "-C", str(tmp_path), "cat-file", "--batch")]


def test_blob_titles_takes_the_heading_not_a_preamble(tmp_path):
    """One title rule on both paths - first heading, else first non-blank.
    The live path used to take the first non-blank line outright, so a
    directive with any line before its heading got one title when batched
    and another off origin/main, and duplicate-live-directive missed."""
    blob = "<!-- drafted -->\nplain line\n# M9.9 Café Directive\n".encode()
    run, _calls = _fake_run(
        {("cat-file", "--batch"): (0, _batch_stream((SHA_FOO, blob)))})
    assert facts._blob_titles(tmp_path, run, [SHA_FOO]) == \
        {SHA_FOO: "# M9.9 Café Directive"}
    # literally the gate path's function - not a parallel implementation
    assert facts._title_line is rg._title_line


def test_gather_degrades_when_git_cannot_run(tmp_path):
    def dead(cmd, **kw):
        raise OSError("no git")

    state = facts.gather(tmp_path / "DemoRepo", run=dead)
    assert state.branch == "" and state.main_files == frozenset()
    assert state.origin_main_sha is None and state.remote_files == {}


def test_queue_ref_is_none_when_the_worktree_fact_is_unresolvable(tmp_path):
    """No queue fact is better than a guessed one: a failed worktree probe,
    empty output, a bare live worktree and a detached live worktree all leave
    the gate on its origin/main fallback."""
    key = ("worktree", "list", "--porcelain")
    cases = [
        (1, ""),
        (0, ""),
        (0, "worktree C:/ws/DemoRepo\nbare\n"),
        (0, "worktree C:/ws/DemoRepo\nHEAD " + SHA_MAIN + "\ndetached\n"),
    ]
    for result in cases:
        outputs = dict(_OUTPUTS)
        outputs[key] = result
        run, _calls = _fake_run(outputs)
        assert facts.gather(tmp_path / "DemoRepo", run=run).queue_ref is None


def test_a_worktree_path_marks_isolated(tmp_path):
    run, _calls = _fake_run(_OUTPUTS)
    repo = tmp_path / ".worktrees" / "DemoRepo--feature"
    repo.mkdir(parents=True)
    assert facts.gather(repo, run=run).is_isolated_worktree is True


def test_show_text_reads_a_file_off_a_remote_ref(tmp_path):
    outputs = {("show", "origin/feature-x:docs/directives/Foo_Directive.md"):
               (0, "# Foo\n")}
    run, _calls = _fake_run(outputs)
    got = facts.show_text(tmp_path / "DemoRepo", run,
                          "origin/feature-x", "docs/directives/Foo_Directive.md")
    assert got == "# Foo\n"


# --- the one real-repo test the directive asks for ---------------------------


def _git(repo: Path, *args) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True,
                   capture_output=True, text=True)


def _repo(tmp_path) -> Path:
    """A real `git init` checkout on main with an empty origin/main ref."""
    repo = tmp_path / "ws" / "DemoRepo"
    (repo / "docs" / "directives").mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=t",
         "commit", "-q", "--allow-empty", "-m", "init")
    _git(repo, "update-ref", "refs/remotes/origin/main", "main")
    return repo


_DIRECTIVE = ("# Foo Directive\n\n## Scope\n\n1. A thing.\n\n"
              "## Sandbox needs\n\n- none\n\n"
              "<!-- queue:start -->\n## Queue\n\n| Field | Value |\n|---|---|\n"
              "| Status | Queued |\n| Assigned to | devin |\n"
              "<!-- queue:end -->\n")


def test_real_repo_on_main_and_untracked_queued_file(tmp_path):
    repo = _repo(tmp_path)
    (repo / "docs" / "directives" / "Foo_Directive.md").write_text(
        _DIRECTIVE, encoding="utf-8")
    state = facts.gather(repo)
    assert state.branch == "main"
    codes = {g.code for g in rg.check_batch(
        state, {"Foo_Directive.md": _DIRECTIVE})}
    assert "on-main" in codes and "uncommitted-live" in codes


def test_real_repo_a_queued_file_only_on_a_remote_branch(tmp_path):
    """A linked worktree's branch is not the queue line: the file is committed
    on feature-x and the probe runs from a directive worktree, but the live
    main worktree still sits on main, so origin/feature-x is only a carrier."""
    repo = _repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "feature-x")
    (repo / "docs" / "directives" / "Foo_Directive.md").write_text(
        _DIRECTIVE, encoding="utf-8")
    _git(repo, "add", "docs/directives/Foo_Directive.md")
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=t",
         "commit", "-q", "-m", "foo")
    _git(repo, "update-ref", "refs/remotes/origin/feature-x", "feature-x")
    _git(repo, "checkout", "-q", "main")
    worktree = tmp_path / "wt" / "DemoRepo--directive-demo"
    _git(repo, "worktree", "add", "-q", "-b", "directive/demo",
         str(worktree), "main")
    state = facts.gather(worktree)
    assert state.branch == "directive/demo"
    assert state.queue_ref == "origin/main"
    hits = [g for g in rg.check_batch(state, {"Foo_Directive.md": _DIRECTIVE})
            if g.code == "uncommitted-live"]
    assert hits and "origin/feature-x" in hits[0].message


def test_real_repo_a_non_ascii_title_survives(tmp_path):
    """Blobs are UTF-8 bytes; a codepage decode would lose this title to
    mojibake or UnicodeDecodeError."""
    title = "# M9.9 Über Café ☕ Directive"
    repo = _repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "feature-x")
    (repo / "docs" / "directives" / "Cafe_Directive.md").write_text(
        title + _DIRECTIVE[_DIRECTIVE.index("\n"):], encoding="utf-8")
    _git(repo, "add", "docs/directives/Cafe_Directive.md")
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=t",
         "commit", "-q", "-m", "cafe")
    _git(repo, "update-ref", "refs/remotes/origin/feature-x", "feature-x")
    state = facts.gather(repo)
    assert state.live_titles[
        "origin/feature-x:docs/directives/Cafe_Directive.md"] == title


def test_real_repo_a_non_ascii_filename_stays_verbatim(tmp_path):
    """core.quotePath makes ls-tree emit "Caf\\303\\251_..." for a non-ASCII
    name: remote_files then carries the quoted name, the file no longer
    equals its own live path, and duplicate-live-directive flags the batch
    file against itself. ls-tree -z emits names verbatim."""
    title = "# M9.9 Café Directive"
    repo = _repo(tmp_path)
    name = "Café_Directive.md"
    rel = f"docs/directives/{name}"
    text = title + _DIRECTIVE[_DIRECTIVE.index("\n"):]
    (repo / "docs" / "directives" / name).write_text(text, encoding="utf-8")
    _git(repo, "add", rel)
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=t",
         "commit", "-q", "-m", "cafe")
    _git(repo, "update-ref", "refs/remotes/origin/main", "main")
    _git(repo, "update-ref", "refs/remotes/origin/feature-x", "main")
    state = facts.gather(repo)
    assert rel in state.main_files
    assert rel in state.remote_files["origin/feature-x"]
    # the file must not flag itself as a duplicate live directive
    hits = [g for g in rg.check_batch(state, {name: text})
            if g.code == "duplicate-live-directive"]
    assert hits == []
