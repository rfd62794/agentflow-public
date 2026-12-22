"""docs/ROADMAP.md: prose for people plus one `yaml roadmap` block the swarm reads.

A repo's roadmap is milestones with machine-checkable exits and steps the swarm turns
into directives (spec: docs/superpowers/specs/2026-09-22-roadmaps-design.md). Robert
approves a draft once (`status: draft` -> `approved`); the writers here re-render only
the fenced block, keys in the spec's order, and leave every other byte of the file -
comments, prose, line endings - exactly as it was.

The block also carries `questions:` - decisions only Robert can make, filed and
answered through this same plain file so every agent can use them, not just an
interactive session with a Skill or a UI-only tool (Robert, 2026-09-22: "we need
this as an agent-compatible system at the core, we cannot rely on Claude Skills").
`ask_question`/`answer_question`/`open_questions` are the read/write surface; an
interactive Claude may render open ones through its own UI as a convenience, but
the record and the ability to ask or answer one never depends on that.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

import yaml

from agentflow_board import children

ROADMAP_STATUSES = ("draft", "approved")
MILESTONE_STATUSES = ("pending", "active", "done", "blocked")
STEP_KINDS = ("tests", "docs", "refactor", "fix", "feature", "design")
STEP_STATUSES = ("pending", "queued", "done")
STEP_SIZES = ("S", "M", "L")
EXIT_KEYS = ("test", "file", "grep")
QUESTION_STATUSES = ("open", "answered")
DEFAULT_REPLAN_DAYS = 14

_TOP_KEYS = ("status", "approved", "reviewed", "replan_after_days", "stop_if",
             "revive_if", "milestones", "questions")
_MILESTONE_KEYS = ("id", "title", "status", "exit", "steps")
_STEP_KEYS = ("id", "title", "kind", "size", "value", "needs", "status",
              "directive", "detail", "accept")
_QUESTION_KEYS = ("id", "status", "asked", "asked_by", "prompt", "options",
                   "answer", "answered")

_FENCE_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})[ \t]*(.*?)[ \t]*$")


@dataclass
class Step:
    id: str
    title: str = ""
    kind: str = ""
    size: str = ""                          # S | M | L, empty when unset
    value: int | None = None                # 1-5, None when unset
    needs: list[str] = field(default_factory=list)   # step ids in the same roadmap
    status: str = ""
    directive: str = ""
    detail: str = ""
    accept: list[dict] = field(default_factory=list) # same entries as milestone exit


@dataclass
class Milestone:
    id: str
    title: str = ""
    status: str = ""
    exit: list[dict] = field(default_factory=list)
    steps: list[Step] = field(default_factory=list)


@dataclass
class Question:
    """A decision only Robert can make, surfaced in the one place every agent -
    headless Devin, headless Claude, interactive Claude - already reads and writes:
    docs/ROADMAP.md. No Skill, no interactive-only tool required to ask or answer
    one; an interactive session may render open ones through its own UI as a
    convenience, but the record lives here regardless of who asks or answers."""
    id: str
    status: str = ""                        # open | answered
    asked: str = ""                         # YYYY-MM-DD
    asked_by: str = ""
    prompt: str = ""
    options: list[str] = field(default_factory=list)  # empty: free-text answer expected
    answer: str = ""
    answered: str = ""                      # YYYY-MM-DD


@dataclass
class Roadmap:
    status: str = ""
    approved: str = ""
    reviewed: str = ""                      # YYYY-MM-DD of the last human/model review
    replan_after_days: int = DEFAULT_REPLAN_DAYS
    stop_if: str = ""                       # the kill/park criterion, one sentence
    revive_if: str = ""                     # for parked repos: what would revive it
    milestones: list[Milestone] = field(default_factory=list)
    questions: list[Question] = field(default_factory=list)
    path: Path | None = None
    errors: list[str] = field(default_factory=list)


def _blocks(text: str) -> list[tuple[int, int, str]]:
    """(open_line, close_line, body) for every fenced block whose info string is
    `yaml roadmap`. An unclosed block's close_line is the line count; a block nested
    inside another fence is content, not a roadmap block. CRLF is normalised first:
    a closing "```\r" is still a closing fence."""
    lines = text.replace("\r\n", "\n").split("\n")
    out = []
    i = 0
    while i < len(lines):
        fence = _FENCE_RE.match(lines[i])
        if not fence:
            i += 1
            continue
        char, size = fence.group(1)[0], len(fence.group(1))
        close_re = re.compile(rf"^[ \t]*{re.escape(char)}{{{size},}}[ \t]*$")
        end = next((j for j in range(i + 1, len(lines)) if close_re.match(lines[j])), len(lines))
        if fence.group(2).strip() == "yaml roadmap":
            out.append((i, end, "\n".join(lines[i + 1:end])))
        i = end + 1
    return out


def _read(path: Path) -> str | None:
    try:
        return path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _load_block(text: str) -> tuple[object, list[str]]:
    """(parsed yaml, errors): the one block's data plus every schema complaint."""
    blocks = _blocks(text)
    if not blocks:
        return None, ["no `yaml roadmap` fenced block"]
    if len(blocks) > 1:
        return None, [f"{len(blocks)} `yaml roadmap` blocks - there must be exactly one"]
    try:
        data = yaml.safe_load(blocks[0][2])
    except yaml.YAMLError as exc:
        return None, [f"bad YAML: {exc}"]
    return data, _validate_data(data)


