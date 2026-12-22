"""The dispatch permission-mode policy (Dispatch_Permission_Policy_Directive).

A dispatched devin run gets the narrowest `--permission-mode` that lets its
declared work finish, derived from the directive's own `## Sandbox needs`
grants — deny by default. The devin CLI modes: `auto` (read-only tools),
`accept-edits` (also workspace edits), `smart` (also actions a fast model
judges safe) and `dangerous` (all tools).

The table, first match wins:

- `[dispatch] permission_mode_kill_switch = true` -> `accept-edits`, always.
- a `permission_mode: dangerous` bullet under `## Sandbox needs` carrying a
  non-empty reason -> `dangerous`. Never inferred; any other declared value,
  or a dangerous declaration without a reason, is ignored.
- no `## Sandbox needs` -> `[dispatch] default_permission_mode`, default
  `accept-edits` (today's behavior: worktree edits only).
- any needs -> `smart`; a need naming a specific external surface (gcloud,
  an mcp tool like mailbox_send, a cross-repo read/write) additionally rides
  home in the run record's `permission_grants` for audit.

Pure text/config in, (mode, why, grants) out — the same discipline as
sandbox.py: no I/O beyond config reads the caller may inject.
"""

from __future__ import annotations

import re
from typing import NamedTuple

from directive_queue_mcp import config, sandbox

#: The modes the devin CLI accepts — a config or declaration naming anything
#: else is ignored, never guessed at.
MODES = ("auto", "accept-edits", "smart", "dangerous")

#: `permission_mode: <value> — <reason>` under `## Sandbox needs`. Only
#: `dangerous` is ever honored, and only with a reason attached.
_DECL_RE = re.compile(
    r"^permission_mode\s*:\s*(?P<mode>[A-Za-z_-]+)\s*(?:[—\-–:;]+\s*(?P<reason>.+))?\s*$")

#: Exec() first tokens that read as repo/worktree work, tests and in-worktree
#: git — the "internal" row of the policy table. Anything else an Exec grants
#: (gcloud, firebase, ansible, ssh, aws, ...) names an external surface.
_INTERNAL_EXEC_FIRST = frozenset({
    "git", "uv", "uvx", "pytest", "python", "python3", "py", "node", "npm",
    "npx", "yarn", "pnpm", "deno", "bun", "cargo", "go", "dotnet", "ruff",
    "mypy", "flake8", "black", "pre-commit", "hugo", "sqlite3", "tsc",
    "eslint", "vitest", "jest", "make", "cmake", "pip", "pip3", "pipx",
    "bash", "sh", "zsh", "fish", "powershell", "pwsh", "cmd", "sed", "awk",
    "grep", "rg", "findstr", "select-string", "cat", "type", "dir", "ls",
    "head", "tail", "wc", "sort", "uniq", "diff", "comm", "where", "file",
    "stat", "readlink", "more", "echo", "printf", "xargs", "jq",
})


class ModeDecision(NamedTuple):
    """The policy's answer: the mode to launch with, why it was chosen, and
    the external-surface grants to record (empty for repo-only needs)."""
    mode: str
    why: str
    grants: list[str]


def declared_mode(text: str) -> tuple[str, str] | None:
    """(value, reason) of a `permission_mode:` bullet under `## Sandbox
    needs`, or None. Reuses the sandbox section's own scan rules: same
    heading, same section end, fences and non-bullet lines ignored."""
    in_section = False
    in_fence = False
    for line in (text or "").splitlines():
        if sandbox._FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if not in_section:
            if sandbox._NEEDS_HEADING_RE.match(line.strip()):
                in_section = True
            continue
        if sandbox._SECTION_END_RE.match(line):
            break
        bullet = sandbox._BULLET_RE.match(line)
        if bullet is None:
            continue
        match = _DECL_RE.match(bullet.group("body").strip("`").strip())
        if match:
            return match.group("mode").lower(), (match.group("reason") or "").strip()
    return None


def _exec_tokens(rule: str) -> list[str]:
    inner = sandbox._exec_inner(rule)
    return inner.lower().split() if inner else []


