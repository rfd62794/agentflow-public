"""`agentflow wait <seconds> --until-change`: the overseer loop's pacer.

The `/overseer-loop` skill's last todo item runs this instead of sleeping, so one
interactive Devin session beats on real change instead of cycling on a timer and
burning the daily quota (Devin_Beat_Skill_Directive, 2026-09-25). Plain
`agentflow wait <seconds>` is untouched - it still wakes on an inbox trigger only.

`until_change` returns the FIRST of these, polling every 5 s (git every 60 s),
or None at the deadline:

- a trigger in the inbox (the existing wait's check);
- new mail for this actor: the hub's newest message id for the actor differs
  from the id saved in `<state_dir>/wait-mail-cursor.json` - the cursor is
  written only when the change is reported, so a `mailbox read` by the agent is
  never consumed by the wait. An unreachable hub counts as "no change", never
  an error;
- origin/main moved: `git ls-remote origin refs/heads/main` in the AgentFlow
  checkout differs from the value seen at start (a git failure counts as no
  change);
- a dispatch run died: a record in the dispatch runs.jsonl that was alive at
  start is no longer alive (`runner.record_alive` - the liveness helper the
  tick's runs view uses);
- the queue changed: the newest status-log timestamp across this repo's
  docs/directives/*.md differs from the start (cheap: mtimes first - a poll
  whose max directive mtime matches the last scan's skips the file reads).

Every probe is a member of `seams`, so tests never touch the network, git or
real files.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop.config import REPO_ROOT

POLL_S = 5
GIT_EVERY_S = 60
CURSOR_NAME = "wait-mail-cursor.json"
_STAMP_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2})")


def _remote_main() -> str | None:
    """origin/main's sha per `git ls-remote`; None on any git failure."""
    from agentflow_loop.pulse import _git
    code, out = _git(REPO_ROOT, "ls-remote", "origin", "refs/heads/main")
    return out.split()[0] if code == 0 and out.split() else None


def _mail_probe():
    """`mail_newest(since)`: the newest (seq, key) cursor for this actor across hubs and
    the relay, or `since` when nothing is newer. None when no road answers (every hub
    down and the relay off or failing) or this install has no mailbox identity - both
    are "no change", never an error. A down hub with a live relay still wakes on mail."""
    from agentflow_loop import mail_beat
    from directive_queue_mcp import mailbox_client
    block = mailbox_client.config_block()
    s = mailbox_client.settings(block=block)

    def newest_for(since):
        if s.problems or not s.agent:
            return None
        try:
            msgs = mail_beat.new_since(s, block, mailbox_client.cursor_pair(since))
        except Exception:                                                # noqa: BLE001
            return None
        return mailbox_client.advance_cursor(since, msgs)

    return newest_for


def _queue_stamp_probe(directives_dir: Path):
    """The newest status-log timestamp across docs/directives/*.md. Cheap first:
    a max-mtime that matches the last scan's means the stamp cannot have moved,
    so the files are not re-read."""
    seen = {"mtime": None, "stamp": ""}

    def stamp() -> str:
        try:
            files = list(directives_dir.rglob("*.md"))
            mtime = max((p.stat().st_mtime for p in files), default=0.0)
        except OSError:
            return seen["stamp"]
        if mtime == seen["mtime"]:
            return seen["stamp"]
        newest = ""
        for p in files:
            try:
                lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            for line in lines:
                if not line.startswith("- "):
                    continue
                m = _STAMP_RE.match(line[2:].strip())
                if m and m.group(1) > newest:
                    newest = m.group(1)
        seen["mtime"], seen["stamp"] = mtime, newest
        return newest

    return stamp


def default_seams(settings) -> SimpleNamespace:
    """The real probes; a test passes its own namespace and never waits on them."""
    from agentflow_loop import inbox

    def runs():
        from directive_queue_mcp import runner
        return runner.last_runs()

    def record_alive(record: dict) -> bool:
        from directive_queue_mcp import runner
        return runner.record_alive(record)

    return SimpleNamespace(
        pending=lambda: inbox.fresh_pending(settings.inbox),
        mail_newest=_mail_probe(),
        remote_main=_remote_main,
        runs=runs,
        record_alive=record_alive,
        queue_stamp=_queue_stamp_probe(REPO_ROOT / "docs" / "directives"),
        clock=time.monotonic,
        sleep=time.sleep,
    )


def _probe(fn, default=None):
    """One probe call; a probe that raises is "no change", never an error."""
    try:
        return fn()
    except Exception:                                                    # noqa: BLE001
        return default


def _read_cursor(path: Path):
    """The (seq, key) pair last reported by the mail probe - an int for a cursor file
    written before global ids, still understood by cursor_pair."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return (0, "")
    from directive_queue_mcp import mailbox_client
    return mailbox_client.cursor_pair(data.get("id") if isinstance(data, dict) else data)


def _write_cursor(path: Path, newest) -> None:
    """Written only on a reported mail change - a quiet wait consumes nothing."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"id": newest}) + "\n", encoding="utf-8")
    except OSError:
        pass


def until_change(settings, seconds: int, seams=None) -> tuple[str, str] | None:
    """(kind, detail) of the first change, or None when `seconds` passes quietly."""
    seams = seams or default_seams(settings)
    clock, sleep = seams.clock, seams.sleep
    deadline = clock() + seconds

    cursor = settings.state_dir / CURSOR_NAME
    mail_seen = _read_cursor(cursor)
    main0 = _probe(seams.remote_main)
    runs = _probe(seams.runs) or {}
    live0 = {key for key, rec in runs.items()
             if _probe(lambda rec=rec: seams.record_alive(rec), False)}
    queue0 = _probe(seams.queue_stamp, "") or ""

    next_git = clock() + GIT_EVERY_S
    while clock() < deadline:
        pending = _probe(seams.pending, []) or []
        if pending:
            return "trigger", str(pending[0])

        newest = _probe(lambda: seams.mail_newest(mail_seen))
        if newest is not None and newest != mail_seen:
            _write_cursor(cursor, newest)
            return "mail", f"id {newest}"

        if clock() >= next_git:
            next_git = clock() + GIT_EVERY_S
            head = _probe(seams.remote_main)
            if head is not None and main0 is not None and head != main0:
                return "main", f"origin/main {main0[:10]} -> {head[:10]}"
            if main0 is None:
                main0 = head              # a failed first read is a baseline, not a move

        now_runs = _probe(seams.runs) or {}
        for key in sorted(live0):
            rec = now_runs.get(key)
            if rec is None or not _probe(lambda rec=rec: seams.record_alive(rec), False):
                return "run", f"{key[0]}/{key[1]} died"

        stamp = _probe(seams.queue_stamp, queue0) or queue0
        if stamp != queue0:
            return "queue", stamp

        sleep(POLL_S)
    return None
