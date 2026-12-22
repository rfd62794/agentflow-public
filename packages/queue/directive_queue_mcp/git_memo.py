"""A per-pass memo for read-only git questions (opt-in, context-scoped).

A bounded sweep (the tick's queue bookkeeping) measures many rows of the same
repo within seconds of one fetch. Each row's verdict re-asks git the same
repo-level questions - which remotes exist, what ``origin/HEAD`` is, does
``refs/remotes/upstream/main`` resolve, is X an ancestor of Y - and on a loaded
box every one of those is a process spawn costing 0.3-1 s. Within one pass the
refs are frozen (the pass fetched once, up front) and objects are immutable,
so the answers cannot change: ``scope(memo)`` makes store.git and the config
remote lookups answer them once.

Nothing is memoized unless a caller enters ``scope`` - the default is no memo,
so every existing caller behaves exactly as before. A fetch invalidates its
repo (``forget``). Only read-only subcommands are memoized and only successful
returns (a timeout raises and is never cached).
"""

from __future__ import annotations

import contextlib
import contextvars

_MEMO: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "queue_git_memo", default=None)

#: Read-only subcommands whose answer is a pure function of the (frozen) refs
#: and the immutable object store.
READ_ONLY = frozenset({"remote", "symbolic-ref", "rev-parse", "merge-base",
                       "rev-list"})


@contextlib.contextmanager
def scope(memo: dict):
    """Within the block (and any context copied from it), memoize into `memo`."""
    token = _MEMO.set(memo)
    try:
        yield
    finally:
        _MEMO.reset(token)


def active() -> dict | None:
    return _MEMO.get()


def get(key, compute):
    """`compute()` once per key while a scope is active; always when not."""
    memo = _MEMO.get()
    if memo is None:
        return compute()
    if key not in memo:
        memo[key] = compute()
    return memo[key]


def forget(memo: dict, repo_root) -> None:
    """Drop every entry for `repo_root` (called after a fetch moves its refs)."""
    root = str(repo_root)
    for key in [k for k in list(memo) if isinstance(k, tuple) and len(k) > 1
                and k[1] == root]:
        memo.pop(key, None)
