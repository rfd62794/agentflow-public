"""Restamp_Head_After_Post_Review_Push_Directive: `restamp-head` moves a Review
row's Head commit to its branch's remote tip after a post-review push - only
forward (descendant), only from Review, under the optimistic expected status."""

import json

import pytest
from directive_queue_mcp import config, service, store
from directive_queue_mcp import queue_block as qb

from tests_queue.conftest import run_git

NOW = "2026-12-07 01:00"
NAME = "Restamp_Demo_Directive.md"


def _commit(repo, name, text="x\n"):
    (repo / name).write_text(text, encoding="utf-8")
    run_git(repo, "add", name)
    run_git(repo, "commit", "-q", "-m", name)
    return run_git(repo, "rev-parse", "HEAD").strip()


def _review_row(repo):
    """A row moved to Review the ordinary way, so its Head commit is the
    remote tip the -> Review write recorded."""
    path = repo / "docs" / "directives" / NAME
    path.write_text("# Restamp demo\n\n" + qb.render(
        qb.QueueState("In progress", "claude", "directive/demo")) + "\n", encoding="utf-8")
    run_git(repo, "checkout", "-q", "-b", "directive/demo")
    first = _commit(repo, "work.txt")
    run_git(repo, "push", "-q", "origin", "directive/demo")
    run_git(repo, "checkout", "-q", "main")
    state = store.update_status(path, repo, "Review", "In progress", "claude-dispatched", now=NOW)
    assert state.head_commit == first
    return path, first


def _push_more(repo, name="rework.txt"):
    run_git(repo, "checkout", "-q", "directive/demo")
    sha = _commit(repo, name)
    run_git(repo, "push", "-q", "origin", "directive/demo")
    run_git(repo, "checkout", "-q", "main")
    return sha


def test_restamp_moves_head_to_a_descendant_tip_and_logs_it(repo):
    path, first = _review_row(repo)
    second = _push_more(repo)
    state, old, new = store.restamp_head(path, repo, "claude-duet-overseer")
    assert (old, new) == (first, second)
    assert state.status == "Review" and state.head_commit == second
    assert state.head_remote                      # the answering remote's account
    assert state.log[-1].endswith(
        f"restamped {first[:7]} -> {second[:7]} by claude-duet-overseer [origin]")
    assert store.read_state(path).head_commit == second


def test_restamp_is_a_noop_when_the_tip_has_not_moved(repo):
    path, first = _review_row(repo)
    before = path.read_bytes()
    state, old, new = store.restamp_head(path, repo, "claude-duet-overseer")
    assert old == new == first and state.head_commit == first
    assert path.read_bytes() == before


def test_restamp_refuses_a_rewritten_branch(repo):
    path, _first = _review_row(repo)
    run_git(repo, "checkout", "-q", "-B", "directive/demo", "main")
    _commit(repo, "other.txt")                    # not a descendant of `first`
    run_git(repo, "push", "-q", "-f", "origin", "directive/demo")
    run_git(repo, "checkout", "-q", "main")
    before = path.read_bytes()
    with pytest.raises(store.StoreError, match="not a descendant"):
        store.restamp_head(path, repo, "claude-duet-overseer")
    assert path.read_bytes() == before


def test_restamp_refuses_a_stale_expected_status(repo):
    path, _first = _review_row(repo)
    _push_more(repo)
    with pytest.raises(store.StoreError, match="status changed since you read it"):
        store.restamp_head(path, repo, "claude-duet-overseer", expected_status="Blocked")


@pytest.mark.parametrize("status", ["Blocked", "Queued"])
def test_restamp_refuses_a_row_that_is_not_in_review(repo, status):
    path = repo / "docs" / "directives" / NAME
    path.write_text("# Restamp demo\n\n" + qb.render(
        qb.QueueState(status, "claude", "directive/demo")) + "\n", encoding="utf-8")
    with pytest.raises(store.StoreError, match="restamp-head is for Review rows"):
        store.restamp_head(path, repo, "claude-duet-overseer", expected_status=status)


def test_service_restamp_head_answers_a_dict(repo, monkeypatch):
    monkeypatch.setattr(config, "WORKSPACE_ROOT", repo.parent)
    _path, first = _review_row(repo)
    out = service.restamp_head(repo.name, NAME, actor="claude-duet-overseer")
    assert "error" not in out and out["restamped"] is False
    second = _push_more(repo)
    out = service.restamp_head(repo.name, NAME, actor="claude-duet-overseer")
    assert out["restamped"] is True and out["old_head"] == first
    assert out["head_commit"] == second
    out = service.restamp_head(repo.name, NAME, "Blocked", actor="claude-duet-overseer")
    assert "status changed" in out["error"]


def test_restamp_refuses_a_head_that_is_not_a_sha(repo):
    path = repo / "docs" / "directives" / NAME
    path.write_text("# Restamp demo\n\n" + qb.render(qb.QueueState(
        "Review", "claude", "directive/demo", head_commit="main")) + "\n",
        encoding="utf-8")
    with pytest.raises(store.StoreError, match="is not a commit sha"):
        store.restamp_head(path, repo, "claude-duet-overseer")


