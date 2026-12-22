"""The bookkeeping escalation dedupe store (Blocked_Row_Auto_Triage, then
Draft_Promotion_Sweep).

A Blocked row whose classified cause already rode a requeue is a repeat -
queue_bookkeeping's step (c) leaves it Blocked and mails the install's
overseer, once per cause per day. Step (d) rides the same store for its
per-repo gated-Draft digest, once per repo per day, under the key
``<repo>/<draft-sweep>@draft-gated``. The dedupe record is
``<state_dir>/bookkeeping-escalations.json``, a flat
``{"<repo>/<file>@<cause-key>": "YYYY-MM-DD"}`` map written atomically (temp
file + os.replace, the mailbox cursor's discipline - the same split
conflict_mail_state.py made when its state logic outgrew the caller). An
absent, unreadable or corrupt store reads as "not yet mailed" - a corrupt
file costs one extra mail, never an exception. Fail-soft throughout: the
mail is the signal, and nothing here moves the row.
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import date, datetime
from pathlib import Path

from directive_queue_mcp import config as queue_config

FILE = "bookkeeping-escalations.json"

#: How long a mailed-day entry is kept. The map would otherwise grow by one
#: row per dead cause forever; a day older than this can never equal today
#: anyway, so pruning changes nothing but the file's size.
RETAIN_DAYS = 30


def _path(settings) -> Path | None:
    state_dir = getattr(settings, "state_dir", None)
    return Path(state_dir) / FILE if state_dir else None


def _load(path, now=None) -> dict:
    """The mailed-days map; anything unreadable reads as "not yet mailed".
    Entries older than RETAIN_DAYS (or with an unparseable day) are dropped
    so the store stays bounded. Age is measured against the caller's `now`
    (the same clock the dedupe compares with), not the wall clock - pruning
    by wall clock dropped a same-day entry whenever `now` lagged real time
    by more than RETAIN_DAYS, so the repeat mailed twice."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    today = (now or datetime.now()).date()
    sent = {}
    for dedupe, day in data.items():
        try:
            age = (today - date.fromisoformat(str(day))).days
        except ValueError:
            continue                                # unparseable stamp: drop it
        if age <= RETAIN_DAYS:
            sent[dedupe] = day
    return sent


def _save(path: Path, sent: dict) -> None:
    """Atomic temp-file-and-replace, the mailbox cursor's discipline."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.stem + ".",
                              suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(sent))
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def send_once(settings, seams, repo: str, file: str, cause: str, key: str,
              now, log) -> None:
    """Mail the install's overseer about a repeat - once per cause per day.

    The row stays Blocked either way; the mail is the signal. A send failure
    is logged and not recorded so the next tick retries; a store failure is
    a log line - worst case is one extra mail, never silence."""
    path = _path(settings)
    if path is None:
        # No state_dir means no dedupe store: every tick mails again. Loud,
        # not silent - an install without state_dir should see why.
        log(f"bookkeeping (c) repeat {repo}/{file}: no state_dir - "
            "escalation mail is not deduped")
    sent = _load(path, now) if path is not None else {}
    dedupe = f"{repo}/{file}@{key}"
    today = (now or datetime.now()).date().isoformat()
    if sent.get(dedupe) == today:
        return
    send = getattr(seams, "send_mail", None)
    if send is None:
        log(f"bookkeeping (c) repeat: {repo}/{file}: no send_mail seam - "
            "not mailed")
        return
    try:
        send(queue_config.human_actor("devin") + "-overseer",
             f"bookkeeping (c) repeat: {repo}/{file} blocked again on "
             f"({cause}); its requeue is spent - the row stays Blocked")
    except Exception as exc:                                        # noqa: BLE001
        log(f"bookkeeping (c) repeat mail failed: {repo}/{file}: {exc}")
        return
    sent[dedupe] = today
    if path is None:
        return
    try:
        _save(path, sent)
    except OSError as exc:
        log(f"bookkeeping (c) escalation store failed: {exc}")


#: The (d) digest's dedupe key: one row in the store per repo - the "file"
#: slot is the sweep itself, so the key reads `<repo>/<draft-sweep>` and can
#: never collide with a real `<repo>/<file>` entry.
DRAFT_KEY = "<draft-sweep>@draft-gated"


def send_draft_digest_once(settings, seams, repo: str, files, now,
                           log) -> None:
    """Mail the install's overseer the gated-Draft digest - once per repo
    per day (Draft_Promotion_Sweep: "N Drafts look ready but are gated -
    review?"). Same send-then-record discipline as send_once: a failed send
    is not recorded so the next pass retries; a store failure costs at most
    one extra mail."""
    path = _path(settings)
    if path is None:
        log(f"bookkeeping (d) gated drafts {repo}: no state_dir - "
            "digest mail is not deduped")
    sent = _load(path, now) if path is not None else {}
    dedupe = f"{repo}/{DRAFT_KEY}"
    today = (now or datetime.now()).date().isoformat()
    if sent.get(dedupe) == today:
        return
    send = getattr(seams, "send_mail", None)
    if send is None:
        log(f"bookkeeping (d) gated drafts: {repo}: no send_mail seam - "
            "not mailed")
        return
    rows = ", ".join(files)
    try:
        send(queue_config.human_actor("devin") + "-overseer",
             f"bookkeeping (d) draft sweep: {repo}: {len(files)} Draft(s) "
             f"look ready but are gated - review? Rows: {rows}")
    except Exception as exc:                                        # noqa: BLE001
        log(f"bookkeeping (d) draft digest mail failed: {repo}: {exc}")
        return
    sent[dedupe] = today
    if path is None:
        return
    try:
        _save(path, sent)
    except OSError as exc:
        log(f"bookkeeping (d) escalation store failed: {exc}")
