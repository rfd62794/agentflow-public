"""Mail as a standard beat step: no agent has to remember to poll (laptop relay #57).

On 2026-09-24 mail sat unread for 45 minutes twice over: once because a cloud watch
lapsed, once because the laptop's bridge wedged on a refused line and nobody could see it.
Robert: "a 5 minute mailbox check, which may need to become a shared agent standard".

So the flow level (every 3-5 minutes on every install) peeks at the mailbox for this
install's names (`[mailbox] watch`, else AGENTFLOW_AGENT / DQ_ACTOR) and keeps what is
new in `<state_dir>/mail-new.jsonl`; the prompt hook (`agentflow news --hook`) shows each
session the mail its reader has not read yet, the way it shows origin/main changes.

A peek never moves the shared read cursor: `agentflow mailbox read` / `mailbox_read` still
mark mail read, and a peeked message stops being shown once they have. The beat keeps its
own cursor per name so each message is fetched once.

The bridge's health lives here too: `mailbox bridge --every N` writes a record per round
and `agentflow doctor` warns when rounds keep failing or the bridge stopped, since a
wedged bridge is otherwise invisible from every side.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

NEW_FILE = "mail-new.jsonl"
HEALTH_FILE = "mailbox-bridge-health.json"
KEEP = 50                       # peeked messages kept for the hook
TEXT_CHARS = 400
STALE_MINUTES = 10              # a bridge with no successful round this long is stuck
FAILING_ROUNDS = 3


def _block(settings) -> dict:
    from directive_queue_mcp import mailbox_client
    source = getattr(settings, "source", None)
    return mailbox_client.config_block({"AGENTFLOW_CONFIG": str(source)}) if source else {}


def names(block: dict, env: dict | None = None) -> list[str]:
    """The mailbox names this install reads: `[mailbox] watch`, else its agent's name."""
    env = os.environ if env is None else env
    watch = block.get("watch")
    if isinstance(watch, str):
        watch = [watch]
    if watch:
        return [str(w) for w in watch if str(w).strip()]
    own = env.get("AGENTFLOW_AGENT") or env.get("DQ_ACTOR") or ""
    return [own] if own and own != "unknown" else []


def _cursor_file(state_dir: Path, name: str) -> Path:
    safe = "".join(c for c in name if c.isalnum() or c in "-_")[:80] or "unknown"
    return Path(state_dir) / "mail-beat" / f"{safe}.json"


def _load_json(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, path)


def load_new(state_dir: Path) -> list[dict]:
    out = []
    try:
        text = (Path(state_dir) / NEW_FILE).read_text(encoding="utf-8")
    except OSError:
        return out
    for line in text.splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def _keep(state_dir: Path, recs: list[dict]) -> None:
    path = Path(state_dir) / NEW_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text("".join(json.dumps(r) + "\n" for r in recs[-KEEP:]), encoding="utf-8")
    os.replace(tmp, path)


def peek(settings, *, env: dict | None = None, read=None) -> dict:
    """One beat's look at the mailbox: {name: new message count} (or {"error": ...}).

    `read(s, block, since) -> (via, msgs, why)` defaults to mailbox_relay.read_any, which
    merges every answering hub and the relay inbox; an explicit `since` (a (seq, key)
    cursor pair) leaves the shared cursor where it is."""
    from directive_queue_mcp import mailbox_client
    env = dict(os.environ if env is None else env)
    block = _block(settings)
    who = names(block, env)
    if not block or not who:
        return {}
    if read is None:
        from agentflow_loop import mailbox_relay
        read = mailbox_relay.read_any
    state_dir = Path(settings.state_dir)
    kept = load_new(state_dir)
    out: dict = {}
    for name in who:
        env["AGENTFLOW_AGENT"] = name
        s = mailbox_client.settings(env, block=block)
        cursor = _cursor_file(state_dir, name)
        saved = mailbox_client.cursor_pair(_load_json(cursor).get("since"))
        shared = mailbox_client.load_cursor(s.cursor_name)
        since = (max(saved[0], shared[0]), max(saved[1], shared[1]))
        try:
            _via, msgs, _why = read(s, block, since)
        except Exception as exc:                                         # noqa: BLE001
            out[name] = {"error": str(exc)[:200]}
            continue
        fresh = [m for m in msgs if mailbox_client.is_new(m, since)]
        for m in fresh:
            kept.append({"to_name": name, "id": m.get("id") or m.get("mid"),
                         "key": mailbox_client.msg_key(m),
                         "from": m.get("from", ""), "to": m.get("to", ""),
                         "at": m.get("at", ""), "verified": m.get("verified"),
                         "kind": str(m.get("kind") or ""),
                         "text": str(m.get("text", ""))[:TEXT_CHARS]})
        if fresh:
            seq, key = mailbox_client.advance_cursor(since, fresh)
            _save_json(cursor, {"since": {"seq": seq, "key": key}})
        out[name] = len(fresh)
    if any(isinstance(v, int) and v for v in out.values()):
        _keep(state_dir, kept)
    return out


