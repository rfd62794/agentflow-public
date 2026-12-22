"""`agentflow order materialize` — the `## Next steps` materializer (§3.2).

An order's `## Next steps` checklist expands into Draft child directives
`<slug>__<n>_<step>_Directive.md` carrying `Parent=<slug>`, `Depth=0`; each
source line is ticked `- [x] <title> → <child>` and the order's `Children`
row is updated. The write path is store.create_file — service.create cannot
apply, an order being no live directive parent (directive §1).
"""

from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import orders
from directive_queue_mcp import queue_block as qb
from directive_queue_mcp.order_file import parse_order


def _settings(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    return SimpleNamespace(workspace=ws), ws


def _repo(ws: Path, name: str = "Self") -> Path:
    repo = ws / name
    (repo / ".git").mkdir(parents=True)
    (repo / "docs" / "directives").mkdir(parents=True)
    return repo


def _order(repo: Path, slug: str, *, steps: str | None = None,
           children: str = "-") -> Path:
    """A real order file, optionally with a `## Next steps` body section."""
    orders_dir = repo / "docs" / "orders"
    orders_dir.mkdir(parents=True, exist_ok=True)
    path = orders_dir / f"{slug}.md"
    section = f"\n## Next steps\n\n{steps}\n" if steps is not None else ""
    path.write_text(f"""# the {slug} order

<!-- order:start -->
## Order

| Field | Value |
|---|---|
| Promise | the {slug} order |
| Acceptance | - |
| Delivery | - |
| Status | open |
| Level | - |
| Children | {children} |
| Opened at | 2026-10-01T09:00:00 |

**Decisions**
<!-- order:end -->
{section}""", encoding="utf-8")
    return path


def _state(repo: Path, name: str) -> qb.QueueState:
    return qb.parse((repo / "docs" / "directives" / name).read_text(encoding="utf-8"))


def test_materialize_spawns_draft_children_and_updates_the_order(tmp_path):
    settings, ws = _settings(tmp_path)
    repo = _repo(ws)
    path = _order(repo, "my-order", steps="""- [ ] cover the error branches | tests | devin | parser.py failure paths
- [ ] document the verb | docs | - | one paragraph in README""")

    created = orders.materialize(settings, "my-order")

    assert created == ["my-order__1_cover-the-error-branches_Directive.md",
                       "my-order__2_document-the-verb_Directive.md"]
    first = _state(repo, created[0])
    second = _state(repo, created[1])
    assert (first.status, first.parent, first.depth) == ("Draft", "my-order", 0)
    assert first.assigned_to == "devin" and first.kind == "tests"
    assert (second.status, second.parent, second.depth) == ("Draft", "my-order", 0)
    assert second.assigned_to is None and second.kind == "docs"
    # Each source line is ticked to its child and the Children row names both.
    text = path.read_text(encoding="utf-8")
    assert "- [x] cover the error branches → " + created[0] in text
    assert "- [x] document the verb → " + created[1] in text
    order = parse_order(text, slug="my-order")
    assert order.children == tuple(created)
    # The child names the order its root - the deliberate Parent overload.
    child_text = (repo / "docs" / "directives" / created[0]).read_text(encoding="utf-8")
    assert "Child of order `my-order`" in child_text
    assert "parser.py failure paths" in child_text


def test_materialize_an_order_without_next_steps_creates_nothing(tmp_path):
    settings, ws = _settings(tmp_path)
    repo = _repo(ws)
    path = _order(repo, "plain-order")
    before = path.read_text(encoding="utf-8")

    assert orders.materialize(settings, "plain-order") == []

    assert path.read_text(encoding="utf-8") == before
    assert not list((repo / "docs" / "directives").glob("*.md"))


def test_materialize_is_idempotent(tmp_path):
    settings, ws = _settings(tmp_path)
    repo = _repo(ws)
    _order(repo, "my-order", steps="- [ ] do the thing | fix | devin | the one line")

    first = orders.materialize(settings, "my-order")
    second = orders.materialize(settings, "my-order")

    assert len(first) == 1 and second == []
    assert len(list((repo / "docs" / "directives").glob("*.md"))) == 1


def test_materialize_indexes_past_existing_children(tmp_path):
    """`n` is the lowest unused index over the order's own Children row."""
    settings, ws = _settings(tmp_path)
    repo = _repo(ws)
    _order(repo, "my-order", children="my-order__1_earlier-step_Directive.md",
           steps="- [ ] another step | fix | devin | the scope line")

    created = orders.materialize(settings, "my-order")

    assert created == ["my-order__2_another-step_Directive.md"]
    order = parse_order(
        (repo / "docs" / "orders" / "my-order.md").read_text(encoding="utf-8"),
        slug="my-order")
    assert order.children == ("my-order__1_earlier-step_Directive.md",
                             "my-order__2_another-step_Directive.md")


def test_materialize_an_unknown_slug_is_a_lookup_error(tmp_path):
    settings, ws = _settings(tmp_path)
    _repo(ws)
    with pytest.raises(LookupError):
        orders.materialize(settings, "no-such-order")


def test_materialize_cli_verb_prints_each_created_child(tmp_path, monkeypatch, capsys):
    settings, ws = _settings(tmp_path)
    repo = _repo(ws)
    _order(repo, "my-order", steps="- [ ] do the thing | fix | devin | the one line")

    rc = orders.main(settings, SimpleNamespace(order_cmd="materialize",
                                               slug="my-order", repo=None))

    assert rc == 0
    assert capsys.readouterr().out.strip() == "my-order__1_do-the-thing_Directive.md"


def test_materialize_cli_repo_filter(tmp_path, capsys):
    """`--repo` names the repo to search; a wrong one finds no order."""
    settings, ws = _settings(tmp_path)
    repo = _repo(ws, "Other")
    _order(repo, "my-order", steps="- [ ] do it | fix | devin | scope")

    rc = orders.main(settings, SimpleNamespace(order_cmd="materialize",
                                               slug="my-order", repo="other"))

    assert rc == 0
    assert "my-order__1_do-it_Directive.md" in capsys.readouterr().out
    assert (repo / "docs" / "directives" / "my-order__1_do-it_Directive.md").exists()

    rc = orders.main(settings, SimpleNamespace(order_cmd="materialize",
                                               slug="my-order", repo="Missing"))
    assert rc == 2
    assert "no order 'my-order'" in capsys.readouterr().err
