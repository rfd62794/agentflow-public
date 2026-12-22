"""`verification-paths`: every repo-relative path a Verification section names
must exist at the base the run starts from.

Queue_Done_Path_Interactive_Claude_Directive.md pointed its architecture test
at `packages/loop/tests_loop/test_architecture.py`; the real file lives under
`packages/core/tests_core/`, and the run found out only when its own
verification command failed at the very end. `_citations` cannot catch that
class of typo: it skips fenced code on purpose (a path in a fence is
illustration, not a claim about the base) and Verification commands live in
fences. This check reads only the Verification (or Tests) section — fences
included — and existence-checks every path-shaped token against
`git cat-file -e <base>:<path>`: never the working tree, never the command
itself.

Its own module for the same reason directive_lint_checks split out of
directive_lint — the architecture ratchet caps a source file at 600 lines and
both were near it. Registered the same way: directive_lint imports this module
on its tail, after `check`/`Finding`/`LintContext`/`CHECKS` exist, so the
`@check` below lands on the shared registry at import time.
"""

from __future__ import annotations

import re
from pathlib import Path

from agentflow_loop.directive_lint import Finding, LintContext, check
from agentflow_loop.directive_lint_checks import (
    _ABSOLUTE_RE,
    _content_lines,
    _HEADING_RE,
    _ref_sha,
    _resolved_ref,
    _SECTION_END_RE,
    _VERIF_WORDS,
)

# A path-shaped token: word characters, dots and the separators a repo-relative
# path uses — anything else (`=`, `(`, a stray quote) makes it a command
# fragment, not a path. Unlike _path_tokens there is no extension filter:
# `git cat-file` answers for directories too, and a directory handed to a test
# runner is a path.
_PATHISH_RE = re.compile(r"[A-Za-z0-9_.@+~-]+(?:/[A-Za-z0-9_.@+~-]+)+/?$")
_NODE_ID_RE = re.compile(r"::.*$")               # a pytest node id: a/b.py::test_x
_LINE_REF_RE = re.compile(r":\d+(?:-\d+)?$")     # a/b.py:12, a/b.py:12-30
_COMMENT_RE = re.compile(r"<!--.*?-->")
_GLOB_CHARS = "*?[]{}"
# A command line in the section: fenced, or its first word is a runner/shell
# lead. Pathish tokens there are arguments - checked unconditionally. On any
# other line (tables, blockquotes, prose) a token only counts when its last
# segment carries a file extension - `before/after`, `passed/failed/skipped`,
# `563/251` and `provider/model` slugs are word pairs, not paths (mail #1609).
_COMMAND_LEADS = frozenset({
    "uv", "uvx", "npx", "npm", "pnpm", "yarn", "bun", "deno", "node", "pytest",
    "python", "python3", "pip", "pip3", "git", "gh", "bash", "sh", "zsh",
    "pwsh", "powershell", "cmd", "cargo", "make", "just", "task", "docker",
    "cd", "curl", "wget", "tar", "unzip", "rg", "ls", "cat", "cp", "mv",
    "rm", "mkdir", "touch", "echo", "env", "xargs", "schtasks", "winget",
})
_LEAD_WORD_RE = re.compile(r"^[\s>|#$*\-.\d]*([A-Za-z_][\w.-]*)\b")
_EXT_RE = re.compile(r"\.[A-Za-z0-9]{1,8}$")
_CD_PREFIX_RE = re.compile(r"^\s*cd\s+([^\s;&|]+)\s*&&")
# A pasted test-run output line inside a fence — `FAIL <path> > <test>`,
# `Test Files  N passed`, a `at ...` stack frame, a diff header, an npm tail.
# It is diagnostic text, not a command: its path tokens are the runner's
# display paths (relative to wherever it ran) and never an existence claim —
# the Lua_Executor `FAIL tests/test_lua_executor_deep_args.ts > ...` false
# positive (the file is declared new under `ts/tests/`).
_OUTPUT_LEAD_RE = re.compile(
    r"^\s*(?:FAIL\b|PASS\b|ok\b|not ok\b|Error\b|Test Files\b|Tests?\s+\d|"
    r"at\s+\S+\s*\(|added\s+\d+\s+packages?|\+\+\+|---|@@|\d+\s+(?:passed|"
    r"failed|skipped|error)s?\b)")


def _verification_path_tokens(line: str) -> list[str]:
    """Repo-relative path candidates on one Verification-section line.

    A candidate must contain `/` (a bare `pytest` or `test_foo.py` is a command
    word, not a path), consist of path characters only, and be neither a URL
    (a `:` survives node-id/line-suffix stripping), nor absolute (the same
    `_ABSOLUTE_RE` `_path_tokens` applies), nor a flag (`-x`), nor a glob, nor
    a `..` escape.
    """
    out: list[str] = []
    for raw in _COMMENT_RE.sub(" ", line).split():
        token = raw.strip("\"'`()[]{}<>")
        token = _NODE_ID_RE.sub("", token)
        token = _LINE_REF_RE.sub("", token)
        token = token.replace("\\", "/").rstrip(".,;/")
        while token.startswith("./"):
            token = token[2:]
        if not token or "/" not in token:
            continue
        if token.startswith("-") or ":" in token:
            continue                             # a flag; a URL/drive/scp-shaped token
        if _ABSOLUTE_RE.match(token):
            continue                             # C:/..., /abs, ~/, UNC
        if ".." in token:
            continue                     # a `..` escape or a rev range (HEAD..origin/main)
        if any(c in token for c in _GLOB_CHARS):
            continue                             # a glob pattern, not one path
        if not _PATHISH_RE.match(token):
            continue
        out.append(token)
    return out


