"""`agentflow doctor` rows for the six core invariants (Core_Invariants_Watchdog
Directive WP2): the same checks the watchdog runs, rendered read-only - no
alert state, no restarts, no findings-ledger writes. Each row's text is the
Finding's own (`core <name>: ...`) so the alert a pass pages on and the row
doctor prints are the same sentence."""

from __future__ import annotations

from agentflow_loop import core_invariants, core_lane_steps


def doctor_checks(settings, *, seams=None) -> list[tuple[bool, str]]:
    out = []
    for finding in core_invariants.once(settings, seams=seams):
        text = finding.text + (f" - fix: {finding.fix}" if finding.fix else "")
        out.append((finding.ok, text))
    out += core_lane_steps.doctor_checks(settings)     # the verify starvation guard
    return out
