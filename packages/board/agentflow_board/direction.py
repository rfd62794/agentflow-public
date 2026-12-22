"""docs/DIRECTION.md: prose for people plus one `yaml direction` block every
agent reads.

The block holds a repo's six direction answers - purpose, done_when, do_not,
audience, hours_per_week, stakes - asked one at a time on any channel (CLI,
Telegram via Tobor, Slack, the board) and written through this one module
(spec: docs/superpowers/specs/2026-09-22-direction-questionnaire-design.md).
docs/direction.schema.json mirrors the same field list for agents that cannot
import Python; a test fails when the file and FIELDS disagree.

Like the roadmap writer, `answer` re-renders only the fenced block - keys in
FIELDS order - and leaves every other byte of the file, prose and line endings
included, exactly as it was. A prose-only DIRECTION.md is a valid file with
zero answers, not an error: every repo starts there and the interview must be
able to begin. An agent may ask the questions; only a human actor (the queue's
HUMAN_ACTORS) may answer one.

A repo with docs/children.json may hold child projects (decisions C3 and C4 in
docs/superpowers/specs/2026-09-22-child-projects-design.md): `load(root,
child_id)` merges the parent's block with the child's own
`<docs_path>/DIRECTION.md` - a child answer overrides the parent's, an
unanswered field inherits it, and the hours_per_week/stakes caps tighten down,
never up.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from agentflow_board import children

VERSION = 1
AUDIENCES = ("me", "players", "clients", "work", "nobody-yet")
HOURS_PER_WEEK = ("0", "<1", "1-3", "3+")
STAKES = ("low", "medium", "high")
MAX_LIST_ITEMS = 4

# The block's keys in spec order, with each one's shape. `version` and
# `answered` are written by the tool, never asked; the other six are the
# questionnaire. Unanswered renders as "" or [] and is never guessed.
FIELDS = {
    "version": {"kind": "int"},
    "answered": {"kind": "str"},
    "purpose": {"kind": "str"},
    "done_when": {"kind": "list"},
    "do_not": {"kind": "list"},
    "audience": {"kind": "choice", "options": AUDIENCES},
    "hours_per_week": {"kind": "choice", "options": HOURS_PER_WEEK},
    "stakes": {"kind": "choice", "options": STAKES},
}

# The exact prompts from the spec's table and each field's allowed options
# (empty for free text). One place, used by every channel's ask loop.
QUESTIONS = {
    "purpose": ("In one sentence, what is this project for?", ()),
    "done_when": ("What would make it finished, or good enough to leave alone?", ()),
    "do_not": ("What should never happen here?", ()),
    "audience": ("Who uses it: `me`, `players`, `clients`, `work`, `nobody-yet`",
                 AUDIENCES),
    "hours_per_week": ("How much of your week may it have: `0`, `<1`, `1-3`, `3+`",
                       HOURS_PER_WEEK),
    "stakes": ("If an agent got it wrong, how bad: `low` (private, revertible), "
               "`medium` (public but recoverable), `high` (money, live service, "
               "client-visible)", STAKES),
}

# An answer that is only a skip marker leaves the field empty - unanswered,
# never guessed - so `next_question` offers it again later.
_SKIP = {"-", "none", "nothing", "n/a", "skip"}

_FENCE_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})[ \t]*(.*?)[ \t]*$")


@dataclass
class Direction:
    version: int | None = None              # None until a known version is parsed
    answered: str = ""                      # "YYYY-MM-DD who", written by `answer`
    purpose: str = ""
    done_when: list[str] = field(default_factory=list)
    do_not: list[str] = field(default_factory=list)
    audience: str = ""
    hours_per_week: str = ""
    stakes: str = ""
    path: Path | None = None
    errors: list[str] = field(default_factory=list)
    inherited: set[str] = field(default_factory=set)   # fields the parent supplied
    tightened: set[str] = field(default_factory=set)   # caps the parent made stricter
    parent: str = ""                        # parent repo name, for the display marks


def _blocks(text: str) -> list[tuple[int, int, str]]:
    """(open_line, close_line, body) for every fenced block whose info string is
    `yaml direction`. An unclosed block's close_line is the line count; a block
    nested inside another fence is content, not a direction block. CRLF is
    normalised first: a closing "```\\r" is still a closing fence."""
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
        end = next((j for j in range(i + 1, len(lines)) if close_re.match(lines[j])),
                   len(lines))
        if fence.group(2).strip() == "yaml direction":
            out.append((i, end, "\n".join(lines[i + 1:end])))
        i = end + 1
    return out


def _read(path: Path) -> str | None:
    try:
        return path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _unknown(item: dict, allowed, where: str) -> list[str]:
    extra = [k for k in item if k not in allowed]
    return [f"{where}: unknown key {k!r} (a rewrite drops it)" for k in extra]


def _validate_data(data: object) -> list[str]:
    if not isinstance(data, dict):
        return ["the `yaml direction` block must be a mapping"]
    errors = _unknown(data, tuple(FIELDS), "direction")
    version = data.get("version")
    if version != VERSION or isinstance(version, bool):
        # fail closed (spec Q5): an unknown or missing version is reported, never
        # guessed, and nothing else in the block is trusted enough to validate.
        return errors + [f"version must be {VERSION} - "
                         "an unknown version is an error, not a guess"]
    for key in ("answered", "purpose"):
        v = data.get(key)
        if v is not None and not isinstance(v, str):
            errors.append(f"{key} must be a string")
    for key in ("done_when", "do_not"):
        v = data.get(key)
        if v is None:
            continue
        if not isinstance(v, list) or not all(isinstance(i, str) for i in v):
            errors.append(f"{key} must be a list of strings")
        elif len(v) > MAX_LIST_ITEMS:
            errors.append(f"{key} has {len(v)} items - at most {MAX_LIST_ITEMS}")
    for key, spec in FIELDS.items():
        if spec["kind"] != "choice":
            continue
        v = data.get(key)
        if v is None or v == "":
            continue                                # unanswered
        if isinstance(v, bool) or str(v) not in spec["options"]:
            errors.append(f"{key} must be one of {', '.join(spec['options'])}")
    return errors


def _load_block(text: str) -> tuple[object, list[str]]:
    """(parsed yaml, errors): the one block's data plus every schema complaint."""
    blocks = _blocks(text)
    if not blocks:
        return None, ["no `yaml direction` fenced block"]
    if len(blocks) > 1:
        return None, [f"{len(blocks)} `yaml direction` blocks - there must be exactly one"]
    try:
        data = yaml.safe_load(blocks[0][2])
    except yaml.YAMLError as exc:
        return None, [f"bad YAML: {exc}"]
    return data, _validate_data(data)


