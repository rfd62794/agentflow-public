"""Dispatch dry-run checks for the directive linter.

These `@check` functions run only in `--dispatch` mode (or from
service.approve(), which passes `dispatch=True`) — except the last,
`_sandbox_wildcard_grant`, which fires in every lint pass: a glob character
inside a written `## Sandbox needs` grant is wrong at authoring time whoever
the assignee is. The dispatch-mode checks surface the permission-death
classes that are knowable from the directive's own text before a run ever
starts:

1. Commands the sandbox would refuse — the prose commands the general sweep
   extracts, plus every fenced command line under `## Verification`/`##
   Tests`, which the sweep's tagged-fence read misses.
2. A check command that fails or cannot collect on the base branch —
   additionally gated on `ctx.run_check` (`agentflow lint --dispatch`
   always; otherwise `[dispatch] lint_run_check = true`, default false,
   so approve()/the tick never spawn it).
3. Repo-relative path citations that do not exist at the base tip, or
   absolute paths that point outside the worktree.

Kept in a separate module so both this file and directive_lint_checks.py
stay under the architecture size ratchet.
"""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path

from agentflow_loop.directive_lint import Finding, LintContext, check
from agentflow_loop.directive_lint_checks import (
    _PATH_EXTS,
    _PATH_TOKEN_RE,
    _SECTION_END_RE,
    _SECTION_HEAD_RE,
    _VERIF_WORDS,
    _content_lines,
    _ref_sha,
    _resolved_ref,
)
from agentflow_loop.directive_lint_verification_checks import (
    _COMMAND_LEADS,
    _LEAD_WORD_RE,
    _OUTPUT_LEAD_RE,
)
from agentflow_loop.directive_lint_path_exemptions import exemption_reason
from agentflow_loop.directive_lint_path_resolve import (
    cited_as_absent,
    resolve_cited_path,
)

# Absolute path citations (`C:\a\b.py`, `C:/a/b`, `/a/b.py`, `~/a/b`, `\\srv\sh\f.py`).
# _PATH_TOKEN_RE cannot match these — its path components exclude `:` and a token
# never starts with a separator — so directive_lint_checks' _ABSOLUTE_RE skip is
# dead code there. Item 3 needs absolute paths flagged, which takes a real pattern.
_ABS_PATH_TOKEN_RE = re.compile(
    r"(?<![\w./\\-])"
    r"((?:[A-Za-z]:[/\\]|~[/\\]|\\\\|[/\\])[A-Za-z0-9_.-]+(?:[/\\][A-Za-z0-9_.-]+)+)"
    r"(?::\d+(?:-\d+)?)?"
    r"(?![\w/\\-])",
)

# `## Sandbox needs` is scanned out of path linting: a `Read(...)` grant there is
# vetted by sandbox.validate() at dispatch time, not by the citation check.
_NEEDS_HEADING_RE = re.compile(r"^##\s+sandbox\s+needs\s*$", re.IGNORECASE)
_NEEDS_END_RE = re.compile(r"^#{1,2}(?:\s|$)")
_HEADING_MARK_RE = re.compile(r"^#{1,6}\s")


def _under_repo_root(token: str, repo_root: Path) -> bool:
    """True when an absolute citation points inside this directive's own repo
    checkout — the `C:/GitHub/<repo>/...` class the 2026-09-27 cleanroom
    review kept error-level. Any other absolute path is a warning for one
    release."""
    norm = os.path.normcase(os.path.normpath(token.replace("/", os.sep)))
    root = os.path.normcase(os.path.normpath(str(repo_root)))
    return norm == root or norm.startswith(root + os.sep)


def _tail(text: str, lines: int = 5, chars: int = 2000) -> str:
    """A compact tail of command output for a lint message."""
    non_empty = [line.strip() for line in (text or "").splitlines() if line.strip()]
    tail = " | ".join(non_empty[-lines:])
    return tail[-chars:] if len(tail) > chars else tail


def _repo_root(ctx: LintContext, path: Path) -> Path:
    """The repo root the dispatch checks run git against.

    `ctx.workspace_root / ctx.repo` is the LIVE checkout - the wrong tree when
    the linted file sits in a `.worktrees/<repo>--<slug>` checkout (the 17
    false not-found errors a worktree-side `lint --dispatch` raised on
    2026-10-06). Ask the file's own directory for its git toplevel and keep it
    when it lies under the workspace root; anything else - a git failure, an
    empty answer, a toplevel elsewhere or the workspace root itself - falls
    back to the old expression. Never raises."""
    fallback = ctx.workspace_root / ctx.repo if ctx.repo else ctx.workspace_root
    try:
        code, out = ctx.seams.git(Path(path).parent, "rev-parse", "--show-toplevel")
    except Exception:                                # noqa: BLE001 - fall back, never raise
        return fallback
    top = out.strip().splitlines()[0] if out.strip() else ""
    if code != 0 or not top:
        return fallback
    try:
        ws = os.path.normcase(os.path.normpath(str(Path(ctx.workspace_root).resolve())))
        cand = os.path.normcase(os.path.normpath(str(Path(top).resolve())))
        if cand == ws or not cand.startswith(ws + os.sep):
            return fallback
    except OSError:
        return fallback
    return Path(top)


