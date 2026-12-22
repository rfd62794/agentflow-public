"""The mailbox manager: a read-only verdict on whether the mail path is wedged.

observe() reads the hub's /health payload (`ids_per_min`, `backlog_by_actor`),
the relay view collect_view() builds from `relay/<agent>.outbox|inbox.jsonl`
and the bridge's `mailbox-bridge-health.json` (mail_beat.record_round) - and
answers `ok`, `degraded` or `wedged` with the reasons as short strings.
wedged: an outbox line older than `outbox_stall_s` (5 min) with no copy in
its recipient's inbox (matched by `mid`, else mailbox_relay.key_of; `to: all`
in the sender's own inbox proves nothing and an undeclared name is a dead
letter; an `all` line owes only inboxes that had mail when it was sent; lines
over `STUCK_MAX_AGE_S` (7 days) are history), or a stalled replicator - `failing_rounds` >= 3, or `last_ok` over
15 min old while the hub reports traffic. degraded: exactly one soft signal -
`failing_rounds` 1 or 2, `refused_last_round` over 5, `last_ok` over 8 min.
Else ok. recycle_request() on wedged sets `recycle_requested_at` once per
cooldown - the flag mailbox_recycle.run consumes; the manager never
stops/starts anything and never writes config.

Unread is an APPROXIMATION: the hub keeps no read state (cursors are client
files), so Store.inbox() updates `last_served` at
<state_dir>/mailbox-served.json and unread counts mail above the last-served
seq. At `unread_soft` a send's reply gains a `backlog` warning; at
`unread_hard` it also writes <state_dir>/mailbox-janitor.request - the Janitor
consumes the marker; the manager never runs it.
"""

import math
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from agentflow_loop import mail_beat, mailbox_relay

SERVED_FILE = "mailbox-served.json"
JANITOR_REQUEST = "mailbox-janitor.request"
WEDGE_FAILING_ROUNDS = 3
WEDGE_LAST_OK_MIN = 15
SOFT_LAST_OK_MIN = 8
SOFT_REFUSED_LAST_ROUND = 5
RECYCLE_COOLDOWN_S = 1800


@dataclass(frozen=True)
class Retention:
    """The `[mailbox.manager]` knobs; an absent table means the defaults."""
    unread_soft: int = 30
    unread_hard: int = 100
    outbox_stall_s: int = 300
    cooldown_s: int = RECYCLE_COOLDOWN_S


def retention_of(block: dict | None) -> Retention:
    """`[mailbox] manager` sub-table -> Retention; a bad value -> its default."""
    table, vals = (block or {}).get("manager") or {}, {}
    for key in Retention.__dataclass_fields__:
        try:
            vals[key] = int(table[key])
        except (KeyError, TypeError, ValueError):
            pass
    return Retention(**vals)


@dataclass(frozen=True)
class Observation:
    verdict: str                               # "ok" | "degraded" | "wedged"
    reasons: tuple[str, ...] = ()


def _aware(now: datetime) -> datetime:
    return now if now.tzinfo else now.replace(tzinfo=timezone.utc)


def _age_s(at, now: datetime) -> float:
    try:                                                        # inf never proves young
        then = datetime.fromisoformat(str(at))
        if then.tzinfo is None:
            then = then.replace(tzinfo=timezone.utc)
        return (_aware(now) - then).total_seconds()
    except (TypeError, ValueError):
        return float("inf")


def _when(at) -> datetime | None:
    try:
        then = datetime.fromisoformat(str(at))
    except (TypeError, ValueError):
        return None
    return then if then.tzinfo else then.replace(tzinfo=timezone.utc)


def _joined(lines) -> datetime | None:
    """When an inbox first carried mail: its earliest parseable `at`; None while empty."""
    times = [t for t in (_when(m.get("at")) for m in lines or ()) if t]
    return min(times) if times else None


def _stuck(view: dict, now: datetime, stall_s: float,
           max_age_s: float = mailbox_relay.STUCK_MAX_AGE_S) -> list[str]:
    """A reason per outbox line no recipient inbox carries, stall_s..max_age_s old.

    `all` fans to every known name but the sender, and only to inboxes that already
    carried mail when it was sent, so a later joiner never owes older `all` mail;
    undeclared names are dead letters. Older than max_age_s is history, not a wedge
    (it also retires pre-`mid` lines no inbox will ever carry). A line whose age is
    unknown (`at` missing or unparseable) is never history: it stays flagged."""
    reasons = []
    inboxes = view.get("inbox") or {}
    known = set(view.get("known") or ()) | set(inboxes)
    for sender, lines in (view.get("outbox") or {}).items():
        for rec in lines:
            age = _age_s(rec.get("at"), now)
            known_age = math.isfinite(age)             # unknown age fails toward flagged
            if known_age and (age <= stall_s or age > max_age_s):
                continue
            fan = str(rec.get("to") or "") == "all"
            targets = known - {sender} if fan else {str(rec.get("to") or "")} & known
            sent = _when(rec.get("at"))
            if fan:                                    # not yet joined at send time: owes nothing
                targets = {t for t in targets
                           if sent is None or (j := _joined(inboxes.get(t))) is None
                           or j <= sent}
            missing = [t for t in sorted(targets)
                       if mailbox_relay.key_of(rec) not in
                       {mailbox_relay.key_of(m) for m in inboxes.get(t) or ()}]
            if missing:
                waited = f"{int(age // 60)}min" if known_age else "unknown age"
                reasons.append(f"{sender}->{rec.get('to') or ''} seq "
                               f"{rec.get('seq') or '?'} undelivered "
                               f"{waited} to {', '.join(missing[:3])}")
    return reasons


