"""The `agentflow/1` typed mail block (Mailbox_Evals_Directive, section 1).

One fenced block inside `text`: opener ```agentflow/1, `key: value` lines, a
closing ``` fence. parse() finds the block; validate() gives the one short
reason it may not route (or None). Nothing here acts on what it reads.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

#: An agentflow-family fence opener, case-insensitive; only the literal
#: lowercase `agentflow/1` is the live version (all others are version-skew).
_OPEN = re.compile(r"^```\s*(agentflow(?:/\S*)?)\s*$", re.IGNORECASE)
_CLOSE = re.compile(r"^```\s*$")
_KV = re.compile(r"^([A-Za-z_][\w.-]*)\s*:\s*(.*)$")

MAX_BLOCK = 1500          # chars, opener through closer
MAX_LINE = 300            # chars, any single block line
MAX_KEYS = 12             # parsed key:value pairs per block
MAX_Q = 200               # chars, a `question` block's q value


@dataclass(frozen=True)
class TypeSpec:
    """Registry row: required keys, `one_of` alternates, the envelope kind."""
    required: tuple
    one_of: tuple = ()
    kind: str = "fyi"


#: The registry, verbatim from the directive's table.
REGISTRY = {
    "plan_queued": TypeSpec(("repo", "ref")),
    "question": TypeSpec(("repo", "ref", "q"), kind="request"),
    "blocked": TypeSpec(("repo", "ref", "cause"), kind="hold"),
    "claim": TypeSpec(("repo", "ref")),
    "release": TypeSpec(("repo", "ref")),
    "delivered": TypeSpec(("repo", "ref"), one_of=("pr", "sha")),
    "verify_result": TypeSpec(("repo", "ref", "sha", "safe"), kind="verdict"),
    "ack": TypeSpec(("re",)),
    "needs_decision": TypeSpec(("repo", "ref", "q"), kind="request"),
    # Swarm message formats (docs/MAIL_FORMATS.md, 2026-12-06): the four shapes the
    # overseers kept writing as prose. Optional keys ride along; only these are required.
    "status": TypeSpec(("state",)),
    "handback": TypeSpec(("repo", "ref"), one_of=("pr", "sha"), kind="handoff"),
    "verify_request": TypeSpec(("repo", "ref", "sha"), kind="request"),
    "decision": TypeSpec(("repo", "ref", "choice")),
    "assign": TypeSpec(("repo", "ref", "ask"), kind="handoff"),
    # kind handoff, not fyi: mail_fold folds fyi, and an answer is what its asker waits on
    "answer": TypeSpec(("re",), kind="handoff"),
}

#: type -> handler label: who handles it. The router performs no action.
HANDLERS = {"plan_queued": "digest", "claim": "digest", "release": "digest",
            "delivered": "digest", "ack": "digest", "verify_result": "evidence",
            "question": "surface", "blocked": "surface",
            "needs_decision": "surface", "status": "digest",
            "handback": "surface", "verify_request": "evidence",
            "decision": "digest", "assign": "surface", "answer": "surface"}

#: The most prose a type may carry outside its block (docs/MAIL_FORMATS.md). The block
#: holds the facts; the body only says what a field cannot. Over the cap is a lint
#: warning, never a refusal: the hub's own MAX_TEXT is still the only hard limit.
BODY_CAP = {"ack": 120, "claim": 200, "release": 200, "plan_queued": 300,
            "status": 300, "verify_request": 300, "verify_result": 300,
            "question": 400, "delivered": 600, "handback": 600, "decision": 600,
            "blocked": 600, "needs_decision": 800, "assign": 600, "answer": 400}
UNTYPED_CAP = 800        # a message with no block at all: keep it short or type it
BLOCK_SOFT = 600         # fields carry ids and short values, not the sentences of a body


@dataclass(frozen=True)
class Block:
    """The first agentflow-family fence; `pairs` keeps order and duplicates -
    a repeated key is a validation failure, never silent."""
    header: str             # the opener's tag exactly as written
    pairs: tuple            # ((key, value), ...) in order
    raw: str                # the fenced region, opener through closer
    count: int              # agentflow-family openers in the whole text
    closed: bool            # a closing ``` followed the first opener

    @property
    def type(self) -> str:
        return next((v for k, v in self.pairs if k == "type"), "")


def parse(text) -> Block | None:
    """The first agentflow-family fenced block in `text`, or None when there is
    none. An unterminated opener swallows the rest of the text as its body."""
    lines = str(text or "").splitlines()
    found, i = [], 0
    while i < len(lines):
        m = _OPEN.match(lines[i])
        if not m:
            i += 1
            continue
        start = i
        i += 1
        while i < len(lines) and not _CLOSE.match(lines[i]):
            i += 1
        closed = i < len(lines)
        found.append((m.group(1), lines[start + 1:i],
                      "\n".join(lines[start:i + closed]), closed))
        i += closed
    if not found:
        return None
    header, body, raw, closed = found[0]
    pairs = tuple((kv.group(1), kv.group(2).strip())
                  for ln in body
                  for kv in [_KV.match(ln.strip())] if kv)
    return Block(header, pairs, raw, len(found), closed)


def validate(block) -> str | None:
    """None for a clean agentflow/1 block, else the fallback reason, in order:
    shape, skew, size, schema. Kind and sender checks are route()'s."""
    if block.count > 1:
        return "multiple-blocks"
    if not block.closed:
        return "unterminated"
    if block.header != "agentflow/1":
        return "version-skew"
    if (len(block.raw) > MAX_BLOCK or len(block.pairs) > MAX_KEYS
            or any(len(ln) > MAX_LINE for ln in block.raw.splitlines())):
        return "oversize"
    fields = {}
    for key, value in block.pairs:
        if key in fields:
            return "invalid"
        fields[key] = value
    spec = REGISTRY.get(fields.get("type") or "")
    if (spec is None or any(not fields.get(k) for k in spec.required)
            or (spec.one_of and not any(fields.get(k) for k in spec.one_of))):
        return "invalid"
    if "safe" in spec.required and fields.get("safe") not in ("true", "false"):
        return "invalid"
    if fields.get("type") == "question" and len(fields.get("q") or "") > MAX_Q:
        return "invalid"
    return None