def _dispatch_path_tokens(text: str) -> list[tuple[int, str, int, bool]]:
    """(line, token, column, is_absolute) for path citations in the prose.

    Same walk as `_path_tokens` (queue block and fenced blocks excluded) plus
    the `## Sandbox needs` section, and absolute-path citations are returned
    flagged rather than skipped.
    """
    out: list[tuple[int, str, int, bool]] = []
    in_needs = False
    for n, line, in_fence in _content_lines(text):
        if not in_fence and _HEADING_MARK_RE.match(line):
            if _NEEDS_HEADING_RE.match(line.strip()):
                in_needs = True
            elif _NEEDS_END_RE.match(line):
                in_needs = False
        if in_fence or in_needs:
            continue
        for m in _PATH_TOKEN_RE.finditer(line):
            token = m.group(1).replace("\\", "/")
            if token.rsplit(".", 1)[-1].lower() not in _PATH_EXTS:
                continue
            out.append((n, token, m.start(1), False))
        for m in _ABS_PATH_TOKEN_RE.finditer(line):
            token = m.group(1)
            if token.rsplit(".", 1)[-1].lower() not in _PATH_EXTS:
                continue
            out.append((n, token, m.start(1), True))
    return out


def _fenced_verification_commands(text: str) -> list[tuple[int, str, str]]:
    """(line, section heading, command) for each fenced command line inside the
    first `## Verification`/`## Tests` section.

    The general command sweep reads only tagged shell fences, so a run's own
    Verification commands in a bare ``` fence go unchecked until the run types
    them — the refusal moment the preflight exists to prevent. The section
    walk mirrors `_verification_paths`: first verif-word heading to the next
    h1/h2, fenced lines only, pasted-output shapes skipped. A fenced line
    counts when its lead word is a `_COMMAND_LEADS` word; each is then split
    on shell chains the same way the prose sweep splits them.
    """
    lines = _content_lines(text)
    heading_at = next((i for i, (_n, line, f) in enumerate(lines)
                       if not f and (m := _SECTION_HEAD_RE.match(line))
                       and any(w in m.group(1).lower() for w in _VERIF_WORDS)), None)
    if heading_at is None:
        return []
    section = lines[heading_at][1].strip()
    from directive_queue_mcp import sandbox

    out: list[tuple[int, str, str]] = []
    for n, line, in_fence in lines[heading_at + 1:]:
        if not in_fence and _SECTION_END_RE.match(line):
            break
        if not in_fence or _OUTPUT_LEAD_RE.match(line):
            continue
        lead = _LEAD_WORD_RE.match(line)
        if lead is None or lead.group(1).lower() not in _COMMAND_LEADS:
            continue
        out += [(n, section, cmd) for cmd in sandbox._command_lines(line)]
    return out


@check
def _dispatch_command_refused(text: str, path: Path, ctx: LintContext) -> list[Finding]:
    """Error per command a Devin/Aider run of this directive would be refused —
    the prose commands the general sweep sees, plus fenced command lines under
    `## Verification`/`## Tests`, whose findings name the section they came
    from."""
    if not ctx.dispatch:
        return []
    if ctx.state is None or ctx.state.assigned_to is None:
        return []
    from directive_queue_mcp import runner

    if ctx.state.assigned_to not in runner.DEVIN_AGENTS + runner.FREE_AGENTS:
        return []
    from directive_queue_mcp import config as qconfig, sandbox

    findings: list[Finding] = []
    seen: set[str] = set()
    for reason in sandbox.refused_commands(text):
        seen.add(reason)
        findings.append(Finding(path, None, "dispatch-command-refused", reason))
    fenced = _fenced_verification_commands(text)
    if fenced:
        # `_refused_reasons` is the allow/deny match `refused_commands` itself
        # applies — run per fenced line so the finding names its section.
        allow, deny = qconfig.load_devin_rules()
        for n, section, cmd in fenced:
            for reason in sandbox._refused_reasons([cmd], allow, deny, text):
                if reason in seen:
                    continue
                seen.add(reason)
                findings.append(Finding(
                    path, n, "dispatch-command-refused",
                    f"{reason} — fenced command under `{section}`"))
    return findings


