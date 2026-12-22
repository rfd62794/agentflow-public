"""Spawn gates (Agent_Totals_Gates_Directive): fixture rows only."""

import pytest

from agentflow_budget import gates
from agentflow_budget.rollup import Row


def row(work, usd, agent="a", source="claude"):
    return Row(source, agent, "", work, "units", 1.0, est_usd=usd)


ROWS = [row("root", 6.0), row("kid", 3.0), row("grandkid", 2.0), row("other", 50.0)]
PARENTS = {"kid": "root", "grandkid": "kid"}


def test_absent_config_is_uncapped():
    assert gates.check(ROWS, PARENTS, "grandkid", projected=1e6) == []


def test_work_cap_holds_at_cap_and_passes_under_it():
    assert gates.check(ROWS, PARENTS, "grandkid", work_cap=12.0) == []          # 11 < 12
    held = gates.check(ROWS, PARENTS, "grandkid", work_cap=12.0, projected=1.0)
    assert held == ["[budget] work_cap_usd: root at est. $11.00 + projected $1.00 "
                    "over cap $12.00"]


def test_child_cap_applies_to_children_only():
    assert gates.check(ROWS, PARENTS, "kid", child_cap=4.0) == ["[queue] max_child_est_usd: "
                                                                "kid at est. $5.00 over cap $4.00"]
    assert gates.check(ROWS, PARENTS, "root", child_cap=4.0) == []            # a root is no child


def test_caps_tighten_downward_only():
    # A strict parent cap binds the child; a looser child cap cannot lift it.
    held = gates.check(ROWS, PARENTS, "grandkid", marker_caps={"kid": 4.0, "grandkid": 100.0})
    assert held == ["est-usd-cap: kid at est. $5.00 over cap $4.00"]
    # A stricter child cap binds even when every parent is fine.
    held = gates.check(ROWS, PARENTS, "grandkid", marker_caps={"root": 100.0, "grandkid": 1.0})
    assert held == ["est-usd-cap: grandkid at est. $2.00 over cap $1.00"]


def test_actor_remaining_gate():
    assert gates.check(ROWS, PARENTS, "kid", actor="claude-cloud",
                       remaining={"claude-cloud": 5.0}) == []
    assert gates.check(ROWS, PARENTS, "kid", actor="claude-cloud", projected=6.0,
                       remaining={"claude-cloud": 5.0}) == [
        "actor budget: claude-cloud has est. $5.00 remaining, projected $6.00"]
    assert gates.check(ROWS, PARENTS, "kid", actor="claude-cloud",
                       remaining={"claude-cloud": 0.0}) != []                 # spent out
    assert gates.check(ROWS, PARENTS, "kid", actor="claude-cloud",
                       remaining={"claude-cloud": None}) == []                # accrual unknown
    assert gates.check(ROWS, PARENTS, "kid", actor="tobor", remaining={}) == []


def test_unpriced_rows_do_not_count_toward_a_cap():
    rows = [Row("devin", "d", "", "root", "min", 500.0, est_usd=None)]
    assert gates.check(rows, {}, "root", work_cap=1.0) == []


def test_a_parent_cycle_in_bad_data_terminates():
    assert gates.path_to_root("a", {"a": "b", "b": "a"}) == ["a", "b"]


def test_markers():
    text = "body <!-- est-usd-cap: 12.5 --> and <!-- est-usd: 3 -->"
    assert gates.marker(text, gates.CAP_MARKER) == 12.5
    assert gates.marker(text, gates.PROJECTED_MARKER) == 3.0
    assert gates.marker("none", gates.CAP_MARKER) is None


def test_budgets_and_accrual():
    cfg = {"devin_budget_usd": 100, "devin_usd_per_credit": 2.0,
           "actor": {"claude-cloud": {"usd": 250, "sources": ["claude"], "reported_usd": 1.5},
                     "no-usd": {"sources": ["claude"]}, "junk": 3}}
    caps, specs = gates.budgets(cfg)
    assert caps == {"devin": 100, "claude-cloud": 250}
    acc = gates.accrued(cfg, ROWS, specs, devin_credits=lambda: 7.0)
    assert acc == {"devin": 14.0, "claude-cloud": pytest.approx(62.5)}
    assert gates.accrued({"devin_budget_usd": 1}, [], {"devin": {}}) == {"devin": None}


@pytest.mark.parametrize("assignee,actor", [("devin", "devin"), ("devin-tower", "devin"),
                                            ("claude-cloud", "claude-cloud"), (None, "")])
def test_actor_of(assignee, actor):
    assert gates.actor_of(assignee) == actor
