"""The directive linter's rules: the twelve `@check` functions registered onto
`directive_lint.CHECKS`, plus the text-scanning helpers only they need.

Split out of directive_lint.py (2026-09-26) to keep both files under the
architecture size ratchet (docs/architecture/violations-baseline.txt's 600-line
guard) — a pure move, no behaviour change. `directive_lint` imports this module
*after* defining `check`/`Finding`/`LintContext`/`CHECKS`, so this module can
import them back without a circular-import error; every public name stays
importable from `directive_lint` via its re-export.
"""

from __future__ import annotations

import re
from pathlib import Path

from agentflow_loop.directive_lint import Finding, LintContext, check
# `_ref_sha`/`_resolved_ref` live in directive_lint_refs (this file is at the
# size ratchet); imported back so `dlc._resolved_ref`, directive_lint's
# re-export and the sibling checks modules' `from
# agentflow_loop.directive_lint_checks import _resolved_ref` keep working.
from agentflow_loop.directive_lint_human_only import is_human_only
from agentflow_loop.directive_lint_refs import _ref_sha, _resolved_ref
from agentflow_loop.directive_lint_rules import (  # noqa: F401 - used by checks below
    _BARE_PY_RE, _BARE_PY_SPAN_CMD_RE, _benign_storage_value, _code_spans,
    _secret_lines)

# --- shared helpers ------------------------------------------------------------

_FENCE_RE = re.compile(r"^\s*```")


def _content_lines(text: str) -> list[tuple[int, str, bool]]:
    """(line_no, line, in_fence) for the directive's own prose.

    The machine-managed queue block is excluded and fenced code blocks are
    tracked (fence markers themselves are never yielded), so a caller can pick
    inside-fence, outside-fence or both. Same fence-tracking loop Small_Fixes_4
    item (c) adds to precheck.py — copied inline here because that directive is
    Approved but not merged on this base.
    """
    from directive_queue_mcp import queue_block

    in_queue = in_fence = False
    out: list[tuple[int, str, bool]] = []
    for n, line in enumerate((text or "").splitlines(), 1):
        # is_marker_line, not a substring check: a line that merely MENTIONS the
        # marker (inside backticks, in prose) must never flip in_queue - that
        # substring check used to do exactly that and made this scanner think
        # everything after a prose mention was inside the queue block.
        if queue_block.is_marker_line(line, queue_block.START):
            in_queue = True
            continue
        if queue_block.is_marker_line(line, queue_block.END):
            in_queue = False
            continue
        if in_queue:
            continue
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        out.append((n, line, in_fence))
    return out


def _row_line(text: str, field_name: str) -> int | None:
    """The line number of a `| <field_name> | ... |` queue-table row."""
    pat = re.compile(r"^\|\s*" + re.escape(field_name) + r"\s*\|")
    for n, line in enumerate((text or "").splitlines(), 1):
        if pat.match(line):
            return n
    return None


# --- the checks -----------------------------------------------------------------


@check
def _queue_block_wellformed(text: str, path: Path, ctx: LintContext) -> list[Finding]:
    """§4.2 — the queue block exists and Status is a known value (or unset)."""
    from directive_queue_mcp import queue_block

    if ctx.state is None:
        return [Finding(path, None, "queue-block",
                        "no <!-- queue:start --> block; the queue has nothing to parse")]
    status = ctx.state.status
    if status is not None and status not in queue_block.STATUSES:
        return [Finding(path, _row_line(text, "Status"), "queue-status",
                        f"Status {status!r} is not one of {queue_block.STATUSES}")]
    return []


@check
def _assignee_known(text: str, path: Path, ctx: LintContext) -> list[Finding]:
    """§4.3 — `Assigned to`, when present, is one of queue_block.ASSIGNEES
    (the same list service.approve refuses on)."""
    from directive_queue_mcp import queue_block

    if ctx.state is None or ctx.state.assigned_to is None:
        return []
    if ctx.state.assigned_to not in queue_block.ASSIGNEES:
        return [Finding(path, _row_line(text, "Assigned to"), "assignee",
                        f"Assigned to {ctx.state.assigned_to!r} is not a known assignee "
                        f"(one of {queue_block.ASSIGNEES})")]
    return []