def validate(text: str) -> list[str]:
    """Every spec violation in a DIRECTION.md's text, as plain strings; [] means
    clean. A file with no `yaml direction` block fails this check - the linter's
    view - even though `load` reads the same file as zero answers."""
    return _load_block(text)[1]


def _to_direction(data: object, path: Path, errors: list[str]) -> Direction:
    d = Direction(path=path, errors=errors)
    version = isinstance(data, dict) and data.get("version")
    if version != VERSION or isinstance(version, bool):
        return d                            # unknown version: fields stay empty
    d.version = VERSION
    d.answered = str(data.get("answered") or "")
    d.purpose = str(data.get("purpose") or "")
    for key in ("done_when", "do_not"):
        v = data.get(key)
        if isinstance(v, list):
            setattr(d, key, [str(i) for i in v])
    for key in ("audience", "hours_per_week", "stakes"):
        v = data.get(key)
        setattr(d, key, "" if v is None else str(v))
    return d


_HOURS_ORDER = {h: i for i, h in enumerate(HOURS_PER_WEEK)}
_STAKES_ORDER = {s: i for i, s in enumerate(STAKES)}


def _load_file(path: Path) -> Direction | None:
    """One DIRECTION.md parsed. Missing file -> None; a bad block -> a Direction
    with `errors` filled rather than an exception. A file with no `yaml
    direction` block is zero answers, not an error."""
    if not path.is_file():
        return None
    text = _read(path)
    if text is None:
        return Direction(path=path, errors=[f"{path.name}: could not read the file as utf-8"])
    if not _blocks(text):
        return Direction(path=path)
    data, errors = _load_block(text)
    return _to_direction(data, path, errors)


