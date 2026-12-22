"""mail-eval live: a read-only routing report over a hub store file - reads
with plain json.loads per line (Store._load shape), never inbox() with a key,
never the `read` verb, never a write. Prints counts and labels only (never
message text or ids) and appends one line per run to
<state_dir>/evals/mail-live.jsonl. Always exit 0 - a report, not a policy."""

from __future__ import annotations

import json
from collections import Counter
from datetime import datetime
from pathlib import Path

from agentflow_loop import mail_block, mail_fold, mail_route, mail_scrub

NEWEST = 150            # the window the measurement covers
NEED_TYPES = 0.40       # routing_rate floor; below it the registry lacks types


def _load(store_path) -> list:
    """Store dict rows (Store._load shape); bad file or line -> skipped."""
    try:
        lines = Path(store_path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    rows = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            row = None
        if isinstance(row, dict):
            rows.append(row)
    return rows


def run(store_path, actors, now=None, overseers=None, state_dir=None, say=print) -> dict:
    """Route the newest NEWEST overseer-inbound records (at-sorted, first copy
    of each `mid`, `to` an overseer or `all`), report, append one ledger line."""
    actors = set(actors or ())
    names = {str(n) for n in (overseers or ())} | {"all"}
    seen = set()
    out = [r for r in sorted(_load(store_path),            # by `at`; first copy
                             key=lambda r: str(r.get("at") or ""))
           if not ((m := str(r.get("mid") or ""))          # of each mid wins,
                   and (m in seen or seen.add(m)))         # dupes skipped
           and str(r.get("to") or "") in names][-NEWEST:]
    results = [(r, mail_route.route(r, actors)) for r in out]
    labels = Counter(res[0] for _r, res in results)
    reasons = Counter(res[1] for _r, res in results)
    total = len(results)
    routed = total - labels.get("needs-model", 0)
    rate = routed / total if total else 0.0
    report = {"ts": (now or datetime.now().astimezone()).isoformat(timespec="seconds"),
              "total": total, "routed": routed, "routing_rate": round(rate, 4),
              "by_label": dict(labels), "by_reason": dict(reasons),
              "adoption": sum(1 for r, _x in results
                              if (b := mail_block.parse(str(r.get("text") or "")))
                              and b.header == "agentflow/1"),
              "unsigned_or_forged": reasons.get("sender", 0),
              "kind_mismatch": reasons.get("kind-mismatch", 0),
              "fold_hidden_actionable": sum(
                  1 for r, (l, _x) in results if l == "surface"
                  and mail_fold.classify(r, actors) == "fold")}
    say(f"mail-eval live: {total} overseer-inbound, {routed} routed ({rate:.0%});"
        f" labels {dict(labels) or {}}; reasons {dict(reasons) or {}}")
    say(f"  adoption {report['adoption']}/{total}; unsigned-or-forged "
        f"{report['unsigned_or_forged']}, kind-mismatch {report['kind_mismatch']},"
        f" fold-hidden-actionable {report['fold_hidden_actionable']}")
    if rate < NEED_TYPES:
        say("REGISTRY NEEDS MORE TYPES")
        shapes = Counter(
            mail_scrub.scrub((str(r.get("text") or "").strip().splitlines()
                              or [""])[0])[:80]
            for r, res in results if res == ("needs-model", "no-block"))
        shapes.pop("", None)
        for shape, n in shapes.most_common(5):
            say(f"  {n}x {shape}")
    if state_dir is not None:
        from agentflow_loop import ledgers
        ledgers.append(state_dir, "evals/mail-live", report)
    return report


def main(settings, args) -> int:
    """`agentflow mail-eval live` - the scheduled report's entry point."""
    from agentflow_loop import mail_beat
    from agentflow_loop.config import REPO_ROOT
    from directive_queue_mcp import identity
    block = mail_beat._block(settings)
    if not (store := getattr(args, "store", None) or block.get("store")):
        print("mail-eval live: no store (pass a file or set [mailbox] store)")
        return 2
    actors = {a for f in sorted((REPO_ROOT / identity.DIRECTORY).glob("*.actors"))
              for a in identity.actors(REPO_ROOT, f.stem)}
    run(store, actors, overseers=mail_beat.names(block),
        state_dir=getattr(args, "state_dir", None) or settings.state_dir)
    return 0
