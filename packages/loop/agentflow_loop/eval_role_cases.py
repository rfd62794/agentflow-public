"""Frozen eval cases for the non-code roles (eval-matrix spec, section 3.3).

The code roles grade on a patch; these roles produce an answer instead, so
they get frozen cases a script can check - never a model judge (the spec's
rule: "code first, model judge never gates"). One case = one JSONL row in
docs/evals/role_cases/<role>/cases.jsonl:

    id              stable case key
    prompt          the text the free model was given (REVIEW_PROMPT,
                    CLASSIFY_PROMPT, DIGEST_PROMPT, MAIL_PROMPT, ...)
    expected        review-triage: PASS | FLAG; blocked-classify: a
                    death_classifier signature name; eval-digest: the list of
                    strings the digest must carry verbatim
    rubric          drafting roles only: the five binary checks in the role's
                    rubric.md, parameterised per case
    oracle          a known-good answer; grade(role, oracle, case) is True
    counterexample  a known-bad answer; grade() is False
    source          provenance (the ledger/report shape the case froze)

The data-backed roles freeze the shapes of the live ledgers without reading
them: review-triage rows follow free_outcomes.jsonl predictions joined to
queue verdicts (free_ramp_joiners._join_review_triage's truth rules),
blocked-classify rows carry the exact (log_tail, facts) pair
death_classifier.classify consumes, eval-digest rows freeze an `eval report`
snapshot. Live ledgers stay in state_dir outside the repo - nothing here
reads them, and no case holds secrets, personal finances or client data.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from agentflow_loop import death_classifier

CASES_DIR = Path("docs") / "evals" / "role_cases"

#: Roles with a literal `expected` answer, and roles graded by the case's
#: five-check rubric (rubric.md beside cases.jsonl).
EXPECTED_ROLES = ("review-triage", "blocked-classify", "eval-digest")
RUBRIC_ROLES = ("mail-draft", "skeletal-draft", "directive-writing", "game-copy")
ROLES = EXPECTED_ROLES + RUBRIC_ROLES

#: The five binary rubric checks, in rubric.md order.
RUBRIC_CHECKS = ("length", "required", "banned", "patterns", "first_line")

#: free_ramp_emit._VERDICT_RE's own contract: the answer leads with the
#: verdict token. Same regex shape here so a case grades exactly what the
#: lane claims.
_VERDICT_RE = re.compile(r"VERDICT:\s*(PASS|FLAG)", re.I)
_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?%?")

#: blocked-classify's answer vocabulary: the classifier's own signature names
#: plus "unknown" (free_ramp_emit._DEATH_LABELS' fallback) - the table is the
#: one source of truth, never a copy.
_DEATH_LABELS = tuple(s.name for s in death_classifier.SIGNATURES) + ("unknown",)


# ---- loading --------------------------------------------------------------------


def cases_path(root, role: str) -> Path:
    """<root>/docs/evals/role_cases/<role>/cases.jsonl."""
    return Path(root) / CASES_DIR / str(role) / "cases.jsonl"


def load_cases(path) -> list[dict]:
    """Every well-formed case row in a cases.jsonl file. `path` may be the
    file itself or the role's directory. Missing file/dir -> []; blank,
    malformed and non-dict lines are skipped - outcomes.rows' discipline
    (the loader never raises; the test suite owns well-formedness)."""
    path = Path(path)
    if path.is_dir():
        path = path / "cases.jsonl"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, TypeError):
        return []
    out = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


# ---- shared extraction ------------------------------------------------------------


def _first_line(text) -> str:
    for line in str(text or "").splitlines():
        if line.strip():
            return line.strip()
    return ""


def _verdict(text) -> str | None:
    m = _VERDICT_RE.search(str(text or ""))
    return m.group(1).upper() if m else None


def _death_label(text) -> str | None:
    """The death label the answer's first line names; when two appear, the
    one written first wins (free_ramp_emit._claim's contract: the label leads
    the line, reasoning follows)."""
    first = _first_line(text)
    found = [(first.find(label), label) for label in _DEATH_LABELS
             if label in first]
    return min(found)[1] if found else None


def _numbers(text) -> set:
    return set(_NUMBER_RE.findall(str(text or "")))


# ---- the five rubric checks ---------------------------------------------------------
#
# Each returns True/False on (answer, check-spec). A check whose spec the
# case does not declare counts False: the rubric is five binary checks,
# never four-and-a-maybe.


def _check_length(answer, spec) -> bool:
    """Word count inside [min_words, max_words]; an absent bound is open, an
    absent band is not a check."""
    spec = spec or {}
    lo, hi = spec.get("min_words"), spec.get("max_words")
    if lo is None and hi is None:
        return False
    words = len(str(answer or "").split())
    if lo is not None and words < int(lo):
        return False
    if hi is not None and words > int(hi):
        return False
    return True


def _check_required(answer, spec) -> bool:
    """Every `terms` string present, case-insensitive substring - the 'names
    real repo facts' check (a fact named differently still counts)."""
    terms = (spec or {}).get("terms")
    if not terms:
        return False
    low = str(answer or "").lower()
    return all(str(t).lower() in low for t in terms)


