"""Robert 2026-12-01: the Claude, Devin and agy overseers are equal in rights
AND in checks. These tests pin both halves: identical edge sets, and the
Robert-only / identical-check edges refusing all three alike."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from agentflow_core.domain.overseers import OVERSEER_KINDS, overseer_actors, overseer_kind
from agentflow_loop import harness_rows, human_signal, oversight, power
from directive_queue_mcp import queue_block as qb

KINDS = ("claude-overseer", "devin-overseer", "agy-overseer")
SCOPED = ("claude-towera-overseer", "devin-tower-overseer", "agy-laptop-overseer")
CLAIM_NOTE = f"{qb.INTERACTIVE_CLAIM_PREFIX} building by hand; no dispatch"
MERGED_NOTE = "superseded_by: PR 1 abc1234"

# (current, new, kwargs): the edges a delegate may carry, and the ones it may not.
GRANTED = [
    ("Queued", "Approved", {}),
    ("Review", "Done", {}),
    ("Blocked", "Done", {}),
    ("Blocked", "Superseded", {"note": MERGED_NOTE}),
    ("Review", "Superseded", {"note": MERGED_NOTE}),
]
# The interactive claim: install-scoped forms only, for EVERY kind alike.
CLAIM = [("Queued", "In progress", {"branch": "b", "note": CLAIM_NOTE}),
         ("Approved", "In progress", {"branch": "b", "note": CLAIM_NOTE})]
# Argument shapes tried on every edge the module declares, so a new edge or a
# new gate is picked up without touching a hand list.
VARIANTS = ({}, {"note": MERGED_NOTE}, {"note": "reason"}, {"note": "legacy close"},
            {"branch": "b"}, {"branch": "b", "note": CLAIM_NOTE})
ROBERT_ONLY = [
    (None, "Done", {"note": "legacy close"}),
    ("Queued", "Superseded", {}),
    ("Review", "Superseded", {"note": "no proof"}),
]


def _outcome(actor, current, new, kw, delegated=True):
    try:
        qb.check_transition(current, new, actor, delegated=delegated, **kw)
    except qb.TransitionError:
        return "refused"
    return "ok"


def test_overseer_kinds_are_the_three_and_scoped_forms_are_covered():
    assert OVERSEER_KINDS == ("claude", "devin", "agy")
    assert set(KINDS) | set(SCOPED) <= qb.OVERSEER_ACTORS
    assert qb.DELEGATE_ACTORS == qb.OVERSEER_ACTORS
    assert overseer_kind("agy-tower-overseer (delegated)", qb.OVERSEER_ACTORS) == "agy"
    assert overseer_kind("robert-claude", qb.OVERSEER_ACTORS) is None
    assert overseer_actors([]) == frozenset(KINDS)


def test_human_actors_not_widened_by_any_overseer():
    assert not (qb.HUMAN_ACTORS & qb.OVERSEER_ACTORS)
    assert not any(a.startswith("robert-claude-towera") for a in qb.HUMAN_ACTORS)


@pytest.mark.parametrize("edge", GRANTED + CLAIM + ROBERT_ONLY, ids=lambda e: f"{e[0]}->{e[1]}")
def test_all_three_kinds_have_identical_outcome_on_every_edge(edge):
    current, new, kw = edge
    for group in (KINDS, SCOPED):          # bare and install-scoped shapes, each across kinds
        outcomes = {a: _outcome(a, current, new, kw) for a in group}
        assert len(set(outcomes.values())) == 1, outcomes


def _declared_edges():
    return [(cur, new) for cur, news in qb._ALLOWED.items() for new in sorted(news)]


def test_every_edge_any_delegate_can_be_granted_is_granted_to_every_kind():
    """Derived from qb._ALLOWED + check_transition itself: for every declared
    edge and argument shape, whatever one kind's overseer may do, each other
    kind's may too - bare and install-scoped shapes compared within their own
    shape. A future gap (a set built for two kinds only) fails here."""
    bare = KINDS
    scoped_by_shape = {s: tuple(f"{k}-{s}-overseer" for k in OVERSEER_KINDS)
                       for s in qb.INSTALL_SUFFIXES.values()}
    granted_edges = set()
    for cur, new in _declared_edges():
        for kw in VARIANTS:
            for delegated in (True, False):
                groups = [bare, *scoped_by_shape.values()]
                for group in groups:
                    outs = {a: _outcome(a, cur, new, kw, delegated) for a in group}
                    assert len(set(outs.values())) == 1, (cur, new, kw, delegated, outs)
                    if "ok" in outs.values() and delegated:
                        granted_edges.add((cur, new))
    # sanity: the derivation really found the delegate edges, incl. the claim
    assert {("Queued", "Approved"), ("Review", "Done"), ("Queued", "In progress")} <= granted_edges


@pytest.mark.parametrize("edge", CLAIM, ids=lambda e: f"{e[0]}->{e[1]}")
def test_interactive_claim_is_open_to_every_kind_alike_but_only_install_scoped(edge):
    current, new, kw = edge
    for kind in OVERSEER_KINDS:
        for suffix in qb.INSTALL_SUFFIXES.values():
            for who in ((f"{kind}-{suffix}-overseer",) if kind == "claude" else (f"{kind}-{suffix}", f"{kind}-{suffix}-overseer")):
                # the claim stands on its own stamp, not on the delegate opt-in
                assert _outcome(who, current, new, kw, delegated=False) == "ok", who
        assert _outcome(f"{kind}-overseer", current, new, kw) == "refused"   # bare: never
        assert _outcome(kind, current, new, kw) == "refused"
        assert _outcome(f"{kind}-tower", current, new, kw, delegated=False) == ("refused" if kind == "claude" else "ok")
    assert _outcome("claude-towera-overseer", current, new, {"branch": "b"}) == "refused"  # no stamp
    assert "claude-towera-overseer" not in qb.HUMAN_ACTORS


@pytest.mark.parametrize("edge", GRANTED, ids=lambda e: f"{e[0]}->{e[1]}")
def test_granted_edges_pass_for_all_three_when_install_delegates(edge):
    current, new, kw = edge
    assert {_outcome(a, current, new, kw) for a in KINDS} == {"ok"}
    # and none of them carries it unless the install opted in
    assert {_outcome(a, current, new, kw, delegated=False) for a in KINDS} == {"refused"}


@pytest.mark.parametrize("edge", ROBERT_ONLY, ids=lambda e: f"{e[0]}->{e[1]}")
def test_robert_only_edges_refuse_all_three(edge):
    current, new, kw = edge
    assert {_outcome(a, current, new, kw) for a in KINDS + SCOPED} == {"refused"}


def test_bounded_requeue_is_the_same_for_all_three():
    for who in KINDS:
        with pytest.raises(qb.TransitionError):
            qb.check_transition("Blocked", "Queued", who, delegated=True)   # no note/log: unbounded
    assert len({_outcome(a, "Blocked", "Queued", {}) for a in KINDS}) == 1


def _settings(tmp_path, setters=()):
    return SimpleNamespace(state_dir=tmp_path, name="t", approvers=("robert-claude",),
                           power={"setters": list(setters)})


def test_power_shorthand_covers_all_kinds_with_the_same_reason_rule(tmp_path):
    st = _settings(tmp_path, ["overseer"])
    for a in KINDS + SCOPED:
        assert oversight.may_set_power(st, a) is True, a
        assert oversight._is_delegated_setter(st, a) is True, a   # reason required
        assert power.may_set(st, a) == (True, ""), a
        assert power.delegated_setter(st, a) is True, a
    none = _settings(tmp_path)
    for a in KINDS:                       # no toml approval -> nothing granted
        assert oversight.may_set_power(none, a) is False
    assert oversight.may_set_power(st, "devin") is False


def test_power_by_any_kind_needs_a_reason(tmp_path):
    st = _settings(tmp_path, ["overseer"])
    for a in KINDS:
        out = oversight.power(st, "low", "2h", actor=a)
        assert "reason" in out["error"]


def test_autopilot_stays_roberts_not_opened_to_overseers():
    import inspect
    from agentflow_loop import autopilot
    src = inspect.getsource(autopilot)
    assert "OVERSEER_ACTORS" not in src


def test_harness_rows_counts_every_overseer_kind_as_a_person():
    for a in KINDS + SCOPED:               # by shape alone, with an empty people set
        assert harness_rows._is_person(a, set()) is True, a
        assert harness_rows._is_person(f"{a} (delegated)", set()) is True, a
    for a in ("claude-laptop", "claude-tower", "agy", "claude"):   # by the named set only
        assert a in harness_rows.EXTRA_PEOPLE, a
        assert harness_rows._is_person(a, set()) is False, a
        assert harness_rows._is_person(a, harness_rows.EXTRA_PEOPLE) is True, a
    assert harness_rows._is_person("dispatcher", set()) is False
    assert harness_rows._is_person("agentflow-tick", set()) is False


def test_overseer_rows_are_tagged_and_never_label_data(tmp_path):
    """An overseer's accept/sendback is telemetry (counts) but never a human
    label: few-shot pool, shadow candidates, the done event and the mail joiner
    all drop it; untagged old rows stay human."""
    from agentflow_loop import events, free_fewshot, free_ramp_joiners, free_shadow_replay as fsr
    human = human_signal.queue_write(tmp_path, repo="R", file="f", actor="robert-claude",
                                     old="Review", new="Done")
    assert human["actor_class"] == "human" and human_signal.is_human_row(human)
    for a in KINDS + SCOPED:
        row = human_signal.queue_write(tmp_path, repo="R", file="f", actor=a, old="Review", new="Done")
        assert row["kind"] == "accept" and row["actor_class"] == "overseer"
        assert not human_signal.is_human_row(row)
        assert events._map("human-signal", {**row, "repo": "R"}) is None
    assert events._map("human-signal", human) is not None
    assert events._map("human-signal", {"kind": "accept", "repo": "R"})["kind"] == "done"   # old row
    # telemetry still counts every row (1 human + 6 overseer)
    rows, _ = human_signal.ledgers.read(tmp_path, human_signal.NAME)
    assert len(rows) == 7
    assert human_signal.counts(tmp_path, "")[0] == "kinds: accept 7"

    ev = {"workload": "review-triage", "id": "review-triage:R/F.md:a1", "outcome": None,
          "input_head": "diff", "at": "2026-10-10T08:00:00"}
    ov = {"source_kind": "review-triage", "source_id": ev["id"], "kind": "sendback",
          "actor_class": "overseer", "ts": "2026-10-10T09:00:00"}
    assert free_fewshot.cases("review-triage", human_signal=[ov], outcomes=[ev]) == []
    old = {k: v for k, v in ov.items() if k != "actor_class"}            # untagged = human
    assert [c["outcome"] for c in free_fewshot.cases("review-triage", human_signal=[old], outcomes=[ev])] == ["sendback"]

    sig = {"repo": "RepoA", "file": "X.md", "label": "accept", "at": "2999-01-01T00:00:00"}
    queue = [{"repo": "RepoA", "file": "X.md", "diff": "diff x"}]
    assert fsr.candidates("review-triage", 7, human_signal=[{**sig, "actor_class": "overseer"}],
                          queue_log=queue, deaths=[]) == []
    assert len(fsr.candidates("review-triage", 7, human_signal=[sig], queue_log=queue, deaths=[])) == 1

    from types import SimpleNamespace
    from datetime import datetime
    ctx = SimpleNamespace(human_signals=[{"kind": "edit", "source_id": "m1", "actor_class": "overseer"}],
                          now=datetime.now())
    assert free_ramp_joiners._join_mail_draft({"id": "m1", "at": datetime.now().isoformat()}, ctx) is None


def test_failover_stand_in_holder_is_display_only_never_an_actor_name():
    import inspect
    from agentflow_loop import failover
    assert "/" in failover.STAND_IN_ACTOR
    assert all("/" not in a for a in failover.STAND_IN_ACTORS)
    src = inspect.getsource(failover)
    # the 'a/b/c' string reaches only the lease row text and the takeover mail
    # body; the one actor-name consumer (send_mail) is given settings.name
    assert "seams.send_mail(getattr(settings" in src


def test_human_signal_records_every_overseer_kind_alike(tmp_path):
    rows = [human_signal.queue_write(tmp_path, repo="r", file="f", actor=a, old="Blocked", new="Queued")
            for a in KINDS]
    assert all(r is not None for r in rows)
    assert human_signal.queue_write(tmp_path, repo="r", file="f", actor="devin", old="Blocked",
                                    new="Queued") is None


def test_companion_hint_names_every_overseer_kind():
    from agentflow_chat import companion
    for a in KINDS:
        assert a in companion.SYSTEM


def test_persona_runs_on_all_three_harnesses():
    import agentflow_agents
    from pathlib import Path
    text = (Path(agentflow_agents.__file__).parent / "defs" / "personas" / "overseer.md").read_text(encoding="utf-8")
    assert "runs_on: [devin, claude, agy]" in text
