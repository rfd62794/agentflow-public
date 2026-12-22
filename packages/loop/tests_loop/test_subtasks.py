"""Sub-task auto-approval (sub-tasks spec S8): the tick may approve a Queued
child stamped `Policy: subtask:<kind>` only when the install's backlog_policy
`subtask` row authorises the kind, the parent is still live, and the day's
shared spawn budget — propel's `created` counter in propel.json — has room.
Fakes only: no real queue scan, no dispatch."""

import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import backlog, propel, tick

NOW = datetime(2026, 9, 23, 10, 0)
TODAY = NOW.strftime("%Y-%m-%d")


@pytest.fixture(autouse=True)
def _no_install_config(monkeypatch):
    """The cap reads [queue] max_subtasks_per_day from AGENTFLOW_CONFIG; the
    real install's file must never leak into a test."""
    monkeypatch.delenv("AGENTFLOW_CONFIG", raising=False)
    monkeypatch.delenv("DQ_MAX_SUBTASKS_PER_DAY", raising=False)


def settings(tmp_path):
    sd = tmp_path / "state"
    sd.mkdir(parents=True, exist_ok=True)
    return SimpleNamespace(state_dir=sd, backlog_policy=sd / "backlog_policy.yaml")


def policy_file(st, yaml="subtask:\n  kinds: [tests, docs, fix, refactor]\n"):
    st.backlog_policy.write_text(yaml, encoding="utf-8")


def d(repo, name):
    """A Queued directive as the tick sees it (scanner.DirectiveInfo shape)."""
    return SimpleNamespace(repo=repo, path=Path(f"C:/ws/{repo}/docs/directives/{name}"),
                           queue_label="Queued", explicit_status="Queued",
                           has_queue_block=True)


def state(**kw):
    base = {"status": "Queued", "policy": None, "parent": None}
    base.update(kw)
    return SimpleNamespace(**base)


def fake_deps(directives, states, approvals):
    return SimpleNamespace(
        directives=lambda: directives,
        read_state=lambda repo, file: states.get((repo, file)),
        subtask_approve=lambda repo, file, kind: approvals.append((repo, file, kind))
                        or {"status": "Approved"})


def propel_json(st):
    return json.loads((st.state_dir / "propel.json").read_text(encoding="utf-8"))


def test_a_declared_child_with_an_authorised_kind_auto_approves(tmp_path):
    s = settings(tmp_path)
    policy_file(s)
    states = {("R", "Child.md"): state(policy="subtask:tests", parent="P.md"),
              ("R", "P.md"): state(status="In progress")}
    approvals = []
    out = tick.subtask_pass(s, fake_deps([d("R", "Child.md")], states, approvals), NOW)
    assert out["approved"] == ["R/Child.md"]
    assert approvals == [("R", "Child.md", "tests")]
    # The approval was charged to the shared spawn counter, not a private one.
    assert propel_json(s)["repos"][propel.SUBTASKS_KEY]["created"] == 1


def test_a_review_parent_is_still_live(tmp_path):
    s = settings(tmp_path)
    policy_file(s)
    states = {("R", "Child.md"): state(policy="subtask:fix", parent="P.md"),
              ("R", "P.md"): state(status="Review")}
    approvals = []
    out = tick.subtask_pass(s, fake_deps([d("R", "Child.md")], states, approvals), NOW)
    assert out["approved"] == ["R/Child.md"] and approvals


def test_undeclared_and_unauthorised_children_wait(tmp_path):
    s = settings(tmp_path)
    policy_file(s)
    states = {
        ("R", "NoStamp.md"): state(parent="P.md"),                    # no Policy row
        ("R", "Bare.md"): state(policy="subtask", parent="P.md"),     # kind "-"
        ("R", "NoKind.md"): state(policy="subtask:feature", parent="P.md"),
        ("R", "P.md"): state(status="In progress"),
    }
    approvals = []
    out = tick.subtask_pass(
        s, fake_deps([d("R", "NoStamp.md"), d("R", "Bare.md"), d("R", "NoKind.md")],
                     states, approvals), NOW)
    assert out["approved"] == [] and approvals == []
    # Nothing spent, nothing written — the day budget is untouched.
    assert not (s.state_dir / "propel.json").exists()


