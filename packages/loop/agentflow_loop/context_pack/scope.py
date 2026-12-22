"""Scope enforcement (spec 5): a closed allow-list table in code, not a rule
engine. Personal-install items never reach a team install; personal and
team items are never co-served in one pack. An item with an unknown,
missing or malformed scope is denied (fail closed), and the filter runs
before ranking and truncation so a denied item can never influence order,
counts or the `truncated` id list.

Scope names are matched case-insensitively.
"""

from __future__ import annotations

_ALIASES: dict = {}

_ALLOW = {
    "personal": frozenset({"personal", "shared"}),
    "team": frozenset({"team", "shared"}),
    "shared": frozenset({"shared"}),
}


def normalize(scope) -> str:
    scope = (scope if isinstance(scope, str) else "").strip().lower()
    return _ALIASES.get(scope, scope)


def allowed(item_scope, caller_scope) -> bool:
    """Whether an item of `item_scope` may be served to a `caller_scope`
    caller. Either side unknown or missing -> False (fail closed)."""
    item = normalize(item_scope)
    caller = normalize(caller_scope)
    return item in _ALLOW.get(caller, frozenset())


def allowed_scopes(caller_scope) -> frozenset:
    """The item scopes a `caller_scope` caller may be served - the set a
    MemoryPort query is scoped with so the store never hands the filter a
    denied row it then has to hide."""
    return _ALLOW.get(normalize(caller_scope), frozenset())


def filter_items(items, caller_scope) -> list:
    """The items of `items` the caller may be served, order preserved."""
    return [item for item in items if allowed(getattr(item, "scope", None), caller_scope)]
