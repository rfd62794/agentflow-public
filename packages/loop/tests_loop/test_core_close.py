"""Core_Merge_Closes_Row WP2: `agentflow merge --apply` closes the row as agentflow-core.

The evidence is merge_log.jsonl (written by `agentflow merge` itself); the write
is service.mark_done under the reserved actor. Fake gh/git/verify through the
safe_merge seams, a recording fake queue service, an injected clock, no network.
"""

import json
import subprocess
from types import SimpleNamespace

import pytest

from agentflow_loop import core_close, ledgers, safe_merge
from directive_queue_mcp import queue_block as qb
from tests_loop.test_safe_merge import (H, SLUG, directive_file, evidence, merge_log, reviewed,
                                        seams, settings, view)

M = "c" * 40            # the PR's merge commit
B = "b" * 40


class FakeService:
    """Records mark_done; optionally writes + commits the row like the real one."""

    def __init__(self, result=None, repo_dir=None):
        self.calls, self.result, self.repo_dir = [], result, repo_dir

    def mark_done(self, repo, filename, *, actor=None, note="", **kw):
        self.calls.append({"repo": repo, "file": filename, "actor": actor, "note": note, **kw})
        if self.result is not None:
            return self.result
        if self.repo_dir is not None:
            row = self.repo_dir / "docs" / "directives" / filename
            row.write_text(row.read_text(encoding="utf-8").replace("| Status | Review |", "| Status | Done |"),
                           encoding="utf-8")
            git(self.repo_dir, "add", ".")
            git(self.repo_dir, "commit", "-q", "-m", f"Queue: {filename} Review -> Done ({actor})")
        return {"status": "Done", "repo": repo, "file": filename}


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@e.x", *args],
                          check=True, capture_output=True, text=True).stdout


def wire(sm, st, service):
    """The default seam's core_close, with the queue service faked."""
    sm.core_close = lambda repo, filename, **core: core_close.close(
        sm.repo_root, filename, settings=st, service=service, **core)
    return sm


def merge_sm(tmp_path, st, service, **kw):
    repo = tmp_path / "AgentFlow"
    repo.mkdir(exist_ok=True)
    views = kw.pop("views", {1: {**view(1), "mergeCommit": {"oid": M}}})
    sm, calls = seams(repo, views=views, **kw)
    sm.repo_root = repo
    return repo, wire(sm, st, service), calls


def log(st, *records):
    path = safe_merge.log_path(st)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")


def rec(result, **kw):
    base = {"timestamp": "2026-12-03T10:00:00-05:00", "actor": "claude-tower-overseer",
            "repo": "AgentFlow", "pr": 1, "branch": "b1", "head": H, "base": "main",
            "base_sha": B, "result": result, "line": "", "detail": "", "slug": SLUG}
    return {**base, **kw}


def close(tmp_path, st, service, **kw):
    args = dict(pr=1, branch="b1", head=H, base="main", merge_sha=M, path="merge")
    args.update(kw)
    root = tmp_path / "AgentFlow"
    root.mkdir(exist_ok=True)
    return core_close.close(root, "Demo_Directive.md", settings=st, service=service, **args)


# --- through `agentflow merge --apply` -----------------------------------------


def test_after_merge_closes_row_as_agentflow_core_with_merge_sha_and_evidence(tmp_path):
    st = settings(tmp_path)
    svc = FakeService()
    repo, sm, calls = merge_sm(tmp_path, st, svc)
    evidence(repo, "b1", H, st)
    directive_file(repo, "Demo_Directive.md", "b1")
    out = safe_merge.merge(repo, ["1"], apply=True, slug=SLUG, settings=st, seams=sm)
    assert [o.action for o in out] == ["merged", "marked done (agentflow-core)"]
    assert not any(c[0] == "mark_done" for c in calls)          # not the merger's own close
    [call] = svc.calls
    assert call["actor"] == qb.CORE_ACTOR == "agentflow-core"
    assert call["file"] == "Demo_Directive.md" and call["repo"] == "AgentFlow"
    note = call["note"]
    assert note.startswith("merge-gate: pr=#1 ") and f"head={H} merge={M} " in note
    assert qb.merge_gate_note_ok(note)
    stamp = [r for r in merge_log(st) if r["result"] == "merged"][-1]["timestamp"]
    assert f"evidence={safe_merge.log_path(st).as_posix()}@{stamp}" in note
    assert "path=merge" in note and note.endswith("closed by agentflow-core")


