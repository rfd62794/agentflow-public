"""Fold routine mail into one digest line (Mail_Digest_Fold_Directive).

Measured 2026-10-06 over a week of hub records: 699 of 901 messages were `fyi`.
`beat._new_mail` turned every unread message into a `Judgment("new_mail", ...)`,
and a non-empty needs_judgment[] is what wakes a model beat - so each
acknowledgement and status note cost a full-context turn whose whole
contribution was to read it and move on.

The fold is an allow-list, not a noise filter: a record folds only when its kind
is explicitly `fyi` or `ack` (a missing or empty kind always keeps - the text is
never trusted to stand in for it), its sender is known (the install's own
mailbox names plus [beat] known_senders), its text carries no `?`, and its
signature did not fail. request/hold/verdict/handoff never fold - those four are
exactly the mail a person or model has to answer.

One structural fact shapes the write side: the mailbox read cursor is a
high-water mark, so it may move only across a *contiguous prefix* of foldable
messages per recipient. Foldable mail sitting behind a kept message is
remembered in <state_dir>/mail-folded.json ("folded": {recipient: [keys]}) and
hidden on later beats; that key set is pruned of keys the cursor has since
passed each time the file is written.

Nothing disappears silently: before any cursor moves, EVERY folded message is
appended in full (id, key, sender, kind, text, ts) to the file's bounded
"records" list, and the digest line names the file and the count. If that write
fails the cursor does not move and the unfolded mail is returned. A recipient
whose unread count exceeds the records the peek kept (its 50-record cap) is
never folded or advanced: the unseen remainder stays visible.

All behaviour sits under [beat]: `mail_fold` (default false) gates the seam,
`mail_fold_dry_run` (default true) counts and logs what would fold while leaving
the judgments byte-identical to today.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

#: kinds that never fold, whatever the text looks like: a request, hold or
#: verdict is exactly the mail someone has to answer, and a hold can mean stop.
NEVER_FOLD = frozenset({"request", "hold", "verdict", "handoff"})

#: the only kinds that may fold; a missing or empty kind is not among them.
FOLDABLE = frozenset({"fyi", "ack"})

#: full records kept in mail-folded.json; the oldest rotate out past this.
MAX_RECORDS = 500

#: The folded-keys file under the install state dir: {"<recipient>": [keys]}.
FOLDED_FILE = "mail-folded.json"

#: The digest line names at most this many senders.
DIGEST_SENDERS = 5


@dataclass(frozen=True)
class Plan:
    """plan()'s verdict over one unread-mail list."""
    folded: tuple          # records classified "fold", input order
    kept: tuple            # records classified "keep", input order
    prefix: dict           # recipient -> contiguous foldable prefix length
    folded_keys: dict      # recipient -> keys folded behind a kept message
    line: str              # the digest line, "" when nothing folds


def classify(rec: dict, known_senders) -> str:
    """"fold" | "keep" for one peeked record - pure over the record dict."""
    kind = str(rec.get("kind") or "").strip().lower()
    if kind in NEVER_FOLD or kind not in FOLDABLE:
        return "keep"
    text = str(rec.get("text") or "")
    sender = str(rec.get("from") or "").strip()
    if not sender or sender not in set(known_senders):
        return "keep"
    if "?" in text or rec.get("verified") is False:
        return "keep"
    return "fold"


def plan(records, known_senders) -> Plan:
    """Fold the unread list: verdicts, the per-recipient contiguous prefix the
    cursor may move across, the keys folded behind a kept message, and the one
    digest line. Records with no recipient keep their verdict but take no part
    in the prefix - there is no cursor to move for them."""
    known = [str(s) for s in known_senders]
    folded, kept, streams = [], [], {}
    for rec in records:
        verdict = classify(rec, known)
        (folded if verdict == "fold" else kept).append(rec)
        name = str(rec.get("to_name") or "")
        if name:
            streams.setdefault(name, []).append((rec, verdict))
    prefix, folded_keys = {}, {}
    for name, stream in streams.items():
        n = 0
        for _rec, verdict in stream:
            if verdict != "fold":
                break
            n += 1
        prefix[name] = n
        keys = [token for rec, verdict in stream[n:]
                for token in [_key(rec)]
                if token and verdict == "fold"]
        if keys:
            folded_keys[name] = keys
    return Plan(tuple(folded), tuple(kept), prefix, folded_keys, _digest(folded))


