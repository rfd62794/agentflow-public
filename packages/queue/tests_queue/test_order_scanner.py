"""docs/orders/*.md discovery — the Order twin of test_scanner.py's coverage:
no dir is an empty list (never an error), the walk crosses repos, a malformed
file is still discovered because parse never fails.
"""

from pathlib import Path

from directive_queue_mcp.order_scanner import (
    discover_order_files, parse_order_file, scan_orders,
)

ORDER = """\
# An order

<!-- order:start -->
## Order

| Field | Value |
|---|---|
| Promise | ship the thing |
| Acceptance | - |
| Delivery | - |
| Status | open |
| Level | - |
| Children | - |
| Opened at | 2026-09-26T09:00:00 |

**Decisions**
<!-- order:end -->
"""


def _write(tmp_path: Path, repo: str, filename: str, content: str) -> Path:
    orders_dir = tmp_path / repo / "docs" / "orders"
    orders_dir.mkdir(parents=True, exist_ok=True)
    (tmp_path / repo / ".git").mkdir(parents=True, exist_ok=True)
    path = orders_dir / filename
    path.write_text(content, encoding="utf-8")
    return path


def test_no_orders_dir_is_an_empty_list(tmp_path):
    repo = tmp_path / "Repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "docs").mkdir()
    assert discover_order_files(repo) == []
    assert scan_orders(tmp_path) == []


def test_discover_skips_template_and_non_md(tmp_path):
    orders_dir = _write(tmp_path, "Repo", "a.md", ORDER).parent
    (orders_dir / "TEMPLATE.md").write_text(ORDER, encoding="utf-8")
    (orders_dir / "notes.txt").write_text("not an order", encoding="utf-8")
    assert [p.name for p in discover_order_files(tmp_path / "Repo")] == ["a.md"]


def test_scan_orders_across_multiple_repos(tmp_path):
    _write(tmp_path, "RepoA", "a.md", ORDER)
    _write(tmp_path, "RepoB", "b.md", ORDER.replace("ship the thing", "other promise"))
    (tmp_path / "NotARepo").mkdir()                      # no .git: not a repo
    infos = scan_orders(tmp_path)
    assert {(i.repo, i.slug) for i in infos} == {("RepoA", "a"), ("RepoB", "b")}
    a = next(i for i in infos if i.slug == "a")
    assert a.status == "open" and a.promise == "ship the thing"
    assert a.opened_at is not None and a.level is None


def test_a_malformed_order_file_is_still_discovered(tmp_path):
    _write(tmp_path, "Repo", "odd.md",
           ORDER.replace("| Status | open |", "| Status | sideways |"))
    _write(tmp_path, "Repo", "plain.md", "# no order block at all\n")
    infos = {i.slug: i for i in scan_orders(tmp_path)}
    assert infos["odd"].status == "sideways"      # verbatim; parse never fails
    assert infos["plain"].status is None          # discovered even without a block


def test_parse_order_file_names_repo_and_slug(tmp_path):
    path = _write(tmp_path, "Repo", "my-order.md", ORDER)
    info = parse_order_file("Repo", path)
    assert (info.repo, info.slug, info.path) == ("Repo", "my-order", path)
