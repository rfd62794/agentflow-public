"""The named rules the tick's auto-approve sweep may add beside the band
selector (Auto_Approve_Rules_Directive).

A band is too coarse: a normal-band harness fix looks the same to the sweep
as a normal-band new-product directive. The catalog here is code, reviewed
through PRs like everything else - enabling it is Robert's ``[queue]
auto_approve_rules`` edit in agentflow.toml, and no run or agent writes the
list (the directive's section 4: the catalog is never free-form text, and
unknown config names surface as a doctor ``config:`` warning through
config.load's warnings pipeline).

`fires(name, info, text, parent_status)` and `match(info, text,
parent_status)` are pure. Both rules share one base: the repo is
``AgentFlow`` (the catalog's `repos` default - other repos never match),
the row is Queued, `## Required from User` says None, no `## Scope`-cited
path hits the deny set built from the merge gate's own predicates
(merge_ready.hold_reason's dependency/rules/CI/web-UI holds,
merge_hold_rules.deploy_hits' deploy/publish/visual paths, merge_defer's
secrets-file names, plus agentflow.toml, .github/, DELEGATION/RULES/AGENTS
markdown, and the approval and merge-gate code itself by basename), and the
never-list holds (protected repo, `Assigned to` robert, an urgent band, a
title or `## 1` paragraph naming a new repo, deploy, publish, credential,
token, or business/service data). The sweep separately skips rows whose
Depends on is unmet and shares the band path's protected skip; a directive
that edits the thing that approves still waits for a person.
"""

from __future__ import annotations

import re
from pathlib import PurePosixPath

from directive_queue_mcp import config as queue_config
from directive_queue_mcp import priority as priority_mod
from directive_queue_mcp import queue_block

from agentflow_loop import merge_defer, merge_hold_rules, merge_ready

#: The catalog - code, ordered; match() names the first that fires.
RULES = ("followup-of-approved-parent", "harness-small")

#: The repo the two opening rules may touch - the catalog default. Other
#: repos never match (the directive's section 4 hard "do not").
REPOS = frozenset({"AgentFlow"})

_KINDS = frozenset({"fix", "docs"})
_SIZES = frozenset({"S", "M"})
_PARENT_OK = frozenset({"Approved", "In progress", "Review", "Done"})

#: The approval and merge-gate code itself, plus the install/policy files, by
#: lowercase basename: a directive that edits the thing that approves must be
#: approved by a person (the directive's deny list).
_DENY_BASENAMES = frozenset({
    "auto_approve.py", "approval_rules.py", "merge_defer.py", "merge_ready.py",
    "merge_hold_rules.py", "safe_merge.py", "queue_block.py", "service.py",
    "merge_review.py", "review_step.py",
    "agentflow.toml", "rules.md", "agents.md", "claude.md", "delegation.md",
})

_SIZE_RE = re.compile(r"\*\*Size:\*\*\s*([A-Za-z]+)")
_SCOPE_HEAD_RE = re.compile(r"^##\s+(?:\d+[.):]?\s*)?scope\b", re.IGNORECASE)
_WHY_HEAD_RE = re.compile(r"^##\s+1[.):\s]")
_REQ_HEAD_RE = re.compile(r"^##\s+required[-\s]from[-\s]user\b", re.IGNORECASE)
_HEAD_RE = re.compile(r"^#{1,2}\s")
_CODE_SPAN_RE = re.compile(r"`([^`\n]+)`")
_LINE_REF_RE = re.compile(r":\d+(?:-\d+)?$")
_BULLET_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s*")
_NONE_RE = re.compile(r"none\b", re.IGNORECASE)
#: The never-list's word match (title + `## 1` paragraph + scope text):
#: a new repo, a deploy, a publish, a credential, a token, or
#: business/service data - case-insensitive, word-boundary.
_NEVER_RE = re.compile(
    r"\bnew repo\b|\bdeploy\w*|\bpublish\w*|\bcredential\w*|\btoken\w*|"
    r"\bsecret\w*|\bservice\b|\bservicetwo\b|\bbusiness\b", re.IGNORECASE)