def test_after_merge_red_base_does_not_close(tmp_path):
    st = settings(tmp_path)
    svc = FakeService()
    repo, sm, _ = merge_sm(tmp_path, st, svc, verdicts={"main": False})
    evidence(repo, "b1", H, st)
    directive_file(repo, "Demo_Directive.md", "b1")
    out = safe_merge.merge(repo, ["1"], apply=True, slug=SLUG, settings=st, seams=sm)
    assert [o.action for o in out] == ["merged", "not safe"]
    assert svc.calls == []
    assert merge_log(st)[-1]["result"] == "stopped"


def test_a_refused_core_close_is_reported_and_logged_not_retried(tmp_path):
    st = settings(tmp_path)
    svc = FakeService(result={"error": "branch b1 is not merged into main"})
    repo, sm, _ = merge_sm(tmp_path, st, svc)
    evidence(repo, "b1", H, st)
    directive_file(repo, "Demo_Directive.md", "b1")
    out = safe_merge.merge(repo, ["1"], apply=True, slug=SLUG, settings=st, seams=sm)
    assert [o.action for o in out] == ["merged", "error"]
    assert "not merged" in out[-1].detail and len(svc.calls) == 1
    assert merge_log(st)[-1]["result"] == "error"


def test_an_unknown_merge_commit_leaves_the_row_open(tmp_path):
    st = settings(tmp_path)
    svc = FakeService()
    repo, sm, _ = merge_sm(tmp_path, st, svc, views={1: view(1)})     # no mergeCommit
    evidence(repo, "b1", H, st)
    directive_file(repo, "Demo_Directive.md", "b1")
    out = safe_merge.merge(repo, ["1"], apply=True, slug=SLUG, settings=st, seams=sm)
    assert [o.action for o in out] == ["merged", "error"] and svc.calls == []
    assert "merge commit sha is unknown" in out[-1].detail


def test_merge_closes_row_false_keeps_todays_mark_done_call(tmp_path):
    st = settings(tmp_path)
    st.core = {"merge_closes_row": False}
    svc = FakeService()
    repo, sm, calls = merge_sm(tmp_path, st, svc)
    evidence(repo, "b1", H, st)
    directive_file(repo, "Demo_Directive.md", "b1")
    out = safe_merge.merge(repo, ["1"], apply=True, slug=SLUG, settings=st, seams=sm)
    assert [o.action for o in out] == ["merged", "marked done"]
    assert ("mark_done", "AgentFlow", "Demo_Directive.md") in calls     # the seam call, unchanged
    assert svc.calls == [] and not any(c[:4] == ("gh", "pr", "view", "1") and "mergeCommit" in c for c in calls)
    assert not (st.state_dir / "core-close.jsonl").exists()


def test_bare_branch_merge_closes_with_pushed_head_as_merge_sha(tmp_path):
    st = settings(tmp_path)
    svc = FakeService()
    repo, sm, calls = merge_sm(tmp_path, st, svc, verdicts={"feature/x": True})
    directive_file(repo, "Demo_Directive.md", "feature/x")
    reviewed(repo, "feature/x", H, st)
    out = safe_merge.merge(repo, ["feature/x"], apply=True, settings=st, seams=sm)
    assert [o.action for o in out] == ["merged", "marked done (agentflow-core)"]
    [call] = svc.calls
    assert f"pr=none head={H} merge={H} " in call["note"] and "path=merge" in call["note"]
    assert not any(c[:3] == ("gh", "pr", "view") for c in calls if "mergeCommit" in c)


