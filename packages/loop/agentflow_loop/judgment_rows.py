"""Judgment rows: a Devin overseer's one bounded question for a Claude lane
(Judgment_Rows_Ask_Claude_Directive section 2.1).
"""

import dataclasses
import json
import re
from datetime import datetime
from pathlib import Path

from directive_queue_mcp import queue_block as qb

PREFIX = "Judgment_"
EVIDENCE_MAX_BYTES = 6144
LANES = ("haiku", "sonnet")                      # the only two automation picks
RULES = ('You are answering one bounded question for an automated overseer. '
         'Read only what you need under this repository. Do not edit files, '
         'run tests, or change queue state. Reply with a JSON object on the '
         'last line: {"option": <number or 0 for none>, "verdict": "<one line, '
         'under 200 chars>", "reasoning": "<under 1200 chars>", '
         '"follow_up_directive": "<title or empty>"}.')


class JudgmentError(ValueError):
    """A bound the row convention enforces (the CLI prints it and exits 2)."""


@dataclasses.dataclass(frozen=True)
class Judgment:
    question: str
    evidence: str
    options: tuple[str, ...]
    asked_by: str
    lane: str
    answer: str


def is_judgment_path(path) -> bool:
    """The `Judgment_` filename prefix is the convention's marker."""
    return str(getattr(path, "name", path) or "").startswith(PREFIX)


def is_judgment(path, state) -> bool:
    """The prefix plus the row's own `Policy | judgment`."""
    return is_judgment_path(path) and getattr(state, "policy", None) == "judgment"


def write(repo_root, slug, *, question, evidence, options, asked_by, lane,
          now: datetime) -> Path:
    """Render the Queued row under docs/directives/ (the caller self-commits)."""
    slug, question = (str(slug or "").strip(),
                      " ".join(str(question or "").split()))
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$", slug):
        raise JudgmentError(f"bad slug {slug!r}: letters, digits, - and _ only")
    if not question:
        raise JudgmentError("a judgment needs a question")
    evidence = str(evidence or "").strip()
    if len(evidence.encode("utf-8")) > EVIDENCE_MAX_BYTES:
        raise JudgmentError(f"evidence is over {EVIDENCE_MAX_BYTES} bytes")
    options = tuple(o for o in (" ".join(str(x).split()) for x in options or ()) if o)
    if not 2 <= len(options) <= 4:
        raise JudgmentError(f"a judgment takes 2-4 options, got {len(options)}")
    asked_by = str(asked_by or "").strip()
    if not asked_by:
        raise JudgmentError("a judgment needs its asker")
    lane = lane if lane in LANES else "sonnet"
    block = qb.render(qb.QueueState(
        "Queued", "claude", policy="judgment", model=lane,
        log=(f"{now:%Y-%m-%d %H:%M} · {asked_by} · "
             "none → Queued — judgment row filed",)))
    text = (f"# Judgment: {slug}\n\n## Question\n\n{question}\n\n"
            f"## Evidence\n\n{evidence or '(none)'}\n\n## Options\n\n"
            + "".join(f"- {o}\n" for o in options)
            + f"\n## Asked by\n\n{asked_by}\n\n## Answer\n\n{block}\n")
    path = Path(repo_root) / "docs" / "directives" / f"{PREFIX}{slug}_Directive.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _sections(text: str) -> dict[str, str]:
    """{lower-case heading: body} for every `## ` section."""
    marks = list(re.finditer(r"^## (.+?)\s*$", text or "", re.M))
    return {m.group(1).lower(): text[m.end():(marks[i + 1].start()
                                             if i + 1 < len(marks) else len(text))].strip()
            for i, m in enumerate(marks)}


def parse(text: str) -> Judgment:
    """The row's facts; the lane comes from the queue block's `Model` row."""
    secs = _sections(text or "")
    options = tuple(l[2:].strip() for l in secs.get("options", "").splitlines()
                    if l.strip().startswith("- "))
    return Judgment(secs.get("question", ""), secs.get("evidence", ""), options,
                    " ".join(secs.get("asked by", "").split()),
                    getattr(qb.parse(text or ""), "model", None) or "sonnet",
                    secs.get("answer", ""))


def prompt(j: Judgment, repo: str) -> str:
    """Question, evidence verbatim, numbered options, then RULES verbatim."""
    numbered = "\n".join(f"{i}. {o}" for i, o in enumerate(j.options, 1))
    return (f"You are judging one question about the {repo} repository.\n\n"
            f"## Question\n\n{j.question}\n\n## Evidence\n\n"
            f"{j.evidence or '(none)'}\n\n## Options\n\n{numbered}\n\n{RULES}")


def parse_answer(text: str) -> dict | None:
    """The last `{...}` object in the model's result text, or None - a missing
    or malformed object is the caller's `error` outcome, never a raise."""
    dec, found = json.JSONDecoder(), None
    for m in re.finditer(r"\{", text or ""):
        try:
            data, _ = dec.raw_decode(text, m.start())
        except ValueError:
            continue
        if isinstance(data, dict) and ("option" in data or "verdict" in data):
            found = data
    return found


def answer_body(j: Judgment, answer: dict, lane: str, turns, seconds) -> str:
    """`## Answer` body: `**Option N** - verdict`, reasoning, `Lane:` line."""
    option = int(answer.get("option") or 0)
    verdict = " ".join(str(answer.get("verdict") or "").split())[:200] or "(no verdict)"
    follow = " ".join(str(answer.get("follow_up_directive") or "").split())
    parts = [f"**Option {option}** - {verdict}", "",
             str(answer.get("reasoning") or "(none given)").strip(), "",
             f"Lane: {lane}, turns: {turns if turns is not None else '-'}, seconds: {seconds}"]
    if follow:
        parts += ["", f"Follow-up: {follow}"]
    return "\n".join(parts)


def chosen_option(j: Judgment, answer: dict) -> str:
    """The picked option's text ('none' when the model refused them all)."""
    n = int(answer.get("option") or 0)
    return j.options[n - 1] if 1 <= n <= len(j.options) else "none"


def apply_answer(text: str, body: str) -> str | None:
    """`text` with `body` under `## Answer`; None when not row-shaped."""
    m = re.search(r"^## Answer\s*$", text or "", re.M)
    end = (text or "").find(qb.START, m.end()) if m else -1
    if m is None or end == -1:
        return None
    return text[:m.end()] + "\n\n" + body.rstrip() + "\n\n" + text[end:]


def choose_lane(question, evidence, options, default) -> str:
    """haiku only for the two-option, sub-2-KB-evidence, non-design question;
    `default` otherwise - opus/fable collapse to sonnet."""
    fallback = default if default in LANES else "sonnet"
    design = re.search(r"design|architecture|should we|trade-off|priority|scope",
                       question or "", re.IGNORECASE)
    if len(options or ()) == 2 and len((evidence or "").encode("utf-8")) < 2048 \
            and not design:
        return "haiku"
    return fallback