@check
def _depends_on(text: str, path: Path, ctx: LintContext) -> list[Finding]:
    """§4.4 — Depends-on rows exist and are Done-and-merged. gates.unmet does the
    walk; each line is a warning, a `dep cycle:` deadlock is an error."""
    if ctx.state is None:
        return []
    from directive_queue_mcp import gates

    from directive_queue_mcp import scanner as _qscanner
    unmet = gates.unmet(ctx.repo, ctx.state, ctx.workspace_root, ctx.seams.gates,
                        file=_qscanner.queue_name(path))
    bad = gates.illegal_status(ctx.repo, ctx.state, ctx.workspace_root, ctx.seams.gates)
    return ([Finding(path, None,
                     "dep-cycle" if line.startswith("dep cycle:") else "depends-unmet",
                     line,
                     "error" if line.startswith("dep cycle:") else "warning")
             for line in unmet]
            + [Finding(path, None, "depends-status-illegal", ln, "warning") for ln in bad])


@check
def _branch_staleness(text: str, path: Path, ctx: LintContext) -> list[Finding]:
    """§4.5 — a `Branch` row that is real: how far behind its base it sits
    (warning past max_behind) and whether it still merges cleanly (error on a
    confirmed conflict, matching Dispatch_Hygiene's merge-tree plumbing —
    copied inline because agentflow_loop.stale is not on this base yet)."""
    state = ctx.state
    if state is None or not state.branch:
        return []
    git = ctx.seams.git
    repo_root = ctx.workspace_root / ctx.repo if ctx.repo else ctx.workspace_root
    branch = _resolved_ref(git, repo_root, state.branch, ff=True)
    if branch is None:
        return []                            # no ref to measure — not yet cut, never stale
    base = state.base_branch or ctx.seams.gates.default_branch(repo_root)
    # The Base==Branch degenerate row (Dispatch_Hygiene §4.4): self-compared, a
    # branch always reads 0-behind and clean — substitute the real default branch.
    if base == state.branch or _ref_sha(git, repo_root, base) == _ref_sha(git, repo_root, branch):
        base = ctx.seams.gates.default_branch(repo_root)
        if base == state.branch or _ref_sha(git, repo_root, base) == _ref_sha(git, repo_root, branch):
            return []                        # nothing else to measure it against
    base_ref = _resolved_ref(git, repo_root, base) or base
    out: list[Finding] = []
    code, res = git(repo_root, "rev-list", "--count", f"{branch}..{base_ref}")
    if code != 0 or not res.strip().isdigit():
        out.append(Finding(path, None, "branch-behind",
                           f"could not measure how far {state.branch} is behind "
                           f"{base_ref} (git rev-list exit {code})", "warning"))
    else:
        behind = int(res.strip())
        if behind > ctx.max_behind:
            out.append(Finding(path, None, "branch-behind",
                               f"{state.branch} is {behind} commits behind {base_ref} "
                               f"(over [dispatch] max_behind {ctx.max_behind})", "warning"))
    code, res = git(repo_root, "merge-tree", "--write-tree", base_ref, branch)
    if code != 0:
        conflicts = [line for line in res.splitlines() if "conflict" in line.lower()]
        if conflicts:
            files = ", ".join(line.rsplit(" ", 1)[-1] for line in conflicts[:5])
            out.append(Finding(path, None, "branch-conflict",
                               f"{state.branch} does not merge cleanly into {base_ref}: {files}"))
        elif "usage" in res.lower() or "unknown option" in res.lower():
            pass                             # this git predates --write-tree; nothing to check
        else:
            out.append(Finding(path, None, "branch-conflict",
                               f"the merge check on {state.branch} could not run "
                               f"(git merge-tree exit {code})", "warning"))
    return out


