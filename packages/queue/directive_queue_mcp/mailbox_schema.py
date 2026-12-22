"""Pydantic models for mailbox messages: the /send request body, a stored message (the
hub's JSONL line and every /inbox item), and the /inbox answer. Boundary 2b of
docs/superpowers/specs/2026-09-27-boundary-schemas.md. Lives in directive_queue_mcp because
both the hub (agentflow_loop.mailbox) and the client (mailbox_client) import it and loop
depends on queue, never the reverse.

Compatibility contract (spec rule 4): the laptop hosts the hub and upgrades on its own
schedule, so a NEW client must read an OLD hub's messages (no schema_version -> treated as
1) and an OLD client must survive a NEW hub's extra `schema_version` key (it ignores unknown
keys today: mailbox_client.mark copies the dict). Both directions are tested.

Two message models, deliberately asymmetric (spec rule 5: writes strict, reads tolerant but
LOUD): MailMessage is the stored shape the hub validates before append; InboxMessage is the
minimum a reader needs - an int `id` (the shared cursor's `m["id"]`) on a dict, with every
other field optional so an old hub's message that predates a field still reads.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, ValidationError

MAIL_SCHEMA_VERSION = 1
MAIL_ACCEPTED_VERSIONS = frozenset({MAIL_SCHEMA_VERSION, MAIL_SCHEMA_VERSION - 1})
MAX_TEXT = 4000            # mailbox.MAX_TEXT; duplicated here so queue never imports loop
MAX_BODY = 100_000         # mailbox_overflow.MAX_BODY; same deliberate duplication
HEAD_CHARS = 3500          # mailbox_overflow.HEAD_CHARS; same deliberate duplication


class SendRequest(BaseModel):
    """POST /send body. `from` is a Python keyword, hence the alias."""
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    from_: str = Field(alias="from", pattern=r"^[a-z0-9][a-z0-9-]*$", max_length=64)
    to: str = Field(min_length=1, max_length=160)
    text: str = Field(min_length=1, max_length=MAX_TEXT)
    at: str | None = None
    from_agent: str | None = Field(default=None, max_length=26)
    work_id: str | None = Field(default=None, max_length=120)
    sig: str | None = Field(default=None, max_length=200)
    sigkey: str | None = Field(default=None, max_length=40)
    mid: str | None = Field(default=None, max_length=64)
    topic: str | None = Field(default=None, max_length=80)
    # The FULL text on a long send: `text` stays the <=MAX_TEXT head, this carries the
    # body the hub stores in its overflow file. Optional - absent on ordinary mail.
    overflow_text: str | None = Field(default=None, max_length=MAX_BODY)
    # A courier's verbatim {sha256, length} ref (a remote hub's admit): unsigned,
    # trusted only as far as read-overflow's own verification takes it.
    overflow: dict | None = None


class MailMessage(BaseModel):
    """One stored message. Every field the hub writes today, plus schema_version."""
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    schema_version: int = MAIL_SCHEMA_VERSION
    id: int = Field(ge=1)
    mid: str | None = None       # the sender-minted global id; pre-hub messages lack it
    at: str
    from_: str = Field(alias="from")
    to: str
    text: str = Field(max_length=MAX_TEXT)
    kind: str | None = None          # Store.send always writes it (KINDS, default "fyi");
                                     # pre-typed-mail lines lack it, a future kind is a str
    from_agent: str | None = None
    work_id: str | None = None
    forwarded_from: str | None = None
    sig: str | None = None
    sigkey: str | None = None
    topic: str | None = None             # unsigned: repeat mail collapses on read


class InboxMessage(BaseModel):
    """The read side of a stored message: `id` is required (read_new's shared cursor indexes
    `m["id"]` - the failure this boundary exists to catch), everything else optional so a
    hub on older code - or a message predating a field - still reads."""
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    schema_version: int = MAIL_SCHEMA_VERSION
    id: int = Field(ge=1)
    mid: str | None = None
    at: str | None = None
    from_: str | None = Field(default=None, alias="from")
    to: str | None = None
    text: str | None = Field(default=None, max_length=MAX_TEXT)
    kind: str | None = None
    from_agent: str | None = None
    work_id: str | None = None
    forwarded_from: str | None = None
    sig: str | None = None
    sigkey: str | None = None
    topic: str | None = None


class InboxAnswer(BaseModel):
    model_config = ConfigDict(extra="ignore")
    messages: tuple[InboxMessage, ...]


def _first_error(exc: ValidationError) -> str:
    first = exc.errors()[0]
    field = ".".join(str(p) for p in first["loc"]) or "<root>"
    return f"{field}: {first['msg']}"


def validate_send(body: dict) -> str:
    """"" when `body` is a valid /send request, else "field: reason"."""
    try:
        SendRequest.model_validate(body)
    except ValidationError as exc:
        return _first_error(exc)
    return ""


def validate_message(msg: dict) -> str:
    try:
        MailMessage.model_validate(msg)
    except ValidationError as exc:
        return _first_error(exc)
    return ""


def read_inbox(answer) -> tuple[list[dict], str]:
    """(the ORIGINAL message dicts, "") when the hub's answer validates and every message's
    schema_version is accepted (missing -> 1); else ([], "hub answer invalid: <why>"). The
    original dicts are returned, not model dumps, so mark() and the cursor see exactly what
    the hub sent."""
    if not isinstance(answer, dict):
        return [], "hub answer invalid: not an object"
    try:
        InboxAnswer.model_validate(answer)
    except ValidationError as exc:
        return [], f"hub answer invalid: {_first_error(exc)}"
    msgs = list(answer["messages"])
    for m in msgs:
        version = m.get("schema_version", 1)
        if version not in MAIL_ACCEPTED_VERSIONS:
            return [], (f"hub answer invalid: message {m.get('id')} schema_version "
                        f"{version!r} not in {sorted(MAIL_ACCEPTED_VERSIONS)}")
    return msgs, ""