def _section(text: str, head_re) -> list[str]:
    """Lines inside the first section whose heading matches `head_re`; the
    section ends at the next h1/h2. The lint's `_section_lines` shape minus
    its fence tracking - a fenced span in these sections is rare and the
    deny side only ever over-blocks."""
    out, inside = [], False
    for line in (text or "").splitlines():
        if _HEAD_RE.match(line.strip()):
            if inside:
                break
            if head_re.match(line.strip()):
                inside = True
                continue
        elif inside:
            out.append(line)
    return out


def _scope_paths(text: str) -> list[str]:
    """Every backticked token in the `## Scope` section (`## 2. Scope` too),
    trailing :line refs stripped - the lint's `_scope_py_paths` generalized
    to all paths, per the directive's "or a ten-line sibling"."""
    out = []
    for line in _section(text, _SCOPE_HEAD_RE):
        for m in _CODE_SPAN_RE.finditer(line):
            token = _LINE_REF_RE.sub("", m.group(1).strip()).strip()
            if token:
                out.append(token.replace("\\", "/"))
    return out


def _deny_path(path: str) -> bool:
    """A scope-cited path that must never approve itself."""
    name = PurePosixPath(path).name.lower()
    if name in _DENY_BASENAMES or name in merge_defer._SECRET_FILES:
        return True
    if path == ".github" or path.startswith(".github/") or "/.github/" in path:
        return True
    return bool(merge_ready.hold_reason([path])
                or merge_hold_rules.deploy_hits([path]))


def _required_none(text: str) -> bool:
    """`## Required from User` says None - the first substantive line of the
    lint's named field (directive_lint_checks.py:588). Absent, or anything
    else first, fails."""
    for line in _section(text, _REQ_HEAD_RE):
        content = _BULLET_RE.sub("", line).strip()
        if content:
            return _NONE_RE.match(content) is not None
    return False


def _small_kind(text: str) -> bool:
    """Header `**Size:**` S or M and a queue `| Kind |` of fix or docs."""
    size = _SIZE_RE.search(text or "")
    if not size or size.group(1) not in _SIZES:
        return False
    block = queue_block.parse(text or "")
    return (getattr(block, "kind", None) or "").strip().lower() in _KINDS


def _eligible(info, text: str) -> bool:
    """The never-list and shared requirements every rule gates on first."""
    repo = getattr(info, "repo", None)
    if repo not in REPOS or repo in queue_config.PROTECTED_REPOS:
        return False
    if (getattr(info, "queue_label", "") or "").strip() != "Queued":
        return False
    if (getattr(info, "assigned_to", "") or "").strip().lower() == "robert":
        return False
    try:
        band_name, _reason = priority_mod.band(info)
    except Exception:                                            # noqa: BLE001
        return False
    if band_name == "urgent":
        return False
    body = (getattr(info, "title", "") or "") + "\n" \
        + "\n".join(_section(text, _WHY_HEAD_RE) + _section(text, _SCOPE_HEAD_RE))
    if _NEVER_RE.search(body):
        return False
    return _required_none(text) \
        and not any(_deny_path(p) for p in _scope_paths(text))


def fires(rule: str, info, text, parent_status=None) -> bool:
    """One rule's predicate, named so the sweep evaluates only the install's
    `[queue] auto_approve_rules` subset."""
    if rule not in RULES or not _eligible(info, text) or not _small_kind(text):
        return False
    if rule == "followup-of-approved-parent":
        return bool(getattr(info, "parent", None)) \
            and parent_status in _PARENT_OK
    return True


def match(info, text, parent_status=None) -> str | None:
    """The name of the first catalog rule that fires for this row, or None."""
    return next((name for name in RULES
                 if fires(name, info, text, parent_status)), None)


def enabled(configured) -> tuple[str, ...]:
    """The configured names that are real catalog rules, in catalog order;
    unknown names drop here (unknown() feeds the doctor warning)."""
    known = {str(n).strip().lower() for n in configured or ()}
    return tuple(r for r in RULES if r in known)


def unknown(configured) -> list[str]:
    """The configured names that name no catalog rule."""
    return sorted({str(n).strip().lower() for n in configured or ()}
                  - set(RULES))
