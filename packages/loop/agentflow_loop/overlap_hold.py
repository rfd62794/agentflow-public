"""The dispatch-time hot-file overlap hold (Dispatch_File_Overlap_Hold).

An advisory admission hold beside the wip cap: a row whose directive cites a
configured hot file that an **In progress** row in the same repo also cites is
held - `{"held": ["overlaps <Name> on <file>"]}` - never blocked; the next tick
retries. Fail open everywhere: an unreadable row or text is not an overlap.

The path set is `_path_tokens` over the prose (the lint rules already exclude
fenced examples and the queue block) plus every `<!-- new: ... -->` path - two
directives creating the same file collide too. Mode `hot` (default) holds only
on configured hot files, `any` on any shared file, `off` never; a blocker whose
In-progress row is older than `max_hold_hours` has expired, so a stuck row
cannot starve the queue.
"""

from __future__ import annotations

import os
import re
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

HOT_FILES = (
    "packages/loop/agentflow_loop/tick.py",
    "packages/queue/directive_queue_mcp/service.py",
    "packages/loop/agentflow_loop/janitor.py",
    "packages/loop/agentflow_loop/verify.py",
)
_MODES = ("hot", "any", "off")
_DEFAULT_MAX_HOLD_HOURS = 12.0
_LOG_LINE = re.compile(
    r"(?P<at>\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:[+-]\d{2}:?\d{2})?)"
    r"\s*·.*->\s*(?P<new>[^-\n]+?)\s*(?:-|·|$)")


def _cfg(settings) -> dict:
    """[dispatch.overlap] read permissively: bad values fall back to the
    defaults - a config typo must never manufacture a hold."""
    raw = getattr(settings, "dispatch", None) or {}
    ov = raw.get("overlap") if isinstance(raw, dict) else None
    ov = ov if isinstance(ov, dict) else {}
    mode = str(ov.get("mode", "hot")).lower()
    hot = ov.get("hot_files", HOT_FILES)
    if not isinstance(hot, (list, tuple)):
        hot = HOT_FILES
    try:
        hours = float(ov.get("max_hold_hours", _DEFAULT_MAX_HOLD_HOURS))
    except (TypeError, ValueError):
        hours = _DEFAULT_MAX_HOLD_HOURS
    return {"mode": mode if mode in _MODES else "hot",
            "hot_files": {str(h).replace("\\", "/") for h in hot},
            "max_hold_hours": max(hours, 0.0)}


def _norm(path: str) -> str:
    """Case-fold on Windows only (the comparison the spec pins)."""
    return path.lower() if os.name == "nt" else path


def cited_files(text: str) -> set[str]:
    """The repo-relative paths a directive cites in prose, forward-slashed -
    `_path_tokens` already skips fences and the queue block - plus every path an
    `<!-- new: ... -->` tag declares. Pure, no I/O."""
    # directive_lint must initialize before directive_lint_checks - the pair is
    # circular and only the lint-first order completes (checks imports Finding/
    # LintContext/check from a partially-initialized lint at line ~17).
    from agentflow_loop import directive_lint as _lint                  # noqa: F401
    from agentflow_loop import directive_lint_checks as dlc
    from agentflow_loop import directive_lint_tree as dlt
    text = text or ""
    from directive_queue_mcp import touches        # a declared ## Touches wins over prose
    declared_touches = touches.parse(text)
    if declared_touches is not None:
        return set(declared_touches)
    tokens = {tok for _n, tok, _c in dlc._path_tokens(text)}
    try:
        declared = set(dlt.declared_new_paths(text))
    except Exception:                                                # noqa: BLE001
        declared = set()
    return {t.replace("\\", "/") for t in tokens | declared}


def _default_seams() -> SimpleNamespace:
    from directive_queue_mcp import scanner, store
    return SimpleNamespace(
        directive_files=lambda repo_path:
            scanner.discover_directive_files(Path(repo_path)),
        read_state=lambda path: store.read_state(Path(path)),
        read_text=lambda path: Path(path).read_text(encoding="utf-8",
                                                    errors="replace"))


def _in_progress_since(state) -> datetime | None:
    """The newest `-> In progress` timestamp in the row's status log; None when
    the log does not show one (a hand-set status is not provably stale)."""
    newest = None
    for raw in getattr(state, "queue_log", ()) or ():
        m = _LOG_LINE.search(str(raw))
        if not m or "in progress" not in m.group("new").lower():
            continue
        try:
            t = datetime.fromisoformat(m.group("at").replace(" ", "T"))
        except ValueError:
            continue
        if newest is None or t >= newest:
            newest = t
    return newest


def _shared(mine: set[str], theirs: set[str], cfg: dict) -> list[str]:
    """The shared cited paths the mode holds on, sorted; [] when the mode's
    filter leaves nothing."""
    shared = sorted(mine & theirs)
    if cfg["mode"] == "any":
        return shared
    hot = {_norm(h) for h in cfg["hot_files"]}
    hot_names = {h.rsplit("/", 1)[-1] for h in hot}
    return [p for p in shared if _norm(p) in hot or
            _norm(p).rsplit("/", 1)[-1] in hot_names]


def hold(repo: str, workspace_root, own_name: str, own_text: str, *,
         settings, now: datetime, seams=None, log=None) -> list[str] | None:
    """["overlaps <Name> on <file>", ...] when an In-progress row in the same
    repo shares a held file - else None. `log` gets one "overlap hold expired"
    call per blocker whose In-progress row outlived max_hold_hours."""
    cfg = _cfg(settings)
    if cfg["mode"] == "off":
        return None
    try:
        from directive_queue_mcp import config as qconfig
        if repo in getattr(qconfig, "PROTECTED_REPOS", ()):
            return None                              # never compare their rows
    except Exception:                                                # noqa: BLE001
        pass                                          # config absent: proceed
    seams = seams or _default_seams()
    mine = cited_files(own_text)
    if not mine:
        return None
    reasons = []
    try:
        candidates = list(seams.directive_files(Path(workspace_root) / repo))
    except Exception:                                                # noqa: BLE001
        return None                                  # fail open on a dead scan
    try:
        from directive_queue_mcp import scanner as _scanner
        _qname = _scanner.queue_name
    except Exception:                                            # noqa: BLE001
        _qname = lambda p: Path(p).name              # standalone: basename rows
    for path in candidates:
        try:
            if _qname(Path(path)) == own_name:
                continue                             # never compare to itself
            try:
                state = seams.read_state(path)
            except Exception:                                        # noqa: BLE001
                continue                  # an unreadable row is not an overlap
            if state is None or getattr(state, "status", None) != "In progress":
                continue
            since = _in_progress_since(state)
            if since is not None:
                n = now if now.tzinfo else now.astimezone()
                s = since if since.tzinfo else since.astimezone()
                expired = (n - s).total_seconds() > cfg["max_hold_hours"] * 3600
            else:
                expired = False
            if expired:
                if log:
                    log(f"overlap hold expired: {_qname(Path(path))}")
                continue                # a stuck In-progress cannot starve us
            try:
                text = seams.read_text(path) or ""
            except Exception:                                        # noqa: BLE001
                continue                  # unreadable text: fail open
            shared = _shared(mine, cited_files(text), cfg)
            if shared:
                name = _qname(Path(path))
                reasons.append(
                    f"overlaps {name} on {shared[0]}"
                    + (f" +{len(shared) - 1} more" if len(shared) > 1 else ""))
        except Exception:                                            # noqa: BLE001
            continue                                   # one bad row never holds
    return reasons or None