def test_restamp_accepts_a_short_recorded_head(repo):
    path, first = _review_row(repo)
    text = path.read_text(encoding="utf-8").replace(first, first[:10])
    path.write_text(text, encoding="utf-8")
    second = _push_more(repo)
    state, old, new = store.restamp_head(path, repo, "claude-duet-overseer")
    assert (old, new) == (first[:10], second) and state.head_commit == second


def test_restamp_refuses_when_no_remote_carries_the_branch(repo):
    path, _first = _review_row(repo)
    run_git(repo, "push", "-q", "origin", "--delete", "directive/demo")
    run_git(repo, "fetch", "-q", "--prune", "origin")
    with pytest.raises(store.StoreError, match="restamp refused"):
        store.restamp_head(path, repo, "claude-duet-overseer")


def test_service_refuses_a_delegate_with_no_envelope(repo, monkeypatch):
    monkeypatch.setattr(config, "WORKSPACE_ROOT", repo.parent)
    _review_row(repo)
    _push_more(repo)
    monkeypatch.setattr(service, "_is_delegated", lambda who: True)
    monkeypatch.setattr(config, "delegate_envelope", lambda: None)
    out = service.restamp_head(repo.name, NAME, actor="claude-duet-overseer")
    assert "delegate.envelope" in out["error"]


# Restamp_Head_Delegate_Audit_Directive: a delegated restamp keeps the delegate
# audit ledger exactly as set_status does - one line per landed write, the
# envelope refusal recorded, a no-op or a store-level refusal recording nothing.

DELEGATE = "devin-overseer"


def _delegate_install(tmp_path, monkeypatch, section='\n[delegate]\napprove_bands = ["normal"]\n'):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(f'[queue]\ndelegate = true\ndelegates = ["{DELEGATE}"]\n' + section,
                   encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))


def _ledger() -> list[dict]:
    path = config.DISPATCH_LOG_DIR / "delegate_actions.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


def test_a_delegated_restamp_records_one_ledger_line(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "WORKSPACE_ROOT", repo.parent)
    _delegate_install(tmp_path, monkeypatch)
    path, first = _review_row(repo)
    out = service.restamp_head(repo.name, NAME, actor=DELEGATE)
    assert out["restamped"] is False and _ledger() == []     # a no-op wrote nothing
    second = _push_more(repo)
    out = service.restamp_head(repo.name, NAME, actor=DELEGATE)
    assert out["restamped"] is True and out["head_commit"] == second, out
    assert "note" not in out
    [rec] = _ledger()
    assert rec["actor"] == DELEGATE and rec["action"] == "restamp_head"
    assert rec["row"] == f"{repo.name}/{out['rel']}"
    assert rec["rule"] == "delegate.envelope" and rec["at"]
    last = store.read_state(path).log[-1]
    assert f"{DELEGATE} (delegated)" in last and "under delegate.envelope" in last


def test_a_non_delegated_restamp_records_nothing(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "WORKSPACE_ROOT", repo.parent)
    _delegate_install(tmp_path, monkeypatch)
    _review_row(repo)
    _push_more(repo)
    out = service.restamp_head(repo.name, NAME, actor="claude-duet-overseer")
    assert out["restamped"] is True, out
    assert not (config.DISPATCH_LOG_DIR / "delegate_actions.jsonl").exists()


def test_a_delegated_restamp_refusal_records_what_set_status_records(
        repo, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "WORKSPACE_ROOT", repo.parent)
    _delegate_install(tmp_path, monkeypatch, section="")       # no [delegate] section
    _review_row(repo)
    _push_more(repo)
    out = service.restamp_head(repo.name, NAME, actor=DELEGATE)
    assert "delegate.envelope" in out["error"]
    refused = service.set_status(repo.name, NAME, "Blocked", "Review",
                                 note="park it", actor=DELEGATE)
    assert "delegate.envelope" in refused["error"]
    restamp_rec, status_rec = _ledger()
    assert {k: restamp_rec[k] for k in ("actor", "action", "row", "rule")} == \
        {k: status_rec[k] for k in ("actor", "action", "row", "rule")}
    assert restamp_rec["action"] == "refused" and restamp_rec["rule"] == "delegate.envelope"


def test_a_delegated_restamp_the_store_refuses_records_nothing(repo, tmp_path, monkeypatch):
    """set_status records no ledger line when the store refuses the write after
    the envelope passed; neither does restamp-head (a force-pushed branch)."""
    monkeypatch.setattr(config, "WORKSPACE_ROOT", repo.parent)
    _delegate_install(tmp_path, monkeypatch)
    _review_row(repo)
    run_git(repo, "checkout", "-q", "-B", "directive/demo", "main")
    _commit(repo, "other.txt")
    run_git(repo, "push", "-q", "-f", "origin", "directive/demo")
    run_git(repo, "checkout", "-q", "main")
    out = service.restamp_head(repo.name, NAME, actor=DELEGATE)
    assert "not a descendant" in out["error"]
    assert _ledger() == []
