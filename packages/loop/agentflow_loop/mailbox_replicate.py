"""The replicator: each install's hub <-> the relay branch, both ways, by global id.

Split out of mailbox_relay when that file crossed the architecture ratchet's 600-line cap
- the relay transport (Branch, relay_send/relay_read, the merged read path) stays in
mailbox_relay; the hub side of the async-hub design lives here: `replicate_once` runs one
sync round (relay lines the hub lacks are admitted verbatim, hub lines the relay lacks are
published to `relay/hub-<install>.jsonl` and the recipients' inbox files), `replicate_loop`
runs it every minute forever, and `HttpHub` adapts a remote hub's HTTP API to the same
shape a Store has. `agentflow mailbox serve` embeds the loop; `agentflow mailbox
replicate` (alias `bridge`) runs it against a configured or local-store hub. The old
`mr.replicate_once` names keep working through the lazy re-export at the bottom of
mailbox_relay.py.
"""

from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path

from . import mailbox_retry, mailbox_stats
from .mailbox import MAX_KEEP
from .mailbox_mid import deterministic_mid
from .mailbox_relay import (REGISTER, Branch, _recipients, hub_log_path, inbox_path,
                            key_of, parse, with_sender)
from .mailbox_window import effective_floor, in_window

log = logging.getLogger(__name__)


