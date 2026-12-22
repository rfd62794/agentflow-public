"""The janitor kind metadata table is registry-complete."""

from agentflow_loop import janitor, janitor_pace
from agentflow_loop.janitor_kind_meta import META

REQUIRED = {"action", "reversible", "cost", "owner_directive", "needs_merged",
            "apply_key", "built", "why", "wave"}
ACTIONS = {"report-only", "record-only", "quarantine", "git-state",
           "queue-write", "store-swap"}


def test_meta_covers_exactly_the_janitor_registry():
    assert set(META) == set(janitor.KINDS) | set(janitor.NOT_YET_BUILT)
    assert len(META) == len(janitor.KINDS) + len(janitor.NOT_YET_BUILT)


def test_every_row_has_the_required_shape_and_imported_cost_class():
    for kind, row in META.items():
        assert REQUIRED <= set(row)
        assert row["action"] in ACTIONS
        assert row["cost"] == janitor_pace.cost_class(kind)
        assert isinstance(row["needs_merged"], list)
        assert row["owner_directive"].endswith(".md")
        assert isinstance(row["reversible"], bool)
        assert isinstance(row["wave"], int)


def test_the_unbuilt_kinds_are_exactly_the_registry_and_say_why():
    assert {k for k, row in META.items() if not row["built"]} == set(janitor.NOT_YET_BUILT)
    for kind in janitor.NOT_YET_BUILT:
        assert META[kind]["why"]
    assert META["leases"]["why"] == "leases self-clean on read; nothing to reap"


def test_guarded_worktree_kinds_wait_for_their_guard_rail_directive():
    need = "Janitors_Enable_Remaining_Kinds_Directive.md"
    assert need in META["dispatch_worktrees"]["needs_merged"]
    assert need in META["review_worktrees"]["needs_merged"]


def test_the_enable_waves_match_the_staged_plan():
    assert META["orphan_processes"]["wave"] == 1
    assert META["resurface"]["wave"] == 1
    assert META["main_red"]["wave"] == 1
    assert META["git_locks"]["wave"] == 2
    assert META["junction_shells"]["wave"] == 2
    assert META["session_worktrees"]["wave"] == 2
    assert META["review_worktrees"]["wave"] == 2
    assert META["disk_pressure"]["wave"] == 3
    assert META["dispatch_worktrees"]["wave"] == 3
    assert META["devin_store"]["wave"] == 4
    assert META["main_red"]["apply_key"] == "apply"
