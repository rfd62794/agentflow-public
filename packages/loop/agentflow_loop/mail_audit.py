"""mail_audit: how much the swarm's mail costs to read, and how much of it follows
docs/MAIL_FORMATS.md. Read-only over the git relay branch; prints counts, never text.

    uv run python -m agentflow_loop.mail_audit [--days 7] [--repo .] [--branch claude/mailbox-relay]

Tokens are estimated as characters / 4 - rough, but the same yardstick before and after.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta

from agentflow_loop import mail_block

#: Windows: no console window flashes up per git call (tests_loop/test_no_popups.py).
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
_STAMP = re.compile(r"\n?\[session [^\]\n]*\]\s*$")


def _at(rec) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(rec.get("at")).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def dedupe(records) -> list[dict]:
    """One record per mid (or per content when a pre-mid line has none)."""
    seen = {}
    for r in records:
        if not isinstance(r, dict):
            continue
        key = r.get("mid") or json.dumps([r.get("at"), r.get("from"), r.get("to"),
                                          r.get("text")])
        if key not in seen or (r.get("from") and not seen[key].get("from")):
            seen[key] = r             # an outbox line carries no `from`; keep the copy that does
    return list(seen.values())


def audit(records, days: int = 7, now: datetime | None = None) -> dict:
    """Counts over the last `days` of `records` (already deduped). No text is returned."""
    now = now or datetime.now(UTC)
    since = now - timedelta(days=days)
    rows = [r for r in records if (t := _at(r)) is not None and t >= since]
    size = [len(str(r.get("text") or "")) for r in rows]
    chars = sum(size)
    typed = clean = machine = 0
    stamp_chars = 0
    by_type = Counter()
    topics = defaultdict(list)
    for r in rows:
        text = str(r.get("text") or "")
        m = _STAMP.search(text)
        stamp_chars += len(m.group(0)) if m else 0
        block = mail_block.parse(text)
        if mail_block.is_evidence_ref(text):
            machine += 1
        elif block is not None and mail_block.validate(block) is None:
            typed += 1
            by_type[block.type] += 1
        if not mail_block.lint(text, str(r.get("from") or "")):
            clean += 1
        if r.get("topic"):
            topics[(r.get("from"), r.get("to"), r.get("topic"))].append(r)
    superseded = [x for group in topics.values()
                  for x in sorted(group, key=lambda r: str(r.get("at")))[:-1]]
    sizes = sorted(size) or [0]
    return {
        "days": days, "messages": len(rows), "chars": chars, "tokens_est": chars // 4,
        "avg_chars": chars // max(len(rows), 1), "p50_chars": sizes[len(sizes) // 2],
        "p90_chars": sizes[int(len(sizes) * 0.9)] if rows else 0,
        "over_1500": sum(1 for n in size if n > 1500),
        "chars_over_1500": sum(n for n in size if n > 1500),
        "typed": typed, "typed_pct": round(100 * typed / max(len(rows), 1), 1),
        "lint_clean": clean, "machine_verdicts": machine, "by_type": dict(by_type.most_common()),
        "no_topic": sum(1 for r in rows if not r.get("topic")),
        "superseded_same_topic": len(superseded),
        "superseded_chars": sum(len(str(r.get("text") or "")) for r in superseded),
        "session_stamp_chars": stamp_chars,
        "by_kind": dict(Counter(str(r.get("kind") or "none") for r in rows).most_common()),
    }


def relay_records(repo: str, branch: str) -> list[dict]:
    """Every JSONL line on the relay branch's inbox/outbox files (read via git show)."""
    ref = f"origin/{branch}"
    names = subprocess.run(["git", "-C", repo, "ls-tree", "--name-only", ref, "relay/"],
                           capture_output=True, text=True, check=True,
                           creationflags=_NO_WINDOW).stdout.split()
    out = []
    for name in names:
        if not name.endswith(".jsonl"):
            continue
        blob = subprocess.run(["git", "-C", repo, "show", f"{ref}:{name}"],
                              capture_output=True, text=True, encoding="utf-8",
                              errors="replace", check=True,
                              creationflags=_NO_WINDOW).stdout
        for line in blob.splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="mail_audit", description=__doc__.splitlines()[0])
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--repo", default=".")
    ap.add_argument("--branch", default="claude/mailbox-relay")
    a = ap.parse_args(argv)
    print(json.dumps(audit(dedupe(relay_records(a.repo, a.branch)), a.days), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
