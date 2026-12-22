"""`agentflow report check`: a deterministic evidence check for helper reports.

Two wrong subagent reports in one day (2026-10-03) shared a shape: a claim the quoted
command could never have produced (a names-only listing "proving" a value), and a real
SHA pinned to the wrong branch. The controller's "a report is a claim; verify it" check
was judgment each time. Most of it is mechanical: every claim needs the command that
proves it, the command must be able to produce that kind of fact, and a quoted SHA must
resolve (and sit on the named branch). This does that deterministically - it never runs
a quoted command, never calls a model, and the only subprocess path is the injected
`seams.git` (same shape as directive_lint._git).

Report shape: fenced ```claim blocks of `key: value` lines (a value may continue on
following lines indented by two spaces). Required keys: claim, command, output_tail;
optional: sha, branch, repo. Prose outside blocks is ignored; zero blocks is itself a
finding. Prints `claim <n>: <rule>: <reason>` per flag, `claim <n>: sha-unchecked:
<reason>` notes that do not fail, then `checked N claims, flagged M`. Exit 0/1.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

_CLAIM_OPEN = re.compile(r"^```claim\s*$")
_CLAIM_CLOSE = re.compile(r"^```\s*$")
_KEY_LINE = re.compile(r"^([A-Za-z_][\w-]*)\s*:\s*(.*)$")
_PLACEHOLDER = re.compile(r"^\s*(n/a|none|see above|-)\s*$", re.IGNORECASE)

# A claim asserting a value or content fact (as opposed to presence/absence/count).
# The spec's surface regex is `\b(empty|blank|set to|equals?|value|contains|is [\"'\w])\b`;
# `is <x>` counts as a value claim only when x is not a presence predicate
# ("X is set" asserts existence, not a value - a names-only listing can prove it).
_VALUE_STRONG = re.compile(r"\b(empty|blank|set to|equals?|value|contains)\b",
                           re.IGNORECASE)
_IS_CLAIM = re.compile(r"\bis\s+([\"'\w])", re.IGNORECASE)
_PRESENCE_IS = re.compile(
    r"\bis\s+(present|absent|set|unset|there|listed|installed|enabled|disabled|"
    r"registered|configured|available|missing|found|defined|declared)\b",
    re.IGNORECASE)


def _asserts_value(claim_text: str) -> bool:
    """The claim asserts a value/content fact a names-only command cannot show."""
    if _VALUE_STRONG.search(claim_text):
        return True
    for m in _IS_CLAIM.finditer(claim_text):
        if not _PRESENCE_IS.match(claim_text, m.start()):
            return True
    return False

# Commands that can only ever produce names, counts or a listing - never a value.
# One (pattern, label) per line so a new case is a one-line addition.
PROVERS = [
    (re.compile(r"^\s*grep\b.*\s-[a-zA-Z]*l\b"), "grep -l shows names only"),
    (re.compile(r"^\s*grep\b.*\s-[a-zA-Z]*c\b"), "grep -c shows a count only"),
    (re.compile(r"^\s*(ls|dir)\b"), "a bare listing"),
    (re.compile(r"Get-ChildItem"), "Get-ChildItem lists names"),
    (re.compile(r"^\s*(env|printenv|set)\s*($|\|)"), "bare env/printenv/set lists names"),
    (re.compile(r"^\s*git\s+branch\b"), "git branch lists names"),
    (re.compile(r"Select-String\b.*\s-List\b"), "Select-String -List shows names only"),
    (re.compile(r"\bkeys\b|\.keys\s*\("), "a keys listing"),
    (re.compile(r"--name-only\b"), "--name-only shows names only"),
    (re.compile(r"\s-Name\b"), "-Name shows names only"),
]

# A 7-40 hex token on the same output line as the word "commit".
_SHA_NEAR_COMMIT = re.compile(r"commit[^\n]*?\b([0-9a-fA-F]{7,40})\b"
                              r"|\b([0-9a-fA-F]{7,40})\b[^\n]*?commit", re.IGNORECASE)
_PASSED_CLAIM = re.compile(r"\bpassed\b|\bgreen\b", re.IGNORECASE)
_FAILED_CLAIM = re.compile(r"\bfailed\b|\berrors?\b", re.IGNORECASE)
_PYTEST_COUNTS = re.compile(r"(\d+)\s+(passed|failed|errors?|skipped)", re.IGNORECASE)

# sha/branch are report text that reaches git argv. Anything that is not a pure
# 7-40 hex token or a safe ref name (no leading '-', no whitespace, no '..',
# no '@{') is a finding, never a subprocess arg - #524 review (option
# injection: `sha: --upload-pack=calc` reached git as an option).
_SHA_OK = re.compile(r"^[0-9a-fA-F]{7,40}$")
_SAFE_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")


def _ref_ok(ref: str) -> bool:
    return bool(_SAFE_REF.match(ref)) and ".." not in ref and "@{" not in ref


def _repo_reason(repo: str, workspace) -> str | None:
    """None when `repo` may reach `git -C`; else the reason it may not. repo: is
    report text, so it is gated before it can name a path: absolute, and (when
    the checker knows the install's workspace) inside it. A missing-but-in-
    workspace path falls through to git and fails as sha-unresolved."""
    if not Path(repo).is_absolute():
        return f"repo {repo!r} is not an absolute path"
    if workspace is not None:
        try:
            Path(repo).resolve().relative_to(Path(workspace).resolve())
        except ValueError:
            return f"repo {repo!r} is outside the workspace"
    return None


def _git(repo: Path, *args: str) -> tuple[int, str]:
    """The real git seam, copied from directive_lint._git: (exit code, stdout+stderr).
    This is the module's only subprocess path - quoted commands are never run.
    `repo:` names a checkout the reporter chose: core.fsmonitor/core.hooksPath
    from its .git/config could execute when git reads it, so both are blanked."""
    try:
        r = subprocess.run(["git", "-c", "core.fsmonitor=", "-c", "core.hooksPath=",
                            "-C", str(repo), *args], capture_output=True,
                           text=True, encoding="utf-8", errors="replace",
                           stdin=subprocess.DEVNULL, timeout=60, creationflags=_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return -1, ""
    return r.returncode, (r.stdout or "") + (r.stderr or "")


def parse_claims(text: str) -> list[dict]:
    """```claim blocks -> [{"claim","command","output_tail","sha","branch","repo"}].
    `key: value` lines; a value continues on lines indented by two spaces. Text
    outside blocks is the helper's prose and is ignored."""
    claims: list[dict] = []
    block: dict | None = None
    last_key = None
    for line in text.splitlines():
        if block is None:
            if _CLAIM_OPEN.match(line):
                block = {}
                last_key = None
            continue
        if _CLAIM_CLOSE.match(line):
            claims.append(block)
            block = None
            last_key = None
            continue
        m = _KEY_LINE.match(line)
        if m and not line.startswith(" "):
            key, value = m.group(1).lower(), m.group(2)
            block[key] = value
            last_key = key
        elif last_key and (line.startswith("  ") or not line.strip()):
            block[last_key] += "\n" + line
        # a non-continuation line inside a block is ignored
    if block is not None:
        claims.append(block)                      # unterminated block still parses
    return claims


def _names_only(command: str) -> str | None:
    """The PROVERS label when the command can only produce names/counts, else None."""
    first = command.strip().split("|", 1)[0].split("&&", 1)[0]
    for pattern, label in PROVERS:
        if pattern.search(first):
            return label
    return None


def _shas(claim: dict) -> list[str]:
    """Explicit `sha:` plus 7-40 hex tokens on an output_tail line saying 'commit'."""
    out = []
    sha = str(claim.get("sha") or "").strip()
    if sha:
        out.append(sha)
    for line in str(claim.get("output_tail") or "").splitlines():
        for m in _SHA_NEAR_COMMIT.finditer(line):
            tok = m.group(1) or m.group(2)
            if tok and tok not in out:
                out.append(tok)
    return out


def _pass_counts(line: str) -> dict[str, int]:
    return {word.lower().rstrip("s") if word.lower().startswith("error") else word.lower():
            int(n) for n, word in _PYTEST_COUNTS.findall(line)}


def _contradicts(claim_text: str, output_tail: str) -> str | None:
    """Only the pytest-summary shape: a 'passed' claim vs a summary line with
    failed/error > 0, or a 'failed' claim vs a summary with failed == 0 and
    passed > 0. Anything fancier is model work and stays out."""
    summaries = [l for l in output_tail.splitlines() if _PYTEST_COUNTS.search(l)]
    if not summaries:
        return None
    counts = _pass_counts(summaries[-1])
    if _PASSED_CLAIM.search(claim_text) and (counts.get("failed") or counts.get("error")):
        return (f"claim says passed/green but the pytest summary shows "
                f"{counts.get('failed', 0)} failed, {counts.get('error', 0)} errors")
    if _FAILED_CLAIM.search(claim_text) and not counts.get("failed") \
            and not counts.get("error") and counts.get("passed"):
        return "claim says failed but the pytest summary shows no failures"
    return None


def check_claim(claim: dict, n: int, seams, workspace=None) -> tuple[list, list]:
    """(findings, notes) for one claim - findings are (rule, reason), notes
    (rule, reason) too but they never fail the run."""
    findings, notes = [], []
    command = str(claim.get("command") or "").strip()
    output_tail = str(claim.get("output_tail") or "").strip()
    claim_text = str(claim.get("claim") or "").strip()

    if not command or not output_tail or _PLACEHOLDER.match(command):
        findings.append(("no-evidence", "command/output_tail missing, blank or "
                                      "a placeholder - the claim carries no proof"))

    if claim_text and command and _asserts_value(claim_text):
        label = _names_only(command)
        if label:
            findings.append(("cannot-prove", f"a value/content claim backed by "
                                             f"{label} - it can never show a value"))

    if claim_text and output_tail:
        reason = _contradicts(claim_text, output_tail)
        if reason:
            findings.append(("output-contradicts-claim", reason))

    repo = str(claim.get("repo") or "").strip()
    branch = str(claim.get("branch") or "").strip()
    repo_reason = _repo_reason(repo, workspace) if repo else None
    if repo and repo_reason:
        findings.append(("unsafe-repo", repo_reason))
    else:
        if branch and not _ref_ok(branch):
            findings.append(("unsafe-ref", f"branch {branch!r} is not a safe ref "
                                           "name - it never reaches git"))
            branch = ""                            # sha may still resolve
        for sha in _shas(claim):
            if not repo:
                notes.append(("sha-unchecked", f"{sha[:12]} quoted with no repo "
                                               "path - cannot resolve it"))
                continue
            if not _SHA_OK.match(sha):
                findings.append(("unsafe-ref", f"sha {sha!r} is not a 7-40 hex "
                                               "token - it never reaches git"))
                continue
            code, _ = seams.git(repo, "cat-file", "-e", "--end-of-options",
                                f"{sha}^{{commit}}")
            if code != 0:
                findings.append(("sha-unresolved", f"{sha[:12]} does not resolve "
                                                   f"to a commit in {repo}"))
                continue
            if branch:
                ok, _ = seams.git(repo, "merge-base", "--is-ancestor",
                                  "--end-of-options", sha, branch)
                ok2 = 1 if ok == 0 else seams.git(
                    repo, "merge-base", "--is-ancestor", "--end-of-options",
                    sha, f"origin/{branch}")[0]
                if ok != 0 and ok2 != 0:
                    _, where = seams.git(repo, "branch", "-a", "--contains", sha)
                    names = ", ".join(b.strip(" *+") for b in where.splitlines()
                                      if b.strip()
                                      and not b.strip().startswith("(")
                                      and "->" not in b) or "no branch"
                    findings.append(("sha-branch-mismatch",
                                     f"{sha[:12]} is not on {branch} (or origin/{branch}); "
                                     f"it is on {names}"))
    return findings, notes


def check_report(text: str, seams=None, workspace=None) -> dict:
    """The whole report -> {"claims", "findings"[(n,rule,reason)],
    "notes"[(n,rule,reason)]}. Zero claim blocks is itself a finding.
    `workspace` is the install's workspace root - repo: values must stay
    inside it when it is known."""
    seams = seams or SimpleNamespace(git=_git)
    claims = parse_claims(text)
    findings, notes = [], []
    if not claims:
        findings.append((0, "no-claims", "report contains no claim blocks"))
    for n, claim in enumerate(claims, start=1):
        f, nt = check_claim(claim, n, seams, workspace)
        findings += [(n, rule, reason) for rule, reason in f]
        notes += [(n, rule, reason) for rule, reason in nt]
    return {"claims": len(claims), "findings": findings, "notes": notes}


def main(args, seams=None, workspace=None) -> int:
    if args.path == "-":
        text = sys.stdin.read()
    else:
        try:
            text = Path(args.path).read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            print(f"report check: cannot read {args.path}: {exc}")
            return 2
    result = check_report(text, seams=seams, workspace=workspace)
    if getattr(args, "json", False):
        print(json.dumps({
            "checked": result["claims"], "flagged": len(result["findings"]),
            "findings": [{"claim": n, "rule": r, "reason": why}
                         for n, r, why in result["findings"]],
            "notes": [{"claim": n, "rule": r, "reason": why}
                      for n, r, why in result["notes"]]}, indent=1))
    else:
        for n, rule, reason in result["findings"]:
            print(f"claim {n}: {rule}: {reason}")
        for n, rule, reason in result["notes"]:
            print(f"claim {n}: {rule}: {reason}")
        tail = f"checked {result['claims']} claims, flagged {len(result['findings'])}"
        if result["notes"]:
            tail += f", noted {len(result['notes'])}"
        print(tail)
    return 1 if result["findings"] else 0