def _unknown(item: dict, allowed: tuple[str, ...], where: str) -> list[str]:
    extra = [k for k in item if k not in allowed]
    return [f"{where}: unknown key {k!r} (a rewrite drops it)" for k in extra]


def _validate_exit(e: object, where: str) -> list[str]:
    if not isinstance(e, dict) or len(e) != 1 or next(iter(e), None) not in EXIT_KEYS:
        return [f"{where}: exit entries must be exactly one of {', '.join(EXIT_KEYS)}"]
    key, value = next(iter(e.items()))
    if key == "grep":
        if not isinstance(value, dict) or not value.get("path") or not value.get("pattern"):
            return [f"{where}: a grep exit needs path and pattern"]
        return _unknown(value, ("path", "pattern"), where)
    if not isinstance(value, str) or not value:
        return [f"{where}: a {key} exit needs a non-empty string"]
    return []


def _validate_question(q: object, index: int) -> list[str]:
    where = f"question {index + 1}"
    if not isinstance(q, dict):
        return [f"{where} is not a mapping"]
    qid = q.get("id")
    label = f"question {qid!r}" if qid else where
    errors = _unknown(q, _QUESTION_KEYS, label)
    if not qid:
        errors.append(f"{where} has no id")
    status = q.get("status")
    if status not in QUESTION_STATUSES:
        errors.append(f"{label}: status must be one of {', '.join(QUESTION_STATUSES)}")
    if not q.get("prompt"):
        errors.append(f"{label}: prompt must be a non-empty string")
    options = q.get("options")
    if options is not None:
        if not isinstance(options, list) or not all(isinstance(o, str) and o for o in options):
            errors.append(f"{label}: options must be a list of non-empty strings")
    if status == "answered" and not q.get("answer"):
        errors.append(f"{label}: status is answered but answer is empty")
    return errors


