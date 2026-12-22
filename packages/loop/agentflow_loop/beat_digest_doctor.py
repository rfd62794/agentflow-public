"""beat_digest's `doctor` source (Digest_Doctor_Source_Directive).

The source reads `pulse-doctor-findings.json` - the pulse's debounced
last-known doctor findings (stall checks, hard-stop streaks and the rest of
doctor.checks' non-ok rows), computed by its detached worker. It never
re-runs doctor.checks itself: the pulse calls that phase unbounded, and the
digest budget cannot hold it. Split out of beat_digest to keep that module
under the architecture size limit.
"""
from __future__ import annotations

from pathlib import Path


def diff(lines: list, stored: list) -> dict:
    """The pulse's last-known doctor findings as a key set, same diff as the
    hardware source: a finding appearing is an item, one going away is its
    `cleared`. The findings are NEW-only already - the stall detectors and
    hard-stop checks only write a row past their own debounce streaks, and
    this diff keeps a constant row from repeating every beat; the
    fingerprint's pending/--ack store holds it as unacked."""
    current = {str(x) for x in (lines or [])}
    prior = set(stored or [])
    items = [f"doctor: {k}" for k in sorted(current - prior)]
    items += [f"doctor: {k} cleared" for k in sorted(prior - current)]
    return {"items": items, "state": {"doctor_rows": sorted(current)}}


def source(seams, prior: dict) -> dict:
    """The gather step: a seams namespace without `doctor_findings` (the old
    shape) is no source; otherwise diff its rows against `doctor_rows`."""
    fn = getattr(seams, "doctor_findings", None)
    if fn is None:
        return {"items": [], "state": {}}
    return diff(fn() or [], prior.get("doctor_rows") or [])


def findings_lines(settings) -> list:
    """The default seam: a file read of the pulse's findings, never a
    doctor.checks run."""
    from agentflow_loop import pulse
    return pulse._load_doctor_file(Path(settings.state_dir))
