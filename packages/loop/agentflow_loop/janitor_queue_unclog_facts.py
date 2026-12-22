"""Pure facts for the `queue_unclog` janitor kind (Queue_Unclog_Janitor_Directive).

Every classifier input arrives here as a value: the row's queue-log entries,
the block reason text, the dispatch-log tail, the exit record dict and the
persisted per-row state. No file, git or queue I/O - the kind module reads
the world through its seams and hands the readings in. Each fact never raises
on partial input: a missing field is a falsy fact, not an exception.
"""

from __future__ import annotations

import re
from datetime import datetime

#: The refusal marker's short form - the same spelling runner.diagnose_log and
#: death_classifier use; covers smart-mode's full "rejected a tool call that
#: requires confirmation" and the clipped near-variant printed without a reason.
REFUSAL_MARKER = "rejected a tool call"

#: Lines allowed between a refusal/sse marker and EOF without disproving the
#: death - mirrors runner._NOISE_AFTER_DEATH plus the post-mortem record line.
_NOISE = (REFUSAL_MARKER, "sse stream error", "postmortem:")

#: Dispatcher-written evidence that the run died before the agent started: the
#: provisioning path's own Blocked notes (service._dispatch writes "setup failed
#: before spawn: ...", "worktree failed: ...", "launch failed: ...") and the
#: cause-class stamp provision_worktree puts on a spent retry.
_PROVISION_MARKERS = ("setup failed before spawn", "setup command",
                      "worktree failed:", "launch failed:", "[setup-")

#: The dep_met gate's wording: the block reason must read as a stale-dependency
#: block before artifact presence is measured at all. Bare "needs"/"requires"
#: is deliberately absent - "Needs Robert to update agentflow.toml" is a human
#: hold, not a stale dep (2026-10-15 review).
_DEP_WORDS = ("depend", "not landed", "waiting for", "blocked on", "blocked by",
              "not merged", "unmet")

#: Queue-log actors whose -> Blocked writes are machine evidence, not human or
#: agent triage (queue_block's AUTO_RETRY_ACTOR/POLICY_ACTOR and service's
#: BALANCE_ACTOR spellings, kept literal so this module stays import-free).
MACHINE_BLOCK_ACTORS = frozenset({"dispatcher", "agentflow-tick",
                                  "backlog-policy", "agentflow-balance"})

#: Network/quota words a transient tail carries (the §3 transient row).
_TRANSIENT_WORDS = ("quota", "rate limit", "credit balance", "connection reset",
                    "sse stream error", "timed out", "network")

_PATH_TOKEN_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./\\-]*\.[A-Za-z0-9]{1,8}")
_BLOCKED_HEADING_RE = re.compile(r"(?im)^#{1,4}\s*blocked\b")
_REQUEUE_RE = re.compile(r" · [^·]* · Blocked → Queued(?: |$)")
_LOG_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2})")
_POSTMORTEM_WAS_RE = re.compile(r"(?im)^postmortem:\s*.*?was:\s*(.+?)\s*$")


def _entries(queue_log) -> list[str]:
    return [str(e).lstrip("- ").strip() for e in (queue_log or ())]


def last_entry(queue_log) -> str:
    entries = _entries(queue_log)
    return entries[-1] if entries else ""


def last_actor(queue_log) -> str:
    """The actor field of the status log's newest entry ('' when none)."""
    parts = last_entry(queue_log).split(" · ")
    if len(parts) < 2:
        return ""
    return parts[1].removesuffix(" (delegated)").strip()


def block_reason(queue_log) -> str:
    """The note on the newest '-> Blocked' entry; '' when the row was never
    blocked through the queue (or the note is absent)."""
    for entry in reversed(_entries(queue_log)):
        if "→ Blocked" in entry:
            return entry.rsplit(" — ", 1)[-1].strip()
    return ""


def blocked_actor(queue_log) -> str:
    """The actor field of the newest '-> Blocked' entry ('' when none)."""
    for entry in reversed(_entries(queue_log)):
        if "→ Blocked" in entry:
            parts = entry.split(" · ")
            if len(parts) >= 2:
                return parts[1].removesuffix(" (delegated)").strip()
    return ""


def block_stamp(queue_log) -> datetime | None:
    """The newest '-> Blocked' entry's minute-resolution stamp (None when the
    row was never blocked through the queue or the stamp won't parse)."""
    for entry in reversed(_entries(queue_log)):
        if "→ Blocked" in entry:
            match = _LOG_TS_RE.match(entry.strip())
            if match:
                try:
                    return datetime.strptime(match.group(1), "%Y-%m-%d %H:%M")
                except ValueError:
                    return None
    return None


def dep_block_machine_written(queue_log) -> bool:
    """dep_met may fire only on a dispatch machine's -> Blocked write: a
    human's or a run's own 'blocked on X' note is a hold, not a stale-dep
    signal."""
    return blocked_actor(queue_log).lower() in MACHINE_BLOCK_ACTORS


def dep_named(reason: str, dep: str) -> bool:
    """The block reason names this depends_on entry - filename or stem match,
    separator-insensitive ('Manager not landed' names 'Manager.md')."""
    dep_file = str(dep).split(":", 1)[-1].strip()
    stem = dep_file.rsplit(".", 1)[0]
    norm = re.sub(r"[^a-z0-9]+", " ", str(reason or "").lower())
    for name in {dep_file.lower(), stem.lower()}:
        cleaned = re.sub(r"[^a-z0-9]+", " ", name).strip()
        if cleaned and cleaned in norm:
            return True
    return False


