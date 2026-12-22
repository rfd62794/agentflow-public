"""
Cross-repo discovery of `docs/orders/*.md` — the Order twin of scanner.py.

Same shape as the directive scanner: read-only and stateless; an order's truth
is its file. `OrderInfo` is a thin read model for `agentflow order list`, not
the full `agentflow_core.domain.order.Order` — the fields the CLI renders
(status, promise, level) plus what its newest-first sort needs (opened_at,
mtime).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from directive_queue_mcp.order_file import parse_order
from directive_queue_mcp.scanner import discover_repos


@dataclass(frozen=True)
class OrderInfo:
    repo: str
    path: Path
    slug: str
    status: str | None
    promise: str | None
    level: str | None
    opened_at: datetime | None
    last_modified: float  # epoch seconds, filesystem mtime


def discover_order_files(repo_path: Path) -> list[Path]:
    """Every `docs/orders/*.md` in one repo; no dir, no error, no results."""
    orders_dir = repo_path / "docs" / "orders"
    if not orders_dir.is_dir():
        return []
    return sorted(
        p for p in orders_dir.glob("*.md")
        if p.name.upper() != "TEMPLATE.MD"
    )


def parse_order_file(repo_name: str, path: Path) -> OrderInfo:
    """One order file's read model. parse_order never fails on read, so a
    malformed file still scans — its fields come through verbatim or None."""
    text = path.read_text(encoding="utf-8", errors="replace")
    order = parse_order(text, slug=path.stem)
    return OrderInfo(
        repo=repo_name,
        path=path,
        slug=path.stem,
        status=order.status if order else None,
        promise=order.promise if order else None,
        level=order.level if order else None,
        opened_at=(order.opened_at
                   if order and isinstance(order.opened_at, datetime) else None),
        last_modified=path.stat().st_mtime,
    )


def scan_orders(workspace_root: Path) -> list[OrderInfo]:
    results: list[OrderInfo] = []
    for repo_path in discover_repos(workspace_root):
        for order_path in discover_order_files(repo_path):
            try:
                results.append(parse_order_file(repo_path.name, order_path))
            except OSError:
                continue  # unreadable file — skip rather than fail the whole scan
    return results
