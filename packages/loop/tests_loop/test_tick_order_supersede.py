"""The Monday order supersede (work-prioritization spec §8, directive §3.4).

Once per Monday — the `order-supersede-done` marker, audit.due's shape plus
`now.weekday() == 0` — a live order opened more than seven days ago is
superseded by a fresh weekly order `<base>-<Monday>` and its still-open
children's `Parent` rows re-point to it (store.set_parent, the narrow
immutability exception). Closed children (Done/Superseded) and the old order
stay put; a non-Monday tick or a second same-Monday tick never re-runs it.

Real files under a tmp workspace: the pass is file I/O, not the deps seam.
"""

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import tick
from directive_queue_mcp import queue_block as qb, store
from directive_queue_mcp.order_file import parse_order

MONDAY = datetime(2026, 10, 5, 9, 0)        # 2026-10-05 is a Monday
TUESDAY = datetime(2026, 10, 6, 9, 0)
EIGHT_DAYS_AGO = datetime(2026, 9, 27, 9, 0)
THREE_DAYS_AGO = datetime(2026, 10, 2, 9, 0)
NEW_SLUG = "old-order-2026-10-05"


def _settings(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    return (SimpleNamespace(workspace=ws, state_dir=tmp_path / "state",
                            protected=frozenset()), ws)


def _repo(ws: Path, name: str = "Self") -> Path:
    repo = ws / name
    (repo / ".git").mkdir(parents=True)
    (repo / "docs" / "orders").mkdir(parents=True)
    (repo / "docs" / "directives").mkdir(parents=True)
    return repo


def _order(repo: Path, slug: str, opened_at: datetime, *, status: str = "open",
           children=(), promise: str | None = None) -> Path:
    from agentflow_core.domain.order import Order
    from directive_queue_mcp.order_file import splice_order
    path = repo / "docs" / "orders" / f"{slug}.md"
    order = Order(slug=slug, promise=promise or f"the {slug} order",
                  status=status, children=tuple(children), opened_at=opened_at)
    path.write_text(splice_order(f"# {order.promise}\n", order), encoding="utf-8")
    return path


def _child(repo: Path, name: str, status: str, parent: str) -> Path:
    path = repo / "docs" / "directives" / name
    block = qb.render(qb.QueueState(status=status, assigned_to="devin",
                                    parent=parent,
                                    log=(f"t · t · none → {status}",)))
    path.write_text(f"# {name}\n\n{block}\n", encoding="utf-8")
    return path


def _status(repo: Path, name: str) -> str | None:
    return store.read_state(repo / "docs" / "directives" / name).status


def _parent(repo: Path, name: str) -> str | None:
    return store.read_state(repo / "docs" / "directives" / name).parent


def _order_status(path: Path, slug: str) -> str | None:
    order = parse_order(path.read_text(encoding="utf-8"), slug=slug)
    return order.status if order else None


def test_a_stale_order_supersedes_and_open_children_carry_forward(tmp_path):
    """The directive's required case: 8-day-old order, two open children and
    one Done - the open pair re-points to the new Monday order, the Done child
    stays on the old, now-superseded one."""
    settings, ws = _settings(tmp_path)
    repo = _repo(ws)
    children = ["old-order__1_open-a_Directive.md",
                "old-order__2_open-b_Directive.md",
                "old-order__3_done-c_Directive.md"]
    old_path = _order(repo, "old-order", EIGHT_DAYS_AGO, children=children)
    _child(repo, children[0], "In progress", "old-order")
    _child(repo, children[1], "Queued", "old-order")
    _child(repo, children[2], "Done", "old-order")

    out = tick.order_supersede_pass(settings, SimpleNamespace(), MONDAY)

    assert out["superseded"] == [f"Self/old-order -> {NEW_SLUG}"]
    assert out["errors"] == []
    # The old order is superseded; its other fields (children list included)
    # are untouched.
    old = parse_order(old_path.read_text(encoding="utf-8"), slug="old-order")
    assert old.status == "superseded" and old.children == tuple(children)
    # The new order exists, is open, and lists only the carried children.
    new_path = repo / "docs" / "orders" / f"{NEW_SLUG}.md"
    new = parse_order(new_path.read_text(encoding="utf-8"), slug=NEW_SLUG)
    assert new.status == "open"
    assert new.children == (children[0], children[1])
    assert "superseded from old-order" in new.promise
    # The open children re-point; the Done child stays on the old order.
    assert _parent(repo, children[0]) == NEW_SLUG
    assert _parent(repo, children[1]) == NEW_SLUG
    assert _parent(repo, children[2]) == "old-order"


def test_a_young_order_is_untouched(tmp_path):
    settings, ws = _settings(tmp_path)
    repo = _repo(ws)
    path = _order(repo, "young-order", THREE_DAYS_AGO)
    before = path.read_text(encoding="utf-8")

    out = tick.order_supersede_pass(settings, SimpleNamespace(), MONDAY)

    assert out["superseded"] == [] and out["errors"] == []
    assert path.read_text(encoding="utf-8") == before
    assert not (repo / "docs" / "orders" / "young-order-2026-10-05.md").exists()


def test_terminal_and_human_held_orders_are_untouched(tmp_path):
    settings, ws = _settings(tmp_path)
    repo = _repo(ws)
    for status in ("shipped", "accepted", "returned", "superseded"):
        _order(repo, f"done-order-{status}", EIGHT_DAYS_AGO, status=status)

    out = tick.order_supersede_pass(settings, SimpleNamespace(), MONDAY)

    assert out["superseded"] == [] and out["errors"] == []
    files = sorted(p.name for p in (repo / "docs" / "orders").glob("*.md"))
    assert len(files) == 4


def test_a_non_monday_never_supersedes(tmp_path):
    settings, ws = _settings(tmp_path)
    repo = _repo(ws)
    path = _order(repo, "old-order", EIGHT_DAYS_AGO)
    before = path.read_text(encoding="utf-8")

    out = tick.order_supersede_pass(settings, SimpleNamespace(), TUESDAY)

    assert out["superseded"] == [] and out["skipped"]
    assert path.read_text(encoding="utf-8") == before
    assert not (settings.state_dir / "order-supersede-done").exists()


def test_the_pass_runs_once_per_monday(tmp_path):
    """A second same-Monday tick is a no-op even when an order is stale; the
    next Monday rolls it again."""
    settings, ws = _settings(tmp_path)
    repo = _repo(ws)
    _order(repo, "old-order", EIGHT_DAYS_AGO)

    first = tick.order_supersede_pass(settings, SimpleNamespace(), MONDAY)
    second = tick.order_supersede_pass(settings, SimpleNamespace(), MONDAY)

    assert first["superseded"] == [f"Self/old-order -> {NEW_SLUG}"]
    assert second["superseded"] == [] and second["skipped"]
    # The marker names the day it ran.
    assert (settings.state_dir / "order-supersede-done").read_text(
        encoding="utf-8") == "2026-10-05"


def test_the_next_monday_supersedes_the_prior_weeks_order(tmp_path):
    """<base>-<Monday> rolls cleanly: old-order-2026-10-05 supersedes into
    old-order-2026-10-12 the following week."""
    settings, ws = _settings(tmp_path)
    repo = _repo(ws)
    _order(repo, "old-order", EIGHT_DAYS_AGO)
    tick.order_supersede_pass(settings, SimpleNamespace(), MONDAY)
    # The new order ages a week and rolls again - strictly more than 7 days,
    # the spec's own gate, so an hour past the exact boundary.
    next_monday = datetime(2026, 10, 12, 10, 0)
    out = tick.order_supersede_pass(settings, SimpleNamespace(), next_monday)

    assert out["superseded"] == [f"Self/{NEW_SLUG} -> old-order-2026-10-12"]
    assert _order_status(repo / "docs" / "orders" / f"{NEW_SLUG}.md",
                         NEW_SLUG) == "superseded"
    assert (repo / "docs" / "orders" / "old-order-2026-10-12.md").exists()


def test_protected_repos_are_never_swept(tmp_path):
    settings, ws = _settings(tmp_path)
    settings.protected = frozenset({"ProtectedApp"})
    repo = _repo(ws, "ProtectedApp")
    path = _order(repo, "service-order", EIGHT_DAYS_AGO)
    before = path.read_text(encoding="utf-8")

    out = tick.order_supersede_pass(settings, SimpleNamespace(), MONDAY)

    assert out["superseded"] == [] and out["errors"] == []
    assert path.read_text(encoding="utf-8") == before


def test_a_child_already_pointed_is_a_noop_repoint(tmp_path):
    """store.set_parent is idempotent: a child already on the new slug gets no
    second write or log line."""
    settings, ws = _settings(tmp_path)
    repo = _repo(ws)
    child = _child(repo, "old-order__1_a_Directive.md", "Queued",
                   "old-order-2026-10-05")
    _order(repo, "old-order", EIGHT_DAYS_AGO,
           children=("old-order__1_a_Directive.md",))
    before = child.read_text(encoding="utf-8")

    out = tick.order_supersede_pass(settings, SimpleNamespace(), MONDAY)

    assert out["errors"] == []
    assert child.read_text(encoding="utf-8") == before
