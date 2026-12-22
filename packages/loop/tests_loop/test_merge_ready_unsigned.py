"""Unsigned-commit findings (Commit_Signing_Health_Directive): a temp repo whose
history mixes a signed commit, an unsigned commit with an Unsigned-Reason:
trailer, and an unsigned commit without one - commit_signing.unsigned_commits
lists the unsigned pair, and merge-ready flags the trailer-less one as a
finding that never blocks the merge. Real git plumbing inside pytest fixtures;
no network, no signing key (the "signed" commit is a hand-written object with
a gpgsig header line - cat-file shows the header, which is all the check reads).
"""

import json
import subprocess
from types import SimpleNamespace

from agentflow_loop import commit_signing, merge_ready, verify


def _git(repo, *args, input_text=None):
    # Bytes stdin on purpose: text mode translates \n to \r\n on Windows and
    # corrupts the raw commit object hash-object writes (fsck badTreeSha1).
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                       input=input_text.encode() if input_text is not None else None)
    out = (r.stdout or b"").decode("utf-8", "replace")
    err = (r.stderr or b"").decode("utf-8", "replace")
    return r.returncode, out + err


def _commit(repo, n, subject, *, trailer=None, signed=False):
    (repo / f"c{n}.txt").write_text(subject, encoding="utf-8")
    _git(repo, "add", "-A")
    _, head = _git(repo, "rev-parse", "--verify", "-q", "HEAD")
    if signed:
        tree = _git(repo, "write-tree")[1].strip()
        body = (f"tree {tree}\n"
                + (f"parent {head.strip()}\n" if head.strip() else "")
                + "author T <t@t> 1700000000 +0000\n"
                  "committer T <t@t> 1700000000 +0000\n"
                  "gpgsig -----BEGIN PGP SIGNATURE-----\n"
                  " fake-signature\n"
                  " -----END PGP SIGNATURE-----\n"
                  f"\n{subject}\n")
        sha = _git(repo, "hash-object", "-t", "commit", "-w", "--stdin",
                   input_text=body)[1].strip()
        _git(repo, "update-ref", "HEAD", sha)
        return sha
    args = ["-c", "user.name=T", "-c", "user.email=t@t",
            "-c", "commit.gpgsign=false", "commit", "-q", "-m", subject]
    if trailer:
        args += ["-m", trailer]
    _git(repo, *args)
    return _git(repo, "rev-parse", "HEAD")[1].strip()


def repo_with_mixed_history(tmp_path):
    """(repo, base, head, unsigned_plain, unsigned_reasoned, signed) - the
    mixed history the directive's test rule asks for."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    base = _commit(repo, 0, "base commit")
    unsigned_plain = _commit(repo, 1, "unsigned, no trailer")
    unsigned_reasoned = _commit(
        repo, 2, "unsigned, explained",
        trailer="Unsigned-Reason: code-sign helper down; approved robert")
    signed = _commit(repo, 3, "signed", signed=True)
    head = _git(repo, "rev-parse", "HEAD")[1].strip()
    return repo, base, head, unsigned_plain, unsigned_reasoned, signed


def test_unsigned_commits_list_the_gpgsig_less_commits_with_their_trailer(tmp_path):
    repo, base, head, plain, reasoned, signed = repo_with_mixed_history(tmp_path)
    rows = commit_signing.unsigned_commits(repo, base, head, _git)
    assert [r["sha"] for r in rows] == [plain, reasoned]   # signed is absent
    assert rows[0]["reason"] == ""
    assert rows[1]["reason"] == "code-sign helper down; approved robert"


def test_unsigned_commits_is_empty_when_git_cannot_answer(tmp_path):
    assert commit_signing.unsigned_commits(tmp_path, "0" * 40, "1" * 40, _git) == []


def _sweep_seams(head, unsigned):
    """The sweep with a one-PR fixture and a verify rep carrying `unsigned` -
    the same seam shape test_merge_ready.py uses."""
    pr = {"number": 1, "title": "PR 1", "headRefName": "b1", "headRefOid": head,
          "baseRefName": "main", "isDraft": False}

    def gh(*args):
        if args[:2] == ("pr", "list"):
            return json.dumps([pr])
        if args[:2] == ("pr", "view"):
            return json.dumps({"files": [], "comments": [], "headRefOid": head,
                               "isDraft": False, "baseRefName": "main"})
        return ""

    rep = SimpleNamespace(safe=True, head=head, unsigned=unsigned, reasons=[],
                          line=f"safe-merge: verified {head[:7]} - suite -> "
                               "5 passed, 0 failed, 0 skipped")
    return SimpleNamespace(gh=gh, verify=lambda b, base: rep,
                           review_hold=lambda branch, head, view: None,
                           diff=lambda n: "", directive_status=lambda b: None)


def test_merge_ready_flags_an_unsigned_commit_missing_the_trailer(tmp_path):
    repo, base, head, plain, reasoned, signed = repo_with_mixed_history(tmp_path)
    unsigned = commit_signing.unsigned_commits(repo, base, head, _git)
    out = merge_ready.sweep(tmp_path, slug="o/R", seams=_sweep_seams(head, unsigned))
    assert out[0].action == "would merge"                  # a finding, not a refusal
    assert "unsigned commits missing Unsigned-Reason" in out[0].detail
    assert plain[:7] in out[0].detail                      # the trailer-less one named
    assert reasoned[:7] not in out[0].detail               # the trailer one is fine


def test_merge_ready_apply_merges_and_still_names_the_finding(tmp_path):
    repo, base, head, plain, _, _ = repo_with_mixed_history(tmp_path)
    unsigned = commit_signing.unsigned_commits(repo, base, head, _git)
    out = merge_ready.sweep(tmp_path, slug="o/R", apply=True,
                            seams=_sweep_seams(head, unsigned))
    assert out[0].action == "merged"
    assert "unsigned commits missing Unsigned-Reason" in out[0].detail


def test_all_trailered_unsigned_commits_are_informational_not_flagged(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    base = _commit(repo, 0, "base")
    _commit(repo, 1, "unsigned, explained",
            trailer="Unsigned-Reason: laptop has no signing key; approved robert")
    head = _git(repo, "rev-parse", "HEAD")[1].strip()
    unsigned = commit_signing.unsigned_commits(repo, base, head, _git)
    assert len(unsigned) == 1 and unsigned[0]["reason"]
    out = merge_ready.sweep(tmp_path, slug="o/R", seams=_sweep_seams(head, unsigned))
    assert out[0].action == "would merge" and out[0].detail == (
        f"safe-merge: verified {head[:7]} - suite -> 5 passed, 0 failed, 0 skipped")


def test_verify_render_lists_unsigned_commits_and_the_missing_trailer(tmp_path):
    repo, base, head, plain, reasoned, _ = repo_with_mixed_history(tmp_path)
    rep = verify.Report(branch="b", head=head, base_sha=base, safe=True,
                        line=f"safe-merge: verified {head[:7]} - suite -> "
                             "1 passed, 0 failed, 0 skipped")
    rep.unsigned = commit_signing.unsigned_commits(repo, base, head, _git)
    text = verify.render(rep)
    assert "unsigned: 2 commit(s) with no gpgsig header" in text
    assert "1 missing Unsigned-Reason:" in text
    assert f"{plain[:7]} MISSING Unsigned-Reason: trailer" in text
    assert f"{reasoned[:7]} code-sign helper down" in text
