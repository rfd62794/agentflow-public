"""Which `needs-robert:` holds still stand: the one predicate every merge reader shares.

The safe-merge gate (safe_merge / merge_defer), the nightly sweep and the PR
pane (merge_ready), merge-unblock, cloud-watch's merge lane and review-triage
all ask this module, so a hold one of them clears is cleared for all of them
and a hold one of them keeps is kept by all of them.

A hold is a comment whose body starts with `needs-robert:` and lacks the
merge tool's own Posted-by mark (that is the defer record, not a new hold).

Robert's decision of 2026-12-13 (register D-209): trusted agents may clear
merge holds. Every agent comments from the same GitHub login as Robert and
every PR is authored by it, so the login cannot tell actors apart. Actors
name themselves, at the same trust merge_review gives a `reviewer:` line:

    needs-robert: <reason>          an AGENT hold: it carries exactly one
    held-by: <actor>                `held-by:` line, from a trusted login

    hold-clear: superseded at <sha> the whole comment, nothing else in it;
    cleared-by: <actor>             <sha> is 7+ hex chars of the PR's head

A clear drops every EARLIER agent hold when ALL of these hold:

- the clearing comment comes from a trusted login;
- the pinned sha is a prefix of the current head (a clear written for an
  older head clears nothing; an unknown head fails closed);
- the clearing actor is not the hold's own actor and not the PR's builder
  (same_actor: one docs/identity/*.actors file listing both names,
  merge_review.is_self_review both ways, or a one-word name such as `devin`
  matching its whole family; unreadable identity files: nobody clears);
  the builder is the queue row's (merge_builder.row_builder) - the PR
  author's login names no agent, so with no row nothing clears - and a
  builder no .actors file names (say `agentflow-tick`) counts as unknown;
- the PR touches no owner file (merge_ready.HOLD_PATHS and the section 3a
  rule, deploy and visual paths in merge_hold_rules).

Limit of the .actors grouping: the files group names by MACHINE, not by
agent, so every agent listed in the same file as the builder or the holder
(for example Claude and Devin on the same tower) counts as that actor and
cannot clear; and the shared `devin-overseer` name is listed in five
machines' files, so it links those machines' groups: an actor signing as it
counts as every agent on those machines, and they as it. Both err toward
keeping the hold.

Robert's holds stay his: a hold with no `held-by:` line (or more than one),
a hold from an untrusted login, and every hold on a PR that touches an owner
file. No comment clears them; he lifts his own hold by editing or deleting
it, or merges by hand. A `needs-robert:` posted after a clear holds again. A
clear in any other shape (no `cleared-by:`, extra text) is a no-op. A caller
that passes no authors, no trusted logins or no builder clears nothing.
"""

from __future__ import annotations

import fnmatch
import re

NEEDS_ROBERT = "needs-robert: "
TOOL_MARK = "Posted by `agentflow merge`"
HOLD_CLEAR = "hold-clear:"

_ACTOR = r"[A-Za-z0-9][A-Za-z0-9._-]*"
_HELD_BY_RE = re.compile(rf"^[ \t]*held-by:[ \t]*({_ACTOR})[ \t]*$", re.MULTILINE)
_PIN = r"hold-clear:[ \t]*superseded[ \t]+at[ \t]+([0-9a-fA-F]{7,40})[ \t]*"
# The bare pin (the old form): never a clear any more, still not a review.
_HOLD_CLEAR_RE = re.compile(rf"\s*{_PIN}\s*")
_SIGNED_CLEAR_RE = re.compile(
    rf"\s*{_PIN}\r?\n[ \t]*cleared-by:[ \t]*({_ACTOR})[ \t]*\s*")


def is_clear_comment(body) -> bool:
    """The whole comment is a hold-clear, signed or bare - merge_review's
    test that it is no review verdict and no rejection."""
    text = body or ""
    return bool(_SIGNED_CLEAR_RE.fullmatch(text) or _HOLD_CLEAR_RE.fullmatch(text))


def owner_files(files) -> bool:
    """A changed path section 3a keeps for Robert: then no comment clears."""
    from agentflow_loop import merge_hold_rules, merge_ready  # merge_ready imports us
    patterns = [p for _label, pats in merge_ready.HOLD_PATHS for p in pats]
    patterns += list(merge_hold_rules.HARD_RULE_PATTERNS)
    patterns += list(merge_hold_rules.SOFT_RULE_PATTERNS)
    patterns += list(merge_hold_rules.DEFER_PATHS)
    return any(fnmatch.fnmatch(str(f), p) for f in files or () for p in patterns)


def _login(entry) -> str:
    """The login from an authors entry: a bare string, a (login, created)
    pair, or a dict carrying `login` (merge_peer_evidence's shapes)."""
    if isinstance(entry, str):
        return entry
    if isinstance(entry, dict):
        return str(entry.get("login") or "")
    if isinstance(entry, (list, tuple)) and entry:
        return str(entry[0] or "")
    return ""