def _validate_data(data: object) -> list[str]:
    if not isinstance(data, dict):
        return ["the `yaml roadmap` block must be a mapping of status/approved/milestones"]
    errors = _unknown(data, _TOP_KEYS, "roadmap")
    if data.get("status") not in ROADMAP_STATUSES:
        errors.append(f"status must be one of {', '.join(ROADMAP_STATUSES)}")
    milestones = data.get("milestones")
    if not isinstance(milestones, list):
        return errors + ["milestones must be a list"]
    m_ids, s_ids, active = set(), set(), 0
    needs_map: dict[str, list] = {}
    for i, m in enumerate(milestones):
        where = f"milestone {i + 1}"
        if not isinstance(m, dict):
            errors.append(f"{where} is not a mapping")
            continue
        mid = m.get("id")
        label = f"milestone {mid!r}" if mid else where
        errors += _unknown(m, _MILESTONE_KEYS, label)
        if not mid:
            errors.append(f"{where} has no id")
        elif mid in m_ids:
            errors.append(f"duplicate milestone id {mid!r}")
        else:
            m_ids.add(mid)
        mstatus = m.get("status")
        if mstatus not in MILESTONE_STATUSES:
            errors.append(f"{label}: status must be one of {', '.join(MILESTONE_STATUSES)}")
        if mstatus == "active":
            active += 1
        exits = m.get("exit") or []
        if not isinstance(exits, list):
            errors.append(f"{label}: exit must be a list")
            exits = []
        for e in exits:
            errors += _validate_exit(e, label)
        steps = m.get("steps") or []
        if not isinstance(steps, list):
            errors.append(f"{label}: steps must be a list")
            steps = []
        for s in steps:
            where_s = f"{label} step"
            if not isinstance(s, dict):
                errors.append(f"{where_s} is not a mapping")
                continue
            sid = s.get("id")
            slabel = f"step {sid!r}" if sid else where_s
            errors += _unknown(s, _STEP_KEYS, slabel)
            if not sid:
                errors.append(f"{label}: a step has no id")
            elif sid in s_ids:
                errors.append(f"duplicate step id {sid!r}")
            else:
                s_ids.add(sid)
            if s.get("kind") not in STEP_KINDS:
                errors.append(f"{slabel}: kind must be one of {', '.join(STEP_KINDS)}")
            if s.get("status") not in STEP_STATUSES:
                errors.append(f"{slabel}: status must be one of {', '.join(STEP_STATUSES)}")
            size = s.get("size")
            if size not in (None, "") and size not in STEP_SIZES:
                errors.append(f"{slabel}: size must be one of {', '.join(STEP_SIZES)}")
            value = s.get("value")
            if value is not None and (not isinstance(value, int) or isinstance(value, bool)
                                      or not 1 <= value <= 5):
                errors.append(f"{slabel}: value must be an int from 1 to 5")
            needs = s.get("needs")
            if needs is not None and not isinstance(needs, list):
                errors.append(f"{slabel}: needs must be a list of step ids")
            elif sid and isinstance(needs, list):
                needs_map[sid] = list(needs)
            accept = s.get("accept")
            if accept is not None and not isinstance(accept, list):
                errors.append(f"{slabel}: accept must be a list")
            elif isinstance(accept, list):
                for e in accept:
                    errors += _validate_exit(e, slabel)
    for sid, deps in needs_map.items():
        for dep in deps:
            if not isinstance(dep, str) or dep not in s_ids:
                errors.append(f"step {sid!r}: needs names {dep!r}, not a step in this roadmap")
    # A needs cycle can never start: flag every step found waiting on itself.
    seen: dict[str, str] = {}

    def visit(sid: str, trail: list) -> None:
        seen[sid] = "visiting"
        trail.append(sid)
        for dep in needs_map.get(sid, []):
            if dep not in needs_map:
                continue
            if seen.get(dep) == "visiting":
                errors.append("needs cycle: " + " -> ".join(trail[trail.index(dep):] + [dep]))
            elif dep not in seen:
                visit(dep, trail)
        trail.pop()
        seen[sid] = "done"

    for sid in needs_map:
        if sid not in seen:
            visit(sid, [])
    if active > 1:
        errors.append(f"{active} milestones are active - at most one may be")
    questions = data.get("questions")
    if questions is not None:
        if not isinstance(questions, list):
            errors.append("questions must be a list")
        else:
            q_ids = set()
            for i, q in enumerate(questions):
                errors += _validate_question(q, i)
                qid = isinstance(q, dict) and q.get("id")
                if qid:
                    if qid in q_ids:
                        errors.append(f"duplicate question id {qid!r}")
                    q_ids.add(qid)
    return errors