@pytest.mark.parametrize("dead", ["Done", "Superseded", "Blocked", "Queued", "Draft"])
def test_a_dead_parents_children_wait_for_robert(tmp_path, dead):
    s = settings(tmp_path)
    policy_file(s)
    states = {("R", "Child.md"): state(policy="subtask:tests", parent="P.md"),
              ("R", "P.md"): state(status=dead)}
    approvals = []
    out = tick.subtask_pass(s, fake_deps([d("R", "Child.md")], states, approvals), NOW)
    assert out["approved"] == [] and approvals == []


def test_a_missing_parent_file_is_a_dead_parent(tmp_path):
    s = settings(tmp_path)
    policy_file(s)
    states = {("R", "Child.md"): state(policy="subtask:tests", parent="Gone.md")}
    approvals = []
    out = tick.subtask_pass(s, fake_deps([d("R", "Child.md")], states, approvals), NOW)
    assert out["approved"] == [] and approvals == []


def test_the_day_cap_counts_propels_creations_too(tmp_path, monkeypatch):
    """One spawn budget per day: propel's `created` consumes the same counter
    the subtask cap measures, so the two engines can never double it."""
    monkeypatch.setenv("DQ_MAX_SUBTASKS_PER_DAY", "2")
    s = settings(tmp_path)
    policy_file(s)
    (s.state_dir / "propel.json").write_text(json.dumps(
        {"repos": {"R": {"day": TODAY, "created": 1}}}), encoding="utf-8")
    states = {("R", "C1.md"): state(policy="subtask:tests", parent="P.md"),
              ("R", "C2.md"): state(policy="subtask:tests", parent="P.md"),
              ("R", "P.md"): state(status="In progress")}
    approvals = []
    out = tick.subtask_pass(
        s, fake_deps([d("R", "C1.md"), d("R", "C2.md")], states, approvals), NOW)
    # created was already 1 of 2 — exactly one subtask approval fits.
    assert out["approved"] == ["R/C1.md"]
    assert "cap" in out["skipped"][-1]
    day = propel_json(s)
    assert day["repos"][propel.SUBTASKS_KEY]["created"] == 1
    # And propel's own counter sees the shared spend unchanged at 2 total.
    assert propel.created_today(propel._load(s.state_dir / "propel.json"), TODAY) == 2


def test_yesterdays_spend_does_not_count(tmp_path):
    s = settings(tmp_path)
    policy_file(s)
    (s.state_dir / "propel.json").write_text(json.dumps(
        {"repos": {"R": {"day": "2026-09-22", "created": 99}}}), encoding="utf-8")
    states = {("R", "Child.md"): state(policy="subtask:tests", parent="P.md"),
              ("R", "P.md"): state(status="In progress")}
    approvals = []
    out = tick.subtask_pass(s, fake_deps([d("R", "Child.md")], states, approvals), NOW)
    assert out["approved"] == ["R/Child.md"]


def test_no_subtask_row_in_the_policy_approves_nothing(tmp_path):
    s = settings(tmp_path)
    policy_file(s, yaml="repos: []\nauthorised: []\n")     # no subtask row
    states = {("R", "Child.md"): state(policy="subtask:tests", parent="P.md"),
              ("R", "P.md"): state(status="In progress")}
    approvals = []
    out = tick.subtask_pass(s, fake_deps([d("R", "Child.md")], states, approvals), NOW)
    assert out["approved"] == [] and approvals == []
    assert "no subtask row" in out["skipped"][0]