def apply(settings, records, fresh: dict) -> tuple[list, dict]:
    """The beat._new_mail seam. Returns (records, fresh); with [beat] mail_fold
    off the inputs come back unchanged - no read happens twice, no file is
    created. The digest line is logged, never returned: it is informational and
    must not by itself make needs_judgment[] non-empty."""
    beat_cfg = getattr(settings, "beat", None) or {}
    if not isinstance(beat_cfg, dict) or not beat_cfg.get("mail_fold"):
        return list(records), dict(fresh)
    from agentflow_loop import tick
    state_dir = Path(settings.state_dir)
    remembered, stored = _load_folded(state_dir)
    visible = [rec for rec in records if not _hidden(rec, remembered)]
    # A recipient with more unread than records held lost its oldest records to
    # the peek's cap: the cursor cannot safely pass anything it did not see.
    held = {}
    for rec in records:
        name = str(rec.get("to_name") or "")
        held[name] = held.get(name, 0) + 1
    capped = {name for name, n in fresh.items() if n > held.get(name, 0)}
    planned = [rec for rec in visible if str(rec.get("to_name") or "") not in capped]
    p = plan(planned, _known_senders(settings, beat_cfg))
    kept_ids = {id(rec) for rec in p.kept}
    kept = [rec for rec in visible
            if id(rec) in kept_ids or str(rec.get("to_name") or "") in capped]
    if beat_cfg.get("mail_fold_dry_run", True):
        if p.folded:
            tick._log(settings, p.line)
        tick._log(settings, f"mail fold would hide {len(p.folded)}, keep {len(p.kept)}")
        return list(records), dict(fresh)
    if not p.folded:
        if remembered:                       # nothing new to save: just prune the key set
            try:
                _record_folded(state_dir, remembered, stored, p)
            except Exception:                                           # noqa: BLE001
                pass
        return kept, dict(fresh)
    try:
        # Persist first: the cursor moves only once every folded message is on disk.
        _record_folded(state_dir, remembered, stored, p)
        _advance(p, planned)
    except Exception as exc:                                            # noqa: BLE001
        tick._log(settings, f"mail fold not applied, keeping all mail: {str(exc)[:200]}")
        return list(records), dict(fresh)
    tick._log(settings, f"{p.line}; {len(p.folded)} full record(s) saved in "
                        f"{_folded_file(state_dir)}")
    kept_names = {str(rec.get("to_name") or "") for rec in kept}
    seen_names = {str(rec.get("to_name") or "") for rec in records}
    fresh_out = {name: n for name, n in fresh.items()
                 if name in kept_names or name not in seen_names}
    return kept, fresh_out


def _known_senders(settings, beat_cfg: dict) -> list:
    """The fold's allow-list: this install's own mailbox names ([mailbox] watch,
    else its agent's name) plus the configured [beat] known_senders."""
    from agentflow_loop import mail_beat
    extra = beat_cfg.get("known_senders") or []
    if isinstance(extra, str):
        extra = [extra]
    return sorted({*mail_beat.names(mail_beat._block(settings)),
                   *(str(s) for s in extra)})


def _key(rec: dict) -> str:
    """A record's identity in the folded-keys set: its global id (mid), else its
    seq id namespaced so the two never collide."""
    key = str(rec.get("key") or "")
    if key:
        return key
    try:
        seq = int(rec.get("id") or 0)
    except (TypeError, ValueError):
        return ""
    return f"#{seq}" if seq else ""


def _seq(rec: dict) -> int:
    try:
        return int(rec.get("id") or 0)
    except (TypeError, ValueError):
        return 0