@check
def _verification_paths(text: str, path: Path, ctx: LintContext) -> list[Finding]:
    """Every repo-relative path the Verification (or Tests) section names —
    fenced or not — exists at the run's base. Missing and named nowhere else in
    the directive is an error (a typo or a moved file, with a same-basename
    suggestion when `git ls-tree` has one); missing but also named in the prose
    is a warning, since the run presumably creates it (`<!-- new: <path> -->`
    silences that). A git seam that errors on a path produces no finding for
    it — never a false error."""
    lines = _content_lines(text)
    heading_at = next((i for i, (_n, line, _f) in enumerate(lines)
                       if (m := _HEADING_RE.match(line))
                       and any(w in m.group(1).lower() for w in _VERIF_WORDS)), None)
    if heading_at is None:
        return []                            # verification-missing is _verification_section's
    section: list[tuple[int, str, bool]] = []
    for n, line, in_fence in lines[heading_at + 1:]:
        # A `#`-led line inside a fence is a comment, not the next h1/h2.
        if _SECTION_END_RE.match(line) and not in_fence:
            break
        section.append((n, line, in_fence))

    def _command_line(line: str, fenced: bool) -> bool:
        if fenced:
            return True
        lead = _LEAD_WORD_RE.match(line)
        return bool(lead and lead.group(1).lower() in _COMMAND_LEADS)

    seen: set[str] = set()
    candidates: list[tuple[int, str, str | None]] = []  # (line, token, cd dir)
    for n, line, in_fence in section:
        if _OUTPUT_LEAD_RE.match(line):
            continue                 # pasted run output — never a path claim
        command = _command_line(line, in_fence)
        cd = _CD_PREFIX_RE.match(line)
        cd_dir = cd.group(1).strip("./") if cd else None
        for token in _verification_path_tokens(line):
            if not command and not _EXT_RE.search(token.rsplit("/", 1)[-1]):
                continue           # prose word-pair/slug - not a path claim
            if token not in seen:
                seen.add(token)
                candidates.append((n, token, cd_dir))
    if not candidates:
        return []

    git = ctx.seams.git
    repo_root = ctx.workspace_root / ctx.repo if ctx.repo else ctx.workspace_root
    state = ctx.state
    if state is not None and state.base_commit:
        # A Base commit row is a sha: it either resolves or there is no base.
        base = state.base_commit if _ref_sha(git, repo_root, state.base_commit) else None
    else:
        wanted = (state.base_branch if state is not None else None) \
            or ctx.seams.gates.default_branch(repo_root)
        base = _resolved_ref(git, repo_root, wanted)
    if base is None:
        return []                            # nothing resolves — skip silently

    section_lines = {n for n, _line, _f in section} | {lines[heading_at][0]}
    elsewhere = [line for n, line, _f in lines if n not in section_lines]

    def _named_elsewhere(token: str) -> bool:
        """The token appears outside the Verification section as a whole word —
        `x/a/b.py` does not count as naming `a/b.py`."""
        pat = re.compile(r"(?<![\w./\\-])" + re.escape(token) + r"(?![\w/\\-])")
        return any(pat.search(line) for line in elsewhere)

    def _declared_new(token: str) -> bool:
        """A `<!-- new: <path> -->` marker anywhere in the prose."""
        pat = re.compile(r"<!--\s*new:\s*" + re.escape(token) + r"\s*-->")
        return any(pat.search(line) for _n, line, _f in lines)

    tree: list[str] | None = None            # lazy — only a real error needs ls-tree
    findings: list[Finding] = []
    for n, token, cd_dir in candidates:
        try:
            rcode, _r = git(repo_root, "rev-parse", "--verify", "--quiet",
                            "--end-of-options", token)
        except Exception:                    # noqa: BLE001 - a failing seam says nothing
            rcode = -1
        if rcode == 0:
            continue            # a git ref (origin/main, upstream/<branch>) - not a path
        exists = False
        for probe in ((f"{cd_dir}/{token}" if cd_dir else None), token):
            if probe is None:
                continue
            try:
                code, _out = git(repo_root, "cat-file", "-e", f"{base}:{probe}")
            except Exception:                # noqa: BLE001 - a failing seam says nothing
                continue
            if code == 0:
                exists = True                # present at base (cd-relative or not)
                break
            if code == -1:
                exists = None                # the seam itself could not answer
                break
        if exists is not False:
            continue
        if _declared_new(token):
            continue                         # the author marked it intentionally new
        if _named_elsewhere(token):
            findings.append(Finding(
                path, n, "verification-path-new",
                f"Verification names `{token}` — not present at {base} but named "
                "elsewhere in the directive, so the run presumably creates it; "
                f"confirm it is meant to be new (or mark it `<!-- new: {token} -->`)",
                "warning"))
            continue
        if tree is None:
            try:
                tcode, tout = git(repo_root, "ls-tree", "-r", "--name-only", base)
                tree = tout.splitlines() if tcode == 0 else []
            except Exception:                # noqa: BLE001 - no tree, no suggestion
                tree = []
        basename = token.rsplit("/", 1)[-1]
        suggestion = next((t for t in tree if t.rsplit("/", 1)[-1] == basename), None)
        findings.append(Finding(
            path, n, "verification-path-missing",
            f"Verification names `{token}` — not present at {base} and named "
            "nowhere else in the directive (a typo or a moved file)"
            + (f"; did you mean {suggestion}" if suggestion else "")))
    return findings