def observe(hub_health, relay_view, bridge_health, state, now,
            retention: Retention) -> Observation:
    """The verdict; observe is pure - recycle_request() is the only writer."""
    now = _aware(now)
    bridge = bridge_health or {}
    wedge = _stuck(relay_view or {}, now, retention.outbox_stall_s)
    failing = int(bridge.get("failing_rounds") or 0)
    refused = int(bridge.get("refused_last_round") or 0)
    last_ok = _age_s(bridge.get("last_ok"), now) if bridge else 0.0
    busy = float((hub_health or {}).get("ids_per_min") or 0) > 0
    ago = "never" if last_ok == float("inf") else f"{int(last_ok // 60)}min ago"
    if failing >= WEDGE_FAILING_ROUNDS:
        wedge.append(f"replicator failing_rounds={failing}")
    if last_ok > WEDGE_LAST_OK_MIN * 60 and busy:
        wedge.append(f"replicator last_ok {ago} while the hub reports traffic")
    soft = [r for r in (
        f"replicator failing_rounds={failing}"
        if 0 < failing < WEDGE_FAILING_ROUNDS else "",
        f"replicator refused_last_round={refused}"
        if refused > SOFT_REFUSED_LAST_ROUND else "",
        f"replicator last_ok {ago}"
        if last_ok > SOFT_LAST_OK_MIN * 60 else "") if r]
    verdict = "wedged" if wedge else ("degraded" if soft else "ok")
    return Observation(verdict, tuple(wedge + soft))


def recycle_request(observation: Observation, state: dict, now: datetime,
                    cooldown_s: int = RECYCLE_COOLDOWN_S) -> bool:
    """True when this call raised the request: wedged and outside cooldown.
    mailbox_recycle.run marks the flag `recycle_consumed_at` when it acts."""
    if observation.verdict != "wedged":
        return False
    box = state.setdefault("mailbox_manager", {})
    last = box.get("recycle_requested_at")
    if last and _age_s(last, now) < cooldown_s:
        return False
    box["recycle_requested_at"] = _aware(now).isoformat(timespec="seconds")
    return True


def served_path(store_path) -> Path:           # <state_dir>/mailbox-served.json
    return Path(store_path).parent / SERVED_FILE


def note_served(store_path, name: str, served: list[dict]) -> None:
    """Record the highest seq the hub served `name`; never fails a read."""
    try:
        top = max(int(m.get("id") or 0) for m in served) if name and served else 0
        data = mail_beat._load_json(served_path(store_path))
        if top and top > int(data.get(name) or 0):
            data[name] = top
            mail_beat._save_json(served_path(store_path), data)
    except (OSError, TypeError, ValueError):
        pass


def unread(messages, name: str, store_path) -> int:
    """Messages to `name` above the last-served seq - the hub approximation."""
    floor = int(mail_beat._load_json(served_path(store_path)).get(name) or 0)
    return sum(1 for m in messages if str(m.get("to") or "") == name
               and int(m.get("id") or 0) > floor)


def backlog(store_path, to: str, messages,
            retention: Retention | None = None) -> dict | None:
    """The send reply's `backlog` note for a named recipient, else None."""
    to = str(to or "")
    if not to or ":" in to or to == "all":
        return None
    r = retention or Retention()
    n = unread(messages, to, store_path)
    if n < r.unread_soft:
        return None
    warning = f"{to} already has {n} unread - this mail may sit unread"
    if n >= r.unread_hard:
        warning += "; compaction was requested"
        try:
            req = {"to": to, "unread": n,
                   "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
            mail_beat._save_json(Path(store_path).parent / JANITOR_REQUEST, req)
        except OSError:
            pass
    return {"to": to, "unread": n, "warning": warning}


def history_digests(store_path, now, retention: Retention | None = None) -> int:
    """The loop slot: mailbox-history/<name>.json per recipient over unread_soft."""
    from agentflow_loop import mailbox, mailbox_history
    msgs = mailbox.Store(store_path).messages() if store_path else []
    return sum(1 for n in {str(m.get("to") or "") for m in msgs}
               if unread(msgs, n, store_path) >= (retention or Retention()).unread_soft
               and mailbox_history.update(Path(store_path).parent, n, msgs, now))


def collect_view(branch, known=()) -> dict:
    """observe()'s relay view: every relay/<agent>.outbox|inbox.jsonl on the
    branch parsed read-only (register lines skipped), plus `known` names."""
    view = {"outbox": {}, "inbox": {}, "known": set(known)}
    tip = branch.fetch()
    for path in branch.files(tip=tip):
        base = path.rsplit("/", 1)[-1]
        for suffix, slot in ((".outbox.jsonl", "outbox"),
                             (".inbox.jsonl", "inbox")):
            if base.endswith(suffix) and len(base) > len(suffix):
                view[slot][base[:-len(suffix)]] = [
                    r for r in branch.lines(path, tip)
                    if not r.get(mailbox_relay.REGISTER)]
    view["known"] |= set(view["inbox"])
    return view


def doctor_line(observation: Observation) -> tuple[bool, str]:
    """doctor's row text, ok-flagged only on the ok verdict."""
    tail = f" ({'; '.join(observation.reasons)})" if observation.reasons else ""
    return observation.verdict == "ok", \
        f"mailbox manager: {observation.verdict}{tail}"


def verdict_row(hub_health: dict, view: dict, state_dir, block: dict):
    """observe() now over this install's bridge health file, doctor-rendered."""
    bridge = mail_beat._load_json(Path(state_dir) / mail_beat.HEALTH_FILE) \
        if state_dir else {}
    return doctor_line(observe(hub_health, view, bridge, {},
                               datetime.now(timezone.utc), retention_of(block)))