def _merged(parent: Direction | None, child: Direction, child_id: str,
            repo: str) -> Direction:
    """C3 + C4 applied to two parsed files: a child answer overrides the
    parent's, an unanswered field inherits it (`inherited` names those fields),
    and the caps tighten down, never up - effective hours_per_week is the
    smaller of the two, effective stakes the stricter (`tightened` names a cap
    the parent pulled below the child's own answer)."""
    merged = Direction(path=child.path, parent=repo)
    merged.errors = (list(parent.errors) if parent else []) + \
        [f"{child_id}: {e}" for e in child.errors]
    merged.version = child.version or (parent.version if parent else None)
    merged.answered = child.answered or (parent.answered if parent else "")
    for key in QUESTIONS:
        value = getattr(child, key)
        if _empty(value) and parent is not None:
            merged.inherited.add(key)
            value = getattr(parent, key)
        setattr(merged, key, value)
    if parent is not None:
        for key, order, tighten in (("hours_per_week", _HOURS_ORDER, min),
                                    ("stakes", _STAKES_ORDER, max)):
            pv, cv = getattr(parent, key), getattr(child, key)
            if pv in order and cv in order:
                winner = tighten(pv, cv, key=lambda v: order[v])
                if winner != cv:
                    merged.tightened.add(key)
                setattr(merged, key, winner)
    return merged


def load(repo_root, child_id: str | None = None) -> Direction | None:
    """<repo_root>/docs/DIRECTION.md parsed - or, when `child_id` names a child
    from docs/children.json, the parent's block merged with the child's own
    `<docs_path>/DIRECTION.md`. Missing file -> None; a bad block -> a Direction
    with `errors` filled rather than an exception. A file with no `yaml
    direction` block is zero answers, not an error. A missing child file
    returns the parent direction with every question key in `inherited`; an
    unknown child_id raises KeyError."""
    if child_id is None:
        return _load_file(Path(repo_root) / "docs" / "DIRECTION.md")
    child_docs = children.path_for(repo_root, child_id)
    parent = _load_file(Path(repo_root) / "docs" / "DIRECTION.md")
    child = _load_file(Path(repo_root) / child_docs / "DIRECTION.md")
    if child is None:
        if parent is None:
            return None
        parent.inherited = set(QUESTIONS)
        parent.parent = Path(repo_root).name
        return parent
    return _merged(parent, child, child_id, Path(repo_root).name)


def _empty(value) -> bool:
    return value is None or (isinstance(value, str) and not value.strip()) \
        or (isinstance(value, list) and not value)


def unanswered(d: Direction | None) -> list[str]:
    """The question keys still empty, in spec order. None counts as all six."""
    if d is None:
        return list(QUESTIONS)
    return [key for key in QUESTIONS if _empty(getattr(d, key))]


def next_question(d: Direction | None) -> tuple[str, str, tuple[str, ...]] | None:
    """(key, prompt, options) for the first unanswered question, or None when all
    six are answered. Every channel is a thin loop over this."""
    for key in unanswered(d):
        prompt, options = QUESTIONS[key]
        return key, prompt, tuple(options)
    return None


def render(d: Direction) -> str:
    """The questionnaire for display: each field's value or (unanswered), the
    `answered` stamp, any schema errors, and a one-line summary of what is left."""
    lines = [f"error: {e}" for e in d.errors]
    for key in QUESTIONS:
        value = getattr(d, key)
        mark = ""
        if key in d.inherited:
            mark = f" (inherited from {d.parent or 'parent'})"
        elif key in d.tightened:
            mark = f" (tightened by {d.parent or 'parent'})"
        if _empty(value):
            lines.append(f"{key}: (unanswered){mark}")
        elif isinstance(value, list):
            lines.append(f"{key}:{mark}")
            lines += [f"  - {i}" for i in value]
        else:
            lines.append(f"{key}: {value}{mark}")
    lines.append(f"answered: {d.answered or '(never)'}")
    left = unanswered(d)
    lines.append("unanswered: " + (", ".join(left) or "none - all six answered"))
    return "\n".join(lines)


def json_schema() -> dict:
    """The JSON-schema mirror of FIELDS, for agents that cannot import this
    module. docs/direction.schema.json holds this document; a test fails when
    the file and FIELDS disagree."""
    properties = {}
    for key, spec in FIELDS.items():
        kind = spec["kind"]
        if kind == "int":
            properties[key] = {"type": "integer", "const": VERSION}
        elif kind == "list":
            properties[key] = {"type": "array", "items": {"type": "string"},
                               "maxItems": MAX_LIST_ITEMS}
        elif kind == "choice":
            # "" is how an unanswered field renders in the block.
            properties[key] = {"type": "string", "enum": ["", *spec["options"]]}
        else:
            properties[key] = {"type": "string"}
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "yaml direction block",
        "type": "object",
        "additionalProperties": False,
        "required": ["version"],
        "properties": properties,
    }


# ------------------------------------------------------------------- writers