_SAFE_KEY = re.compile(r"^[A-Za-z_][\w.-]*$")
_STAMP = re.compile(r"\n?\[session [^\]\n]*\]\s*$")


def compose(type_: str, fields: dict, body: str = "") -> str:
    """The text of one typed message: the `agentflow/1` block, then the optional body.
    Raises ValueError on an unknown type, a bad key, a value with a newline, or a
    block validate() would refuse - a composed message always routes."""
    if type_ not in REGISTRY:
        raise ValueError(f"unknown type {type_!r}; one of {', '.join(REGISTRY)}")
    lines = ["```agentflow/1", f"type: {type_}"]
    for key, value in fields.items():
        value = str(value).strip()
        if key == "type" or not _SAFE_KEY.match(str(key)):
            raise ValueError(f"bad field name {key!r}")
        if "\n" in value or "\r" in value:
            raise ValueError(f"field {key!r} must be one line")
        if value:
            lines.append(f"{key}: {value}")
    lines.append("```")
    block_text = "\n".join(lines)
    problem = validate(parse(block_text))
    if problem:
        spec = REGISTRY[type_]
        given = {k for k, v in fields.items() if str(v).strip()}
        missing = [k for k in spec.required if k not in given]
        need = (f"; {type_} needs {', '.join(missing)}" if missing
                else f"; {type_} needs one of {', '.join(spec.one_of)}"
                if spec.one_of and not given & set(spec.one_of)
                else "; safe must be true or false"
                if "safe" in spec.required and fields.get("safe") not in ("true", "false")
                else f"; q is over {MAX_Q} chars"
                if type_ == "question" and len(str(fields.get("q") or "")) > MAX_Q
                else "")
        raise ValueError(f"block would not route ({problem}{need})")
    body = str(body or "").strip()
    text = block_text + ("\n" + body if body else "")
    if validate(parse(text)) is not None:
        raise ValueError("the body holds its own agentflow block; quote it by mid instead")
    return text


def lint(text, sender: str = "") -> list[str]:
    """Short, non-fatal notes on how `text` departs from docs/MAIL_FORMATS.md, [] when it
    follows it. Never edits or refuses anything, never raises; a trailing session stamp
    is ignored."""
    try:
        return _lint(text, sender)
    except Exception:                                   # noqa: BLE001 - advisory only
        return []


def type_kind(text) -> str:
    """The envelope kind a message's routable block calls for, "" when it has none.
    A sender that left kind empty gets this one, so a typed answer or handback is
    never stored as fyi and folded unread."""
    try:
        block = parse(_STAMP.sub("", str(text or "")))
        if block is None or validate(block) is not None:
            return ""
        return REGISTRY[block.type].kind
    except Exception:                                   # noqa: BLE001 - advisory only
        return ""


def kind_note(text, kind) -> str:
    """A lint note when an explicit `kind` disagrees with the block's own, else ""."""
    want = type_kind(text)
    kind = str(kind or "").strip().lower()
    if want and kind and kind != want:
        return f"kind {kind} but a {parse(str(text)).type} block is kind {want}; it will not route"
    return ""


def is_evidence_ref(text) -> bool:
    """True for the verify lane's machine verdict body (`evidence.ref_text`)."""
    return _is_evidence_ref(_STAMP.sub("", str(text or "")).strip())


def _lint(text, sender: str) -> list[str]:
    text = _STAMP.sub("", str(text or "")).strip()
    if _is_evidence_ref(text):
        return []                  # the verify lane's own verdict form (evidence.ref_text)
    notes = []
    block = parse(text)
    if block is None:
        if len(text) > UNTYPED_CAP:
            notes.append(f"no agentflow/1 block and {len(text)} chars (untyped cap "
                         f"{UNTYPED_CAP}); type it with --type")
        else:
            notes.append("no agentflow/1 block; type it with --type")
        prose = text
    else:
        problem = validate(block)
        if problem:
            notes.append(f"block would not route ({problem})")
        prose = text.replace(block.raw, "", 1).strip()
        if len(block.raw) > BLOCK_SOFT:
            notes.append(f"block is {len(block.raw)} chars (soft cap {BLOCK_SOFT}); "
                         "fields hold ids and short values, not sentences")
        cap = BODY_CAP.get(block.type)
        if cap is not None and len(prose) > cap:
            notes.append(f"{block.type} body is {len(prose)} chars (cap {cap}); "
                         "move detail into a repo file and give its path")
    if sender and re.match(rf"{re.escape(sender)}(?![\w-])", prose.lstrip(), re.I):
        notes.append("opens with the sender's own name; the envelope already says who")
    return notes


def _is_evidence_ref(text: str) -> bool:
    """True for a machine verdict body: a JSON object carrying `evidence_ref`."""
    if not (text.startswith("{") and text.endswith("}")):
        return False
    try:
        return isinstance(json.loads(text).get("evidence_ref"), str)
    except (ValueError, AttributeError):
        return False
