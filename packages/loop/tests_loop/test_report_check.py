"""`agentflow report check` (Helper_Report_Evidence_Check_Directive): deterministic
evidence rules for helper reports - every claim needs a command that could prove
it, and a quoted sha must resolve on the named branch. All fakes: no real repo,
no quoted command ever runs, no model."""

import inspect
import json
import re
from types import SimpleNamespace

from pathlib import Path

from agentflow_loop import report_check

# An absolute repo path on whichever OS runs the suite (`C:/repo` is only absolute
# on Windows; the checker's absolute-path gate rightly rejects it on POSIX).
REPO = str(Path(__file__).resolve().anchor) + "repo"


def report(*blocks: str) -> str:
    return "\n".join(
        b if b.startswith("```claim") else f"```claim\n{b}\n```" for b in blocks)


def claim(text="X is true", command="cat f", output="ok", **extra):
    lines = [f"claim: {text}", f"command: {command}", f"output_tail: {output}"]
    lines += [f"{k}: {v}" for k, v in extra.items()]
    return "\n".join(lines)


def git_fails(repo, *args):
    return (1, "")


# --- the anchored contract tests ----------------------------------------------


def test_missing_command_or_output_flagged():
    text = report(claim(command="", output=""), claim(output=""))
    out = report_check.check_report(text)
    assert len(out["findings"]) == 2
    assert all(r == "no-evidence" for _, r, _ in out["findings"])
    # a claim carrying both keys is clean
    ok = report_check.check_report(report(claim()))
    assert ok["findings"] == []


def test_names_only_command_cannot_prove_value():
    # the 2026-10-03 fixture: a value claim backed by a names-only grep -l
    bad = report_check.check_report(report(claim(
        text="GEMINI_API_KEY is empty",
        command="grep -l GEMINI_API_KEY secrets.env",
        output="secrets.env")))
    assert [(r, n) for n, r, _ in bad["findings"]] == [("cannot-prove", 1)]
    # a presence-only claim on the same command is fine
    good = report_check.check_report(report(claim(
        text="GEMINI_API_KEY is listed in secrets.env",
        command="grep -l GEMINI_API_KEY secrets.env",
        output="secrets.env")))
    assert good["findings"] == []


def test_unresolvable_sha_flagged():
    sha = "deadbeef" * 5
    text = report(claim(sha=sha, repo=REPO))
    out = report_check.check_report(text, seams=SimpleNamespace(git=git_fails))
    assert out["findings"] == [(1, "sha-unresolved",
                                f"{sha[:12]} does not resolve to a commit in {REPO}")]
    # no repo -> a note, not a failure
    out2 = report_check.check_report(report(claim(sha=sha)),
                                     seams=SimpleNamespace(git=git_fails))
    assert out2["findings"] == []
    assert out2["notes"] and out2["notes"][0][1] == "sha-unchecked"
    # a sha inside output_tail next to 'commit' is picked up too
    text2 = report(claim(output=f"landed at commit {sha}\n", repo=REPO))
    out3 = report_check.check_report(text2, seams=SimpleNamespace(git=git_fails))
    assert [r for _, r, _ in out3["findings"]] == ["sha-unresolved"]


def test_swapped_branch_sha_pair_flagged():
    sha = "abcdef1234567"
    calls = []

    def fake_git(repo, *args):
        calls.append(args)
        joined = " ".join(args)
        if "cat-file" in joined:
            return (0, "")
        if "--is-ancestor" in joined and args[-1] in ("b-main", "origin/b-main"):
            return (1, "")
        if "--contains" in joined:
            return (0, "  b-feature\n  origin/b-feature\n")
        return (0, "")

    text = report(claim(sha=sha, branch="b-main", repo=REPO))
    out = report_check.check_report(text, seams=SimpleNamespace(git=fake_git))
    rules = [r for _, r, _ in out["findings"]]
    assert rules == ["sha-branch-mismatch"]
    assert "b-feature" in out["findings"][0][2]      # names the real branch
    # a sha that IS an ancestor is clean
    def git_ok(repo, *args):
        return (0, "  b-main\n" if "--contains" in " ".join(args) else "")
    ok = report_check.check_report(text, seams=SimpleNamespace(git=git_ok))
    assert ok["findings"] == []


def test_output_contradicts_pass_claim():
    text = report(claim(
        text="the suite passed: 200 green",
        output="================== 198 passed, 2 failed in 3.2s =================="))
    out = report_check.check_report(text)
    assert [r for _, r, _ in out["findings"]] == ["output-contradicts-claim"]
    # the reverse: a failed claim against a clean summary
    rev = report_check.check_report(report(claim(
        text="2 failed in the run",
        output="================== 200 passed in 3.2s ==================")))
    assert [r for _, r, _ in rev["findings"]] == ["output-contradicts-claim"]
    # matching claim/summary is clean
    ok = report_check.check_report(report(claim(
        text="200 passed", output="==== 200 passed in 3.2s ====")))
    assert ok["findings"] == []


def test_zero_claims_flagged_and_prose_ignored():
    prose = "I checked everything myself, it all passed.\nNo fences anywhere."
    out = report_check.check_report(prose)
    assert len(out["findings"]) == 1
    n, rule, _ = out["findings"][0]
    assert rule == "no-claims"
    # prose AROUND a block never becomes a claim
    text = "narrative before\n\n" + report(claim()) + "\nnarrative after: sha deadbeef"
    out2 = report_check.check_report(text)
    assert out2["claims"] == 1 and out2["findings"] == []


