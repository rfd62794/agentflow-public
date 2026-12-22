"""Doctor rows for the spool.

The row is deliberately small and read-only: total bytes currently under the
spool root, how many transfer states are stuck, and the newest state file's
transfer time plus recorded ``rate_bps``. Any stuck transfer makes the row not
ok; an absent or empty spool is healthy.
"""

from __future__ import annotations

from pathlib import Path

from .ops import status


def _spool_bytes(root: Path) -> int:
    if not root.is_dir():
        return 0
    return sum(path.stat().st_size for path in root.rglob("*") if path.is_file())


def _rate_text(value) -> str:
    try:
        rate = float(value or 0.0)
    except (TypeError, ValueError):
        rate = 0.0
    if rate.is_integer():
        return f"{int(rate)} B/s"
    return f"{rate:.3f} B/s"


def _latest(rows: list[dict]) -> dict | None:
    def key(row: dict) -> str:
        return str(row.get("finished_at") or row.get("verified_at") or row.get("updated_at") or "")
    return max(rows, key=key) if rows else None


def spool_rows(spool_root: str | Path, *, clock=None) -> list[tuple[bool, str]]:
    """The ok-and-text doctor row for one spool root."""
    root = Path(spool_root)
    rows = status(root, clock=clock)
    stuck = sum(1 for row in rows if row.get("status") == "stuck")
    size = _spool_bytes(root)
    latest = _latest(rows)
    if latest is None:
        return [(True, f"spool: {size} B; stuck 0; no transfers")]
    when = str(latest.get("finished_at") or latest.get("verified_at")
               or latest.get("updated_at") or "never")
    text = (f"spool: {size} B in {len(rows)} transfer(s); stuck {stuck}; "
            f"last transfer {when}; last rate {_rate_text(latest.get('rate_bps'))}")
    return [(stuck == 0, text)]