# Repo-relative path citations: `a/b/file.py`, `a/b/file.py:120`, `a/b/file.py:120-125`.
# Needs a path separator (bare `service.py:905` stays a module reference, not a path)
# and a known source extension — see _PATH_EXTS.
_PATH_TOKEN_RE = re.compile(
    r"(?<![\w./\\-])"
    r"([A-Za-z0-9_.-]+(?:[/\\][A-Za-z0-9_.-]+)+)"
    r"(?::\d+(?:-\d+)?)?"
    r"(?![\w/\\-])",
)
_PATH_EXTS = frozenset({
    "py", "pyi", "md", "toml", "json", "jsonl", "yaml", "yml", "ts", "tsx",
    "js", "jsx", "ps1", "cmd", "bat", "sh", "txt", "csv", "cfg", "ini",
    "html", "css",
})
_ABSOLUTE_RE = re.compile(r"^(?:[A-Za-z]:[/\\]|[/\\~]|\\\\)")
# `name()`, `mod.func(...)`, `def name(` — call-shaped citations only; a bare
# `identifier` in backticks is prose, not a symbol reference.
_SYMBOL_RE = re.compile(r"`([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)\s*\(")
_DEF_RE = re.compile(r"\bdef\s+([A-Za-z_]\w*)\s*\(")


def _path_tokens(text: str) -> list[tuple[int, str, int]]:
    """(line, token, column) for every repo-relative path citation in the prose —
    outside the queue block and outside fenced code (an example path in a fence
    is illustration, not a claim about the base)."""
    out: list[tuple[int, str, int]] = []
    for n, line, in_fence in _content_lines(text):
        if in_fence:
            continue
        for m in _PATH_TOKEN_RE.finditer(line):
            token = m.group(1).replace("\\", "/")
            if _ABSOLUTE_RE.match(token):
                continue
            if token.rsplit(".", 1)[-1].lower() not in _PATH_EXTS:
                continue
            out.append((n, token, m.start(1)))
    return out


def _symbol_refs(text: str) -> list[tuple[int, str, int]]:
    """(line, symbol, column) for `name()`/`mod.name(...)`/`def name(` citations."""
    out: list[tuple[int, str, int]] = []
    for n, line, in_fence in _content_lines(text):
        if in_fence:
            continue
        for m in _SYMBOL_RE.finditer(line):
            out.append((n, m.group(1).rsplit(".", 1)[-1], m.start(1)))
        for m in _DEF_RE.finditer(line):
            out.append((n, m.group(1), m.start(1)))
    return out


@check
def _citations(text: str, path: Path, ctx: LintContext) -> list[Finding]:
    """§4.6 — cited files exist in the tree the directive is judged against (its
    own worktree first, then origin/<base>, then the local base, then the live
    checkout — see directive_lint_tree), and a cited `name()` still has a
    `def name` in the file it was cited against. Warnings, always. A path the
    directive itself declares new is never flagged missing."""
    tokens = _path_tokens(text)
    if not tokens:
        return []
    from agentflow_loop import directive_lint_tree as dlt

    git = ctx.seams.git
    repo_root = ctx.workspace_root / ctx.repo if ctx.repo else ctx.workspace_root
    base = (ctx.state.base_branch if ctx.state else None) \
        or ctx.seams.gates.default_branch(repo_root)
    judged_ref = dlt.base_ref(git, repo_root, base)
    declared_new = dlt.declared_new_paths(text)

    resolved: dict[str, str | None] = {}
    findings: list[Finding] = []
    seen: set[str] = set()
    for n, token, _col in tokens:
        if token in seen:
            continue
        seen.add(token)
        if token in declared_new:
            resolved[token] = ""             # declared new — unflagged, nothing to scan yet
            continue
        resolved[token] = dlt.resolve_token(git, token=token, path=path,
                                            repo_root=repo_root, base=base)
        if resolved[token] is None:
            findings.append(Finding(path, n, "cited-path",
                                    f"cites `{token}` — not found"
                                    + (f" at {judged_ref}" if judged_ref else " in the checkout")
                                    + " — may have moved or been renamed; "
                                      "verify before dispatch", "warning"))
    ok_tokens = [(n, token, col) for n, token, col in tokens
                 if resolved.get(token) not in (None, "")]
    if not ok_tokens:
        return findings
    for n, name, col in _symbol_refs(text):
        same_line = [(token, abs(col - tcol)) for ln, token, tcol in ok_tokens if ln == n]
        if same_line:
            target = min(same_line, key=lambda item: item[1])[0]
        else:
            earlier = [(ln, token) for ln, token, _col in ok_tokens if ln < n]
            target = earlier[-1][1] if earlier else None
        if target is None:
            continue
        if not re.search(r"\bdef\s+" + re.escape(name) + r"\b", resolved[target]):
            findings.append(Finding(path, n, "cited-symbol",
                                    f"`{name}` has no `def {name}` in {target} — may have "
                                    "moved or been renamed; verify before dispatch",
                                    "warning"))
    return findings


