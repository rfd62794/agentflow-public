"""Judgment_Rows_Ask_Claude_Directive: the flow level's judgment_pass - the
answer lands under `## Answer`, the row moves to Review (Blocked on failure),
the lane is ledgered, the asker is mailed, the gates hold - and the answered
branchless row closes under the delegate's mark_done with a note."""
import dataclasses
import subprocess
from datetime import datetime
from types import SimpleNamespace

import pytest

from agentflow_loop import judgment_ledger, judgment_rows
from agentflow_loop.pulse_steps import judgment
from directive_queue_mcp import config as qconfig, queue_block as qb, service, store

NOW = datetime(2026, 10, 10, 9, 0)


def settings(tmp_path, judgment_cfg=None, claude_cli="claude"):
    sd = tmp_path / "state"
    return SimpleNamespace(
        name="test-install", workspace=tmp_path / "ws", state_dir=sd,
        protected=frozenset({"ProtectedLists"}),
        claude=SimpleNamespace(auth_method="subscription", api_key_env=""),
        claude_cli=claude_cli, judgment=judgment_cfg or {},
        memory_sse="", memory_mcp="", source=tmp_path / "agentflow.toml",
        log_file=sd / "agentflow.log")


def row(tmp_path, slug="lane-pick", question="Which lane?", repo="DemoRepo",
        options=("Haiku", "Sonnet")):
    return judgment_rows.write(
        tmp_path / "ws" / repo, slug, question=question,
        evidence="one line of log", options=options,
        asked_by="devin-overseer-tower", lane="haiku", now=NOW)


def directive(path, repo="DemoRepo", label="Queued", policy="judgment"):
    return SimpleNamespace(repo=repo, path=path, queue_label=label,
                           policy=policy)


def deps(*ds):
    return SimpleNamespace(directives=lambda: list(ds))


def answering(calls, option=2, verdict="pick sonnet"):
    """A headless_run seam: reports the envelope the real claude -p prints."""
    def run(cli, prompt, mcp_path, model, cwd, timeout, **kw):
        calls.append({"cli": cli, "model": model, "cwd": cwd, "timeout": timeout,
                      "prompt": prompt})
        kw["on_envelope"]({"result": f'looked\n{{"option": {option}, "verdict": '
                                   f'"{verdict}", "reasoning": "because"}}',
                           "num_turns": 4, "duration_ms": 12000,
                           "session_id": "s1"})
        return {"summary": "x"}, "raw"
    return run


def seams(run, mail=None):
    return SimpleNamespace(headless_run=run,
                           mail_send=mail or (lambda *a, **k: ("relay", 1, "")))


@pytest.fixture(autouse=True)
def _no_commits(monkeypatch):
    commits = []
    monkeypatch.setattr(store, "commit_status",
                        lambda *a, **k: commits.append(a) or None)
    yield commits


def test_an_answer_lands_under_the_heading_and_moves_the_row(tmp_path,
                                                             _no_commits):
    s = settings(tmp_path)
    path = row(tmp_path)
    calls, mail = [], []
    out = judgment.judgment_pass(
        s, deps(directive(path)), NOW, lambda *a, **k: None,
        seams(answering(calls), lambda *a, **k: mail.append(a) or ("h", 1, "")))
    assert out["answered"] == [path.name] and out["errors"] == []
    text = path.read_text(encoding="utf-8")
    assert "**Option 2** - pick sonnet" in text
    assert "Lane: haiku, turns: 4, seconds: 12.0" in text
    state = qb.parse(text)
    assert state.status == "Review" and state.policy == "judgment"
    assert "→ Review — judgment: Sonnet" in state.log[-1]
    # The headless call rode the haiku lane, read-only, against the row's repo.
    assert calls[0]["model"] == "claude-haiku-4-5-20251001"
    assert calls[0]["cwd"] == path.parents[2]
    # One ledger line with the lane; the asker got fyi mail.
    rec = judgment_ledger.entries(s.state_dir)[0]
    assert rec["lane"] == "haiku" and rec["outcome"] == "answered"
    assert rec["chosen_option"] == 2 and rec["repo"] == "DemoRepo"
    assert mail and mail[0][0] == "devin-overseer-tower"
    # The move self-commits under the tick actor.
    assert _no_commits and _no_commits[0][-2:] == ("Review", "agentflow-tick")


def test_a_timeout_blocks_the_row_with_the_reason(tmp_path, _no_commits):
    s = settings(tmp_path)
    path = row(tmp_path)

    def dead_run(cli, prompt, mcp_path, model, cwd, timeout, **kw):
        return None, "timed out after 600s"

    out = judgment.judgment_pass(s, deps(directive(path)), NOW,
                                 lambda *a, **k: None, seams(dead_run))
    assert out["blocked"] == [path.name]
    state = qb.parse(path.read_text(encoding="utf-8"))
    assert state.status == "Blocked"
    assert "→ Blocked — judgment timeout:" in state.log[-1]
    rec = judgment_ledger.entries(s.state_dir)[0]
    assert rec["outcome"] == "timeout" and rec["chosen_option"] is None