@check
def _dispatch_check_command(text: str, path: Path, ctx: LintContext) -> list[Finding]:
    """Run the directive's `<!-- check: ... -->` on the base tip in a scratch
    worktree, under the `[dispatch] lint_test_timeout_s` cap. Runs only when
    ctx.run_check — `agentflow lint --dispatch` sets it always, and
    `[dispatch] lint_run_check = true` (default false) opts other
    dispatch-mode lints in; approve()/the tick never spawn it otherwise
    (2026-09-27 cleanroom: the run inside approve() reintroduced tick.lock
    stalls and concurrent suites). A non-zero exit is an error; a bare
    timeout — pytest or not — is not a failure, unless the command is a
    pytest invocation whose `--collect-only` retry also fails or times out.
    No marker means no check at all — precheck.review()'s "no check command"
    precedent, never a finding."""
    if not (ctx.dispatch and ctx.run_check):
        return []
    from agentflow_loop import precheck
    from agentflow_loop.directive_lint import _lint_test_timeout_s

    command = precheck.check_command(text)
    if command is None:
        return []
    run = getattr(ctx.seams, "run", None)
    if run is None:
        return []

    repo_root = _repo_root(ctx, path)
    git = ctx.seams.git
    base = (ctx.state.base_branch if ctx.state else None) \
        or ctx.seams.gates.default_branch(repo_root)
    base_ref = _resolved_ref(git, repo_root, base) or base
    timeout = _lint_test_timeout_s()

    # Next to the repo, never under TMPDIR - the worktree-add git subprocess
    # must not cross the dispatched env's basetemp/TMPDIR boundary.
    tree = Path(tempfile.mkdtemp(prefix="agentflow-lint-dispatch-",
                                 dir=repo_root.resolve().parent))
    try:
        code, out = git(repo_root, "worktree", "add", "--detach", "-f", str(tree), base_ref)
        if code != 0:
            return [Finding(path, None, "dispatch-check-failed",
                            f"could not create scratch worktree at {base_ref}: {_tail(out)}")]
        prepare = getattr(ctx.seams, "prepare", None)
        if prepare is not None:
            prepare(repo_root, tree)

        code, out = run(command, tree, timeout=timeout)
        if code == "timeout":
            if "pytest" not in command.lower():
                return []                        # a bare timeout is not a failure
            code, out = run(f"{command} --collect-only", tree, timeout=timeout)
            if code == 0:
                return []                        # clean collection: not a failure
            return [Finding(path, None, "dispatch-check-failed",
                            "test command timed out and `--collect-only` also failed "
                            f"({('timed out' if code == 'timeout' else 'exited ' + str(code))}): "
                            f"{_tail(out)}")]
        if code != 0:
            return [Finding(path, None, "dispatch-check-failed",
                            f"test command failed on the base "
                            f"(exited {code}): {_tail(out)}")]
        return []
    finally:
        cleanup = getattr(ctx.seams, "cleanup", None)
        if cleanup is not None:
            cleanup(tree)
        git(repo_root, "worktree", "remove", "--force", str(tree))
        git(repo_root, "worktree", "prune")