_HEADING_RE = re.compile(r"^#{1,6}\s+(.*?)\s*$")
# A `## Verification` or `## Tests`-style heading — substring-matched against the
# heading text, because the convention numbers them ("## 6. Verification") and a
# `## Test files ...` section serves the same purpose (§4.11's loose matching).
# Section start needs h2+: an h1 is the directive's title, and a title like
# "# test-suite speedup" must not open the Verification section (the
# Test_Suite_Speedup bare-python false positive, 2026-10-02).
_SECTION_HEAD_RE = re.compile(r"^#{2,6}\s+(.*?)\s*$")
_VERIF_WORDS = ("verif", "test")
_SECTION_END_RE = re.compile(r"^#{1,2}(?:\s|$)")
# The bare-invocation grammar (`_BARE_PY_RE` command position modulo a
# list/prompt marker, `_BARE_PY_SPAN_CMD_RE` for `...` spans, `_code_spans`)
# lives in directive_lint_rules — this file is at the 600-line ratchet.
# `<!-- lint-ignore: bare-python -->` on a line waives bare-python for that line
# only — for prose that mentions `pytest` under a heading the section match picks
# up. Secrets have no such waiver on purpose.
_IGNORE_BARE_PY_RE = re.compile(r"<!--\s*lint-ignore:\s*bare-python\s*-->")


@check
def _verification_section(text: str, path: Path, ctx: LintContext) -> list[Finding]:
    """§4.7 — a Verification (or Tests) section exists, and inside it no line
    invokes `python`/`pip`/`pytest` bare: `uv run` only, or the run resolves a
    different interpreter than CI (the 2026-09-20 postmortem)."""
    lines = _content_lines(text)
    heading_at = next((i for i, (_n, line, _f) in enumerate(lines)
                       if (m := _SECTION_HEAD_RE.match(line))
                       and any(w in m.group(1).lower() for w in _VERIF_WORDS)), None)
    if heading_at is None:
        from agentflow_loop.judgment_rows import is_judgment_path
        if is_human_only(path, ctx.state.assigned_to if ctx.state else None) \
                or is_judgment_path(path):
            return []                        # Robert answers it by hand; nothing dispatches it
        return [Finding(path, None, "verification-missing",
                        "no ## Verification (or ## Tests) section — every directive "
                        "names the command that proves its work")]
    section: list[tuple[int, str]] = []
    for n, line, _f in lines[heading_at + 1:]:
        if _SECTION_END_RE.match(line):
            break
        section.append((n, line))
    return [Finding(path, n, "bare-python",
                    "bare `python`/`pip`/`pytest` invocation — write the `uv run` form "
                    "(a bare interpreter can resolve differently than CI)")
            for n, line in section
            if (_BARE_PY_RE.search(line)
                or any(_BARE_PY_SPAN_CMD_RE.search(s)
                       for s in _code_spans(line)))
            and "uv run" not in line
            and not _IGNORE_BARE_PY_RE.search(line)]


# `<!-- check: ... -->` / `<!-- output(s): ... -->` markers — precheck reads only
# the real ones, so an example inside a fence declares nothing.
_MARKER_RE = re.compile(r"<!--\s*(check|outputs?):")


