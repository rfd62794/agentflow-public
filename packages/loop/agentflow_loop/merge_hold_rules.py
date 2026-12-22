"""The merge holds that need the diff, not just the path list.

merge_ready.HOLD_PATHS holds a "permission or allow-list rules" file on path
alone, but most touches of RULES.md / AGENTS.md / CLAUDE.md /
docs/COLLABORATION.md are prose - a status note, a verified-on date - not
grants (RFD_Memory_MCP #11 held on a one-line "verified 2026-10-10" note).
soft_hold splits the label in two tiers: the machine files (devin_rules json,
sandbox.py) hold unconditionally, and a markdown policy file holds when an
ADDED line in its own diff section reads like a grant - a rule-name call
(Exec(, Read(, ...), an allow/deny bullet, or the words allow-list /
allowlist / permission - OR when that section REMOVES any line at all: a
deleted deny rule must not slip the hold §3a exists for. A markdown file the
diff cannot account for still holds: a missing or truncated diff proves
nothing.

deploy_hits is the merge_defer deploy/publish/visual path check with the
documentation carve-out: a `deploy/ROLLOUT.md` status table (DNS done,
certbot done - RFD_IT_Services_Site #14) is a note, not a deploy.
"""

from __future__ import annotations

import fnmatch
import re

RULES_LABEL = "permission or allow-list rules"
HARD_RULE_PATTERNS = ("*devin_rules*.json", "*/sandbox.py")
SOFT_RULE_PATTERNS = ("RULES.md", "AGENTS.md", "CLAUDE.md", "docs/COLLABORATION.md")

# Deploy/publish and visual/gameplay paths COLLABORATION.md section 3a
# reserves for Robert, on top of merge_ready.HOLD_PATHS - deliberately broad:
# a false defer costs one glance, a missed one costs a blind merge. (Moved
# here from merge_defer._DEFER_PATHS; that module reads it via deploy_hits.)
DEFER_PATHS = (
    "deploy*", "*/deploy*", "publish*", "*/publish*", "*/deploy/*", "*/publish/*",
    "assets/*", "*/assets/*",
    "*.png", "*.gif", "*.jpg", "*.ogg", "*.wav", "*.mp3",
    "*scene*", "*gameplay*",
)

_DOC_SUFFIXES = (".md", ".txt", ".rst")

# An added line that reads like a grant: a rule-name call, an allow/deny
# bullet, or the words allow-list/allowlist/permission anywhere on the line.
_GRANT_RE = re.compile(
    r"(?i)\b(Exec|Read|Write|Edit|Bash)\(|^\+\s*[-*]\s*(allow|deny|never|always)\b"
    r"|allow-list|allowlist|permission")


def deploy_hits(files) -> list[str]:
    """DEFER_PATHS matches minus documentation: a matched .md/.txt/.rst file
    is a note, never a deploy, a publish step or a visual asset."""
    return [f for f in files or []
            if any(fnmatch.fnmatch(f, p) for p in DEFER_PATHS)
            and not f.lower().endswith(_DOC_SUFFIXES)]


def _grant_sections(diff: str, targets: set):
    """(hit, seen) file sets over the diff: a target is seen when the diff
    carries its `+++ b/<path>` section at all, hit when one of that section's
    ADDED lines matches the grant grammar or ANY line in it is REMOVED - no
    judgement of which removal matters; that call is Robert's, not a
    regex's. `current` resets at each `diff --git` boundary and `--- `/`+++ `
    are file headers only OUTSIDE a hunk: inside one (after `@@`) they are
    removed/added content lines whose own text begins `-- ` / `++ `. A
    header-shaped content line must neither reset the section - losing the
    hold on the removals after it - nor repoint `current` onto a file the
    diff never sectioned (which would mark that target seen)."""
    hits, seen = set(), set()
    current, in_hunk = None, False
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            current, in_hunk = None, False
        elif not in_hunk and line.startswith("--- "):
            current = None
        elif not in_hunk and line.startswith("+++ "):
            target = line[4:].strip()
            current = None if target == "/dev/null" else \
                (target[2:] if target.startswith("b/") else target)
            if current in targets:
                seen.add(current)
        elif line.startswith("@@ "):
            in_hunk = True
        elif current in targets and (
                line.startswith("-")
                or (line.startswith("+") and _GRANT_RE.search(line))):
            hits.add(current)
    return hits, seen


def soft_hold(label: str, files, diff) -> str | None:
    """The 'permission or allow-list rules' hold, two tiers: HARD_RULE_PATTERNS
    files hold on sight; a SOFT_RULE_PATTERNS markdown file holds when its
    diff section adds a grant-grammar line or removes any line (or the diff
    cannot show that section at all - an unreadable or truncated diff proves
    nothing). A markdown-only, grammar-free, additions-only change returns
    None."""
    hard = [f for f in files
            if any(fnmatch.fnmatch(f, p) for p in HARD_RULE_PATTERNS)]
    if hard:
        return f"touches {label}: {', '.join(sorted(hard)[:4])}"
    md = [f for f in files
          if any(fnmatch.fnmatch(f, p) for p in SOFT_RULE_PATTERNS)]
    if not md:
        return None
    if not diff:
        return f"touches {label}: {', '.join(sorted(md)[:4])}"
    hits, seen = _grant_sections(diff, set(md))
    hold = sorted(hits | {f for f in md if f not in seen})
    if hold:
        return f"touches {label}: {', '.join(hold[:4])}"
    return None