# --- the evidence check ---------------------------------------------------------


def test_close_refused_without_verified_and_merged_log_records(tmp_path):
    st = settings(tmp_path)
    for records in ([],                                                        # no log at all
                    [rec("verified")],                                         # never merged
                    [rec("merged")],                                           # merged, never verified
                    [rec("verified"), rec("merged", head="d" * 40)],           # a different head
                    [rec("verified", pr=2), rec("merged", pr=2)],              # a different PR
                    [rec("verified", repo="Other"), rec("merged", repo="Other")],
                    [rec("merged"), rec("verified")],                          # verified AFTER merge
                    [rec("verified"), rec("refused"), rec("error")]):
        log(st, *records)
        svc = FakeService()
        out = close(tmp_path, st, svc)
        assert "core close refused" in out["error"], records
        assert svc.calls == []


def test_close_succeeds_on_a_verified_then_merged_pair(tmp_path):
    st = settings(tmp_path)
    log(st, rec("verified"), rec("merged"))
    svc = FakeService()
    assert close(tmp_path, st, svc)["status"] == "Done"
    assert len(svc.calls) == 1


def test_close_refused_after_a_later_stopped_record(tmp_path):
    st = settings(tmp_path)
    svc = FakeService()
    log(st, rec("verified"), rec("merged"), rec("stopped", pr=2, detail="post-merge main is red"))
    out = close(tmp_path, st, svc)
    assert "stopped" in out["error"] and svc.calls == []
    # a stopped record for another base or repo is not this base's red
    log(st, rec("verified"), rec("merged"), rec("stopped", base="release"), rec("stopped", repo="Other"))
    assert close(tmp_path, st, svc)["status"] == "Done"


def test_bare_branch_close_needs_the_pushed_head_as_merge_sha(tmp_path):
    st = settings(tmp_path)
    log(st, rec("verified", pr=0, branch="feature/x"), rec("merged", pr=0, branch="feature/x"))
    svc = FakeService()
    out = close(tmp_path, st, svc, pr=0, branch="feature/x", merge_sha=M)
    assert "pushed head" in out["error"] and svc.calls == []
    assert close(tmp_path, st, svc, pr=0, branch="feature/x", merge_sha=H)["status"] == "Done"
    out = close(tmp_path, st, svc, pr=0, branch="other", merge_sha=H)    # not this branch's merge
    assert "no merged record" in out["error"]


@pytest.mark.parametrize("bad", [{"head": "abc"}, {"merge_sha": ""}, {"merge_sha": "z" * 40}])
def test_close_refuses_malformed_shas(tmp_path, bad):
    st = settings(tmp_path)
    log(st, rec("verified"), rec("merged"))
    svc = FakeService()
    assert "40-hex" in close(tmp_path, st, svc, **bad)["error"] and svc.calls == []


def test_close_refuses_a_protected_repo_before_any_read(tmp_path, monkeypatch):
    st = settings(tmp_path)
    log(st, rec("verified"), rec("merged"))
    monkeypatch.setattr(core_close, "_records", lambda s: pytest.fail("evidence read before the protected check"))
    monkeypatch.setattr(core_close.dq_config, "PROTECTED_REPOS", frozenset({"AgentFlow"}))
    svc = FakeService()
    assert "protected" in close(tmp_path, st, svc)["error"] and svc.calls == []
    monkeypatch.setattr(core_close.dq_config, "PROTECTED_REPOS", frozenset())
    monkeypatch.setattr(core_close.merge_ready, "PROTECTED", ("AgentFlow",))
    assert "protected" in close(tmp_path, st, svc)["error"] and svc.calls == []