def test_a_malformed_policy_file_approves_nothing(tmp_path):
    """Same fail-closed shape as the rest of backlog_policy: an unreadable
    file authorises nothing."""
    s = settings(tmp_path)
    s.backlog_policy.write_text("subtask: [unclosed\n", encoding="utf-8")
    states = {("R", "Child.md"): state(policy="subtask:tests", parent="P.md"),
              ("R", "P.md"): state(status="In progress")}
    approvals = []
    out = tick.subtask_pass(s, fake_deps([d("R", "Child.md")], states, approvals), NOW)
    assert out["approved"] == [] and approvals == []


def test_an_approve_refusal_is_reported_not_fatal(tmp_path):
    s = settings(tmp_path)
    policy_file(s)
    states = {("R", "Child.md"): state(policy="subtask:tests", parent="P.md"),
              ("R", "P.md"): state(status="In progress")}
    deps = fake_deps([d("R", "Child.md")], states, [])
    deps.subtask_approve = lambda repo, file, kind: {"error": "refused for test"}
    out = tick.subtask_pass(s, deps, NOW)
    assert out["approved"] == [] and "refused for test" in out["skipped"][0]


def test_load_policy_reads_the_subtask_row(tmp_path):
    """Both spellings of the row land in Policy.subtask; a missing row is ()."""
    path = tmp_path / "p.yaml"
    path.write_text("subtask:\n  kinds: [tests, docs]\n", encoding="utf-8")
    assert backlog.load_policy(path).subtask == ("tests", "docs")
    path.write_text("subtask: [fix]\n", encoding="utf-8")
    assert backlog.load_policy(path).subtask == ("fix",)
    path.write_text("repos: []\n", encoding="utf-8")
    assert backlog.load_policy(path).subtask == ()


# --- the reassembler (fan-in) and the tick-side expander -------------------------
# Queue_Fanout_Fanin: a child's terminal state folds back onto its parent's row.

def pd(repo, name, parent=None, label="Queued"):
    """A directive as the reassembler sees it (scanner.DirectiveInfo shape)."""
    return SimpleNamespace(repo=repo, path=Path(f"C:/ws/{repo}/docs/directives/{name}"),
                           queue_label=label, parent=parent)


def qstate(status, log=(), policy=None, parent=None):
    return SimpleNamespace(status=status, log=tuple(log), policy=policy, parent=parent)


def fanin_deps(directives, states, writes):
    return SimpleNamespace(
        directives=lambda: directives,
        read_state=lambda repo, file: states.get((repo, file)),
        set_status=lambda repo, file, status, expected, note=None:
            writes.append(("set", repo, file, status, expected, note)) or {"status": status},
        append_log=lambda repo, file, note:
            writes.append(("log", repo, file, note)) or {"status": "logged"})


def test_a_blocked_child_surfaces_on_a_review_parent():
    """A child's Blocked reason lands on the parent's row — never silently."""
    ds = [pd("R", "P.md", label="Review"),
          pd("R", "P__1_x_Directive.md", parent="P.md")]
    states = {("R", "P.md"): qstate("Review"),
              ("R", "P__1_x_Directive.md"): qstate(
                  "Blocked", log=("t · t · In progress → Blocked — refused `rm`",))}
    writes = []
    out = tick._fanin(fanin_deps(ds, states, writes))
    assert writes == [("set", "R", "P.md", "Blocked", "Review",
                       "fan-in: child P__1_x_Directive.md blocked: refused `rm`")]
    assert out["surfaced"] == ["R/P.md: child P__1_x_Directive.md blocked: refused `rm`"]


def test_the_reassembler_waits_for_every_child_to_settle():
    ds = [pd("R", "P.md", label="Review"),
          pd("R", "P__1_a_Directive.md", parent="P.md"),
          pd("R", "P__2_b_Directive.md", parent="P.md")]
    states = {("R", "P.md"): qstate("Review"),
              ("R", "P__1_a_Directive.md"): qstate("Review"),
              ("R", "P__2_b_Directive.md"): qstate("In progress")}
    writes = []
    tick._fanin(fanin_deps(ds, states, writes))
    assert writes == []


