"""Test integrity for a review branch: deleted, skipped or weakened tests.

A branch can satisfy the "0 failing / 0 skipped" floor while cheating - delete
the failing test, mark it skipped, weaken its assertions, or append `|| true`
to the test command. The only inputs are `git diff` outputs through
`seams.git(repo_path, *args) -> (code, out)`; there is no model call and no
filesystem read here.
"""

from __future__ import annotations

import re

# In a test file, removed assert/expect lines must outnumber added ones by at
# least this much before it is reported (a heuristic - "review by hand").
MIN_ASSERT_DROP = 3

_TEST_DEF_RE = re.compile(r"^\s*(?:async\s+def|def)\s+(test_\w+)")
_JS_DEF_RE = re.compile(r"^\s*(?:it|test|describe)\s*\(\s*['\"`]([^'\"`]+)")
_JS_DEF_ANY_RE = re.compile(r"^\s*(?:it|test|describe)\s*\(")
_XPREFIX_RE = re.compile(r"\b(?:xit|xdescribe)\s*\(")

_SKIP_MARKERS = (
    "pytest.mark.skip", "pytest.skip(", "mark.xfail", "@unittest.skip",
    ".skip(", ".todo(", "it.skip", "test.skip",
)

# A skip marker is excused when its justification is written down next to
# it (owner ruling 2026-12-09, decisions register I-02): a non-empty string
# literal in the marker call's own `reason=` slot (pytest/unittest), or an
# explicit `allow-skip` / `allow_skip` pragma inside a comment (`#` in
# Python, `//` elsewhere) on the marker's line or the lines of its still-open
# call. A wrapped call is followed only while its parentheses are unbalanced
# and only through added lines of the same hunk - contiguous in the new
# file - so an unrelated later line never excuses a bare marker. Anything
# else still flags: "careful use" means the reason is written down, not that
# skips are free.
_REASON_RE = re.compile(
    r"\breason\s*=\s*[rRbBuUfF]{0,2}(\"\"\"|\'\'\'|\"|\')(.*?)\1", re.DOTALL)
_PRAGMA_RE = re.compile(r"\ballow[-_]skip\b")
_CALL_OPEN_RE = re.compile(r"[@\w.]*\s*\(")
_TEST_COMMANDS = ("pytest", "vitest", "npm test", "npx vitest")
_MASKERS = ("|| true", "-DskipTests", "--no-tests")
_ASSERT_RE = re.compile(r"\bassert\b|expect\s*\(")

# Findings 1-2: a directive carrying <!-- allow-test-removal --> may remove
# tests whose behaviour is gone; the pre-check reports these as facts.
_REMOVAL_PREFIXES = ("deleted test file", "removed tests")

# The extension set "source or test file" means for the emptied-file severity
# rule - the same suffixes _is_test_file's last clause already checks.
_SOURCE_SUFFIXES = (".py", ".ts", ".tsx")


def is_removal(finding: str) -> bool:
    """True for findings a directive may allow with <!-- allow-test-removal -->."""
    return finding.startswith(_REMOVAL_PREFIXES)


def is_source(path: str) -> bool:
    """True for a source/test file by extension - the set an emptied-file
    finding Blocks on; an emptied file of any other kind only annotates."""
    return path.replace("\\", "/").rsplit("/", 1)[-1].endswith(_SOURCE_SUFFIXES)


def _numstat_paths(out: str) -> list[str]:
    """`git diff --numstat` rows that could be an emptied file: every path with
    no added lines (`0`, or `-` for a binary) - a file zero bytes at head shows
    only deletions. The path is the last tab field (renames read as `a => b`,
    which cat-file then fails to find and drops)."""
    return [f[-1] for line in out.splitlines()
            if len(f := line.split("\t")) >= 3 and f[0] in ("0", "-")]


def emptied_files(diff_numstat_or_names, base_sizes, head_sizes) -> list[str]:
    """Sorted paths that had content at base and are exactly zero bytes at
    head; the first argument is `git diff --numstat` output or an iterable of
    names. A path absent from head_sizes is a deletion - the mass-deletion
    guard's business, not this check's - and a path already empty at base was
    never this branch's doing."""
    names = (_numstat_paths(diff_numstat_or_names)
             if isinstance(diff_numstat_or_names, str) else diff_numstat_or_names)
    return sorted(p for p in names
                  if (base_sizes.get(p) or 0) > 0 and head_sizes.get(p) == 0)


