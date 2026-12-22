"""The dispatch-prompt contract (docs/prompts/CONTRACT.md).

Every prompt a run launches with is the same four named parts in a fixed
order - Invariants (the rules every lane gets verbatim), Task (the directive
body, untouched), Variant (per-model phrasing - the only part a candidate may
change) and Verification (the report close, verbatim).

A lane's variant lives at ``docs/prompts/variants/<lane>.md``, with
``default.md`` as the baseline every lane falls back to. The file holds the
prompt's rules body - the run of fixed text between the task head and the
report close - because that is the part a model may legitimately want phrased
differently (worked example, how much it wants spelled out). It must carry
every invariant below verbatim: a variant that restates or weakens one is
refused, since the invariants are the one piece no model gets to rephrase.

``assemble`` is the seam ``runner.build_prompt`` calls. The caller hands in
the prompt text it built and gets it back with the lane's body in place of
the default's - the baseline text itself marks the region to swap. With no
variant file, or only the untouched default, the text returns unchanged:
byte-identical to what the dispatcher has always sent.
"""

from __future__ import annotations

import re
from pathlib import Path

#: The harness checkout's variant directory: ``<lane>.md`` per lane plus the
#: ``default.md`` baseline. Under the repo, so a promoted variant ships with
#: the code it tunes to every install.
VARIANTS_DIR = Path(__file__).resolve().parents[3] / "docs" / "prompts" / "variants"

#: A lane names a file, never a path: the variant lookup builds
#: ``variants_dir/<lane>.md`` from the raw string, so anything that could
#: climb out of the directory - ``..``, a slash, a backslash, a drive or
#: separator of any kind - is refused before a path is ever built.
_LANE_RE = re.compile(r"[A-Za-z0-9._-]+")

#: A variant file's size ceiling: the rules body is ~8 KB, so 64 KB leaves
#: generous room for phrasing and a worked example while refusing a file that
#: was never a prompt (a multi-MB drop would otherwise be read whole and
#: spliced into every dispatch on that lane).
MAX_VARIANT_BYTES = 64 * 1024

#: The named invariants a variant file must carry verbatim. The check is
#: substring presence over the variant's text - a variant may reflow
#: or reword the rest of the body, but every one of these must appear
#: byte-for-byte or the file is refused. The last one lives in the prompt's
#: task head rather than the rules body, so the checked-in default cannot
#: carry it without changing the dispatched text: it binds lane variant
#: files, never the baseline itself (default.md is trusted - it IS the
#: baseline the earlier invariants were distilled from).
INVARIANTS = (
    # the deletion refusal (deletions are refused on purpose, never worked around)
    "git push --force, git reset --hard, git rm, git merge/rebase/stash are "
    "refused on purpose, not by accident; a variant of the same operation is "
    "refused too",
    # the test-count requirement
    "`--lf` is the inner loop, never a substitute for the reported "
    "full-suite tail a Verification section asks for",
    # the one-command-per-call rule
    "One command per shell call, always: no |, no &&, no ;, no redirects (2>, >, >>), and "
    "no cd prefix - the working directory is already the worktree, so `cd <path> && "
    "<command>` is two commands chained together and the whole chain is refused. Use the "
    "built-in Read, Grep and Glob tools to read and search files instead of a shell command; "
    "never run python -c or any other interpreter one-liner. If a task needs several steps, "
    "run them as separate calls, one at a time.",
    # the report shape
    "If a command is refused, stop and call set_directive_status with "
    "status='Blocked' and the refused command in note",
    # the default-branch push refusal (lives in the task head; binds variant
    # files, not the baseline - see the comment above)
    "never merge, rebase onto, or push to the default branch",
)


class PromptContractError(ValueError):
    """A variant file broke the contract - refused, never silently used."""


def _body_file(variants_dir: Path, lane: str | None) -> Path | None:
    """The variant file for `lane`: variants/<lane>.md when present, the
    default otherwise; None when the directory holds neither.

    `lane` is a file name, never a path: ``..``, separators and anything
    outside [A-Za-z0-9._-] refuse outright, and the resolved file must stay
    inside `variants_dir` - a checked-in symlink cannot smuggle a body in
    from outside the variants directory."""
    if lane:
        lane = str(lane)
        if not _LANE_RE.fullmatch(lane) or ".." in lane:
            raise PromptContractError(
                f"variant lane {lane!r} is not a file name - expected "
                "[A-Za-z0-9._-]+ with no '..' and no path separators")
        root = variants_dir.resolve()
        path = (root / f"{lane}.md").resolve()
        if not path.is_relative_to(root):
            raise PromptContractError(
                f"variant lane {lane!r} resolves outside {root} - refused")
        if path.is_file():
            return path
    default = variants_dir / "default.md"
    return default if default.is_file() else None


def _check_invariants(body: str, source: Path) -> None:
    missing = [text for text in INVARIANTS if text not in body]
    if missing:
        raise PromptContractError(
            f"variant {source} does not carry the invariant block verbatim - "
            f"{len(missing)} of {len(INVARIANTS)} invariant(s) absent or "
            "altered; restating or weakening one is refused")


def _splice(directive_text: str, body: str, variants_dir: Path) -> str:
    """`directive_text` with the default rules body swapped for `body` - the
    Variant-part substitution assemble performs. Returns the text unchanged
    when the default file is missing or empty, or when its text is not in
    the prompt: the contract only swaps a region it can find. The prompt
    library's assemble uses the same seam - a keyed template is a Variant
    body too, only the lookup differs."""
    default = variants_dir / "default.md"
    baseline = default.read_text(encoding="utf-8").strip() \
        if default.is_file() else ""
    if not baseline or baseline not in directive_text:
        return directive_text
    return directive_text.replace(baseline, body, 1)


def assemble(directive_text: str, *, lane: str | None = None,
             variants_dir=None) -> str:
    """Build the prompt for `lane` from the contract's four parts.

    ``directive_text`` is the caller's assembled text - Invariants, Task and
    Verification as the dispatcher already composes them, with the default
    rules body in the middle. The Variant part comes from
    ``variants/<lane>.md`` (``default.md`` when the lane has none): the
    default body's own text marks the region, and the lane's body is spliced
    in its place. Returns ``directive_text`` unchanged when no variant file
    exists, when the lane's file is the untouched default, or when the text
    does not carry the baseline body at all - today that means byte-identical
    output until a lane's first variant ships. Pure: files are read, never
    written.
    """
    root = Path(variants_dir) if variants_dir is not None else VARIANTS_DIR
    path = _body_file(root, lane)
    if path is None:
        return directive_text
    if path.stat().st_size > MAX_VARIANT_BYTES:
        raise PromptContractError(
            f"variant {path} is over the {MAX_VARIANT_BYTES}-byte cap - "
            "a file that size was never a prompt body; refused, never spliced")
    body = path.read_text(encoding="utf-8").strip()
    default = root / "default.md"
    # The invariant check binds lane variant files. The last invariant lives
    # in the prompt's task head, outside the swappable body, so the checked-in
    # default cannot carry it without changing the dispatched text - and the
    # default is the trusted baseline the check protects anyway.
    if path.resolve() != default.resolve():
        _check_invariants(body, path)
    return _splice(directive_text, body, root)