def test_all_children_settled_marks_the_parents_log_once():
    ds = [pd("R", "P.md", label="Review"),
          pd("R", "P__1_a_Directive.md", parent="P.md"),
          pd("R", "P__2_b_Directive.md", parent="P.md")]
    note = ("fan-in: all children settled "
            "(P__1_a_Directive.md, P__2_b_Directive.md)")
    states = {("R", "P.md"): qstate("Review"),
              ("R", "P__1_a_Directive.md"): qstate("Review"),
              ("R", "P__2_b_Directive.md"): qstate("Done")}
    writes = []
    out = tick._fanin(fanin_deps(ds, states, writes))
    assert writes == [("log", "R", "P.md", note)]
    assert out["forwarded"] == ["R/P.md"]
    # The same sweep never writes the same line twice.
    states[("R", "P.md")] = qstate("Review", log=(f"t · t · {note}",))
    writes = []
    tick._fanin(fanin_deps(ds, states, writes))
    assert writes == []


def test_a_fanin_blocked_parent_unblocks_when_children_settle():
    ds = [pd("R", "P.md", label="Blocked"),
          pd("R", "P__1_a_Directive.md", parent="P.md")]
    states = {("R", "P.md"): qstate(
                  "Blocked",
                  log=("t · t · Review → Blocked — fan-in: child P__1_a_Directive.md "
                       "blocked: refused `rm`",)),
              ("R", "P__1_a_Directive.md"): qstate("Review")}
    writes = []
    out = tick._fanin(fanin_deps(ds, states, writes))
    assert writes == [("set", "R", "P.md", "Review", "Blocked",
                       "fan-in: all children settled (P__1_a_Directive.md)")]
    assert out["forwarded"] == ["R/P.md"]


def test_a_human_blocked_parent_stays_blocked():
    """Only the reassembler's own Blocked unwinds - a human's stands."""
    ds = [pd("R", "P.md", label="Blocked"),
          pd("R", "P__1_a_Directive.md", parent="P.md")]
    states = {("R", "P.md"): qstate(
                  "Blocked", log=("t · robert-claude · Review → Blocked — needs rework",)),
              ("R", "P__1_a_Directive.md"): qstate("Done")}
    writes = []
    tick._fanin(fanin_deps(ds, states, writes))
    assert writes == []


def test_a_blocked_parent_gets_a_new_childs_reason_logged_once():
    ds = [pd("R", "P.md", label="Blocked"),
          pd("R", "P__1_a_Directive.md", parent="P.md"),
          pd("R", "P__2_b_Directive.md", parent="P.md")]
    states = {("R", "P.md"): qstate(
                  "Blocked", log=("t · robert-claude · Review → Blocked — needs rework",)),
              ("R", "P__1_a_Directive.md"): qstate("Done"),
              ("R", "P__2_b_Directive.md"): qstate(
                  "Blocked", log=("t · t · In progress → Blocked — tests fail",))}
    writes = []
    tick._fanin(fanin_deps(ds, states, writes))
    assert writes == [("log", "R", "P.md",
                       "fan-in: child P__2_b_Directive.md blocked: tests fail")]
    # Already surfaced: the same sweep appends nothing more.
    states[("R", "P.md")] = qstate(
        "Blocked",
        log=("t · robert-claude · Review → Blocked — needs rework",
             "t · t · fan-in: child P__2_b_Directive.md blocked: tests fail"))
    writes = []
    tick._fanin(fanin_deps(ds, states, writes))
    assert writes == []


def test_an_in_progress_parent_is_untouched():
    """A live run (or the dead-run path) owns the row, not the reassembler."""
    ds = [pd("R", "P.md", label="In progress"),
          pd("R", "P__1_a_Directive.md", parent="P.md")]
    states = {("R", "P.md"): qstate("In progress"),
              ("R", "P__1_a_Directive.md"): qstate("Blocked",
                                                  log=("t · t · In progress → Blocked — x",))}
    writes = []
    tick._fanin(fanin_deps(ds, states, writes))
    assert writes == []


def test_a_parent_naming_no_directive_is_skipped():
    """The Parent overload: an order slug finds no sibling directive and is
    never a fan-in target."""
    ds = [pd("R", "C.md", parent="order-slug")]
    writes = []
    tick._fanin(fanin_deps(ds, {}, writes))
    assert writes == []


