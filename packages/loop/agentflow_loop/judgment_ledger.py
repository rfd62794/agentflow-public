"""One JSON line per judgment call in `<state_dir>/judgments.jsonl` - the record
the model ladder (Model_Ladder_Exploration_Directive) later grades. A ledger
failure never raises: it must not eat the answer it records."""
import json
from datetime import datetime, timedelta
from pathlib import Path

FILE = "judgments.jsonl"


def append(state_dir, *, at, repo, file, lane, asked_by, turns, seconds,
           outcome, chosen_option) -> None:
    """`{at, repo, file, lane, asked_by, turns, seconds, outcome, chosen_option}` -
    outcome is answered|timeout|error. Rides the registry writer for v + ts."""
    from agentflow_loop import ledgers
    ledgers.append(state_dir, "judgments", {
        "at": at.isoformat() if hasattr(at, "isoformat") else str(at),
        "repo": str(repo or ""), "file": str(file or ""), "lane": str(lane or ""),
        "asked_by": str(asked_by or ""), "turns": turns, "seconds": seconds,
        "outcome": str(outcome or ""), "chosen_option": chosen_option}, now=at)


def entries(state_dir) -> list[dict]:
    """Every parseable line, oldest first; malformed lines are skipped."""
    try:
        lines = (Path(state_dir) / FILE).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def used_in_hour(state_dir, now: datetime) -> int:
    """Calls this install made in the trailing hour - the per_hour cap's measure."""
    cutoff = now - timedelta(hours=1)
    count = 0
    for rec in entries(state_dir):
        try:
            at = datetime.fromisoformat(str(rec.get("at") or ""))
        except ValueError:
            continue
        if at.tzinfo is not None and now.tzinfo is None:
            at = at.replace(tzinfo=None)
        if at >= cutoff:
            count += 1
    return count