def test_the_hour_cap_holds_back_the_rest(tmp_path, _no_commits):
    s = settings(tmp_path, {"per_hour": 1})
    first, second = row(tmp_path, slug="one"), row(tmp_path, slug="two")
    calls = []
    out = judgment.judgment_pass(
        s, deps(directive(first), directive(second)), NOW, lambda *a, **k: None,
        seams(answering(calls)))
    assert len(calls) == 1
    statuses = {p.name: qb.parse(p.read_text(encoding="utf-8")).status
                for p in (first, second)}
    assert statuses == {"Judgment_one_Directive.md": "Review",
                        "Judgment_two_Directive.md": "Queued"}
    assert out["answered"] == ["Judgment_one_Directive.md"]


def test_no_claude_lane_skips_without_touching_the_rows(tmp_path, _no_commits):
    s = settings(tmp_path, claude_cli="")
    path = row(tmp_path)
    calls = []
    out = judgment.judgment_pass(
        s, deps(directive(path)), NOW, lambda *a, **k: None,
        seams(answering(calls)))
    assert calls == [] and "skipped" in out
    assert qb.parse(path.read_text(encoding="utf-8")).status == "Queued"
    # The budget gate is the same: claude_ok=False never spends a wake.
    out = judgment.judgment_pass(
        s, deps(directive(path)), NOW, lambda *a, **k: None,
        seams(answering(calls)), claude_ok=False)
    assert calls == [] and "skipped" in out


def test_a_prefix_file_without_the_policy_is_not_a_judgment(tmp_path,
                                                            _no_commits):
    s = settings(tmp_path)
    # Judgment_-named but no Policy row: a hand file, never a question.
    path = tmp_path / "ws" / "DemoRepo" / "docs" / "directives" / \
        "Judgment_hand-file_Directive.md"
    path.parent.mkdir(parents=True)
    path.write_text(
        "# note\n\n"
        + qb.render(qb.QueueState("Queued", "claude")) + "\n", encoding="utf-8")
    calls = []
    out = judgment.judgment_pass(
        s, deps(directive(path, policy=None)), NOW, lambda *a, **k: None,
        seams(answering(calls)))
    assert calls == [] and out["answered"] == [] and out["blocked"] == []
    assert qb.parse(path.read_text(encoding="utf-8")).status == "Queued"


def test_a_hand_edited_opus_row_answers_on_sonnet(tmp_path, _no_commits):
    s = settings(tmp_path)
    path = row(tmp_path)
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace("| Model | haiku |", "| Model | opus |"),
                    encoding="utf-8")
    calls = []
    judgment.judgment_pass(s, deps(directive(path)), NOW, lambda *a, **k: None,
                           seams(answering(calls)))
    assert calls[0]["model"] == "claude-sonnet-5"
    assert judgment_ledger.entries(s.state_dir)[0]["lane"] == "sonnet"


def test_protected_repos_are_never_asked(tmp_path, _no_commits):
    s = settings(tmp_path)
    path = row(tmp_path, repo="ProtectedLists")
    calls = []
    out = judgment.judgment_pass(
        s, deps(directive(path, repo="ProtectedLists")), NOW,
        lambda *a, **k: None, seams(answering(calls)))
    assert calls == [] and out["answered"] == []


def test_a_review_judgment_row_closes_under_the_delegate(tmp_path, monkeypatch,
                                                        _no_commits):
    """Spec section 6: the asker reads the Review note and closes the row with
    mark_done(note=<what it did>). A Judgment row carries no Branch, so the
    caller's note is the only evidence update_status's Done gate can take -
    under [delegate] done_if_merged the close lands."""
    repo = tmp_path / "ws" / "DemoRepo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)],
                   check=True, capture_output=True)
    path = row(tmp_path)                                     # Queued Judgment
    cur = store.read_state(path)
    store.splice_write(path, repo, dataclasses.replace(cur, status="Review"),
                       "agentflow-tick")
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[queue]\ndelegate = true\n'
                   'delegates = ["devin-overseer"]\n'
                   '[delegate]\ndone_if_merged = true\n', encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    monkeypatch.setattr(qconfig, "WORKSPACE_ROOT", tmp_path / "ws")
    monkeypatch.setattr(qconfig, "DISPATCH_LOG_DIR", tmp_path / "logs")

    out = service.mark_done("DemoRepo", path.name, actor="devin-overseer",
                            note="judgment answered: picked Option 2")

    assert out["status"] == "Done", out
    last = store.read_state(path).log[-1]
    assert "devin-overseer (delegated) · Review → Done" in last
    assert "note: judgment answered: picked Option 2" in last
