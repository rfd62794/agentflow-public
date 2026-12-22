"""Whether a re-used per-run .devin.json has fallen behind devin_rules.json.

A dispatch writes its permission snapshot once (runner.write_devin_config reads
config.load_devin_rules() at dispatch time), so a nudge or resume that re-uses
that file inherits the rules as they were THEN - the class-(d) refusal shape of
the 2026-09-26 evidence review (74 of 452 headless-dispatch refusals, 16.4%):
runs refused on commands a rule added mid-week already grants.

Pure functions only - no I/O of its own. The caller hands both rule sets in;
what a snapshot's allow/deny lists contain beyond the global rules (the per-run
push literals, declared needs, Write/Read grants) is the caller's problem to
hold out of the comparison.
"""

from __future__ import annotations

from collections.abc import Iterable


def stale(snapshot_allow: Iterable[str], snapshot_deny: Iterable[str],
          live_allow: Iterable[str], live_deny: Iterable[str],
          ) -> tuple[list[str], list[str]]:
    """The rules added to or removed from the live set since the snapshot.

    Two sorted lists, (added, removed), over the union of allow and deny:
    `added` is what a refresh would newly grant or forbid, `removed` is what
    the snapshot still carries that the live set no longer does - including a
    deny the live set dropped, which is how that drop gets reported.
    """
    snapshot = set(snapshot_allow) | set(snapshot_deny)
    live = set(live_allow) | set(live_deny)
    return sorted(live - snapshot), sorted(snapshot - live)


def refresh_needed(snapshot_allow: Iterable[str], snapshot_deny: Iterable[str],
                   live_allow: Iterable[str], live_deny: Iterable[str]) -> bool:
    """True only when the live set ADDS an allow rule and removes no deny rule
    relative to the snapshot.

    Narrow on purpose, in both directions:

    - A deny added after the run started never waits for a refresh: any write
      of the run's config composes the live deny set, so the next write for
      ANY reason applies it. An added deny alone is not a reason to rewrite.
    - A snapshot that holds a deny the live set dropped is reported (stale()'s
      removed list), not refreshed: rewriting it would silently bless the drop
      instead of surfacing it for a human.
    """
    adds_allow = set(live_allow) - set(snapshot_allow)
    drops_deny = set(snapshot_deny) - set(live_deny)
    return bool(adds_allow) and not drops_deny