@check
def _fenced_markers(text: str, path: Path, ctx: LintContext) -> list[Finding]:
    """§4.8 — a `<!-- check: -->`/`<!-- outputs: -->` example shown inside a fence
    and nowhere outside one is a marker the author thinks exists but precheck
    will never see (once Small_Fixes_4 item (c) lands it stops matching fenced
    text at all; this is the authoring-time half of the same bug). A real marker
    outside a fence wins — no finding."""
    inside, outside = [], []
    for n, line, in_fence in _content_lines(text):
        if _MARKER_RE.search(line):
            (inside if in_fence else outside).append((n, line))
    if outside or not inside:
        return []
    return [Finding(path, n, "marker-in-fence",
                    f"`{_MARKER_RE.search(line).group(0).strip()}` example sits inside a "
                    "code fence with no real marker outside it — the marker does nothing "
                    "from inside a fence", "warning")
            for n, line in inside]


# `_benign_storage_value` (the *_KEY save-slot heuristic, review #1614) lives
# in directive_lint_rules — this file is at the 600-line ratchet.


def _is_credential_shaped(line: str) -> bool:
    """Check if a line contains a credential-shaped secret, not just the word 'token'."""
    # Known prefixes followed by 20+ token characters — the bare prefix alone
    # (`ghp_` in prose or in regex source) is not a credential.
    prefix_pattern = r"(?:(?:ghp_|gho_|github_pat_|sk-ant-)[a-zA-Z0-9_-]{20,}|sk-[a-zA-Z0-9]{20,}|xox[bp]-[a-zA-Z0-9]{20,}|AKIA[a-zA-Z0-9]{16,}|AIza[a-zA-Z0-9]{34,})"
    if re.search(prefix_pattern, line):
        return True

    # KEY=/TOKEN=/SECRET=/PASSWORD= style with 16+ chars, excluding placeholders.
    # The variable name is captured too — keyword-terminal, so `_SECRET_RE =`
    # (a regex name) does not read as a secret assignment — and the save-slot
    # carve-out below applies only to names ending in KEY (review #1614 — a
    # *_TOKEN/SECRET/PASSWORD name never gets the benefit of the doubt).
    assignment_pattern = (r"\b([A-Za-z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD|APIKEY"
                          r"|AUTH_TOKEN))\s*[:=]\s*"
                          r"((?![\<\{\$])[^\s\<\{\$\*]{16,})(?![\>\}\$\*])")
    for match in re.finditer(assignment_pattern, line, re.IGNORECASE):
        name = match.group(1)
        value = match.group(2).strip("'`\";,)]}")
        # A `*_KEY = 'snake_name'` constant (a localStorage/save-slot name) is
        # an identifier, not a credential — but only when the value is itself
        # benign (see _benign_storage_value). A plain run of 16+ credential
        # characters with no separator still counts (the API_KEY=abc... fence
        # case), a mixed-case base64url token with underscores still counts,
        # and the prefix shapes above catch real tokens before this matters.
        if name.upper().endswith("KEY") and _benign_storage_value(value):
            continue
        # A digit-free dotted name (`read_secret=doctor.read_secret`) is a keyword
        # argument in prose about code, not a credential — the dot is the tell;
        # a pure snake_case value (`correct_horse_battery_staple`) is no dotted
        # name and keeps flagging on a non-*KEY variable.
        dotted = re.fullmatch(r"[A-Za-z_][A-Za-z_.]*[`'\",)]*", match.group(2))
        if not (dotted and re.search(r"\.", match.group(2))):
            return True

    # Bearer <16+ chars>
    bearer_pattern = r"Bearer\s+(?![\<\{\$\*])[^\s\<\{\$\*]{16,}(?![\>\}\$\*])"
    if re.search(bearer_pattern, line, re.IGNORECASE):
        return True

    return False


@check
def _secrets(text: str, path: Path, ctx: LintContext) -> list[Finding]:
    """§4.9 — credential-shaped secrets anywhere in the file are an error. The
    finding names the line number, never the matched text. Bare words like 'token'
    in prose are not flagged — only actual credential patterns. Also skipped
    (_secret_lines): regex source — a `re.compile(` line, a `*_RE =` pattern
    assignment, a `|` alternation of the known prefixes, a ```regex fence — and
    the queue block's Status log lines, which quote prior findings verbatim."""
    return [Finding(path, n, "secret",
                    "contains a secrets-looking string (redacted — check the line by hand)")
            for n in _secret_lines(text, _is_credential_shaped)]