def _load_refused(path: Path | None) -> set[str]:
    """Dedup keys the hub permanently refused on a previous round, when `refused_file`
    is configured. A 429 is never recorded - the window heals and the line retries."""
    try:
        return set(json.loads(Path(path).read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError):
        return set()


def _save_refused(path: Path, keys: set) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(str(path) + ".tmp")
    tmp.write_text(json.dumps(sorted(keys)), encoding="utf-8")
    os.replace(tmp, path)


def _rate_limited(exc: Exception) -> bool:
    from .mailbox import RateLimited
    return isinstance(exc, RateLimited) or "refused (429)" in str(exc)


def _keys_of(m: dict) -> set[str]:
    """Every key a hub message may be known by: its own, plus the legacy content hash a
    no-mid relay line carried before the hub minted it a mid. Without the second, the
    stored copy of a legacy line never matches the relay's key and is re-admitted (and
    re-published) every round. The deterministic mid is the third: a relay copy of a
    legacy line still matches when the hub holds it only under its `-legacy` mid."""
    return {key_of(m), key_of({k: m.get(k) for k in ("at", "from", "to", "text")}),
            deterministic_mid(m)}


def replicate_once(hub, branch: Branch, *, extra=(), repo: Path | None = None,
                   refused_file: Path | None = None) -> dict:
    """One round for this install's hub against the relay branch:

    1. relay -> hub: every message the branch carries that the hub does not (by dedup key)
       is admitted - validated and routed like a send, its mid/at/sig kept verbatim. A
       refusal is logged and skipped, never wedged: the rest of the round still flows.
       Permanent refusals (bad address, unknown actor) are remembered in `refused_file`
       so they are not retried forever; a 429 is just the rate window and does retry.
    2. hub -> relay: every message the hub accepted that the branch does not carry is
       appended to this install's hub log (relay/hub-<install>.jsonl) and to each
       recipient's inbox file, all in one commit.

    `hub` is anything with messages()/admit()/members() - a Store for the embedded
    replicator, an HttpHub for `mailbox replicate` talking to a hub over HTTP. `extra` is
    `[mailbox] relay_agents`; `repo` the checkout whose docs/identity/*.actors the hub
    checks bare names against. Idempotent: a second run publishes and ingests nothing."""
    tip = branch.fetch()
    seen_keys: set[str] = set()
    file_keys: dict[str, set[str]] = {}
    incoming: dict[str, dict] = {}
    known = {str(a) for a in extra if a}
    for path in branch.files(tip=tip):
        recs = parse(branch.read(path, tip))
        file_keys[path] = {key_of(r) for r in recs if not r.get(REGISTER)}
        base = path.rsplit("/", 1)[-1]
        for suffix in (".inbox.jsonl", ".outbox.jsonl"):
            if base.endswith(suffix) and len(base) > len(suffix):
                known.add(base[: -len(suffix)])
        for r in recs:
            if r.get(REGISTER):
                continue
            r = with_sender(path, r)             # a pre-mid outbox line named no sender
            key = key_of(r)
            seen_keys.add(key)
            incoming.setdefault(key, r)
    refused = _load_refused(refused_file)
    attempts = mailbox_retry.Attempts(
        refused_file.with_name(mailbox_retry.FILE) if refused_file else None)
    hub_msgs = hub.messages()
    have = set().union(*(_keys_of(m) for m in hub_msgs))
    # The window is a window only once the store filled it: a hub still under its
    # `keep` trimmed nothing, so its oldest `at` cannot excuse skipping mail.
    keep = getattr(hub, "keep", MAX_KEEP)
    # ...and the window is bounded by count too: the hub holds `keep` records by position,
    # so nothing older than the keep-th newest relay record can stay, however old its
    # oldest `at` is (the relay's in-window surplus otherwise rotated forever).
    floor = effective_floor(hub_msgs, incoming.values(), keep)
    now = datetime.now(timezone.utc)
    ingested = skipped = admitted_old = 0
    for key in sorted(incoming):
        if key in have or key in refused:
            continue
        if not in_window(incoming[key], floor):
            # Older than the hub's oldest kept `at`: the store trimmed it long ago, and
            # re-admitting only evicts newer mail under a fresh id each round. Remember
            # it in the same refused-file so every later round skips it without a call.
            refused.add(key)
            continue
        try:
            _msg, is_new = hub.admit(incoming[key], repo=repo)
            ingested += 1 if is_new else 0
            if is_new and mailbox_stats.looks_admitted_old(incoming[key], now):
                admitted_old += 1            # re-admission signature: at trails its mid
        except Exception as exc:                                   # noqa: BLE001
            # The hub's verdict on this one record - a bad address, its own rate limit.
            # It is skipped so one bad line never wedges the round; the bridge's old
            # cursor stalled both directions for 45 minutes on exactly this (2026-09-24).
            log.warning("replicate: %s refused by the hub, skipped - %s", key, exc)
            skipped += 1
            if _rate_limited(exc):
                if isinstance(hub, HttpHub) and attempts.bump(key) >= mailbox_retry.RETRIES:
                    refused.add(key)     # a remote 429, retried RETRIES rounds: permanent
            elif refused_file is not None:
                refused.add(key)
    if refused_file is not None:
        _save_refused(refused_file, refused)
    attempts.save()
    try:
        members = hub.members()
    except Exception:                                              # noqa: BLE001
        members = {}
    known |= set(members)
    hub_msgs = hub.messages()
    hub_log = hub_log_path(getattr(hub, "install", "") or "unknown")
    writes: dict[str, list[dict]] = {}
    published = 0
    for m in hub_msgs:
        key = key_of(m)
        if seen_keys & _keys_of(m):
            continue
        for path in [hub_log] + [inbox_path(n)
                                 for n in _recipients(str(m.get("to") or ""), known, members)]:
            if key in file_keys.get(path, ()):
                continue
            file_keys.setdefault(path, set()).add(key)
            writes.setdefault(path, []).append(dict(m))
        published += 1
    if writes:
        branch.append_many(writes, "relay: replicate "
                             f"{published} message(s) from {getattr(hub, 'install', 'hub')}")
    return {"ingested": ingested, "published": published, "skipped": skipped,
            "refused": len(refused), "admitted_old": admitted_old}


class HttpHub:
    """A remote hub seen by a replicator: messages() = GET /log, admit() = POST /send with
    the relayed fields kept verbatim, members() = GET /members. `install` names the hub
    log it publishes to."""

    def __init__(self, hubs, token: str, install: str = ""):
        self.hubs, self.token, self.install = hubs, token, install

    def messages(self) -> list[dict]:
        from directive_queue_mcp import mailbox_client
        answer, _ = mailbox_client.request(self.hubs, self.token, "GET", "/log",
                                           skip_dead=False)
        return answer["messages"]

    def members(self) -> dict:
        from directive_queue_mcp import mailbox_client
        answer, _ = mailbox_client.request(self.hubs, self.token, "GET", "/members",
                                           skip_dead=False)
        return answer["members"]

    def admit(self, rec: dict, *, repo: Path | None = None) -> tuple[dict, bool]:
        from directive_queue_mcp import mailbox_client
        body = {"from": str(rec.get("from") or ""), "to": str(rec.get("to") or ""),
                "text": str(rec.get("text") or "")}
        # `overflow` rides too: dropping it would store a head-only copy whose
        # message hides the real ref a read-overflow could still reach.
        for name in ("from_agent", "work_id", "at", "sig", "sigkey", "kind",
                     "mid", "topic", "overflow"):
            if rec.get(name):
                body[name] = rec[name]
        answer, _ = mailbox_client.request(self.hubs, self.token, "POST", "/send",
                                           body, skip_dead=False)
        return {"id": answer["id"]}, True


def replicate_loop(hub, branch: Branch, state_dir: Path, *, every: int = 60,
                   extra=(), repo: Path | None = None, sink=None) -> None:
    """replicate_once every `every` seconds, forever, writing the round's health for
    `agentflow doctor` (mail_beat.record_round) - the task `install-task mailbox` keeps
    alive on every install whose [mailbox] serve_bind says it hosts a hub."""
    from agentflow_loop import mail_beat, mailbox_replog
    sink = sink or mailbox_replog.make_sink(state_dir)
    refused_file = Path(state_dir) / "mailbox-relay-refused.json"
    rounds = 0
    while True:
        rounds += 1
        try:
            got = replicate_once(hub, branch, extra=extra, repo=repo,
                                 refused_file=refused_file)
            mail_beat.record_round(state_dir, refused=int(got.get("skipped") or 0))
            if (got["ingested"] or got["published"] or got["skipped"]
                    or got.get("admitted_old") or rounds % 10 == 0):
                sink(f"replicate: {got['ingested']} in, {got['published']} out, "
                     f"{got['skipped']} skipped, "
                     f"admitted_old={got.get('admitted_old', 0)}")
        except Exception as exc:                                   # noqa: BLE001
            mail_beat.record_round(state_dir, error=str(exc)[:300])
            sink(f"replicate: {exc}")              # keep going; the next round retries
        time.sleep(every)
