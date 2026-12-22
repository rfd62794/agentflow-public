"""The mailbox janitor: archive, expire, dedupe, dead-address cleanup and
compaction for the hub's JSONL store, without losing mail (Mailbox_Janitor_Directive).

run() plans every action, appends each doomed (or simply old) record to
<archive_dir>/YYYY-MM.jsonl - fsynced and verified read back in the same run -
and only then rewrites the live store, atomically, with seq ids, order and any
torn line intact. Order: archive -> expire (non-actionable past
retention_days; actionable mail - mailbox_window.ACTIONABLE - only past
actionable_keep_days, and only with a verified archive copy) -> dedupe
(identical from/to/kind/text, keep newest; actionable mail only when a copy is
already past archive_after_days) -> dead-address (a bare `to` no install
declares and no live alias lands or names, past dead_address_days) ->
compaction (one atomic rewrite, only on a prune; max_prune_per_run caps
removals, oldest first).

The hub holds no read state: actionable mail counts as unread until it is
older than actionable_keep_days. The relay branch is never touched. Knobs live
in [mailbox.janitor]; --apply asks and the dry_run knob (default true) must
also be false - the [beat] mail_fold two-key shape.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import mailbox_janitor_archive as archive
from .mailbox_lock import store_lock, unique_tmp

KNOB_DEFAULTS = {
    "retention_days": 30,
    "archive_after_days": 7,
    "dead_address_days": 14,
    "actionable_keep_days": 90,
    "dry_run": True,
    "max_prune_per_run": 500,
}
_INT_KNOBS = ("retention_days", "archive_after_days", "dead_address_days",
              "actionable_keep_days", "max_prune_per_run")


def knobs(block: dict | None) -> dict:
    """[mailbox.janitor] merged over KNOB_DEFAULTS; unknown keys ignored."""
    out = dict(KNOB_DEFAULTS)
    for key, value in (block or {}).items():
        if key in _INT_KNOBS:
            try:
                out[key] = int(value)
            except (TypeError, ValueError):
                raise ValueError(
                    f"mailbox.janitor.{key} must be an integer, got {value!r}") from None
        elif key == "dry_run" and isinstance(value, bool):
            out[key] = value
    return out


_merge_knobs = knobs


def _at(rec: dict) -> datetime | None:
    """The record's `at` as an aware datetime; None when missing/unparseable -
    such a record is never old enough for anything and is never pruned."""
    try:
        stamp = datetime.fromisoformat(str(rec.get("at") or ""))
    except ValueError:
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def _now(value) -> datetime:
    try:
        stamp = value if isinstance(value, datetime) \
            else datetime.fromisoformat(str(value or ""))
    except ValueError:
        return datetime.now(timezone.utc)
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def _kind(rec: dict) -> str:
    from directive_queue_mcp import mailbox_window   # lazy: untyped mail is fyi
    return mailbox_window.kind_of(rec)


def _actionable(rec: dict) -> bool:
    from directive_queue_mcp import mailbox_window   # request/hold/handoff/verdict
    return _kind(rec) in mailbox_window.ACTIONABLE


def _live_names(repo, store_path=None, now=None) -> tuple[set, set, dict]:
    """(live names, live alias targets, the alias map); repo defaults to this
    checkout's docs/identity, like the hub's. The names are the hub's own
    _addressable set - declared actors plus the store's roster and live
    presence actors - so the janitor never calls dead what the hub delivers to."""
    from directive_queue_mcp import mailbox_client
    from agentflow_loop import mailbox_alias, mailbox_names
    repo = repo or mailbox_client.HARNESS_ROOT
    known = mailbox_names.declared_names(repo)
    if store_path is not None:
        from .mailbox import Store
        hub = Store(store_path)
        stamp = now.isoformat() if isinstance(now, datetime) else None
        known = known | hub._addressable(Path(repo), hub.roster(), stamp)
    aliases = mailbox_alias.safe_load(repo)
    targets = set()
    for old in aliases:
        try:
            targets.add(mailbox_alias.resolve(old, aliases)[0])
        except mailbox_alias.AliasError:
            continue                                # an expired alias targets nothing
    return known, targets, aliases


def _dead_to(to: str, known: set, targets: set, aliases: dict) -> bool:
    """True when `to` is a bare name nothing reads: not declared, not a live
    alias's old name or resolved target. Routed kinds are never dead."""
    from .mailbox import _NAME_RE
    if to == "all" or not _NAME_RE.match(to):
        return False
    if to in known or to in targets:
        return False
    from agentflow_loop import mailbox_alias
    try:
        final, _ = mailbox_alias.resolve(to, aliases)
    except mailbox_alias.AliasError:
        return True                                 # an expired alias is a dead name
    return not (final != to and final in known)


def _read_store(path: Path) -> tuple[list[str], list[dict | None]]:
    """(raw lines, parsed record or None per line). A line that does not parse
    is a torn line - kept verbatim through compaction and reported."""
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return [], []
    parsed = []
    for line in lines:
        try:
            rec = json.loads(line)
            parsed.append(rec if isinstance(rec, dict) else None)
        except ValueError:
            parsed.append(None)
    return lines, parsed


def _rewrite(path: Path, doomed: set[str]) -> int:
    """The live store, atomically, under the shared store lock: RE-READ it and
    drop only the doomed raw lines - so anything the hub appended since the
    plan is kept; seq ids, order and torn lines intact. Returns lines dropped.
    Raises LockTimeout (store untouched) when the hub holds the lock too long."""
    with store_lock(path):
        current = Path(path).read_text(encoding="utf-8").splitlines()
        keep = [line for line in current if line not in doomed]
        if len(keep) == len(current):
            return 0
        tmp = unique_tmp(path)
        try:
            with open(tmp, "w", encoding="utf-8") as handle:
                handle.write("".join(line + "\n" for line in keep))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
        return len(current) - len(keep)


