"""Human-readable rendering of a verify Report (split out of verify.py at the size ratchet)."""
from __future__ import annotations

from agentflow_loop import commit_signing, secret_redact, touches_diff, verify_smell


def render(rep: Report) -> str:
    c = rep.counts
    lines = [f"verify {rep.branch} @ {rep.head[:7] or '?'} merged onto {rep.base} "
             f"@ {rep.base_sha[:7] or '?'}"]
    if rep.steps:
        for s in rep.steps:
            seg = (f"  {s['name']}: exit {s['code']} ({s['seconds']}s)" if s.get("code") is not None
                   else f"  {s['name']}")
            sc = s.get("counts")
            if sc:
                seg += (f" - {sc.get('passed', 0)} passed, {sc.get('failed', 0)} failed, "
                        f"{sc.get('skipped', 0)} skipped")
            lines.append(seg)
    elif c:
        lines.append(f"  suite: {c.get('passed', 0)} passed, {c.get('failed', 0)} failed, "
                     f"{c.get('skipped', 0)} skipped, {c.get('error', 0)} errors")
    if getattr(rep, "platform_skips", 0):
        lines.append(f"  platform skips: {rep.platform_skips} windows-only (declared; "
                     "excused off Windows, not counted against the floor)")
    if rep.workers_why:
        lines.append(f"  workers: {rep.workers_why}")
    if rep.cached:
        lines.append(f"  cached from {rep.cached.get('by', '?')} at "
                     f"{rep.cached.get('at', '?')} (tree "
                     f"{(rep.cached.get('tree') or rep.merged_tree)[:7]}, "
                     f"{rep.tier})"
                     + (f", evidence {rep.cached['evidence_ref']}"
                        if rep.cached.get("evidence_ref") else ""))
    if getattr(rep, "reuse", None):
        lines.append(f"  reused: {rep.reuse['reason']}")
    if getattr(rep, "reuse_miss", ""):
        lines.append(f"  reuse: {rep.reuse_miss}")
    if getattr(rep, "reuse_shadow", ""):
        lines.append(f"  reuse shadow: {rep.reuse_shadow}")
    for f in rep.failures:
        tag = "" if rep.base_failures is None else (
            "  (also fails on base)" if f in rep.base_failures else "  (NEW)")
        lines.append(f"  FAILED {f}{tag}")
    if rep.prepared:
        lines.append(f"  worktree: {'; '.join(rep.prepared)}")
    lines.append(f"  integrity: {'; '.join(rep.integrity) or 'no findings'}")
    lines += commit_signing.render_unsigned(rep.unsigned) + touches_diff.render(rep.touches)
    if rep.evidence:
        lines.append(f"  evidence: {rep.evidence}")
    if getattr(rep, "smell", "") == "starved":
        lines.append(f"  {verify_smell.STARVED_HINT}")
    elif getattr(rep, "smell", "") == "hung":
        lines.append(f"  {verify_smell.HUNG_HINT}")
    if not rep.safe and not rep.failures and getattr(rep, "tail", None):
        for tl in secret_redact.redact_lines(list(rep.tail)[-20:]):
            lines.append(f"  | {tl}")
    lines.append(rep.line if rep.safe else
                 ("TIMEOUT (queue wait, no verdict on the diff): " if rep.queue_timeout
                  else "RESOURCE-KILLED (machine pressure, no verdict): "
                  if rep.resource_kill
                  else "INCONCLUSIVE (unverified; the suite never judged the branch): "
                  if rep.timed_out
                  else "VERIFY ERROR (no verdict): " if rep.verify_error
                  else "NOT SAFE: ") + "; ".join(rep.reasons))
    return "\n".join(lines)