def peer_owned(queue_log, *, peer_suffixes=(), peer_installs=()) -> str | None:
    """The other-install name or actor owning the row's last write, else None.

    Two spellings: the entry's actor carries a peer install's suffix
    ('devin-laptop-overseer' on a tower install), or the note names the peer
    install outright ('dispatched devin on personal-laptop in ...')."""
    entry = last_entry(queue_log)
    if not entry:
        return None
    actor = last_actor(queue_log).lower()
    tokens = actor.split("-")
    for suffix in peer_suffixes:
        if suffix and suffix in tokens:
            return actor
    low = entry.lower()
    for name in peer_installs:
        if f" on {name}" in low:
            return name
    return None


def refusal_terminal(log_tail: str) -> bool:
    """The tail's last substantive act is the confirmation-refusal line -
    runner._terminal_position's rule applied to an already-read tail."""
    text = log_tail or ""
    at = text.rfind(REFUSAL_MARKER)
    if at == -1:
        return False
    end = text.find("\n", at)
    for line in (text[end + 1:] if end != -1 else "").splitlines():
        stripped = line.strip()
        if stripped and not any(noise in stripped for noise in _NOISE):
            return False
    return True


def refusal_signature(log_tail: str) -> str:
    """A stable signature for a refusal death: the post-mortem's named call when
    refusals.record recovered one, else the bare marker. '' when the tail is not
    refusal-terminal."""
    if not refusal_terminal(log_tail):
        return ""
    named = _POSTMORTEM_WAS_RE.findall(log_tail or "")
    sig = f"refused: {named[-1]}" if named else f"refused: {REFUSAL_MARKER}"
    return " ".join(sig.split())[:200]


def self_blocked_report(log_tail: str) -> bool:
    """The log tail carries the run's own committed '## Blocked' report."""
    return bool(_BLOCKED_HEADING_RE.search(log_tail or ""))


def provision_failed(reason: str, log_tail: str) -> bool:
    """A setup/provisioning step exited nonzero before agent start - read from
    the dispatcher's Blocked note or the log tail (the .devin.json half of the
    signal is the kind's: the config exists but the run never wrote)."""
    text = f"{reason or ''}\n{log_tail or ''}".lower()
    return any(marker in text for marker in _PROVISION_MARKERS)


def dep_wording(reason: str) -> bool:
    """The block reason reads as a stale-dependency block."""
    low = f" {(reason or '').lower()} "
    return any(word in low for word in _DEP_WORDS)


def dep_artifacts(reason: str, depends_on) -> list[tuple[str | None, str]]:
    """(dep repo | None, repo-relative path) pairs to prove at the default ref:
    a `depends_on` entry maps to its docs/directives path ONLY when the block
    reason itself names that dep (the file exists from the dep's draft day, so
    an unnamed dep contributes nothing provable), plus every path-shaped token
    the reason names. Order-preserving, deduped."""
    out: list[tuple[str | None, str]] = []
    for dep in depends_on or ():
        dep = str(dep).strip()
        if not dep or not dep_named(reason, dep):
            continue
        if ":" in dep:
            repo, name = dep.split(":", 1)
            pair = (repo.strip() or None, f"docs/directives/{name.strip()}")
        else:
            pair = (None, f"docs/directives/{dep}")
        if pair not in out:
            out.append(pair)
    for token in _PATH_TOKEN_RE.findall(reason or ""):
        path = token.replace("\\", "/").lstrip("./")
        if not path or ".." in path:
            continue
        pair = (None, path)
        if pair not in out:
            out.append(pair)
    return out


def transient_cause(exit_record, log_size, log_tail: str, silent_bytes: int) -> str | None:
    """The transient evidence, or None: `exit_code 0` with a log under
    `silent_bytes`, a refusal-terminal tail, or a network/quota word."""
    code = (exit_record or {}).get("exit_code")
    if code == 0 and (log_size or 0) < silent_bytes:
        return f"exit 0 with a {int(log_size or 0)}B log (< {silent_bytes}B)"
    if refusal_terminal(log_tail):
        return "ended on the confirmation-refusal line"
    low = (log_tail or "").lower()
    for word in _TRANSIENT_WORDS:
        if word in low:
            return f"network/quota word: {word}"
    return None


def requeue_entries(queue_log) -> list[datetime]:
    """The minute-resolution timestamps of every 'Blocked -> Queued' entry."""
    out = []
    for entry in _entries(queue_log):
        if not _REQUEUE_RE.search(entry):
            continue
        stamp = _LOG_TS_RE.match(entry)
        if stamp is None:
            continue
        try:
            out.append(datetime.strptime(stamp.group(1), "%Y-%m-%d %H:%M"))
        except ValueError:
            continue
    return out


def requeued_after(queue_log, seen_at: datetime) -> bool:
    """The log shows a requeue at or after the signature's recorded minute."""
    if seen_at is None:
        return False
    floor = seen_at.replace(second=0, microsecond=0)
    return any(stamp >= floor for stamp in requeue_entries(queue_log))