@check
def _dispatch_paths_exist(text: str, path: Path, ctx: LintContext) -> list[Finding]:
    """Errors for citations a dispatch cannot afford to hunt for: repo-relative
    paths missing from the base tip (`git check-ignore -v` explains a
    gitignored miss when it can). An absolute path is an error only when it
    points inside the directive's own repo checkout (`C:/GitHub/<repo>/...`);
    anywhere else it warns for one release (2026-09-27 cleanroom: the blanket
    error would have refused ~half the live queue). Directory citations
    without an extension aren't matched — the finding text says so."""
    if not ctx.dispatch:
        return []
    tokens = _dispatch_path_tokens(text)
    if not tokens:
        return []

    repo_root = _repo_root(ctx, path)
    git = ctx.seams.git
    base = (ctx.state.base_branch if ctx.state else None) \
        or ctx.seams.gates.default_branch(repo_root)
    base_ok = _ref_sha(git, repo_root, base) is not None
    from agentflow_loop import directive_lint_tree as dlt

    declared_new = dlt.declared_new_paths(text)

    # Gitignored files the dispatcher copies into every worktree are not dead
    # citations either - the target repo's manifest, loaded once here.
    from directive_queue_mcp.worktree import worktree_files
    manifest = {p.replace("\\", "/") for p in worktree_files(repo_root)}

    tracked: list[str] | None = None             # lazy: `git ls-tree` only on a miss
    lines = text.splitlines()
    findings: list[Finding] = []
    seen: set[str] = set()
    for n, token, _col, is_abs in tokens:
        if token in seen:
            continue
        seen.add(token)
        if is_abs:
            if _under_repo_root(token, repo_root):
                findings.append(Finding(
                    path, n, "dispatch-absolute-path",
                    f"cites absolute path `{token}` inside this repo's own "
                    "checkout — use a repo-relative path (directory paths "
                    "without an extension aren't matched)"))
            else:
                findings.append(Finding(
                    path, n, "dispatch-absolute-path",
                    f"cites absolute path `{token}` outside the worktree "
                    "(directory paths without an extension aren't matched)",
                    "warning"))
            continue
        if base_ok:
            code, _out = git(repo_root, "show", f"{base}:{token}")
            if code == 0:
                continue
        elif (repo_root / token).is_file():
            continue

        # A path the directive itself declares new - `<!-- new: -->`, "New
        # module", a Create:/New files: block - is missing at the base tip by
        # design: one warning covers every citation of the token.
        if token in declared_new:
            findings.append(Finding(
                path, n, "cited-path-new",
                f"cites `{token}` - not found at {base}, but the directive "
                "declares it new", "warning"))
            continue

        # Line-scoped exemptions live in directive_lint_path_exemptions; a
        # guardrail exemption leaves `seen` so a real citation of the same
        # token still reports.
        reason = exemption_reason(text, n, token, manifest)
        if reason is not None:
            if reason == "guardrail":
                seen.discard(token)
            continue

        if base_ok:
            if tracked is None:
                code, out = git(repo_root, "ls-tree", "-r", "--name-only", base)
                tracked = out.splitlines() if code == 0 else []
            full = resolve_cited_path(token, tracked)
            if full is not None:                 # unique shorthand for a real file
                continue

        line_text = lines[n - 1] if n and n <= len(lines) else ""
        if cited_as_absent(line_text):
            findings.append(Finding(
                path, n, "dispatch-path-unverified",
                f"cites `{token}` — not found"
                + (f" at {base}" if base_ok else " in the checkout")
                + ", but the line says it is absent or will be created",
                "warning"))
            continue

        explain = ""
        if base_ok:
            c_ignore, out_ignore = git(repo_root, "check-ignore", "-v", token)
            if c_ignore == 0 and out_ignore.strip():
                explain = f" ({out_ignore.strip()})"
        findings.append(Finding(
            path, n, "dispatch-path-missing",
            f"cites `{token}` — not found"
            + (f" at {base}" if base_ok else " in the checkout")
            + explain))
    return findings


# `<!-- lint-ignore: sandbox-wildcard-grant -->` waives this rule on its own
# bullet — the same line-scoped marker shape bare-python uses.
_IGNORE_WILDCARD_RE = re.compile(
    r"<!--\s*lint-ignore:\s*sandbox-wildcard-grant\s*-->")
_NEEDS_BULLET_RE = re.compile(r"^\s*[-*+]\s+(?P<body>.*?)\s*$")
_NEEDS_EXEC_RE = re.compile(r"^Exec\((?P<prefix>.*)\)$")
_COMMENT_RE = re.compile(r"<!--.*?-->")
_WILDCARD_CHARS = "*?["


@check
def _sandbox_wildcard_grant(text: str, path: Path, ctx: LintContext) -> list[Finding]:
    """`sandbox-wildcard-grant` — error per `## Sandbox needs` bullet whose
    `Exec(...)` contains a glob character (`*`, `?`, `[`). Exec grants are
    literal prefixes: `Exec(uv run pytest *)` matches nothing (the run RULES.md
    records dying on exactly that), and parse_needs' silent trailing-star fold
    or malformed drop never warned the author. Not dispatch-gated — the grant
    text is wrong at authoring time whoever the assignee is."""
    findings: list[Finding] = []
    in_needs = False
    for n, line, in_fence in _content_lines(text):
        if not in_fence and _HEADING_MARK_RE.match(line):
            if _NEEDS_HEADING_RE.match(line.strip()):
                in_needs = True
            elif _NEEDS_END_RE.match(line):
                in_needs = False
        if in_fence or not in_needs:
            continue
        if _IGNORE_WILDCARD_RE.search(line):
            continue
        bullet = _NEEDS_BULLET_RE.match(line)
        if bullet is None:
            continue
        body = _COMMENT_RE.sub("", bullet.group("body")).strip("`").strip()
        match = _NEEDS_EXEC_RE.match(body)
        if match is not None and any(c in match.group("prefix") for c in _WILDCARD_CHARS):
            findings.append(Finding(
                path, n, "sandbox-wildcard-grant",
                f"{body} — grants are literal prefixes; `*` matches nothing — "
                "write the exact command prefix the run will type"))
    return findings