def validate(text: str) -> list[str]:
    """Every spec violation in a ROADMAP.md's text, as plain strings; [] means clean."""
    return _load_block(text)[1]


def _to_roadmap(data: object, path: Path, errors: list[str]) -> Roadmap:
    rm = Roadmap(path=path, errors=errors)
    if not isinstance(data, dict):
        return rm
    rm.status = str(data.get("status") or "")
    rm.approved = str(data.get("approved") or "")
    rm.reviewed = str(data.get("reviewed") or "")
    try:
        if data.get("replan_after_days") is not None:
            rm.replan_after_days = int(data["replan_after_days"])
    except (TypeError, ValueError):
        rm.replan_after_days = DEFAULT_REPLAN_DAYS
    rm.stop_if = str(data.get("stop_if") or "")
    rm.revive_if = str(data.get("revive_if") or "")
    for item in data.get("milestones") or []:
        if not isinstance(item, dict):
            continue
        m = Milestone(id=str(item.get("id") or ""), title=str(item.get("title") or ""),
                      status=str(item.get("status") or ""),
                      exit=[dict(e) for e in item.get("exit") or [] if isinstance(e, dict)])
        for s in item.get("steps") or []:
            if not isinstance(s, dict):
                continue
            value = s.get("value")
            if not isinstance(value, int) or isinstance(value, bool):
                value = None
            needs = s.get("needs")
            accept = s.get("accept")
            m.steps.append(Step(id=str(s.get("id") or ""), title=str(s.get("title") or ""),
                                kind=str(s.get("kind") or ""), size=str(s.get("size") or ""),
                                value=value,
                                needs=[str(n) for n in needs] if isinstance(needs, list) else [],
                                status=str(s.get("status") or ""),
                                directive=str(s.get("directive") or ""),
                                detail=str(s.get("detail") or ""),
                                accept=[dict(e) for e in accept if isinstance(e, dict)]
                                if isinstance(accept, list) else []))
        rm.milestones.append(m)
    for item in data.get("questions") or []:
        if not isinstance(item, dict):
            continue
        options = item.get("options")
        rm.questions.append(Question(
            id=str(item.get("id") or ""), status=str(item.get("status") or ""),
            asked=str(item.get("asked") or ""), asked_by=str(item.get("asked_by") or ""),
            prompt=str(item.get("prompt") or ""),
            options=[str(o) for o in options] if isinstance(options, list) else [],
            answer=str(item.get("answer") or ""), answered=str(item.get("answered") or "")))
    return rm


def load(repo_root, child_id: str | None = None) -> Roadmap | None:
    """<repo_root>/docs/ROADMAP.md parsed - or, when `child_id` names a child from
    docs/children.json, the child's own `<docs_path>/ROADMAP.md` (decision C3 in
    docs/superpowers/specs/2026-09-22-child-projects-design.md). Missing file ->
    None; a bad block -> a Roadmap with `errors` filled rather than an exception -
    one bad roadmap must not take the board's whole page down. An unknown
    child_id raises KeyError."""
    docs = Path("docs") if child_id is None else children.path_for(repo_root, child_id)
    path = Path(repo_root) / docs / "ROADMAP.md"
    if not path.is_file():
        return None
    text = _read(path)
    if text is None:
        return Roadmap(path=path, errors=[f"{path.name}: could not read the file as utf-8"])
    data, errors = _load_block(text)
    return _to_roadmap(data, path, errors)


def next_steps(rm: Roadmap) -> list[Step]:
    """The pending steps of the active milestone whose `needs` are all done -
    highest `value` first, file order breaking ties. Propulsion consumes this."""
    active = next((m for m in rm.milestones if m.status == "active"), None)
    if active is None:
        return []
    done = {s.id for m in rm.milestones for s in m.steps if s.status == "done"}
    ready = [s for s in active.steps
             if s.status == "pending" and all(n in done for n in s.needs)]
    return sorted(ready, key=lambda s: -(s.value or 0))