def _check_banned(answer, spec) -> bool:
    """No `terms` string present - banned claims, boilerplate, names a draft
    must never carry."""
    terms = (spec or {}).get("terms")
    if not terms:
        return False
    low = str(answer or "").lower()
    return not any(str(t).lower() in low for t in terms)


def _check_patterns(answer, spec) -> bool:
    """Every `must` regex matches and no `never` regex matches (search,
    case-insensitive) - vendor-scale promises and secret shapes live on the
    `never` side, a required structure (step list, `uv run`, direct address)
    on the `must` side."""
    spec = spec or {}
    must = [str(p) for p in (spec.get("must") or [])]
    never = [str(p) for p in (spec.get("never") or [])]
    if not must and not never:
        return False
    text = str(answer or "")
    flags = re.IGNORECASE | re.MULTILINE
    if any(re.search(p, text, flags) is None for p in must):
        return False
    return all(re.search(p, text, flags) is None for p in never)


def _check_first_line(answer, spec) -> bool:
    """The first non-blank line matches `regex` (search, case-insensitive) -
    titles, greetings, opening hooks."""
    pattern = (spec or {}).get("regex")
    if not pattern:
        return False
    return re.search(str(pattern), _first_line(answer), re.IGNORECASE) is not None


_RUBRIC_FNS = {
    "length": _check_length,
    "required": _check_required,
    "banned": _check_banned,
    "patterns": _check_patterns,
    "first_line": _check_first_line,
}


def rubric_results(answer, rubric) -> dict:
    """check name -> bool, one entry per RUBRIC_CHECKS name. A check the case
    does not declare grades False - the rubric is exactly five binary checks."""
    rubric = rubric or {}
    return {name: _RUBRIC_FNS[name](answer, rubric.get(name))
            for name in RUBRIC_CHECKS}


# ---- the data-backed graders ----------------------------------------------------------


def _grade_eval_digest(answer, case) -> bool:
    """The spec's 'numbers copied exactly from eval report': every `expected`
    string appears verbatim, and every number the answer writes is a number
    the source snapshot carried - an invented or mis-typed figure fails even
    when the rest is right."""
    expected = [str(r) for r in (case.get("expected") or [])]
    if not expected:
        return False
    text = str(answer or "")
    if not all(req in text for req in expected):
        return False
    source = case.get("source")
    if source is None:
        return True
    allowed = _numbers(source) | _numbers(" ".join(expected))
    return _numbers(text) <= allowed


# ---- the entry point --------------------------------------------------------------------


def grade(role: str, answer, case: dict) -> bool:
    """True when the model's `answer` is correct for `case` - mechanical
    only, no model judge. An unknown role grades False (never guessed)."""
    role = str(role or "")
    case = case or {}
    expected = case.get("expected")
    if role == "review-triage":
        return expected in ("PASS", "FLAG") and _verdict(answer) == expected
    if role == "blocked-classify":
        return expected in _DEATH_LABELS and _death_label(answer) == expected
    if role == "eval-digest":
        return _grade_eval_digest(answer, case)
    if role in RUBRIC_ROLES:
        return all(rubric_results(answer, case.get("rubric")).values())
    return False