def test_close_refuses_when_the_flag_is_off(tmp_path):
    st = settings(tmp_path)
    st.core = {"merge_closes_row": False}
    log(st, rec("verified"), rec("merged"))
    svc = FakeService()
    assert "merge_closes_row" in close(tmp_path, st, svc)["error"] and svc.calls == []


def test_a_service_refusal_is_returned_untouched_and_writes_no_ledger_line(tmp_path):
    st = settings(tmp_path)
    log(st, rec("verified"), rec("merged"))
    svc = FakeService(result={"error": "cannot mark Done: open child Kid.md"})
    out = close(tmp_path, st, svc)
    assert out == {"error": "cannot mark Done: open child Kid.md"} and len(svc.calls) == 1
    assert not (st.state_dir / "core-close.jsonl").exists()


# --- the audit line -------------------------------------------------------------


def _real_row_repo(tmp_path):
    repo = tmp_path / "AgentFlow"
    repo.mkdir(exist_ok=True)
    git(repo, "init", "-q", "-b", "main")
    directive_file(repo, "Demo_Directive.md", "b1")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "row")
    return repo


def test_close_writes_one_ledger_line_with_prior_status_and_revert_hint(tmp_path):
    st = settings(tmp_path)
    repo = _real_row_repo(tmp_path)
    log(st, rec("verified"), rec("merged"))
    svc = FakeService(repo_dir=repo)
    clock = SimpleNamespace(isoformat=lambda timespec="seconds": "2026-12-03T11:00:00-05:00")
    out = close(tmp_path, st, svc, now=clock)
    assert out["status"] == "Done" and "note" not in out
    lines = (st.state_dir / "core-close.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    row = json.loads(lines[0])
    sha = git(repo, "rev-parse", "HEAD").strip()
    assert row["actor"] == "agentflow-core" and row["repo"] == "AgentFlow"
    assert row["row"] == "Demo_Directive.md" and row["prior_status"] == "Review"
    assert row["outcome"] == "Done" and row["pr"] == 1 and row["head"] == H and row["merge_sha"] == M
    assert row["path"] == "merge" and row["at"] == "2026-12-03T11:00:00-05:00"
    assert row["evidence"] == f"{safe_merge.log_path(st).as_posix()}@2026-12-03T10:00:00-05:00"
    assert row["queue_commit"] == sha == out["queue_commit"]
    assert row["revert_hint"] == f"git -C {repo} revert {sha}"
    assert row["v"] == 1 and row["ts"]
    # the revert hint is real: reverting that one commit restores the row to Review
    git(repo, "revert", "--no-edit", sha)
    assert "| Status | Review |" in (repo / "docs/directives/Demo_Directive.md").read_text(encoding="utf-8")


def test_the_ledger_is_registered():
    assert ledgers.ledger("core-close").relpath == core_close.LEDGER_NAME == "core-close.jsonl"


def test_ledger_failure_is_reported_and_close_stands(tmp_path, monkeypatch):
    st = settings(tmp_path)
    log(st, rec("verified"), rec("merged"))
    monkeypatch.setattr(core_close.ledgers, "append",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    svc = FakeService()
    out = close(tmp_path, st, svc)
    assert out["status"] == "Done" and "error" not in out
    assert out["note"] == "audit ledger write failed: disk full" and len(svc.calls) == 1
    monkeypatch.setattr(core_close.ledgers, "append", lambda *a, **k: None)
    assert "audit ledger write failed" in close(tmp_path, st, svc)["note"]


def test_a_queue_commit_that_is_not_the_core_close_is_not_claimed(tmp_path):
    st = settings(tmp_path)
    repo = _real_row_repo(tmp_path)                       # last commit: "row", not a core close
    log(st, rec("verified"), rec("merged"))
    out = close(tmp_path, st, FakeService())              # fake service commits nothing
    assert out["queue_commit"] == ""
    row = json.loads((st.state_dir / "core-close.jsonl").read_text(encoding="utf-8"))
    assert row["revert_hint"] == "" and row["queue_commit"] == ""