def test_cli_exit_codes_and_json(tmp_path, capsys, monkeypatch):
    clean = tmp_path / "clean.md"
    clean.write_text(report(claim()))
    dirty = tmp_path / "dirty.md"
    dirty.write_text(report(claim(command="")))

    args = SimpleNamespace(path=str(clean), json=False)
    assert report_check.main(args) == 0
    assert "flagged 0" in capsys.readouterr().out

    args.path = str(dirty)
    assert report_check.main(args) == 1
    out = capsys.readouterr().out
    assert "claim 1: no-evidence" in out and "checked 1 claims, flagged 1" in out

    args.json = True
    assert report_check.main(args) == 1
    blob = json.loads(capsys.readouterr().out)
    assert blob["checked"] == 1 and blob["flagged"] == 1
    assert blob["findings"][0]["rule"] == "no-evidence"

    # stdin via '-'
    args.json = False
    args.path = "-"
    monkeypatch.setattr("sys.stdin", SimpleNamespace(read=lambda: report(claim())))
    assert report_check.main(args) == 0
    capsys.readouterr()

    # unreadable path is a 2, never a traceback
    args.path = str(tmp_path / "missing.md")
    assert report_check.main(args) == 2


def test_never_runs_quoted_commands():
    """The only subprocess path is the injected seams.git. A hostile `command:`
    value is parsed as data and nothing else."""
    src = inspect.getsource(report_check)
    assert src.count("subprocess.run(") == 1        # _git itself, and nowhere else
    calls = []
    seam = SimpleNamespace(git=lambda repo, *a: calls.append(a) or (0, ""))
    text = report(claim(
        text="the disk is empty",
        command="rm -rf /",
        output="",
        sha="a" * 40, branch="main", repo=REPO))
    report_check.check_report(text, seams=seam)
    for call in calls:
        joined = " ".join(call)
        assert "rm" not in joined and "/" != call[-1]
        assert call[0] in ("cat-file", "merge-base", "branch")


def test_brief_template_has_claim_fence():
    from agentflow_loop.config import REPO_ROOT
    text = (REPO_ROOT / "docs" / "templates" / "helper-report-brief.md").read_text(
        encoding="utf-8")
    assert "```claim" in text
    for phrase in ("the exact command you ran",
                   "cannot show a value",
                   "agentflow report check"):
        assert phrase in text


# --- #524 review #1588: report text can never reach git argv ---------------------


def test_hostile_sha_never_reaches_git():
    """`sha: --upload-pack=calc` must be a finding, not a git option."""
    calls = []
    seam = SimpleNamespace(git=lambda repo, *a: calls.append(a) or (0, ""))
    for bad in ("--upload-pack=calc", "-x", "--output=/tmp/pwn"):
        text = report(claim(sha=bad, repo=REPO))
        out = report_check.check_report(text, seams=seam)
        assert ("unsafe-ref", )[0] in {r for _, r, _ in out["findings"]}
    assert calls == []                       # not one of them reached the seam


def test_hostile_branch_never_reaches_git():
    """A leading-'-' or '..' branch is unsafe-ref once; the sha itself can
    still resolve via cat-file."""
    calls = []
    seam = SimpleNamespace(git=lambda repo, *a: calls.append(a) or (0, ""))
    text = report(claim(sha="a" * 40, branch="-evil", repo=REPO))
    out = report_check.check_report(text, seams=seam)
    assert [r for _, r, _ in out["findings"]] == ["unsafe-ref"]
    assert calls == [("cat-file", "-e", "--end-of-options", "a" * 40 + "^{commit}")]
    for bad in ("..", "a..b", "a b", "@{u}"):
        out2 = report_check.check_report(
            report(claim(sha="a" * 40, branch=bad, repo=REPO)), seams=seam)
        assert "unsafe-ref" in {r for _, r, _ in out2["findings"]}


def test_repo_outside_workspace_is_a_finding(tmp_path):
    calls = []
    seam = SimpleNamespace(git=lambda repo, *a: calls.append(a) or (0, ""))
    inside = tmp_path / "ws" / "repo"
    text = report(claim(sha="a" * 40, repo="relative/path"))
    out = report_check.check_report(text, seams=seam, workspace=tmp_path / "ws")
    assert [r for _, r, _ in out["findings"]] == ["unsafe-repo"]
    out2 = report_check.check_report(
        report(claim(sha="a" * 40, repo=str(tmp_path / "other"))),
        seams=seam, workspace=tmp_path / "ws")
    assert [r for _, r, _ in out2["findings"]] == ["unsafe-repo"]
    assert calls == []                       # neither path reached git
    out3 = report_check.check_report(
        report(claim(sha="a" * 40, repo=str(inside))),
        seams=seam, workspace=tmp_path / "ws")
    assert out3["findings"] == []            # inside the workspace is fine
    assert calls and calls[0][0] == "cat-file"


def test_end_of_options_on_git_calls_and_contains_noise():
    """cat-file/merge-base carry --end-of-options; 'branch -a --contains'
    pseudo-lines ('(no branch)', '+ work', 'origin/HEAD ->') never print."""
    recorded = []

    def git(repo, *a):
        recorded.append(a)
        if a[0] == "branch":
            return (0, "* main\n  + work\n  (no branch)\n"
                       "  remotes/origin/HEAD -> origin/main\n")
        if a[0] == "merge-base":
            return (1, "")
        return (0, "")

    text = report(claim(sha="b" * 40, branch="feat", repo=REPO))
    out = report_check.check_report(text, seams=SimpleNamespace(git=git))
    mm = [r for _, r, _ in out["findings"]]
    assert mm == ["sha-branch-mismatch"]
    reason = out["findings"][0][2]
    assert "it is on main, work" in reason
    assert "(no branch)" not in reason and "->" not in reason
    assert recorded[0][:3] == ("cat-file", "-e", "--end-of-options")
    assert recorded[1][:3] == ("merge-base", "--is-ancestor", "--end-of-options")