def _digest(folded) -> str:
    """`mail: folded N fyi/ack (senders: a x3, b x2)` - "" when nothing folded."""
    if not folded:
        return ""
    counts = {}
    for rec in folded:
        sender = str(rec.get("from") or "?")
        counts[sender] = counts.get(sender, 0) + 1
    top = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:DIGEST_SENDERS]
    return (f"mail: folded {len(folded)} fyi/ack "
            f"(senders: {', '.join(f'{name} x{n}' for name, n in top)})")


def _hidden(rec: dict, remembered: dict) -> bool:
    """A record a previous live fold already counted: hidden again this beat."""
    token = _key(rec)
    return bool(token) and token in remembered.get(str(rec.get("to_name") or ""), ())


def _folded_file(state_dir) -> Path:
    return Path(state_dir) / FOLDED_FILE


def _load_folded(state_dir) -> tuple[dict, list]:
    """(hidden keys {recipient: [keys]}, stored full records) from the file."""
    from agentflow_loop import mail_beat
    data = mail_beat._load_json(_folded_file(state_dir))
    keys = data.get("folded")
    records = data.get("records")
    hidden = {str(name): [str(k) for k in ks] for name, ks in keys.items()
              if isinstance(ks, list)} if isinstance(keys, dict) else {}
    return hidden, [r for r in records if isinstance(r, dict)]         if isinstance(records, list) else []


def _at_or_below(token: str, seq: int, key: str) -> bool:
    """Pruned once the cursor has passed it: a mid at/below the key floor, or a
    seq id at/below the seq floor."""
    if token.startswith("#"):
        try:
            return int(token[1:]) <= seq
        except ValueError:
            return True
    return bool(token) and bool(key) and token <= key


def _advance(p: Plan, records) -> None:
    """Move each recipient's shared read cursor across its contiguous foldable
    prefix only - never past a kept message."""
    from directive_queue_mcp import mailbox_client
    by_name = {}
    for rec in records:
        by_name.setdefault(str(rec.get("to_name") or ""), []).append(rec)
    for name, n in p.prefix.items():
        if not name or not n:
            continue
        cursor_name = mailbox_client.Settings(agent=name).cursor_name
        seq, key = mailbox_client.load_cursor(cursor_name)
        for rec in by_name.get(name, ())[:n]:
            rec_key = str(rec.get("key") or "")
            if rec_key:
                key = max(key, rec_key)
            else:
                seq = max(seq, _seq(rec))
        mailbox_client.save_cursor(cursor_name, (seq, key))


def _record_folded(state_dir, remembered: dict, stored: list, p: Plan) -> None:
    """Write the file BEFORE any cursor moves (raises on failure): every folded
    message appended in full to the bounded "records" list, plus the folded-behind
    keys merged into "folded" and pruned of keys the cursor has already passed.
    Written atomically the way mail_beat._save_json writes."""
    from agentflow_loop import mail_beat
    from directive_queue_mcp import mailbox_client
    merged = {name: list(keys) for name, keys in remembered.items()}
    for name, keys in p.folded_keys.items():
        merged[name] = merged.get(name, []) + [k for k in keys
                                               if k not in merged.get(name, ())]
    pruned = {}
    for name, keys in merged.items():
        cursor_name = mailbox_client.Settings(agent=name).cursor_name
        seq, key = mailbox_client.load_cursor(cursor_name)
        live = [k for k in dict.fromkeys(keys) if not _at_or_below(k, seq, key)]
        if live:
            pruned[name] = live
    have = {(str(r.get("to_name") or ""), _key(r)) for r in stored}
    records = list(stored)
    for rec in p.folded:
        ident = (str(rec.get("to_name") or ""), _key(rec))
        if ident in have and ident[1]:
            continue
        have.add(ident)
        records.append({"id": rec.get("id"), "key": rec.get("key") or "",
                        "to_name": rec.get("to_name") or "",
                        "from": rec.get("from") or "", "kind": rec.get("kind") or "",
                        "text": rec.get("text") or "",
                        "ts": rec.get("at") or rec.get("ts") or "",
                        "verified": rec.get("verified")})
    mail_beat._save_json(_folded_file(state_dir),
                         {"folded": pruned, "records": records[-MAX_RECORDS:]})