def open_questions(rm: Roadmap) -> list[Question]:
    """Every question still waiting on an answer, in file order."""
    return [q for q in rm.questions if q.status == "open"]


def stale(rm: Roadmap, today) -> bool:
    """True when `reviewed` is missing or older than `replan_after_days` - the
    roadmap wants re-planning. `today` is a date, datetime or YYYY-MM-DD string."""
    if isinstance(today, datetime):
        today = today.date()
    elif isinstance(today, str):
        try:
            today = date.fromisoformat(today[:10])
        except ValueError:
            return True                        # no usable clock reading: treat as stale
    try:
        reviewed = date.fromisoformat(str(rm.reviewed)[:10])
    except ValueError:
        return True
    return (today - reviewed).days > (rm.replan_after_days or DEFAULT_REPLAN_DAYS)


# ------------------------------------------------------------------- writers

def _order_step(s: dict) -> dict:
    """One step with keys in the spec's order; optional keys appear only when set."""
    step = {"id": s.get("id"), "title": s.get("title") or "", "kind": s.get("kind")}
    if s.get("size"):
        step["size"] = s["size"]
    if s.get("value") is not None:
        step["value"] = s["value"]
    if s.get("needs"):
        step["needs"] = [n for n in s["needs"]]
    step["status"] = s.get("status")
    step["directive"] = s.get("directive") or ""
    step["detail"] = s.get("detail") or ""
    if s.get("accept"):
        step["accept"] = [dict(e) for e in s["accept"] if isinstance(e, dict)]
    return step


def _order_question(q: dict) -> dict:
    """One question with keys in the spec's order; answer/answered appear only when set."""
    question = {"id": q.get("id"), "status": q.get("status"),
                "asked": q.get("asked") or "", "asked_by": q.get("asked_by") or "",
                "prompt": q.get("prompt") or ""}
    if q.get("options"):
        question["options"] = [str(o) for o in q["options"]]
    if q.get("answer"):
        question["answer"] = q["answer"]
    if q.get("answered"):
        question["answered"] = q["answered"]
    return question


def _ordered(data: dict) -> dict:
    """The block's data with keys in the spec's order and only the spec's keys.
    The optional depth keys are emitted only when present, so an old-format
    roadmap re-renders exactly as it was."""
    top = {"status": data.get("status"), "approved": data.get("approved") or ""}
    for key in ("reviewed", "replan_after_days", "stop_if", "revive_if"):
        if data.get(key) not in (None, ""):
            top[key] = data[key]
    top["milestones"] = [
        {"id": m.get("id"), "title": m.get("title") or "", "status": m.get("status"),
         "exit": [dict(e) for e in m.get("exit") or [] if isinstance(e, dict)],
         "steps": [_order_step(s) for s in m.get("steps") or [] if isinstance(s, dict)]}
        for m in data.get("milestones") or [] if isinstance(m, dict)
    ]
    if data.get("questions"):
        top["questions"] = [_order_question(q) for q in data["questions"] if isinstance(q, dict)]
    return top


def _edit(path: Path, mutate) -> str | None:
    """Parse the block, let `mutate(data)` change it (or return a refusal string), then
    re-render only the block and write the file back with its own line endings."""
    raw = _read(path)
    if raw is None:
        return f"{path.name}: could not read the file as utf-8"
    newline = "\r\n" if "\r\n" in raw else "\n"
    text = raw.replace("\r\n", "\n")
    blocks = _blocks(text)
    if len(blocks) != 1:
        return f"{path.name}: expected exactly one `yaml roadmap` block, found {len(blocks)}"
    try:
        data = yaml.safe_load(blocks[0][2])
    except yaml.YAMLError as exc:
        return f"{path.name}: bad YAML: {exc}"
    if not isinstance(data, dict):
        return f"{path.name}: the `yaml roadmap` block is not a mapping"
    refusal = mutate(data)
    if refusal:
        return refusal
    body = yaml.safe_dump(_ordered(data), sort_keys=False, allow_unicode=True, width=4096)
    lines = text.split("\n")
    start, end, _ = blocks[0]
    lines[start + 1:end] = body.rstrip("\n").split("\n")
    out = "\n".join(lines).replace("\n", newline)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(out.encode("utf-8"))
    os.replace(tmp, path)
    return None


