"""`agentflow queue waves <repo>`: a read-only wave plan for the queue.

The dispatch-time overlap hold (overlap_hold.hold) refuses a launch whose
directive cites a file an In-progress row also cites - but nothing told the
overseer which Queued/Approved directives could run alongside each other
without tripping that hold; the order was rediscovered by hand each beat.
plan() is the pure half: rows in, waves out, no I/O. collect_rows() is the
seam-driven read the CLI uses to build those rows from the repo's directive
files - the same seams overlap_hold uses, injectable so tests stay fakes.
"""

from __future__ import annotations

from pathlib import Path

from agentflow_loop import overlap_hold

_PLANNED = ("Approved", "Queued")


def collect_rows(repo: str, workspace_root, *, seams=None) -> list[tuple]:
    """(name, status, cited_files) per directive row in the repo - the I/O
    half; plan() never sees a filesystem. Same fail-open posture as
    overlap_hold.hold: a row whose state cannot be read is skipped, an
    unreadable text cites nothing."""
    seams = seams or overlap_hold._default_seams()
    try:
        from directive_queue_mcp import scanner as _scanner
        _qname = _scanner.queue_name
    except Exception:                                            # noqa: BLE001
        _qname = lambda p: Path(p).name              # standalone: basename rows
    try:
        files = list(seams.directive_files(Path(workspace_root) / repo))
    except Exception:                                            # noqa: BLE001
        return []                                   # a dead scan plans nothing
    rows = []
    for path in files:
        try:
            status = getattr(seams.read_state(path), "status", None)
        except Exception:                                        # noqa: BLE001
            continue                     # an unreadable row cannot be planned
        if status is None:
            continue
        try:
            text = seams.read_text(path) or ""
        except Exception:                                        # noqa: BLE001
            text = ""                              # unreadable text cites nothing
        # The row's name is its queue_name: two same-named files in different
        # docs/directives/ subdirs stay distinguishable in the wave output.
        rows.append((_qname(Path(path)), status,
                     frozenset(overlap_hold.cited_files(text))))
    return rows


def plan(rows, *, mode: str = "hot", hot_files=None):
    """(waves, conflicts): greedy wave assignment over Queued/Approved rows.

    Rows sort Approved-first, then Queued, then name; each lands in the
    earliest wave whose members share no held cited path with it, else opens a
    new wave. `waves` is a list of lists of the input row tuples. `conflicts`
    maps every wave-2+ member's name to (shared_path, blocker_name) - the
    first cited path it shares with an earlier wave's member. `mode` honours
    overlap_hold's: `hot` plans on the configured hot files only, `any` on
    any shared path, `off` puts everything in wave 1.
    """
    cfg = {"mode": mode, "hot_files": set(hot_files or overlap_hold.HOT_FILES)}
    order = {status: i for i, status in enumerate(_PLANNED)}
    ordered = sorted((r for r in rows if r[1] in order),
                     key=lambda r: (order[r[1]], r[0]))
    if cfg["mode"] == "off":
        return ([ordered] if ordered else []), {}
    waves: list[list] = []
    conflicts: dict[str, tuple[str, str]] = {}
    for row in ordered:
        for wave in waves:
            blocker = first = None
            for member in wave:
                shared = overlap_hold._shared(set(row[2]), set(member[2]), cfg)
                if shared:
                    blocker, first = member, shared[0]
                    break
            if blocker is None:
                wave.append(row)
                break
            conflicts.setdefault(row[0], (first, blocker[0]))
        else:
            waves.append([row])
    return waves, conflicts


def report_lines(waves, conflicts) -> list[str]:
    """The human-readable plan: one `wave N: A, B` line per wave, and under
    each later wave one indented `<row> shares <path> with <blocker>` line
    per member - why it could not join an earlier wave."""
    lines = []
    for i, wave in enumerate(waves, 1):
        lines.append(f"wave {i}: {', '.join(r[0] for r in wave)}")
        if i > 1:
            for row in wave:
                path, blocker = conflicts[row[0]]
                lines.append(f"  {row[0]} shares {path} with {blocker}")
    return lines


def as_json(waves, conflicts) -> dict:
    """The --json shape: member names per wave plus the same conflict pairs
    report_lines prints."""
    return {"waves": [[r[0] for r in wave] for wave in waves],
            "conflicts": {name: {"path": path, "with": blocker}
                          for name, (path, blocker) in conflicts.items()}}
