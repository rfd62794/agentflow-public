"""`agentflow order new|list|show|materialize|approve-batch` — the Overseer's orders.

new writes docs/orders/<slug>.md in this checkout (or a named repo's with
--repo) and refuses a duplicate slug; list reads every order across the
workspace newest-first; show prints one order's file or fails clean on a
missing slug; approve-batch runs service.approve over an order's Queued
children only.
"""

from pathlib import Path

from agentflow_loop import cli, config


def write_config(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(f"""
[install]
name = "t"
workspace = "{ws.as_posix()}"
state_dir = "{(tmp_path / 'state').as_posix()}"
[approvers]
humans = ["robert"]
[accounts.claude]
auth_method = "claude.ai"
org_id = "o"
[accounts.devin]
team_id = "d"
""", encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    return ws


def _install_repo(ws: Path, monkeypatch) -> Path:
    """The checkout `order new` writes into, inside the workspace so `list` sees it."""
    repo = ws / "Self"
    (repo / ".git").mkdir(parents=True)
    monkeypatch.setattr(config, "REPO_ROOT", repo)
    return repo


def _order_file(repo: Path, slug: str, promise: str, opened_at: str,
                children: str = "-") -> Path:
    orders = repo / "docs" / "orders"
    orders.mkdir(parents=True, exist_ok=True)
    path = orders / f"{slug}.md"
    path.write_text(f"""# {promise}

<!-- order:start -->
## Order

| Field | Value |
|---|---|
| Promise | {promise} |
| Acceptance | - |
| Delivery | - |
| Status | open |
| Level | - |
| Children | {children} |
| Opened at | {opened_at} |

**Decisions**
<!-- order:end -->
""", encoding="utf-8")
    return path


def _directive_file(repo: Path, name: str, status: str, parent: str | None = None) -> Path:
    """A child directive with a minimal queue block."""
    from directive_queue_mcp import queue_block as qb
    directives = repo / "docs" / "directives"
    directives.mkdir(parents=True, exist_ok=True)
    path = directives / name
    block = qb.render(qb.QueueState(status=status, assigned_to="devin",
                                    parent=parent,
                                    log=(f"t · t · none → {status}",)))
    path.write_text(f"# {name}\n\n{block}\n", encoding="utf-8")
    return path


def test_order_new_writes_a_wellformed_file(tmp_path, monkeypatch, capsys):
    ws = write_config(tmp_path, monkeypatch)
    repo = _install_repo(ws, monkeypatch)
    assert cli.main(["order", "new", "make the board green"]) == 0
    assert "make-the-board-green" in capsys.readouterr().out
    text = (repo / "docs" / "orders" / "make-the-board-green.md") \
        .read_text(encoding="utf-8")
    assert "| Promise | make the board green |" in text
    from directive_queue_mcp import order_file
    order = order_file.parse_order(text)
    assert order.status == "open" and order.opened_at is not None


def test_order_new_refuses_a_duplicate_slug(tmp_path, monkeypatch, capsys):
    ws = write_config(tmp_path, monkeypatch)
    _install_repo(ws, monkeypatch)
    assert cli.main(["order", "new", "dup me"]) == 0
    capsys.readouterr()
    assert cli.main(["order", "new", "dup me"]) == 2
    assert "already exists" in capsys.readouterr().err


def test_order_new_refuses_a_promise_with_no_slug(tmp_path, monkeypatch, capsys):
    ws = write_config(tmp_path, monkeypatch)
    repo = _install_repo(ws, monkeypatch)
    assert cli.main(["order", "new", "!!!"]) == 2
    assert not (repo / "docs").exists() or not list((repo / "docs" / "orders").glob("*.md"))


def test_order_list_on_an_empty_workspace(tmp_path, monkeypatch, capsys):
    write_config(tmp_path, monkeypatch)
    assert cli.main(["order", "list"]) == 0
    assert "no orders" in capsys.readouterr().out


def test_order_list_shows_one_order(tmp_path, monkeypatch, capsys):
    ws = write_config(tmp_path, monkeypatch)
    repo = _install_repo(ws, monkeypatch)
    assert cli.main(["order", "new", "paint it black"]) == 0
    capsys.readouterr()
    assert cli.main(["order", "list"]) == 0
    out = capsys.readouterr().out
    assert "Self:paint-it-black" in out and "open" in out and "paint it black" in out
    assert (repo / "docs" / "orders" / "paint-it-black.md").exists()


def test_order_list_is_newest_opened_first_across_repos(tmp_path, monkeypatch, capsys):
    ws = write_config(tmp_path, monkeypatch)
    _install_repo(ws, monkeypatch)
    other = ws / "Other"
    (other / ".git").mkdir(parents=True)
    _order_file(ws / "Self", "older", "older promise", "2026-09-24T09:00:00")
    _order_file(other, "newer", "newer promise", "2026-09-26T09:00:00")
    assert cli.main(["order", "list"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 2
    assert lines[0].startswith("Other:newer") and lines[1].startswith("Self:older")


def test_order_show_prints_the_file(tmp_path, monkeypatch, capsys):
    ws = write_config(tmp_path, monkeypatch)
    repo = _install_repo(ws, monkeypatch)
    path = _order_file(repo, "a-real-order", "a real order", "2026-09-26T09:00:00")
    assert cli.main(["order", "show", "a-real-order"]) == 0
    assert capsys.readouterr().out == path.read_text(encoding="utf-8")


def test_order_show_a_missing_slug_fails_clean(tmp_path, monkeypatch, capsys):
    ws = write_config(tmp_path, monkeypatch)
    _install_repo(ws, monkeypatch)
    assert cli.main(["order", "show", "no-such-order"]) == 2
    assert "no order 'no-such-order'" in capsys.readouterr().err


def test_order_new_repo_writes_into_the_named_repo(tmp_path, monkeypatch, capsys):
    """`--repo` opens the order in that repo's docs/orders/, case-insensitively."""
    ws = write_config(tmp_path, monkeypatch)
    repo = _install_repo(ws, monkeypatch)
    other = ws / "Other"
    (other / ".git").mkdir(parents=True)
    assert cli.main(["order", "new", "--repo", "other", "make it so"]) == 0
    out = capsys.readouterr().out
    assert "make-it-so" in out
    assert (other / "docs" / "orders" / "make-it-so.md").exists()
    assert not (repo / "docs").exists()


def test_order_new_repo_refuses_an_unknown_repo(tmp_path, monkeypatch, capsys):
    ws = write_config(tmp_path, monkeypatch)
    _install_repo(ws, monkeypatch)
    assert cli.main(["order", "new", "--repo", "Nowhere", "make it so"]) == 2
    assert "no repo 'Nowhere'" in capsys.readouterr().err


def test_approve_batch_approves_only_the_queued_children(tmp_path, monkeypatch, capsys):
    """Queued children go through service.approve; every other status is
    skipped, and no directive the order does not name is ever touched."""
    ws = write_config(tmp_path, monkeypatch)
    repo = _install_repo(ws, monkeypatch)
    _directive_file(repo, "ord__1_a_Directive.md", "Queued", parent="ord")
    _directive_file(repo, "ord__2_b_Directive.md", "Approved", parent="ord")
    _directive_file(repo, "ord__3_c_Directive.md", "Done", parent="ord")
    _directive_file(repo, "Unrelated.md", "Queued")        # not the order's child
    _order_file(repo, "ord", "the order", "2026-10-01T09:00:00",
                children="ord__1_a_Directive.md, ord__2_b_Directive.md, "
                         "ord__3_c_Directive.md")
    calls = []
    from directive_queue_mcp import service
    monkeypatch.setattr(service, "approve",
                        lambda repo, file, **kw: calls.append((repo, file))
                        or {"status": "Approved"})
    assert cli.main(["order", "approve-batch", "ord"]) == 0
    assert calls == [("Self", "ord__1_a_Directive.md")]
    out = capsys.readouterr().out
    assert "ord__1_a_Directive.md" in out
    assert "ord__2_b_Directive.md: Approved" in out
    assert "ord__3_c_Directive.md: Done" in out
    assert "Unrelated.md" not in out


def test_approve_batch_an_unknown_slug_fails_clean(tmp_path, monkeypatch, capsys):
    ws = write_config(tmp_path, monkeypatch)
    _install_repo(ws, monkeypatch)
    assert cli.main(["order", "approve-batch", "no-such-order"]) == 2
    assert "no order 'no-such-order'" in capsys.readouterr().err


def test_approve_batch_an_order_with_no_children(tmp_path, monkeypatch, capsys):
    ws = write_config(tmp_path, monkeypatch)
    repo = _install_repo(ws, monkeypatch)
    _order_file(repo, "ord", "the order", "2026-10-01T09:00:00")
    assert cli.main(["order", "approve-batch", "ord"]) == 0
    assert "nothing to approve" in capsys.readouterr().out
