"""Shared agent threads: one device, many agents, one readable thread.

v1 of Shared_Agent_Threads_Directive (2026-11-17): the Tower runs several
agents at once - the two overseers, dispatched runs, the tick - and their only
shared context was async mail, queue status logs and docs/notes. Mail is
polite but heavyweight for in-flight coordination ("I'm mid-verify on X, hold
dispatch on Y"); notes are durable but not conversational. A thread is the
cheap middle: a named, append-only JSONL file under
``<state_dir>/threads/<name>.jsonl`` that any local agent can post a short
entry to and any local agent can read.

An entry is ``{seq, ts, actor, kind, text, refs}`` - ``refs`` carries the
structured pointers (repo, directive file, PR number, branch, sha) so a peer
can act on an entry without parsing its prose. ``seq`` is the cursor
``--since`` reads against.

The bounds are deliberate, in the directive's own words: no cross-install
relay in v1 (per-install file access is the whole transport), no threading
UI, no chat adapters, and threads never drive queue writes - they are
advisory context, and mail stays the surface for decisions and answers. It
also means the concurrency story is "small appends under a file lock": posts
are serialised so a seq is never reused, and a reader that misses an
interleaved post sees it on the next read.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path

from agentflow_loop import os_file_lock

LOCK_WAIT_S = 10.0

KINDS = ("note", "breadcrumb", "hold", "status")

# The keys `refs` may carry (Shared_Agent_Threads_Directive §Scope.2): the
# structured pointers a peer needs to act on an entry without parsing prose.
REF_KEYS = ("repo", "directive", "pr", "branch", "sha")

MAX_NAME = 64
MAX_ACTOR = 80
MAX_TEXT = 4000
MAX_REF_VALUE = 200

# [a-z0-9_-] only, first char alphanumeric: the name IS the filename, so no
# separators, no dots (a trailing dot is not a Windows filename) and no case
# ("Smoke"/"smoke" are one file on Windows - refuse rather than merge them).
_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}\Z")

# Windows device names stay reserved with an extension: con.jsonl still
# opens CON. A refused name costs less than a file that cannot be written.
_RESERVED = {"con", "prn", "aux", "nul"} | {f"com{i}" for i in range(1, 10)} \
            | {f"lpt{i}" for i in range(1, 10)}

# The beat-report seam's own read cursor, per thread name -> last seq it
# reported. It lives beside the JSONL files but never matches the *.jsonl
# glob, and it is the BEAT's cursor - consuming it is the design (each beat
# reports what is new since the last beat), not the cursor-stealing the mail
# read is careful to avoid.
_BEAT_SEEN = ".beat-seen.json"


class ThreadError(Exception):
    """A refused name, actor, kind, text or ref - the CLI prints it, exit 2."""


def threads_dir(state_dir: Path | str) -> Path:
    return Path(state_dir) / "threads"


def _file(state_dir: Path | str, name: str) -> Path:
    return threads_dir(state_dir) / f"{name}.jsonl"


def check_name(name: str) -> str:
    """The thread name, or a ThreadError naming what is wrong with it."""
    name = (name or "").strip()
    if not name:
        raise ThreadError("thread name is empty")
    if len(name) > MAX_NAME:
        raise ThreadError(f"thread name is over {MAX_NAME} chars: {name!r}")
    if not _NAME_RE.match(name):
        raise ThreadError(
            f"thread name must be [a-z0-9_-], first char a letter or digit: {name!r}")
    if name in _RESERVED:
        raise ThreadError(f"thread name is a reserved device name: {name!r}")
    return name


def _check_actor(actor: str) -> str:
    actor = (actor or "").strip()
    if not actor:
        raise ThreadError("actor is empty (pass --as or set DQ_ACTOR/AGENTFLOW_AGENT)")
    if len(actor) > MAX_ACTOR or any(c.isspace() for c in actor):
        raise ThreadError(f"actor must be one token, <={MAX_ACTOR} chars: {actor!r}")
    return actor


def _check_text(text: str) -> str:
    text = (text or "").strip()
    if not text:
        raise ThreadError("entry text is empty")
    if len(text) > MAX_TEXT:
        raise ThreadError(f"entry text is over {MAX_TEXT} chars ({len(text)})")
    return text


def parse_refs(pairs) -> dict:
    """`--ref k=v` occurrences -> the entry's refs dict.

    Keys are the fixed REF_KEYS set - a typo'd key is refused rather than
    silently landing where no reader looks for it. `pr` coerces to int so a
    peer can compare PR numbers numerically.
    """
    refs: dict = {}
    for pair in pairs or []:
        key, sep, value = str(pair).partition("=")
        key, value = key.strip(), value.strip()
        if not sep:
            raise ThreadError(f"--ref needs key=value: {pair!r}")
        if key not in REF_KEYS:
            raise ThreadError(f"ref key must be one of {', '.join(REF_KEYS)}: {key!r}")
        if not value or len(value) > MAX_REF_VALUE:
            raise ThreadError(f"ref value empty or over {MAX_REF_VALUE} chars: {pair!r}")
        refs[key] = int(value) if key == "pr" and value.isdigit() else value
    return refs


def _entries(path: Path) -> list[dict]:
    """Every well-formed entry in one thread file, in file order.

    A corrupt line is skipped, not fatal - the brief's rule applies here too:
    this is ambient context read on every beat, and one bad line must not take
    the rest of the thread down with it. A missing file is simply no entries.
    """
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return []
    out = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            out.append(entry)
    return out


def post(state_dir: Path | str, name: str, actor: str, text: str, *,
         kind: str = "note", refs: dict | None = None,
         now: datetime | None = None) -> dict:
    """Append one entry and return it. Refuses bad input with ThreadError."""
    name = check_name(name)
    actor = _check_actor(actor)
    text = _check_text(text)
    if kind not in KINDS:
        raise ThreadError(f"kind must be one of {', '.join(KINDS)}: {kind!r}")
    refs = dict(refs or {})
    bad = [k for k in refs if k not in REF_KEYS]
    if bad:
        raise ThreadError(f"ref key must be one of {', '.join(REF_KEYS)}: {bad[0]!r}")
    path = _file(state_dir, name)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Read-the-last-seq and append are one step under the cross-process lock the
    # other stores use (os_file_lock, sidecar <name>.jsonl.lock - outside *.jsonl),
    # so two overlapping posts never share a seq.
    try:
        with os_file_lock.held(path.with_name(path.name + ".lock"), LOCK_WAIT_S,
                               label="thread lock"):
            last = 0
            for entry in _entries(path):
                try:
                    last = max(last, int(entry.get("seq") or 0))
                except (TypeError, ValueError):
                    continue
            entry = {
                "seq": last + 1,
                "ts": (now or datetime.now().astimezone()).isoformat(timespec="seconds"),
                "actor": actor,
                "kind": kind,
                "text": text,
                "refs": refs,
            }
            with path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except os_file_lock.LockTimeout as exc:
        raise ThreadError(f"thread {name!r} is busy: {exc}") from exc
    return entry


def read(state_dir: Path | str, name: str, *,
         since: int | None = None, last: int | None = None) -> list[dict]:
    """A thread's entries, oldest first.

    `since` is the seq cursor: only entries with seq > since come back, so a
    reader tracks its own position and every entry travels exactly once per
    reader. `last` then bounds how much of what is left prints. A thread that
    does not exist yet reads as empty - open reads must not error on a thread
    nobody has posted to.
    """
    name = check_name(name)
    entries = _entries(_file(state_dir, name))
    if since is not None:
        entries = [e for e in entries
                   if isinstance(e.get("seq"), int) and e["seq"] > since]
    if last is not None and last >= 0:
        entries = entries[-last:] if last else []
    return entries


def list_threads(state_dir: Path | str) -> list[dict]:
    """One summary row per named thread, most recently active first."""
    out = []
    for path in sorted(threads_dir(state_dir).glob("*.jsonl")):
        entries = _entries(path)
        tail = entries[-1] if entries else {}
        out.append({
            "name": path.name[:-len(".jsonl")],
            "entries": len(entries),
            "last_ts": str(tail.get("ts") or ""),
            "last_actor": str(tail.get("actor") or ""),
        })
    out.sort(key=lambda row: (row["last_ts"], row["name"]), reverse=True)
    return out


def format_entry(entry: dict) -> str:
    """One entry as the read verb prints it: `[seq] ts actor (kind) text {refs}`."""
    refs = entry.get("refs") or {}
    tail = f" {json.dumps(refs, sort_keys=True, separators=(',', ':'))}" if refs else ""
    return (f"[{entry.get('seq', '?')}] {entry.get('ts', '?')} "
            f"{entry.get('actor', '?')} ({entry.get('kind', 'note')}) "
            f"{entry.get('text', '')}{tail}")


def beat_line(state_dir: Path | str) -> str | None:
    """The optional `threads:` line for beat-report, or None to print nothing.

    The cursor is the beat's own (<threads>/.beat-seen.json): each call reports
    the entries posted since the last call and then advances it, so "N unread"
    means "new since the last beat", exactly like beat-digest's own delta. No
    threads at all returns None - the line degrades to absent rather than
    reporting "threads: none" about a facility nobody used yet.
    """
    seen_path = threads_dir(state_dir) / _BEAT_SEEN
    try:
        seen = json.loads(seen_path.read_text(encoding="utf-8"))
        if not isinstance(seen, dict):
            seen = {}
    except (OSError, ValueError):
        seen = {}
    parts, new_seen, total = [], {}, 0
    for row in list_threads(state_dir):
        name = row["name"]
        entries = _entries(_file(state_dir, name))
        if not entries:
            continue
        try:
            prior = int(seen.get(name) or 0)
        except (TypeError, ValueError):
            prior = 0
        unread = sum(1 for e in entries
                     if isinstance(e.get("seq"), int) and e["seq"] > prior)
        new_seen[name] = max(e.get("seq") or 0 for e in entries)
        total += unread
        if unread:
            parts.append(f"{name}: {unread}")
    if not new_seen:
        return None                           # no thread yet: touch nothing on disk
    if new_seen != seen:
        try:
            seen_path.write_text(json.dumps(new_seen), encoding="utf-8")
        except OSError:
            pass                              # advisory: a failed cursor write is not a beat error
    if not total:
        return f"threads: none new ({len(new_seen)} named)"
    detail = f" ({', '.join(parts)})" if parts else ""
    return f"threads: {total} unread{detail}"
