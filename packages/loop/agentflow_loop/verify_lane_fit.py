"""The verify lane's RAM fit walk: which scan candidate runs this pass.

Split out of verify_lane.py at the file-size ratchet (2026-10-10). Before the
split a RAM-deferred first candidate returned the whole pass, so the evening's
25 smaller candidates - PhantomArbiter, RFD_Memory_MCP suites that fit in a
minute - starved behind one too-big AgentFlow row. The walk now logs each
deferred candidate once and moves on. "Deferred unclaimed" semantics stay: a
skipped candidate gets no report and is retried on the next pass.
"""

from __future__ import annotations


def fits(need_gb, free_gb, floor_gb=0.0) -> bool:
    """True when free RAM covers both the suite's need and this install's
    power-profile floor: free >= max(need, floor). The floor is a second bar,
    not a reserve added on top of the need."""
    return float(free_gb) >= max(float(need_gb), float(floor_gb))


def next_fitting(candidates, *, need_for, free, floor=0.0, log):
    """The first candidate whose suite fits `free` RAM (and the install
    `floor`), walking `candidates` in order; None only when none fit.

    `need_for(candidate)` -> (need_gb, tier) - called lazily, so the measure
    (classify + ledger read) is paid only until the first fit. Each deferred
    candidate earns exactly one `scan-deferred: ram` line through `log`, the
    same text run_one logged inline; `log` is the lane's own sink so the
    `verify-lane:` prefix lands wherever _lane_log puts it.
    """
    for c in candidates:
        need, tier = need_for(c)
        if fits(need, free, floor):
            return c
        log("scan-deferred: ram "
            f"({c.repo}/{c.branch} tier={tier} needs {max(need, floor):g} GB, "
            f"free {free:g} GB)")
    return None