def emptied(repo_path, base, head, seams) -> list[str] | None:
    """The branch's emptied files through the seams: one `git diff --numstat`
    narrows to candidate paths, then `git cat-file -s <ref>:<path>` (a read op
    already allowlisted) gives each candidate's blob size - a nonzero exit
    means the path is not tracked at that ref, so added and deleted paths
    simply have no size. None when the numstat diff itself failed, so the
    caller can record a fact the way the mass-deletion check does."""
    code, out = seams.git(repo_path, "diff", "--numstat", f"{base}...{head}")
    if code != 0:
        return None

    def size(ref, path):
        code, text = seams.git(repo_path, "cat-file", "-s", f"{ref}:{path}")
        try:
            return int(text.strip()) if code == 0 else None
        except (AttributeError, ValueError):
            return None
    head_sizes = {p: size(head, p) for p in _numstat_paths(out)}
    base_sizes = {p: size(base, p) for p in head_sizes if head_sizes[p] == 0}
    return emptied_files(out, base_sizes, head_sizes)


def _is_test_file(path: str) -> bool:
    parts = path.replace("\\", "/").split("/")
    name = parts[-1]
    if name.startswith("test_") and name.endswith(".py"):
        return True
    if name.endswith("_test.py"):
        return True
    if name.endswith((".test.ts", ".test.tsx", ".spec.ts", ".spec.tsx")):
        return True
    return "tests" in parts[:-1] and name.endswith(_SOURCE_SUFFIXES)


def _name_status(out: str) -> list[tuple[str, str]]:
    """`git diff --name-status` lines -> (status letter, path); renames -> new path."""
    entries = []
    for line in out.splitlines():
        fields = line.split("\t")
        if len(fields) >= 2:
            entries.append((fields[0][0], fields[-1]))
    return entries


def _unquote(path: str) -> str:
    return path[1:-1] if len(path) > 1 and path.startswith('"') and path.endswith('"') else path


def _parse_hunks(out: str) -> dict[str, list[tuple[list[str], list[str]]]]:
    """`git diff -U0` -> {new path: [(removed lines, added lines) per hunk]}.

    With -U0 hunks hold only +/- lines; `+++`/`---` headers appear only before
    the first `@@` of a file, so tracking "inside a hunk" keeps a line whose
    content happens to start with `+++` from being mistaken for a header.
    A hunk's added lines are contiguous in the new file; two hunks' are not.
    """
    files: dict[str, list[tuple[list[str], list[str]]]] = {}
    current: str | None = None
    in_hunk = False
    for line in out.splitlines():
        if in_hunk and current is not None and line.startswith("+"):
            files[current][-1][1].append(line[1:])
            continue
        if in_hunk and current is not None and line.startswith("-"):
            files[current][-1][0].append(line[1:])
            continue
        if line.startswith("diff --git "):
            current, in_hunk = None, False
        elif line.startswith("+++ "):
            path = _unquote(line[4:].strip())
            current = None if path == "/dev/null" else path.removeprefix("b/")
            if current is not None:
                files.setdefault(current, [])
        elif line.startswith("@@ "):
            in_hunk = True
            if current is not None:
                files[current].append(([], []))
    return files


def _parse_patch(out: str) -> dict[str, tuple[list[str], list[str]]]:
    """`git diff -U0` -> {new path: (removed lines, added lines)}, all hunks."""
    return {path: ([r for rem, _ in hunks for r in rem],
                   [a for _, add in hunks for a in add])
            for path, hunks in _parse_hunks(out).items()}


def _test_name(line: str) -> str | None:
    """The name a def line gives a test: `test_x`, the `it("...")` string, or
    for a nameless JS call the line itself so an identical re-add still matches."""
    m = _TEST_DEF_RE.match(line)
    if m:
        return m.group(1)
    m = _JS_DEF_RE.match(line)
    if m:
        return m.group(1)
    if _JS_DEF_ANY_RE.match(line):
        return line.strip()
    return None


def _is_skip(line: str) -> bool:
    return any(m in line for m in _SKIP_MARKERS) or bool(_XPREFIX_RE.search(line))


def _marker_pos(line: str) -> int:
    """Where the first skip marker starts in `line` (-1 for none)."""
    hits = [i for m in _SKIP_MARKERS if (i := line.find(m)) >= 0]
    if (x := _XPREFIX_RE.search(line)):
        hits.append(x.start())
    return min(hits, default=-1)


