"""The scanner's no-directives cache (Pulse_Watch_Stall WP6): pure helpers,
split out of scanner.py to keep it under the architecture size ratchet."""

from __future__ import annotations

import json
import os
from pathlib import Path


#
# Most workspace repos have no docs/directives; the scan still paid two stat
# calls per repo per pass for years of runs. `scanner-nodirs.json` in the
# state dir records each no-directives repo with an mtime signature - repo
# dir + docs dir - so a scan skips it entirely until the signature moves
# (creating docs/, directives/ or docs/directives/ bumps a parent's mtime).
#
# A repo that HOLDS a directives dir is never marked: a file added inside an
# existing docs/directives/ (or directives/, or a nested rebuild/) bumps only
# that directory's mtime, which this signature cannot see, so caching it
# would hide new directives forever (2026-11-09 review). Its rglob over a
# small dir is cheap enough to run every pass.


def nodirs_signature(repo_path: Path) -> int | None:
    """A cheap change marker for a no-directives repo: repo dir mtime plus
    docs dir mtime. None when either stat fails - the cache just misses."""
    try:
        sig = repo_path.stat().st_mtime_ns
    except OSError:
        return None
    try:
        sig += (repo_path / "docs").stat().st_mtime_ns
    except OSError:
        pass
    return sig


def load_cache(path: Path | None) -> dict:
    """The cache dict at `path`; empty on a missing/corrupt file or None."""
    if path is None:
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_cache(path: Path | None, cache: dict) -> None:
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(cache, indent=1, sort_keys=True) + "\n",
                       encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass
