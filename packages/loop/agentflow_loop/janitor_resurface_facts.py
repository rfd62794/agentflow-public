"""Pure facts for the `resurface` janitor kind (Resurface_Lost_Work_Janitor_Directive).

Every classifier input arrives here as a value: queue-row fields, git-seam
output (for-each-ref text, ahead counts), the worktree census and the clock.
No file, git or queue I/O - the kind module reads the world through its seams
and hands the readings in. Each fact never raises on partial input: a missing
field is a falsy fact, not an exception.
"""

from __future__ import annotations

import re
from datetime import datetime

#: The §3 classification table, in matching order. First hit wins.
CLASSES = ("protected", "peer_owned", "unpushed_branch", "status_lost",
           "orphan_worktree", "wip_dirty", "approved_never_dispatched",
           "review_no_pr", "needs_human", "unknown")

#: Queue rows whose work can still be lost: terminal rows are closed history.
ROW_STATUSES = ("Draft", "Queued", "Approved", "In progress", "Review",
                "Blocked")

#: The only branch namespaces a salvage-push may ever touch (§5).
BRANCH_PREFIXES = ("directive/", "feature/")
NEVER_PUSH = {"main", "master", "staging", "production"}

#: A worktree's owning repo tail `<repo>--<slug>` (the dispatch convention).
_REPO_TAIL_RE = re.compile(r"^(?P<repo>[^-][^-]*)--(?P<slug>.+)$")
#: branch_name's trailing 6-hex collision suffix on truncated slugs.
_HEX_SUFFIX = re.compile(r"-[0-9a-f]{6}$")
#: "<ts> · <actor> · <rest>" - the status-log line shape.
_LOG_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2})")
#: The direction questionnaire rows a human must answer (direction_closure's
#: generated names).
_QUESTIONNAIRE_RE = re.compile(r"^Auto_", re.IGNORECASE)


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(text).lower()).strip("-")


def _slug_core(slug: str) -> str:
    """Normalised slug minus a trailing 6-hex collision suffix - the same
    reduction janitor_done_worktrees._slug_core makes."""
    return _HEX_SUFFIX.sub("", _norm(slug))


def slug_forms(repo: str, stem: str) -> set[str]:
    """Every slug a worktree dir may carry for this directive file - the bare
    stem, `repo-stem`, and the truncated 33-char form."""
    r, s = _norm(repo), _norm(stem)
    return {s, f"{r}-{s}", f"{r}-{s[:33].rstrip('-')}"}


def repo_tail(name: str) -> tuple[str, str] | None:
    """(repo, slug) for a <repo>--<slug> worktree name, else None."""
    match = _REPO_TAIL_RE.match(str(name))
    if not match:
        return None
    return match.group("repo"), match.group("slug")


# --- status-log reading -------------------------------------------------------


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


def _stamp_of(entry: str) -> datetime | None:
    """The log line's minute-resolution timestamp, or None."""
    match = _LOG_TS_RE.match(entry.strip())
    if match is None:
        return None
    try:
        return datetime.strptime(f"{match.group(1)} {match.group(2)}",
                                 "%Y-%m-%d %H:%M")
    except ValueError:
        return None


def newest_stamp(queue_log) -> datetime | None:
    """The newest timestamped log entry's stamp (None when nothing parses)."""
    for entry in reversed(_entries(queue_log)):
        stamp = _stamp_of(entry)
        if stamp is not None:
            return stamp
    return None


def status_stamp(queue_log, status: str) -> datetime | None:
    """The newest '-> <status>' entry's stamp - a row's Approved age is the
    stamp of the write that approved it, not the file's mtime."""
    arrow = f"→ {status}"
    for entry in reversed(_entries(queue_log)):
        if arrow in entry:
            return _stamp_of(entry)
    return None


def peer_actor(queue_log, *, peer_suffixes=(), peer_installs=()) -> str | None:
    """The other-install name or actor owning the row's last write, else None.

    janitor_queue_unclog_facts' rule, restated for this kind: the actor carries
    a peer install's suffix ('devin-laptop-overseer' on a tower install), or the
    note names the peer install outright ('dispatched devin on
    personal-laptop in ...')."""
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


def is_questionnaire(filename: str) -> bool:
    """A generated human-questionnaire row (Auto_missing-direction-* and kin)."""
    return bool(_QUESTIONNAIRE_RE.match(str(filename)))


# --- git-seam output parsing --------------------------------------------------


def parse_for_each_ref(text: str) -> list[dict]:
    """`git for-each-ref --format=%(refname:short)%00%(committerdate:unix)
    %00%(committername)` rows as {name, committed, committer} dicts."""
    out = []
    for line in str(text or "").splitlines():
        parts = line.split("\x00")
        name = parts[0].strip()
        if not name:
            continue
        try:
            committed = float(parts[1]) if len(parts) > 1 else None
        except (TypeError, ValueError):
            committed = None
        out.append({"name": name, "committed": committed,
                    "committer": parts[2].strip() if len(parts) > 2 else ""})
    return out