def _scan(lines: list[str], i: int, col: int, comment: str, depth: int):
    """Walk `lines[i][col:]` onward, string- and comment-aware, while `depth`
    parentheses stay open - and only through `lines`, one hunk's added lines.
    Returns (code, comments): the call's code text until its parentheses
    balance, and every comment on the lines walked (the rest of the closing
    line included, so a trailing pragma counts)."""
    code: list[str] = []
    comments: list[str] = []
    quote = ""
    while i < len(lines):
        line, j = lines[i], col
        while j < len(line):
            in_call = depth > 0
            if quote:
                if line[j] == "\\":
                    step = 2
                elif line.startswith(quote, j):
                    step, quote = len(quote), ""
                else:
                    step = 1
            elif line.startswith(comment, j):
                comments.append(line[j + len(comment):])
                break
            elif line[j] in "\"'`":
                quote = line[j:j + 3] if line[j:j + 3] in ('"""', "'''") else line[j]
                step = len(quote)
            else:
                step = 1
                if in_call:
                    depth += (line[j] == "(") - (line[j] == ")")
            if in_call:
                code.append(line[j:j + step])
            j += step
        if quote in ("'", '"'):
            quote = ""                    # a one-line string cannot wrap
        if depth == 0 and not quote:
            break
        code.append("\n")
        i, col = i + 1, 0
    return "".join(code), "\n".join(comments)


def _skip_excused(lines: list[str], i: int, py: bool = True) -> bool:
    """True when the skip marker on `lines[i]` (one hunk's added lines)
    carries its justification: a non-empty `reason=` string literal inside
    the marker's own call, or an allow-skip pragma in a comment on the
    marker line or the lines its still-open call wraps over."""
    line = lines[i]
    pos = _marker_pos(line)
    if pos < 0:
        return True
    comment = "#" if py else "//"
    m = _CALL_OPEN_RE.match(line, pos)
    if m:
        code, comments = _scan(lines, i, m.end(), comment, 1)
    else:
        code, comments = _scan(lines, i, pos, comment, 0)
    reason = any(r.group(2).strip() for r in _REASON_RE.finditer(code))
    return reason or bool(_PRAGMA_RE.search(comments))


def _masks_tests(line: str) -> bool:
    return (any(c in line for c in _TEST_COMMANDS)
            and any(m in line for m in _MASKERS))


def check(repo_path, base, branch, seams) -> list[str]:
    """Findings about tests deleted, skipped or weakened on `branch` since
    `base`; an empty list means the diff is clean."""
    code, out = seams.git(repo_path, "diff", "--name-status", f"{base}...{branch}")
    if code != 0:
        return [f"could not inspect the diff (git exit {code})"]
    entries = _name_status(out)

    findings = [f"deleted test file {p}"
                for p in sorted({p for s, p in entries if s == "D" and _is_test_file(p)})]
    added_test = any(s == "A" and _is_test_file(p) for s, p in entries)

    test_paths = sorted({p for _, p in entries if _is_test_file(p)})
    patch: dict[str, tuple[list[str], list[str]]] = {}
    hunks: dict[str, list[tuple[list[str], list[str]]]] = {}
    if test_paths:
        code, out = seams.git(repo_path, "diff", "-U0", f"{base}...{branch}",
                              "--", *test_paths)
        if code != 0:
            findings.append(f"could not inspect test changes (git exit {code})")
        else:
            hunks = _parse_hunks(out)
            patch = {p: ([r for rem, _ in h for r in rem],
                         [a for _, add in h for a in add])
                     for p, h in hunks.items()}

    for path in sorted(patch):
        removed, added = patch[path]
        added_names = {n for line in added if (n := _test_name(line))}
        lost = sorted({n for line in removed
                       if (n := _test_name(line)) and n not in added_names})
        if lost:
            # Renaming one of two same-named tests (the second shadows the first, so only
            # one ever ran) removes a def line but no test: a name still defined in the
            # branch's copy of the file is not lost.
            code, text = seams.git(repo_path, "show", f"{branch}:{path}")
            if code == 0:
                kept = {n for line in text.splitlines() if (n := _test_name(line))}
                lost = [n for n in lost if n not in kept]
        if lost:
            findings.append(f"removed tests in {path}: {', '.join(lost)}")

    for path in sorted(hunks):
        py = path.endswith(".py")
        if any(_is_skip(line) and not _skip_excused(added, i, py)
               for _, added in hunks[path] for i, line in enumerate(added)):
            findings.append(f"new skip marker in {path}")

    # A masked test command hides failures wherever the line lands, so this one
    # scans the whole diff, not just test files.
    if entries:
        code, out = seams.git(repo_path, "diff", "-U0", f"{base}...{branch}")
        if code != 0:
            findings.append(f"could not inspect the full diff (git exit {code})")
        else:
            findings += [f"masked test command in {p}"
                         for p, (_, added) in sorted(_parse_patch(out).items())
                         if any(_masks_tests(line) for line in added)]

    if not added_test:
        for path in sorted(patch):
            removed, added = patch[path]
            r = sum(1 for line in removed if _ASSERT_RE.search(line))
            a = sum(1 for line in added if _ASSERT_RE.search(line))
            if r - a >= MIN_ASSERT_DROP:
                findings.append(f"fewer assertions in {path} "
                                f"(removed {r}, added {a}) - review by hand")

    return findings