def _archive_new(archive_dir: Path, months: dict) -> dict:
    """{stem: records not already in that month file} - the idempotent append
    plan against the archive dir as it stands on disk."""
    out = {}
    for stem, recs in months.items():
        have = archive.load_archive_keys(Path(archive_dir) / f"{stem}.jsonl")
        out[stem] = [m for m in recs if archive.archive_key(m) not in have]
    return out


def _plan(parsed: list[dict | None], cfg: dict, now: datetime, repo,
          store_path=None) -> dict:
    """The whole plan, no I/O: per-line prune reasons, the archive append set
    and the cutoff ages the knobs define."""
    day = {k: now - timedelta(days=cfg[k]) for k in _INT_KNOBS[:4]}
    indexed = [(i, m) for i, m in enumerate(parsed) if isinstance(m, dict)]
    at_of = {i: _at(m) for i, m in indexed}
    reasons: dict[int, str] = {}
    for i, m in indexed:
        if at_of[i] is None:
            continue
        limit = "actionable_keep_days" if _actionable(m) else "retention_days"
        if at_of[i] < day[limit]:
            reasons[i] = "expire"
    groups: dict[tuple, list[int]] = {}
    for i, m in indexed:
        if i in reasons or at_of[i] is None:
            continue
        key = (str(m.get("from") or ""), str(m.get("to") or ""),
               _kind(m), str(m.get("text") or ""))
        groups.setdefault(key, []).append(i)
    for ids in groups.values():
        if len(ids) < 2:
            continue
        if _actionable(parsed[ids[0]]) \
                and not any(at_of[i] < day["archive_after_days"] for i in ids):
            continue                                # fresh actionable repeats stay
        newest = max(ids, key=lambda i: (at_of[i], i))
        for i in ids:
            if i != newest:
                reasons[i] = "dedupe"
    known, targets, aliases = _live_names(repo, store_path, now)
    for i, m in indexed:
        if i not in reasons and at_of[i] is not None \
                and at_of[i] < day["dead_address_days"] \
                and _dead_to(str(m.get("to") or ""), known, targets, aliases):
            reasons[i] = "dead_address"
    order = sorted(reasons, key=lambda i: (at_of[i], i))     # oldest first
    prune = order[:max(int(cfg["max_prune_per_run"]), 0)]
    months: dict[str, list[dict]] = {}
    for i, m in indexed:
        if at_of[i] is not None and (at_of[i] < day["archive_after_days"] or i in prune):
            months.setdefault(archive.month_stem(at_of[i]), []).append(m)
    counts = {"archive": 0, "expire": 0, "dedupe": 0, "dead_address": 0,
              "remaining": len(order) - len(prune)}
    for i in prune:
        counts[reasons[i]] += 1
    return {"indexed": indexed, "at_of": at_of, "months": months,
            "counts": counts, "day": day, "prune": prune}


def run(store, archive_dir, knobs=None, now=None, *, apply=False, repo=None) -> dict:
    """One janitor pass over the hub store (a Store or a path): plan, archive,
    verify, prune, compact. Dry unless `apply` and the dry_run knob is off."""
    cfg = _merge_knobs(knobs)
    now = _now(now)
    store_path = Path(getattr(store, "path", store))
    archive_dir = Path(archive_dir)
    lines, parsed = _read_store(store_path)
    plan = _plan(parsed, cfg, now, repo, store_path)
    applied = bool(apply) and not cfg["dry_run"]
    appended = 0
    drop: set[int] = set()
    new_in = _archive_new(archive_dir, plan["months"])
    if applied:
        for stem in sorted(plan["months"]):
            if new_in[stem]:
                appended += archive.append_archive(
                    archive_dir / f"{stem}.jsonl", new_in[stem])  # raises -> store untouched
            plan["counts"]["archive"] += len(new_in[stem])
        verified = {stem: archive.load_archive_keys(archive_dir / f"{stem}.jsonl")
                    for stem in plan["months"]}
        drop = {i for i in plan["prune"]
                if archive.archive_key(parsed[i])
                in verified[archive.month_stem(plan["at_of"][i])]}
        if drop:                                   # archived AND verified: now it may go
            _rewrite(store_path, {lines[i] for i in drop})
    else:
        plan["counts"]["archive"] = sum(len(recs) for recs in new_in.values())
    removed = drop if applied else set(plan["prune"])
    kept_actionable = sum(
        1 for i, m in plan["indexed"] if i not in removed and _actionable(m)
        and plan["at_of"][i] is not None
        and plan["at_of"][i] < plan["day"]["retention_days"])
    torn = sum(1 for i, m in enumerate(parsed) if m is None and lines[i].strip())
    # The mailbox manager's hard-pressure marker (<state_dir>/
    # mailbox-janitor.request): consumed here - it names the deep recipient in
    # the report; it never changes what the plan prunes.
    request, marker_path = {}, store_path.parent / "mailbox-janitor.request"
    try:
        marker = json.loads(marker_path.read_text("utf-8"))
        request = marker if isinstance(marker, dict) else {}
    except (OSError, ValueError):
        pass
    if applied:                                    # a dry run leaves it for the real one
        try:
            marker_path.unlink()
        except OSError:
            pass
    return {"planned": plan["counts"], "applied": applied, "archived": appended,
            "request": request,
            "pruned": len(drop) if applied else 0,
            "kept_actionable": kept_actionable, "torn": torn,
            "store": str(store_path), "archive_dir": str(archive_dir)}
