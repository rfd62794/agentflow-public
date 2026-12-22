"""direction_closure: the pass that retires Auto_missing-direction rows once the
repo's direction interview is answered.

Every workspace is a tmp_path, `supersede` is a recording fake - no real queue
write runs here. The one caller-level test fakes backlog_pass's settings/deps
to prove the protected-repo filter is the caller's, not this module's.
"""

from datetime import datetime
from types import SimpleNamespace

from agentflow_loop import direction_closure

NOW = datetime(2026, 10, 10, 12, 0)

DIRECTION_FULL = """version: 1
answered: "2026-10-01 robert"
purpose: "A thing."
done_when:
  - "Done."
do_not:
  - "Nope."
audience: me
hours_per_week: "1-3"
stakes: medium
"""

DIRECTION_PARTIAL = """version: 1
answered: "2026-10-01 robert"
purpose: "A thing."
stakes: low
"""


def _direction(root, block):
    """Write docs/DIRECTION.md: a `yaml direction` block, or prose-only when
    block is the string "prose"."""
    docs = root / "docs"
    docs.mkdir(parents=True, exist_ok=True)
    if block == "prose":
        (docs / "DIRECTION.md").write_text("# Direction\n\nProse only.\n",
                                           encoding="utf-8")
    else:
        (docs / "DIRECTION.md").write_text(
            f"# Direction\n\n```yaml direction\n{block}```\n", encoding="utf-8")


def _row(root, status, name="Auto_missing-direction-direction.md"):
    """A docs/directives/<name> file carrying a real queue block at `status`."""
    from directive_queue_mcp import queue_block as qb
    directives = root / "docs" / "directives"
    directives.mkdir(parents=True, exist_ok=True)
    path = directives / name
    path.write_text("# Question sheet\n\n" + qb.render(
        qb.QueueState(status=status, assigned_to="robert",
                      log=(f"2026-10-10 12:00 · backlog-policy · none → {status}",))) + "\n",
                    encoding="utf-8")
    return path


def _repo(ws, name, block=DIRECTION_FULL):
    root = ws / name
    root.mkdir(parents=True)
    if block is not None:
        _direction(root, block)
    return root


def _recorder(calls, raise_for=()):
    def supersede(repo, filename, expected_status, note):
        calls.append((repo, filename, expected_status, note))
        if repo in raise_for:
            raise RuntimeError(f"boom on {repo}")
        return {"status": "Superseded"}
    return supersede


def test_an_answered_repos_approved_row_is_closed(tmp_path):
    ws = tmp_path / "ws"
    _row(_repo(ws, "R"), "Approved")
    calls = []
    closed = direction_closure.close_answered(ws, ("R",), supersede=_recorder(calls))
    assert calls == [("R", "Auto_missing-direction-direction.md", "Approved",
                      "direction-answered: all six answers recorded in docs/DIRECTION.md")]
    assert closed == ["R/Auto_missing-direction-direction.md"]


def test_a_queued_row_is_closed_too(tmp_path):
    ws = tmp_path / "ws"
    _row(_repo(ws, "R"), "Queued")
    calls = []
    closed = direction_closure.close_answered(ws, ("R",), supersede=_recorder(calls))
    assert [c[2] for c in calls] == ["Queued"]
    assert closed == ["R/Auto_missing-direction-direction.md"]


def test_an_unanswered_repo_is_never_touched(tmp_path):
    """Partial blocks, prose-only files and no file at all all count as
    unanswered - the row waits for a human either way."""
    ws = tmp_path / "ws"
    _row(_repo(ws, "Partial", DIRECTION_PARTIAL), "Approved")
    _row(_repo(ws, "Prose", "prose"), "Approved")
    _row(_repo(ws, "Missing", None), "Approved")
    calls = []
    closed = direction_closure.close_answered(
        ws, ("Partial", "Prose", "Missing"), supersede=_recorder(calls))
    assert closed == [] and calls == []


def test_done_and_superseded_rows_are_history(tmp_path):
    ws = tmp_path / "ws"
    root = _repo(ws, "R")
    _row(root, "Done", "Auto_missing-direction-direction.md")
    _row(root, "Superseded", "Auto_missing-direction-extra.md")
    calls = []
    assert direction_closure.close_answered(ws, ("R",), supersede=_recorder(calls)) == []
    assert calls == []


def test_a_raising_supersede_is_logged_and_the_next_repo_still_runs(tmp_path):
    ws = tmp_path / "ws"
    _row(_repo(ws, "A"), "Approved")
    _row(_repo(ws, "B"), "Approved")
    calls, logs = [], []
    closed = direction_closure.close_answered(
        ws, ("A", "B"), supersede=_recorder(calls, raise_for={"A"}), log=logs.append)
    assert closed == ["B/Auto_missing-direction-direction.md"]
    assert logs and "A" in logs[0]


def test_open_rows_lists_only_open_statuses(tmp_path):
    root = tmp_path / "R"
    _row(root, "Queued", "Auto_missing-direction-direction.md")
    _row(root, "Done", "Auto_missing-direction-old.md")
    (root / "docs" / "directives" / "Auto_untested-module-x.md").write_text(
        "# other\n", encoding="utf-8")
    assert [p.name for p in direction_closure.open_rows(root)] == [
        "Auto_missing-direction-direction.md"]


def test_is_answered_needs_all_six_answers(tmp_path):
    root = tmp_path / "R"
    root.mkdir()
    assert not direction_closure.is_answered(root)              # no file
    _direction(root, DIRECTION_PARTIAL)
    assert not direction_closure.is_answered(root)              # 2 of 6
    _direction(root, DIRECTION_FULL)
    assert direction_closure.is_answered(root)                  # 6 of 6


def test_the_backlog_pass_never_offers_a_protected_repo(tmp_path):
    """The protected filter is the caller's: policy.repos is filtered before
    close_answered sees it, so a protected repo's row is never offered to
    supersede while a plain repo's is."""
    from agentflow_loop.pulse_steps import backlog as step
    ws = tmp_path / "ws"
    _row(_repo(ws, "Prot"), "Approved")
    _row(_repo(ws, "R"), "Approved")
    state = tmp_path / "state"
    state.mkdir(parents=True)
    policy = tmp_path / "backlog_policy.yaml"
    policy.write_text("repos: [Prot, R]\nauthorised: []\n", encoding="utf-8")
    settings = SimpleNamespace(
        workspace=ws, protected={"Prot"}, backlog_policy=policy,
        backlog_state=state / "backlog.json", state_dir=state,
        log_file=state / "agentflow.log")
    calls = []

    def set_status(repo, f, status, expected, **kw):
        calls.append((repo, f, status, expected, kw))
        return {}

    deps = SimpleNamespace(directives=lambda: [],
                           service=SimpleNamespace(set_status=set_status),
                           approve=lambda repo, f: {})
    step.backlog_pass(settings, deps, NOW, {"blocked": []})
    assert calls == [("R", "Auto_missing-direction-direction.md", "Superseded", "Approved",
                      {"actor": "backlog-policy", "note": direction_closure.NOTE})]