def _ordered(data: dict) -> dict:
    """The block's data with keys in FIELDS order and only FIELDS keys. Every key
    is emitted - an unanswered field is "" or [], never dropped - so the block
    always shows the full questionnaire."""
    out = {}
    for key, spec in FIELDS.items():
        v = data.get(key)
        if spec["kind"] == "int":
            out[key] = VERSION
        elif spec["kind"] == "list":
            out[key] = [str(i) for i in v] if isinstance(v, list) else []
        else:
            out[key] = "" if v is None else str(v)
    return out


def _edit(path: Path, mutate) -> str | None:
    """Like roadmap._edit: `mutate(data)` changes the parsed block (or returns a
    refusal string), then only the fenced block is re-rendered and the file is
    written back with its own line endings. A missing file is created; a file
    without a block gains one at the end."""
    raw = _read(path)
    if raw is None:
        if path.is_file():
            return f"{path.name}: could not read the file as utf-8"
        raw = ""
    newline = "\r\n" if "\r\n" in raw else "\n"
    text = raw.replace("\r\n", "\n")
    blocks = _blocks(text)
    if len(blocks) > 1:
        return (f"{path.name}: expected at most one `yaml direction` block, "
                f"found {len(blocks)}")
    if blocks:
        try:
            data = yaml.safe_load(blocks[0][2])
        except yaml.YAMLError as exc:
            return f"{path.name}: bad YAML: {exc}"
        if not isinstance(data, dict):
            return f"{path.name}: the `yaml direction` block is not a mapping"
        errors = [e for e in _validate_data(data) if "unknown key" not in e]
        if errors:
            return f"{path.name}: fix the block first - " + "; ".join(errors)
    else:
        data = {}
    refusal = mutate(data)
    if refusal:
        return refusal
    body = yaml.safe_dump(_ordered(data), sort_keys=False, allow_unicode=True,
                          width=4096).rstrip("\n").split("\n")
    lines = text.split("\n")
    if blocks:
        start, end, _ = blocks[0]
        lines[start + 1:end] = body
    elif text.strip():
        while lines and not lines[-1].strip():
            lines.pop()
        lines += ["", "```yaml direction", *body, "```", ""]
    else:
        name = path.parent.parent.name if path.parent.name == "docs" else path.stem
        lines = [f"# Direction: {name}", "", "```yaml direction", *body, "```", ""]
    out = "\n".join(lines).replace("\n", newline)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(out.encode("utf-8"))
    os.replace(tmp, path)
    return None


def _human(who: str) -> bool:
    try:
        from directive_queue_mcp.queue_block import HUMAN_ACTORS
    except ImportError:
        return False            # the queue package is absent: nobody verifies as human
    return who in HUMAN_ACTORS


def _coerce(key: str, value):
    """(normalised, None) or (None, refusal) - one answer into the field's shape."""
    spec = FIELDS[key]
    if spec["kind"] == "list":
        items = value if isinstance(value, (list, tuple)) \
            else re.split(r"[;\n]", str(value))
        items = [str(i).strip() for i in items if str(i).strip()]
        if len(items) == 1 and items[0].lower() in _SKIP:
            items = []
        if len(items) > MAX_LIST_ITEMS:
            return None, f"{key} takes at most {MAX_LIST_ITEMS} items"
        return items, None
    text = str(value).strip()
    if text.lower() in _SKIP:
        text = ""
    if spec["kind"] == "choice" and text and text not in spec["options"]:
        return None, f"{key} must be one of {', '.join(spec['options'])}"
    return text, None


def answer(path, key, value, who, today) -> str:
    """Record one answer and stamp `answered: "<today> <who>"`. One field at a
    time, so an interview can be abandoned and resumed on any channel.

    Only a human actor may answer - an agent may ask but never write - so a
    `who` the queue does not know as human raises PermissionError. Every other
    refusal (unknown key, bad value, a broken block) comes back as a one-line
    message with the file untouched."""
    if not _human(who):
        raise PermissionError(f"{who!r} may not answer direction questions - "
                              "only a human actor may")
    if key not in QUESTIONS:
        return f"no direction question {key!r} (one of {', '.join(QUESTIONS)})"
    normalised, problem = _coerce(key, value)
    if problem:
        return problem
    stamp = f"{today} {who}"

    def mutate(data):
        data[key] = normalised
        data["answered"] = stamp
        return None

    problem = _edit(Path(path), mutate)
    return problem or f"{key}: answered ({stamp})"