@check
def _protected_repos(text: str, path: Path, ctx: LintContext) -> list[Finding]:
    """§4.10 — a directive filed inside a protected repo can never dispatch
    (error, the floor service.approve already enforces); a bare body mention of a
    protected repo name as a change target is a warning — prose legitimately
    discusses them, but the author should check it is discussion, not a target."""
    from directive_queue_mcp import config as qconfig

    protected = set(qconfig.PROTECTED_REPOS) | set(ctx.protected)
    out: list[Finding] = []
    if ctx.repo in protected:
        out.append(Finding(path, None, "protected-repo",
                           f"filed inside protected repo {ctx.repo} — "
                           "it can never be approved or dispatched"))
    for name in sorted(protected):
        if name == ctx.repo:
            continue
        pat = re.compile(r"`[^`\n]*\b" + re.escape(name) + r"\b[^`\n]*`"
                         r"|\b" + re.escape(name) + r"[/\\:]")
        for n, line, _f in _content_lines(text):
            if pat.search(line):
                out.append(Finding(path, n, "protected-mention",
                                   f"mentions protected repo {name} — if this targets a "
                                   "change there, it can never dispatch", "warning"))
                break                        # one finding per repo name, not per line
    return out


@check
def _scope_and_criteria(text: str, path: Path, ctx: LintContext) -> list[Finding]:
    """§4.14 — the review gate's two authoring-time rules (Review_Gate_Scope_
    Criteria): criteria with zero <!-- test: --> tags, and a <!-- scope: -->
    glob matching nothing in the repo tree. Warnings, always — the gate itself
    is what blocks."""
    from agentflow_loop.directive_lint import _scope_and_criteria_rules

    from agentflow_loop.directive_lint_scope_files import checkout_root

    root = checkout_root(path, ctx)
    if root is None:
        return []
    return [Finding(path, None, code, msg, "warning")
            for code, msg in _scope_and_criteria_rules(text, root)]


# The loose section contract: substring match on heading text, `## ` or deeper,
# numbered or not — both existing Robert-approved shapes lint clean.
_REQUIRED_SECTIONS = (
    (("why",), "a Why section"),
    (("scope",), "a ## Scope section"),
    (("test", "verif"), "a ## Tests or ## Verification section"),
    (("completion criteria",), "a ## Completion criteria section"),
    (("report",), "a ## Report section"),
)


@check
def _sections(text: str, path: Path, ctx: LintContext) -> list[Finding]:
    """§4.11 — the structural sections a reader expects, one warning per miss."""
    headings = [m.group(1).lower() for _n, line, f in _content_lines(text)
                if not f and (m := _HEADING_RE.match(line))]
    return [Finding(path, None, "section-missing", f"missing {label}", "warning")
            for words, label in _REQUIRED_SECTIONS
            if not any(any(w in h for w in words) for h in headings)]


@check
def _model_row(text: str, path: Path, ctx: LintContext) -> list[Finding]:
    """§4.12 — no `Model` row is a warning (the dispatch falls back to the
    default lane, worth flagging so the author knows it was not chosen); a row
    that IS set reuses service._model_row_error's exact catalog check — a
    malformed or unlisted value is an error, never softened."""
    if ctx.state is None:
        return []
    if not ctx.state.model:
        return [Finding(path, None, "model-row",
                        "no Model row — the dispatch falls back to the default lane; "
                        "fine if that was deliberate", "warning")]
    from directive_queue_mcp import service as qservice

    err = qservice._model_row_error(ctx.state)
    if err:
        return [Finding(path, _row_line(text, "Model"), "model-row", err)]
    return []


