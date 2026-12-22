"""refusal_block: a deterministic dispatch refusal Blocks the row once; a
held, gate-check, claim-race or unknown error keeps today's behavior."""

from types import SimpleNamespace

from agentflow_loop.pulse_steps import GENERIC_DEAD_RUN, refusal_block


def _deps(calls, result=None):
    return SimpleNamespace(
        set_status=lambda *a, **k: calls.append((a, k)) or dict(result or {}))


def _out():
    return {"blocked": [], "errors": [], "held": []}


def test_a_sandbox_refusal_blocks_the_row_once():
    calls, out = [], _out()
    err = "sandbox needs refused: Exec(git)"
    assert refusal_block.block_refused(_deps(calls), "R", "D.md", err, out)
    args, kw = calls[0]
    assert args == ("R", "D.md", "Blocked", "Approved")
    assert "sandbox needs refused" in kw["note"]
    assert GENERIC_DEAD_RUN not in kw["note"]       # never auto-retried
    assert out["blocked"] == ["R/D.md"]


def test_a_lint_refusal_blocks_the_row():
    calls, out = [], _out()
    assert refusal_block.block_refused(
        _deps(calls), "R", "D.md", "directive lint failed: missing grants", out)
    assert calls and out["blocked"] == ["R/D.md"]


def test_non_deterministic_errors_are_not_blocked():
    calls, out = [], _out()
    for err in ("held: no free slots", "gate check failed", "claim race lost",
                "boom"):
        assert not refusal_block.block_refused(_deps(calls), "R", "D.md", err, out)
    assert calls == [] and out["blocked"] == []


def test_a_set_status_error_is_reported_and_not_retried():
    calls, out = [], _out()
    deps = _deps(calls, result={"error": "queue refused"})
    assert refusal_block.block_refused(deps, "R", "D.md",
                                       "sandbox needs refused: x", out)
    assert out["blocked"] == []
    assert any("R/D.md" in e for e in out["errors"])


def test_deterministic_reason_classification():
    assert refusal_block.deterministic_reason("sandbox needs refused: x")
    assert refusal_block.deterministic_reason("directive lint failed: y")
    assert refusal_block.deterministic_reason("held") is None
    assert refusal_block.deterministic_reason(None) is None
    assert refusal_block.deterministic_reason("") is None


_LINT = "directive lint failed: D.md: error: [{code}] x"


def test_repo_state_lint_findings_keep_retrying():
    for code in refusal_block.REPO_STATE_LINT_CODES:
        assert refusal_block.deterministic_reason(_LINT.format(code=code)) is None


def test_transient_read_and_branch_conflict_keep_retrying():
    """`read` (a transient OSError) and `branch-conflict` (repo state) clear
    without a directive edit, so a lint refusal citing either keeps retrying."""
    calls, out = [], _out()
    for code in ("read", "branch-conflict"):
        err = _LINT.format(code=code)
        assert refusal_block.deterministic_reason(err) is None
        assert not refusal_block.block_refused(_deps(calls), "R", "D.md", err, out)
    assert calls == [] and out["blocked"] == []


def test_repo_state_lint_finding_is_not_blocked():
    calls, out = [], _out()
    err = _LINT.format(code="dispatch-path-missing")
    assert not refusal_block.block_refused(_deps(calls), "R", "D.md", err, out)
    assert calls == [] and out["blocked"] == []


def test_text_lint_finding_still_blocks():
    assert refusal_block.deterministic_reason(
        "directive lint failed: D.md: error: [dispatch-command-refused] x")


def test_a_code_substring_inside_prose_is_not_a_repo_state_finding():
    """'read' occurs inside 'already'/'thread'/'spread' - a bare substring
    match would misclassify this deterministic refusal as repo-state and it
    would keep re-refusing every pass. Only the bracketed `[code]` form a
    Finding.__str__ emits counts."""
    err = ("directive lint failed: D.md: error: "
           "[dispatch-command-refused] the path already exists in the thread "
           "spread of notes")
    assert refusal_block.deterministic_reason(err) == "directive lint failed"
    assert refusal_block.block_refused(_deps([]), "R", "D.md", err, _out())
