"""The delegate audit ledger: delegate_actions.jsonl, beside runs.jsonl and
death_events.jsonl in the install's dispatch-log dir.

The "(delegated)" suffix in a status log says WHO carried Robert's stamp; this
ledger says WHICH [delegate] clause authorized (or refused) the write - one
JSON line per delegated action: `approve`, `done`, `requeue` after the write
lands, `refused` when the envelope refused before it. It is how the install's
delegate precision is reviewed without reading every row.

Same seam as agentflow_loop.death_classifier: the module owns the record shape
({at, actor, action, row, rule}), the caller owns the path
(config.DISPATCH_LOG_DIR / "delegate_actions.jsonl"). Nothing here raises: a
missing dir, an unwritable file or a parse error reads as no records and never
blocks a status write.

Hard ceilings - Robert's regardless of config (Delegate_Policy_Envelope
directive, section d):

- urgent-band approval: unreachable even when approve_bands names it - the
  envelope parses malformed, so no delegated edge fires at all.
- protected-repo anything: PROTECTED_REPOS' floor stands and cannot be
  config-shrunk.
- Done except through done_if_merged's deterministic merged-evidence chain:
  no note, no force, no flag creates another path.
- force-merges, merges, pushes: not queue actions. The merge-all-safe grant
  stays bound by COLLABORATION §3a/§3b plus the 2026-10-02 note; this
  directive bounds the approval half and does not widen the merge half.
- the [delegate]/[queue] sections themselves: config edits are Robert's
  authority. Nothing here writes agentflow.toml.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path


def _append(path: Path, record: dict) -> dict:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\n")
    return record


def record_action(path, *, actor: str, action: str, row: str, rule: str,
                  at: datetime | None = None) -> str | None:
    """Append one ledger line ({at, actor, action, row, rule}) and return None,
    or return the failure's text - never raises, so a bad ledger can never
    block or corrupt the status write it follows. A failure on a granted action
    must not pass silently: the caller surfaces it as
    `audit ledger write failed: <err>` on the returned note."""
    record = {
        "at": (at or datetime.now()).isoformat(timespec="seconds"),
        "actor": actor,
        "action": action,
        "row": row,
        "rule": rule,
    }
    try:
        _append(Path(path), record)
    except Exception as exc:                                        # noqa: BLE001
        return str(exc)
    return None


def count_actions(path, action: str, since: datetime) -> int:
    """How many `action` records the ledger holds at-or-after `since` - the
    approvals_per_hour window read. Missing file, unreadable file and
    unparseable lines all count as no records; a record whose `at` will not
    parse cannot be placed in the window and is skipped the same way."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return 0
    count = 0
    for line in text.splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if record.get("action") != action:
            continue
        try:
            at = datetime.fromisoformat(str(record.get("at", "")))
        except ValueError:
            continue
        if at >= since:
            count += 1
    return count