def new_since(s, block: dict, since, *, read=None) -> list[dict]:
    """New mail for `s.agent` past the cursor pair `since`, from every hub that answers AND
    the relay inbox (mailbox_relay.read_any, deduped by global id). An explicit `since`
    makes read_any neither adopt nor save a cursor, so a report or wake probe can never
    consume mail. A hub that is down while the relay answered is not an error - mail is
    async over the git relay; it raises MailboxError only when no road answered."""
    from directive_queue_mcp import mailbox_client
    if read is None:
        from agentflow_loop import mailbox_relay
        read = mailbox_relay.read_any
    roads: dict = {}
    _via, msgs, why = read(s, block, since, roads=roads)
    if not (roads.get("hub") or roads.get("relay")):
        raise mailbox_client.MailboxError(why or "no hub answered and the relay is off")
    return msgs


def unread(state_dir: Path, cursor=None) -> list[dict]:
    """Peeked mail its reader has not read yet (mid past the shared cursor's key floor, or
    - for pre-mid mail - its id past the seq floor)."""
    from directive_queue_mcp import mailbox_client
    cursor = cursor or (lambda name: mailbox_client.load_cursor(
        mailbox_client.Settings(agent=name).cursor_name))
    marks: dict[str, tuple[int, str]] = {}
    out = []
    for rec in load_new(state_dir):
        name = str(rec.get("to_name", ""))
        if name not in marks:
            marks[name] = mailbox_client.cursor_pair(cursor(name))
        seq, key = marks[name]
        rec_key = str(rec.get("key") or "")
        if rec_key and rec_key > key:
            out.append(rec)
        elif not rec_key and int(rec.get("id", 0)) > seq:
            out.append(rec)
    return out


def line(rec: dict) -> str:
    tag = {True: "signed", False: "BAD SIGNATURE"}.get(rec.get("verified"), "unsigned")
    text = " ".join(str(rec.get("text", "")).split())
    if len(text) > 160:
        text = text[:157] + "..."
    return (f"mail #{rec.get('id')} for {rec.get('to_name')} from {rec.get('from')} ({tag}, "
            f"unread - `agentflow mailbox read`): {text}")


# ---- the bridge's health ---------------------------------------------------------------------

def _now() -> datetime:
    return datetime.now(timezone.utc)


def record_round(state_dir: Path, error: str | None = None, refused: int = 0,
                 now: datetime | None = None) -> dict:
    """What `mailbox bridge --every N` did this round, for `agentflow doctor`."""
    path = Path(state_dir) / HEALTH_FILE
    health = _load_json(path)
    stamp = (now or _now()).isoformat(timespec="seconds")
    health["last_round"] = stamp
    if error:
        health["failing_rounds"] = int(health.get("failing_rounds") or 0) + 1
        health["last_error"] = error[:300]
    else:
        health["failing_rounds"] = 0
        health["last_ok"] = stamp
        health["last_error"] = ""            # a clean round clears the sticky error
    health["refused"] = int(health.get("refused") or 0) + int(refused or 0)
    health["refused_last_round"] = int(refused or 0)
    _save_json(path, health)
    return health


def _age_min(value, now: datetime) -> float | None:
    try:
        then = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    return (now - then).total_seconds() / 60


def bridge_check(state_dir: Path, now: datetime | None = None) -> list[tuple[bool, str]]:
    """Nothing on an install that never ran a bridge; else one line, a warn when stuck."""
    health = _load_json(Path(state_dir) / HEALTH_FILE)
    if not health:
        return []
    now = now or _now()
    last = health.get("refused_last_round")
    n = int(last if last is not None else health.get("refused") or 0)
    when = "last round" if last is not None else "by the hub and skipped"
    tail = f"; {n} line(s) refused {when}" if n else ""
    last_round = _age_min(health.get("last_round"), now)
    if last_round is None or last_round > STALE_MINUTES:
        return [(False, "mailbox bridge: no round for "
                        f"{'?' if last_round is None else int(last_round)} min - is "
                        "`agentflow mailbox bridge --every 60` running?" + tail)]
    failing = int(health.get("failing_rounds") or 0)
    last_ok = _age_min(health.get("last_ok"), now)
    if failing >= FAILING_ROUNDS or last_ok is None or last_ok > STALE_MINUTES:
        return [(False, f"mailbox bridge: {failing} round(s) failing, last success "
                        f"{'never' if last_ok is None else f'{int(last_ok)} min ago'} - "
                        f"{health.get('last_error', '')}{tail}")]
    return [(True, f"mailbox bridge: last round ok {int(last_ok)} min ago{tail}")]