def branch_in_scope(name: str) -> bool:
    """Only directive/* and feature/* are salvage-push candidates, and never a
    namespace's main/staging/production spelling."""
    name = str(name or "")
    return (name.startswith(BRANCH_PREFIXES)
            and name.split("/", 1)[-1] not in NEVER_PUSH)


def _to_float(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def ahead_of(commits_ahead) -> int:
    """A git-seam ahead count normalised to int (0 when unreadable)."""
    n = _to_float(commits_ahead)
    return int(n) if n is not None and n > 0 else 0


def age_hours(stamp, now: datetime) -> float | None:
    """Hours between now and a datetime/epoch/iso stamp (None unreadable);
    aware/naive pairs compare naive-local - disk_guard._age_s's rule."""
    then = None
    if isinstance(stamp, datetime):
        then = stamp
    elif isinstance(stamp, (int, float)):
        try:
            then = datetime.fromtimestamp(stamp)
        except (OSError, OverflowError, ValueError):
            return None
    elif isinstance(stamp, str):
        try:
            then = datetime.fromisoformat(stamp)
        except ValueError:
            return None
    if then is None:
        return None
    now_l = now.astimezone().replace(tzinfo=None) if now.tzinfo else now
    return (now_l - then.replace(tzinfo=None)).total_seconds() / 3600


# --- classification -----------------------------------------------------------


def _classified(cls: str, reason: str) -> tuple[str, str]:
    return cls, reason


def classify(item: dict, cfg: dict) -> tuple[str, str]:
    """(class, reason) for one census item, in §3's table order - first hit
    wins. `item` is a plain dict: {"item": "row"|"branch"|"worktree", ...}
    whose signal fields the kind filled from seams. A signal that is None
    means 'not measured' and never produces its class."""
    repo = str(item.get("repo") or "")
    if item.get("protected"):
        return _classified("protected", f"{repo} is in [repos] protected")
    peer = item.get("peer")
    if peer:
        return _classified("peer_owned",
                           f"last write names {peer} - a peer install's work")
    kind = item.get("item")
    if kind == "branch":
        name = str(item.get("name") or "")
        ahead = ahead_of(item.get("ahead"))
        if branch_in_scope(name) and ahead > 0:
            return _classified(
                "unpushed_branch",
                f"{name} is {ahead} commit(s) ahead of {item.get('remote')}"
                f" - work exists only on this disk")
        return _classified("unknown", f"{name}: in sync or out of scope")
    if kind == "worktree":
        if not item.get("row_live") and item.get("ahead_of_main"):
            return _classified(
                "orphan_worktree",
                "no live queue row owns this worktree and its branch is "
                "ahead of main")
        idle = _to_float(item.get("idle_days"))
        if item.get("dirty") and idle is not None \
                and idle >= float(cfg["wip_age_days"]):
            return _classified(
                "wip_dirty",
                f"uncommitted changes idle {idle:.1f}d "
                f">= wip_age_days {cfg['wip_age_days']:g}")
        return _classified("unknown", "live row or no provable lost work")
    # kind == "row"
    status = str(item.get("status") or "")
    file = str(item.get("file") or "")
    if status == "Review" and item.get("remote_tip_ahead"):
        return _classified(
            "status_lost",
            "recorded head commit is an ancestor of the remote branch tip - "
            "work landed newer than the row knows")
    if status == "Approved" and not item.get("has_run"):
        age = _to_float(item.get("approved_age_h"))
        if age is not None and age >= float(cfg["approved_age_hours"]):
            return _classified(
                "approved_never_dispatched",
                f"Approved {age:.1f}h with no run record "
                f"(>= {cfg['approved_age_hours']:g}h)")
    if (status == "Review" and item.get("branch_pushed")
            and item.get("has_open_pr") is False):
        return _classified("review_no_pr",
                           "Review row's branch is pushed but no open PR "
                           "names it - a prs-ensure gap")
    age_h = _to_float(item.get("row_age_h"))
    if (str(item.get("assigned_to") or "") == "robert"
            or is_questionnaire(file)) \
            and age_h is not None and age_h >= float(cfg["human_age_days"]) * 24:
        who = str(item.get("assigned_to") or "") or file
        return _classified(
            "needs_human",
            f"assigned to {who}: idle {age_h / 24:.1f}d "
            f">= human_age_days {cfg['human_age_days']:g}")
    return _classified("unknown", "no classification signal matched - kept, "
                       "never guessed")
