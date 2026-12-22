"""Dispatch preflight: what the directive's own text proves a run will be refused.

service._dispatch runs this before a worktree exists and Blocks the row with
`preflight: needs: <what to declare or rewrite>` instead of letting the run die
mid-flight on the same refusal (2026-09-30: Core_Extract, Demo_Importer_T5 and
PlanetOfGreed_StyleSplit each burned a dispatch slot and Devin credits on
sandbox refusals that were knowable up front; permission refusals were 65% of
mid-run death events in the 7-day measurement,
docs/notes/2026-09-26-devin-refusal-classes.md).

Three checks, each reusing sandbox.py's public functions - the module only ever
reports what the sandbox already refuses:

1. Commands - sandbox.refused_commands on the directive as written. approve()'s
   _command_gate_error runs it, but the tick's Blocked -> Queued -> Approved
   retry path and rows approved before a rule changed reach _dispatch without
   it being re-run.
2. Verification commands in ANY fence. refused_commands reads only tagged shell
   fences - untagged/console/text fences hold output far more often than
   commands - but the fence under a directive's Verification (or Tests) heading
   is exactly what a run types last. Every non-blank line of every fenced block
   under that heading is re-checked through the same public function, wrapped
   in one synthetic ```bash fence, with the directive's own declared needs
   still counting as grants.
3. Cross-repo paths. An absolute <drive>:/Github/<Other>/... path in the prose
   is a read outside the run's worktree: refused on first use unless
   `## Sandbox needs` already declares a Read(...) whose path covers it. The
   emitted need is the declaration form the author should add.

Text in, need strings out - no git, no writes, never a wider sandbox.
"""

from __future__ import annotations

import re

from directive_queue_mcp import config, queue_block, sandbox

_QUEUE_BLOCK_RE = queue_block.block_pattern(queue_block.START, queue_block.END)
_FENCE_RE = re.compile(r"^\s*```")
_HEADING_RE = re.compile(r"^(#{1,6})\s")
# The section whose commands a run executes last. Any heading level opens it;
# the section ends at the next heading of the same or higher level, like the
# `## Sandbox needs` scan's.
_VERIFICATION_HEADING_RE = re.compile(r"^#{1,6}\s+(?:verification|tests)\s*$",
                                      re.IGNORECASE)
# <drive>:/Github/<Name>/... in either slash direction - a path into a sibling
# checkout the run's own-worktree grant does not cover. `Github` is the
# workspace root's fixed dirname, matched case- and separator-insensitively
# because authors write both.
_REPO_PATH_RE = re.compile(
    r"(?P<full>(?P<drive>[A-Za-z]):[/\\]Github[/\\](?P<rel>[^\s\"'`<>|()]+))",
    re.IGNORECASE)
_READ_RE = re.compile(r"^Read\((?P<path>.*)\)$", re.DOTALL)
#: WORKTREES_ROOT's fixed dirname: <repo>--<branch> lives directly under it.
_WORKTREES = ".worktrees"
#: The remedy every refused command carries, verbatim after its reason text.
_COMMAND_REMEDY = (", declare Exec(<prefix>) under ## Sandbox needs "
                   "or rewrite the step")


def _verification_lines(body: str) -> list[str]:
    """Every non-blank line of every fenced block under a Verification (or
    Tests) heading, whatever the fence's language tag - the slice
    refused_commands' tagged-fences rule deliberately cannot see."""
    lines: list[str] = []
    level: int | None = None          # heading level of the open section
    in_fence = False
    for line in body.splitlines():
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            if level is not None and line.strip():
                lines.append(line)
            continue
        heading = _HEADING_RE.match(line)
        if heading is None:
            continue
        depth = len(heading.group(1))
        if level is not None and depth <= level:
            level = None
        if _VERIFICATION_HEADING_RE.match(line.strip()):
            level = depth
    return lines


def _read_roots(rules) -> list[str]:
    """Normalized roots of the declared Read(...) rules: slashes folded, case
    lowered, a trailing `*`/`**` the author added dropped - a declared read
    root already means everything beneath it."""
    roots = []
    for rule in rules:
        match = _READ_RE.match(rule.strip())
        if match is None:
            continue
        root = match.group("path").strip().strip('"')
        root = root.replace("/", "\\").rstrip("\\*").lower()
        if root:
            roots.append(root)
    return roots


def _covered_by(path: str, roots) -> bool:
    """`path` equals a declared Read root or sits beneath it - the same
    normalized prefix-containment test sandbox._under_copy_root applies."""
    normalized = path.replace("/", "\\").rstrip("\\").lower()
    return any(normalized == root or normalized.startswith(root + "\\")
               for root in roots)


def _cross_repo_needs(body: str, repo: str, rules) -> list[str]:
    """One `Read(<drive>:/Github/<Name>/**)` per sibling checkout the prose
    names - the directive's own repo and a worktree of it (the run's own)
    excepted, and nothing a declared Read(...) already covers."""
    own = (repo or "").lower()
    roots = _read_roots(rules)
    out: list[str] = []
    for match in _REPO_PATH_RE.finditer(body):
        segments = [s for s in re.split(r"[/\\]+", match.group("rel")) if s]
        if not segments:
            continue
        name = segments[0]
        if name.lower() == _WORKTREES:
            # A worktree path names <repo>--<branch>: the run's own worktree
            # (any worktree of its own repo) is already granted; another
            # repo's is a cross-repo read worth a grant scoped to that tree.
            if len(segments) < 2:
                grant = _WORKTREES
            else:
                slug = segments[1]
                if slug.lower().startswith(own + "--"):
                    continue
                grant = f"{_WORKTREES}/{slug}"
        elif name.lower() == own:
            continue                        # the directive's own checkout
        else:
            grant = name
        if _covered_by(match.group("full"), roots):
            continue
        need = f"Read({match.group('drive').upper()}:/Github/{grant}/**)"
        if need not in out:
            out.append(need)
    return out


def needs(text: str, *, repo: str, allow=None, deny=None) -> list[str]:
    """The needs a dispatch of this directive would hit - empty when clear.

    Each entry is the remedy itself: a refused command keeps
    refused_commands' reason text plus "declare Exec(<prefix>) under
    ## Sandbox needs or rewrite the step"; a cross-repo path names the
    `Read(<drive>:/Github/<Name>/**)` declaration that would cover it.

    `allow`/`deny` are the same rules-file seam refused_commands exposes -
    _dispatch reads the live file, tests inject a fixed pair.
    """
    text = text or ""
    if allow is None or deny is None:
        config_allow, config_deny = config.load_devin_rules()
        allow = config_allow if allow is None else allow
        deny = config_deny if deny is None else deny
    declared = sandbox.parse_needs(text).rules
    body = _QUEUE_BLOCK_RE.sub("", text)
    out: list[str] = []
    seen: set[str] = set()

    def add(reason: str) -> None:
        if reason not in seen:
            seen.add(reason)
            out.append(reason + _COMMAND_REMEDY)

    for reason in sandbox.refused_commands(text, allow=allow, deny=deny):
        add(reason)
    lines = _verification_lines(body)
    if lines:
        synthetic = "```bash\n" + "\n".join(lines) + "\n```"
        # The directive's declared needs stay grants for this pass too - a
        # Verification command it declared Exec() for is covered, not a
        # finding.
        for reason in sandbox.refused_commands(
                synthetic, allow=[*allow, *declared], deny=deny):
            add(reason)
    out += _cross_repo_needs(body, repo, declared)
    return out