def approve(path, who, today) -> str:
    """Stamp `status: approved` / `approved: "<today> <who>"`. Refuses - a message, and
    the file untouched - when `validate` finds anything wrong."""
    path = Path(path)
    text = _read(path)
    if text is None:
        return f"{path.name}: could not read the file as utf-8"
    errors = validate(text)
    if errors:
        return "not approved: " + "; ".join(errors)
    stamp = f"{today} {who}"
    problem = _edit(path, lambda data: data.update(status="approved", approved=stamp))
    if problem:
        return problem
    return f"roadmap approved ({stamp})"


def set_step(path, step_id, status, directive="") -> str:
    """Move one step's status (and record the directive the swarm filed for it)."""
    if status not in STEP_STATUSES:
        return f"unknown step status {status!r} (one of {', '.join(STEP_STATUSES)})"

    def mutate(data):
        for m in data.get("milestones") or []:
            for s in m.get("steps") or []:
                if isinstance(s, dict) and s.get("id") == step_id:
                    s["status"] = status
                    if directive:
                        s["directive"] = directive
                    return None
        return f"no step {step_id!r}"

    problem = _edit(Path(path), mutate)
    return problem or f"{step_id}: status -> {status}"


def set_milestone(path, milestone_id, status) -> str:
    """Move one milestone's status."""
    if status not in MILESTONE_STATUSES:
        return f"unknown milestone status {status!r} (one of {', '.join(MILESTONE_STATUSES)})"

    def mutate(data):
        for m in data.get("milestones") or []:
            if isinstance(m, dict) and m.get("id") == milestone_id:
                m["status"] = status
                return None
        return f"no milestone {milestone_id!r}"

    problem = _edit(Path(path), mutate)
    return problem or f"{milestone_id}: status -> {status}"


def ask_question(path, question_id, prompt, options=None, asked_by="", today="") -> str:
    """File a new open question. Any agent can call this - headless Devin editing its
    worktree, headless Claude, an interactive Claude rendering it live - the record is
    a plain file, not an interactive-only tool. Refuses a duplicate id."""
    if not prompt:
        return "prompt must be non-empty"
    if options is not None and (not isinstance(options, list)
                                 or not all(isinstance(o, str) and o for o in options)):
        return "options must be a list of non-empty strings"

    def mutate(data):
        questions = data.setdefault("questions", [])
        if any(isinstance(q, dict) and q.get("id") == question_id for q in questions):
            return f"question {question_id!r} already exists"
        entry = {"id": question_id, "status": "open", "asked": str(today),
                  "asked_by": asked_by, "prompt": prompt}
        if options:
            entry["options"] = list(options)
        questions.append(entry)
        return None

    problem = _edit(Path(path), mutate)
    return problem or f"{question_id}: asked"


def answer_question(path, question_id, answer, today="") -> str:
    """Record an answer and close the question. Works the same way regardless of
    who's answering or how the answer reached this session - Robert editing the file
    directly, or an agent transcribing what he said live."""
    if not answer:
        return "answer must be non-empty"

    def mutate(data):
        for q in data.get("questions") or []:
            if isinstance(q, dict) and q.get("id") == question_id:
                q["status"] = "answered"
                q["answer"] = answer
                q["answered"] = str(today)
                return None
        return f"no question {question_id!r}"

    problem = _edit(Path(path), mutate)
    return problem or f"{question_id}: answered"
