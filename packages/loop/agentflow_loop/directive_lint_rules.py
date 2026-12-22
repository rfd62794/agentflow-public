"""directive_lint_rules — the small pure helpers the lint checks share:
the `*_KEY` save-slot value heuristic, the bare-invocation grammar, the
lint cache key and its rules version.

Their own module for the same reason directive_lint_verification_checks
split out: the architecture ratchet caps a source file at 600 lines and
both directive_lint and directive_lint_checks were at the line. No imports
from directive_lint or directive_lint_checks here — that keeps the tail-
import convention (directive_lint -> checks modules) a one-way edge.
"""

from __future__ import annotations

import re
from pathlib import Path

from agentflow_loop.lint_cache_key import rules_version


def _cache_key(path: Path, state_mtime: float | None = None,
               head_sha: str | None = None) -> str:
    """A cache key for (path, mtime, branch head sha if any, rules version)."""
    mtime_str = f"{state_mtime:.1f}" if state_mtime else "0"
    sha_str = (head_sha[:8] if head_sha else "none")
    return f"{path}|{mtime_str}|{sha_str}|v{rules_version()}"


# A segment that turns a `*_KEY` value back into credential territory: a
# secret-ish word, or a digit-bearing 4+-char run of hex characters (the
# fragment shape of a real token tail).
_STORAGE_BAD_WORDS = {"secret", "password", "token", "live", "prod", "key",
                      "pass", "whsec"}
_STORAGE_HEX_FRAG_RE = re.compile(r"[0-9a-fA-F]{4,}")