def test_fanin_reads_states_from_scanned_infos_not_per_row_lookups():
    """Regression (flow level hard-stopped at `fan-in pass` 300s x2,
    2026-11-16): deps.read_state resolves each name through service._find,
    a full workspace scan - one per parent plus one per child, hundreds of
    scans per pass. With read_state_of on deps every state read comes from
    the pass's own scan and the per-row lookup is never touched."""
    ds = [pd("R", "P.md", label="Review"),
          pd("R", "P__1_a_Directive.md", parent="P.md"),
          pd("R", "P__2_b_Directive.md", parent="P.md")]
    by_name = {"P.md": qstate("Review"),
               "P__1_a_Directive.md": qstate("Review"),
               "P__2_b_Directive.md": qstate("Done")}
    writes = []
    deps = SimpleNamespace(
        directives=lambda: ds,
        read_state=lambda repo, file: pytest.fail(
            "per-row read_state rescans the whole workspace"),
        read_state_of=lambda info: by_name.get(info.path.name),
        set_status=lambda repo, file, status, expected, note=None:
            writes.append(("set", repo, file, status, expected, note))
            or {"status": status},
        append_log=lambda repo, file, note:
            writes.append(("log", repo, file, note)) or {"status": "logged"})
    out = tick._fanin(deps)
    note = ("fan-in: all children settled "
            "(P__1_a_Directive.md, P__2_b_Directive.md)")
    assert writes == [("log", "R", "P.md", note)]
    assert out["forwarded"] == ["R/P.md"]


def _file_directive(tmp_path, repo, name, label, body):
    """A real file under tmp_path, scanned as a DirectiveInfo-shaped fake."""
    path = tmp_path / repo / "docs" / "directives" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return SimpleNamespace(repo=repo, path=path, queue_label=label, parent=None)


def test_the_tick_expander_materialises_a_review_parents_checklist(tmp_path, monkeypatch):
    """The tick-side expander fires on Review parents only - a live run owns
    its In-progress parent's checklist."""
    from directive_queue_mcp import subtasks as subtasks_mod

    calls = []
    monkeypatch.setattr(subtasks_mod, "expand",
                        lambda repo, name, **kw: calls.append((repo, name))
                        or {"spawned": [f"{name}-child"], "matched": [], "refused": []})
    body = "# P\n\n## Sub-tasks\n\n- [ ] piece | fix | devin | do it\n"
    ds = [_file_directive(tmp_path, "R", "P.md", "Review", body),
          _file_directive(tmp_path, "R", "Q.md", "In progress", body),
          _file_directive(tmp_path, "R", "N.md", "Review", "# N\n")]
    deps = SimpleNamespace(directives=lambda: ds)
    out = tick._expand_subtasks(deps)
    assert calls == [("R", "P.md")]      # the Review parent's checklist, only
    assert out["expanded"] == ["R/P.md"]


def test_subtask_pass_expands_before_it_approves(tmp_path, monkeypatch):
    """The lifecycle pass fans out first, then approves - and expansion is not
    gated on the `subtask` policy row (the row gates approval, not creation)."""
    from directive_queue_mcp import subtasks as subtasks_mod

    calls = []
    monkeypatch.setattr(subtasks_mod, "expand",
                        lambda repo, name, **kw: calls.append((repo, name))
                        or {"spawned": [], "matched": [], "refused": []})
    s = settings(tmp_path)
    policy_file(s, yaml="repos: []\nauthorised: []\n")   # no subtask row
    body = "# P\n\n## Sub-tasks\n\n- [ ] piece | fix | devin | do it\n"
    ds = [_file_directive(tmp_path, "R", "P.md", "Review", body)]
    out = tick.subtask_pass(s, SimpleNamespace(directives=lambda: ds), NOW)
    assert calls == [("R", "P.md")]
    assert "no subtask row" in out["skipped"][-1]