def _held_by(body: str) -> str | None:
    found = _HELD_BY_RE.findall(body)
    return found[0] if len(found) == 1 else None


def _family(name: str) -> str:
    """An actor's first word (a `robert-` prefix dropped): `devin` for
    `devin-tower-overseer`, `claude` for `robert-claude-tower`."""
    words = [w for w in re.split(r"[^a-z0-9]+", name.lower()) if w]
    if words[:1] == ["robert"] and len(words) > 1:
        words = words[1:]
    return words[0] if words else ""


def actor_groups() -> list[set[str]] | None:
    """The name sets docs/identity/*.actors publishes, one per install (the
    reader merge_defer's ledger tier uses). None when they cannot be read:
    then nobody can be told apart, so nothing clears."""
    from agentflow_loop import merge_defer  # it imports us
    published = merge_defer._install_actors(None)
    if not published:
        return None
    return [{n.casefold() for n in names} | {inst.casefold()}
            for inst, names in published.items()]


def _published(name, groups) -> bool:
    """`name` appears in some .actors file. A builder no file names (say
    `agentflow-tick`) has no known aliases, so it counts as unknown: no clear."""
    return groups is not None and any(str(name or "").casefold() in g for g in groups)


def same_actor(a, b, groups=None) -> bool:
    """Could `a` and `b` be the same agent? Yes when any one .actors file
    lists both (`devin-ide` ~ `devin-tower-overseer`, `robert-claude-tower` ~
    `claude-tower-overseer`, `grokbot` ~ `grok-overseer`), when the review
    gate's alias-aware test (merge_review.is_self_review) matches either way,
    or when one is a one-word name of the other's family (queue logs record
    `devin` for whichever Devin ran: `devin` ~ `devin-tower-overseer`). With
    no `groups` (unreadable identity files), or a missing name, the answer
    is yes: in doubt, the clear does not count."""
    from agentflow_loop import merge_review  # it imports us
    a, b = str(a or ""), str(b or "")
    if not a or not b or groups is None:
        return True
    if any(a.casefold() in g and b.casefold() in g for g in groups):
        return True
    if merge_review.is_self_review({"reviewer": b}, a) \
            or merge_review.is_self_review({"reviewer": a}, b):
        return True
    bare = [n for n in (a, b) if len(re.split(r"[^A-Za-z0-9]+", n.strip("-_. "))) == 1]
    return bool(bare) and _family(a) == _family(b)


def live_holds(comment_bodies, *, authors=None, trusted_logins=(), head=None,
               builder=None, files=(), groups=None) -> list[int]:
    """The indexes of the `needs-robert:` comments that still hold, in order.
    `groups`: actor_groups(), read on the first candidate clear when None."""
    author_list = list(authors or [])
    trusted = set(trusted_logins or ())
    clearable = (bool(builder) and bool(head) and files is not None
                 and not owner_files(files))      # unread files: fail closed
    holds = []                       # (index, actor or None) of each live hold
    for i, body in enumerate(comment_bodies or []):
        text = body or ""
        login = _login(author_list[i]) if i < len(author_list) else ""
        if text.lstrip().startswith(HOLD_CLEAR):
            clear = _SIGNED_CLEAR_RE.fullmatch(text)
            if clear and clearable and login in trusted \
                    and str(head).lower().startswith(clear.group(1).lower()):
                by = clear.group(2)
                groups = groups if groups is not None else actor_groups()
                if _published(builder, groups) and not same_actor(by, builder, groups):
                    holds = [(j, a) for j, a in holds
                             if a is None or same_actor(a, by, groups)]
        elif text.lstrip().startswith(NEEDS_ROBERT) and TOOL_MARK not in text:
            holds.append((i, _held_by(text) if login in trusted else None))
    return [j for j, _a in holds]


def pr_files(view) -> list[str] | None:
    """The changed paths, or None when the view carries no file list - an
    unread list keeps every hold (fail closed)."""
    files = (view or {}).get("files")
    if not isinstance(files, list):
        return None
    return [str(f.get("path", "")) for f in files if isinstance(f, dict)]


def view_holds(view, trusted_logins, *, head=None, builder=None) -> list[str]:
    """The bodies of the live holds on a `gh pr view` payload (comments with
    author logins, files, headRefOid). `head` overrides the view's own
    headRefOid when the caller pinned one; no head or no builder clears
    nothing."""
    comments = list((view or {}).get("comments") or [])
    bodies = [(c.get("body") or "") for c in comments]
    live = live_holds(
        bodies, authors=[_login(c.get("author")) for c in comments],
        trusted_logins=trusted_logins or (),
        head=head or (view or {}).get("headRefOid"), builder=builder,
        files=pr_files(view))
    return [bodies[i] for i in live]