def _benign_storage_value(value: str) -> bool:
    """A `*_KEY = 'name'` value that is a save-slot/storage identifier, not a
    credential (review #1614): word characters in ONE case with separators, at
    least two plain word segments, and no segment that looks credential —
    no secret-ish word (secret/password/token/live/prod/key/pass/whsec) and no
    digit-bearing 4+-char hex-looking fragment. A `_vN`-style state suffix is
    a version marker, benign; `derby_sim_state_v1` and `voiddrift_tutorial_seen`
    are identifiers, `my_secret_password_123` and `prod_live_token_8f3a` are not.
    """
    if not (re.fullmatch(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)+", value)
            or re.fullmatch(r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+", value)):
        return False
    plain = 0
    for seg in value.split("_"):
        if re.fullmatch(r"[A-Za-z]+", seg):
            plain += 1
            if seg.lower() in _STORAGE_BAD_WORDS:
                return False
            continue
        if re.fullmatch(r"v\d+", seg):
            continue                                    # a benign _v1-style suffix
        if any(c.isdigit() for c in seg):
            if len(seg) >= 4 and _STORAGE_HEX_FRAG_RE.fullmatch(seg):
                return False                            # a hex credential fragment
            if not re.fullmatch(r"[a-z0-9]+|[A-Z0-9]+", seg):
                return False
            continue                                    # a short non-hex suffix
        return False                                    # anything else is not benign
    return plain >= 2


# A bare `python`/`pip`/`pytest` invocation — and only an invocation: the word
# must sit in command position — line start modulo whitespace and an optional
# list/prompt marker (`- `, `* `, `> `, `$ `, `1. `), or right after a shell
# separator. `)` is deliberately absent: ") pytest" is a closed paren in
# prose, not a subshell. "Run the pytest line again" and "the `pytest` suite"
# are mentions, not calls (the Polish_Wire_Rust_TierA and ZipVerifier false
# positives, 2026-10-04). `uv run` stays waived at the call site.
_BARE_PY_RE = re.compile(
    r"(?:^\s*(?:(?:[-*+>]|\$|\d{1,3}[.)])\s+)?|[;|&(]\s*)\s*"
    r"(?:python|pip|pytest)\b")
# ...or the word starts a command inside a code span: `pytest -q tests/` flags,
# a bare `pytest` span is the tool named in prose and does not. Spans are split
# on backticks and each checked on its own — a regex must never run across two
# spans and read the prose BETWEEN them as code (the Wire_Rust `(9 new). Run
# the pytest line` false positive, review #1614).
_BARE_PY_SPAN_CMD_RE = re.compile(
    r"(?:^\s*(?:(?:[-*+>]|\$|\d{1,3}[.)])\s+)?|[;|&(]\s*)\s*"
    r"(?:python|pip|pytest)\s+\S")


def _code_spans(line: str) -> list[str]:
    """The `...`-delimited inline-code regions of a line — split, not regexed,
    so the prose between two spans is never mistaken for span content."""
    return line.split("`")[1::2]


# --- the `secret` check's regex-source skip (Small_Fixes_6 (e)) -----------------

# A fence delimiter with its info-string tag — ```regex opens the one fence
# whose body is pattern source by declaration, never credential material.
_FENCE_TAG_RE = re.compile(r"^\s*```(\w*)")

# One side of a `|`-alternation of the known token prefixes. TWO hits on one
# line is the regex-source shape (`ghp_|gho_|sk-`, `KEY=|token|Bearer\s`); a
# single `| ghp_...` can still be a real token sitting in a table cell, so one
# hit alone never skips the line.
_PREFIX_ALT_RE = re.compile(
    r"(?:ghp_|gho_|github_pat_|sk-ant-|xox[bp]-|AKIA|AIza|Bearer)\s*\|"
    r"|\|\s*(?:ghp_|gho_|github_pat_|sk-ant-|xox[bp]-|AKIA|AIza|Bearer)")
_REGEX_SOURCE_RE = re.compile(r"re\.compile\(|\b\w*_RE\s*=")


def _regex_context(line: str) -> bool:
    """True when the line is regex SOURCE describing credential shapes — a
    `re.compile(` call, a `*_RE =` pattern assignment, or a `|` alternation
    of the known token prefixes. Such a line names what it matches; it does
    not hold a credential (Silver_D0's `_SECRET_RE = re.compile(...)` lint
    overrides were waived at every approval since 2026-09-27 — the finding
    fired on the pattern's own source)."""
    return bool(_REGEX_SOURCE_RE.search(line)
                or len(_PREFIX_ALT_RE.findall(line)) >= 2)


def _secret_lines(text: str, is_credential) -> list[int]:
    """The 1-based line numbers carrying a credential-shaped string, under the
    secret check's skip contexts (Small_Fixes_6 (e)): the queue block's Status
    log lines (they quote prior findings verbatim), the body of a ```regex
    fence, and regex source (`_regex_context`). `is_credential` is the caller's
    credential predicate — a parameter so this module keeps its one-way edge
    and never imports directive_lint_checks."""
    from directive_queue_mcp import queue_block
    hits, queue, status_log, fence_tag = [], False, False, None
    for n, line in enumerate((text or "").splitlines(), 1):
        if queue_block.is_marker_line(line, queue_block.START):
            queue = True
        elif queue_block.is_marker_line(line, queue_block.END):
            queue = status_log = False
        elif (m := _FENCE_TAG_RE.match(line)) is not None:
            fence_tag = m.group(1).lower() if fence_tag is None else None
        elif (queue and (status_log := status_log or "Status log" in line)) \
                or fence_tag == "regex" or _regex_context(line):
            continue            # Status log quotes findings; regex source describes
        if is_credential(line):
            hits.append(n)
    return hits


# --- the `harness-freeze` rule (Harness_Mechanism_Freeze_Directive) --------------
#
# This module is imported by directive_lint BEFORE `check`/`Finding` exist
# (the tail-import convention keeps the edge one way: directive_lint -> the
# checks modules), so the rule registers explicitly at directive_lint's tail
# via `check(_harness_freeze)` instead of a decorator here, and everything it
# needs arrives function-late — exactly how _secret_lines already defers its
# directive_queue_mcp import.


def _harness_freeze(text: str, path: Path, ctx) -> list:
    """`harness-freeze`, error severity: while `[harness] freeze_until` is in
    the future, a directive filed in a `freeze_repos` repo whose Kind row is
    not in `freeze_allow_kinds` (a missing Kind counts as `feature`), whose
    filename `freeze_exempt_files` does not name and whose Priority row is not
    high/urgent is refused at authoring time — an ordinary error Finding, so
    approve()'s `lint_override=<reason>` waves one through with the reason
    logged, exactly like the other error-severity rules."""
    from datetime import date as _date

    from agentflow_loop import harness_freeze
    from agentflow_loop.directive_lint import Finding

    freeze = harness_freeze.current()
    if freeze is None:
        return []
    state = ctx.state
    reason = harness_freeze.applies(
        freeze, repo=ctx.repo,
        kind=getattr(state, "kind", None) or "feature",
        filename=path.name,
        priority=getattr(state, "priority", None),
        today=_date.today())
    if reason is None:
        return []
    return [Finding(path, None, "harness-freeze", reason)]