def _external(rule: str, worktree_prefix: str | None = None) -> bool:
    """Does this need name a surface outside repo/worktree work?

    `mcp__*` tools (mailbox_send and friends), Exec() commands outside the
    repo-toolchain set (gcloud, firebase, ansible, ssh, ...), and a Read() or
    Copy() path outside the run's own worktree are external. Copy()/Download()
    are staging declarations — Copy() only counts external by its declared
    source path, never by being staged."""
    if rule.startswith("mcp__"):
        return True
    tokens = _exec_tokens(rule)
    if tokens:
        return tokens[0] not in _INTERNAL_EXEC_FIRST
    for match in (sandbox._READ_RE.match(rule), sandbox._COPY_RE.match(rule)):
        if match is None:
            continue
        gd = match.groupdict()
        path = (gd.get("path") or gd.get("target") or "").strip().strip('"')
        if not path:
            return True
        if worktree_prefix:
            norm = path.replace("/", "\\").rstrip("\\").lower()
            wt = worktree_prefix.replace("/", "\\").rstrip("\\").lower()
            if norm == wt or norm.startswith(wt + "\\"):
                return False
        # No worktree to compare against: a Read()/Copy() root is a declared
        # extra surface by construction — the worktree grant is never declared.
        return True
    return False


def permission_mode_for(text: str, *, worktree: str | None = None,
                        env: dict | None = None) -> ModeDecision:
    """The (mode, why, grants) policy answer for one directive's text.

    `text` is the whole directive body; `worktree` (when given) lets a
    Read()/Copy() of the run's own tree read as internal. `env` is the config
    override seam tests inject (AGENTFLOW_CONFIG lookups pass it through)."""
    block = config._dispatch_block(env)
    if bool(block.get("permission_mode_kill_switch")):
        return ModeDecision("accept-edits",
                            "[dispatch] permission_mode_kill_switch is set", [])
    declared = declared_mode(text)
    if declared is not None:
        value, reason = declared
        if value == "dangerous" and reason:
            return ModeDecision(
                "dangerous",
                f"explicit `permission_mode: dangerous` on the row ({reason})", [])
        # Never inferred: a bare `dangerous`, or any other mode name, is a
        # declaration the table does not honor — policy decides below.
    needs = sandbox.parse_needs(text).rules
    if not needs:
        default = str(block.get("default_permission_mode") or "").lower()
        if default in MODES:
            return ModeDecision(default, "[dispatch] default_permission_mode", [])
        return ModeDecision("accept-edits",
                            "no `## Sandbox needs` — default deny", [])
    grants = [r for r in needs if _external(r, worktree)]
    why = (f"{len(needs)} declared need(s); {len(grants)} external"
           if grants else f"{len(needs)} declared need(s), repo-scoped only")
    return ModeDecision("smart", f"`## Sandbox needs` declared ({why})", grants)


def grants_signature(rules) -> frozenset[str]:
    """The comparable form of a granted-needs list for the retry gate: a dead
    run's `permission_grants` vs the directive's current external needs."""
    return frozenset(str(r) for r in (rules or ()))


def retry_allowed_after_gate(record: dict, text: str, *, env: dict | None = None) -> bool:
    """May the tick retry a row whose last death was a gate rejection?

    Only when the policy answer CHANGED since that dispatch: a different
    resolved mode, or a `## Sandbox needs` external-grant set that no longer
    matches what the record captured. Same mode and same grants means the
    next run dies at the same gate — the row Blocks instead of retrying.
    A record with no mode predates the policy: the mode it launched under is
    unknown, so there is nothing to compare and one retry is allowed (the next
    run records a mode, after which the comparison above applies).
    """
    decision = permission_mode_for(text, env=env)
    recorded_mode = str(record.get("permission_mode") or "")
    if not recorded_mode:
        return True  # pre-policy record: the launched mode is unknown; the next run records one
    if recorded_mode != decision.mode:
        return True
    recorded_grants = grants_signature(record.get("permission_grants"))
    return recorded_grants != grants_signature(decision.grants)