@check
def _in_progress_overlap(text: str, path: Path, ctx: LintContext) -> list[Finding]:
    """§4.13 — another In-progress directive citing the same file path(s) is a
    warning naming it: the coordination note Small_Fixes_4 had to write by hand
    for Small_Fixes_3, made automatic. Self-comparison and protected repos are
    skipped by construction. The cited paths are judged by the same rules
    _citations uses: a path either directive declares new is exempt — two
    directives that merely both create `foo_new.py` do not collide."""
    from agentflow_loop import directive_lint_tree as dlt

    declared = dlt.declared_new_paths(text)
    mine = {token for _n, token, _c in _path_tokens(text)} - declared
    if not mine:
        return []
    out: list[Finding] = []
    for repo, other in ctx.seams.directive_files(ctx.workspace_root, ctx.protected):
        if Path(other) == path:
            continue                                 # never compare a directive to itself
        try:
            other_state = ctx.seams.read_state(other)
        except Exception:                            # noqa: BLE001 - unreadable, not actionable
            continue
        if other_state is None or getattr(other_state, "status", None) != "In progress":
            continue
        other_text = ctx.seams.read_text(other) or ""
        theirs = ({token for _n, token, _c in _path_tokens(other_text)}
                  - dlt.declared_new_paths(other_text))
        shared = sorted(mine & theirs)
        if shared:
            from directive_queue_mcp import scanner as _qscanner
            out.append(Finding(path, None, "overlap",
                               f"{repo}/{_qscanner.queue_name(Path(other))} is In progress and cites the "
                               f"same path(s): {', '.join(shared[:8])}"
                               + (f" (+{len(shared) - 8} more)" if len(shared) > 8 else "")
                               + " — coordinate before dispatch", "warning"))
    return out


@check
def _draft_claim(text: str, path: Path, ctx: LintContext) -> list[Finding]:
    """Directive_Draft_Claims — a directive file new relative to origin/main
    warns `no draft claim for <file>: run agentflow claim-draft` when nothing
    claims it (no local draft: lease, no own CLAIMS mail), or `<file> is
    claimed by <actor> until <time>` when another install does. Warnings only —
    they never gate approve(); mail or git that can't be read emits nothing
    (silence over a false warning)."""
    if ctx.repo in ctx.protected or not path.name.endswith("_Directive.md"):
        return []
    from agentflow_loop import draft_claims
    from directive_queue_mcp import scanner as _qscanner
    return [Finding(path, None, "draft-claim", w, "warning")
            for w in draft_claims.lint_warnings(_qscanner.queue_name(path), ctx)]


# --- Directive_Templates §2.2: Devin Playbooks' named fields ----------------------

def _headings(text: str) -> list[str]:
    """Every markdown heading's text, lowercased; queue block and fences excluded."""
    return [m.group(1).lower() for _n, line, f in _content_lines(text)
            if not f and (m := _HEADING_RE.match(line))]


@check
def _forbidden_actions(text: str, path: Path, ctx: LintContext) -> list[Finding]:
    """`## Forbidden Actions` is a named field now: absolute, mechanical
    prohibitions (never push to main, never install a package) live under their
    own heading instead of folding into `## What NOT to do`'s design-boundary
    prose (Directive_Templates §2.2, portability note item 3). A warning — every
    pre-template directive lacks the heading and stays valid."""
    if any("forbidden actions" in h for h in _headings(text)):
        return []
    return [Finding(path, None, "forbidden-actions",
                    "no ## Forbidden Actions section — the named field for absolute, "
                    "mechanical prohibitions (sibling of ## What NOT to do, additive)",
                    "warning")]


@check
def _required_from_user(text: str, path: Path, ctx: LintContext) -> list[Finding]:
    """`## Required from User` is a named field now: anything only Robert can
    supply (a decision, a credential name, an approval) gets its own heading
    rather than prose inside the work spec (Directive_Templates §2.2)."""
    if any("required from user" in h or "required-from-user" in h
           for h in _headings(text)):
        return []
    return [Finding(path, None, "required-from-user",
                    "no ## Required from User section — the named field for what only "
                    "Robert can supply (sibling of ## What NOT to do, additive)",
                    "warning")]
