"""The mailbox boundary schema (boundary 2b of
docs/superpowers/specs/2026-09-27-boundary-schemas.md): the stored-message shape validates,
an old hub's versionless answer still reads, a future version is refused loudly, and both
checked-in JSON schemas match model_json_schema() byte-for-byte.
"""

import json
from pathlib import Path

from directive_queue_mcp import mailbox_schema

# Mail #752 as the hub served it on 2026-09-27 (text shortened, real signature), pasted
# verbatim into Boundary_Schemas_2_Status_Mailbox_Directive.md. No schema_version: this
# message predates the boundary work and reads as version 1.
LIVE_MESSAGE = json.loads(
    '{"id": 752, "at": "2026-09-27T19:11:36+00:00", "from": "robert-claude-laptop",'
    ' "to": "claude-cleanroom-overseer",'
    ' "text": "Merged #2: PR #343, fix/dispatch-env-facts-rebased ...",'
    ' "sig": "FpzJUFl3LY4BIb1fUOV38AzXPntEsSl1naLhPoVM73VISepeBOlQP0eoVT7sG57RZ6GuV'
    '/uB8c63QSZtPhc/Cw==",'
    ' "sigkey": "personal-laptop"}')


def test_stored_message_validates_the_live_shape():
    assert mailbox_schema.validate_message(LIVE_MESSAGE) == ""


def test_read_inbox_accepts_an_old_hub():
    """A hub on pre-schema code serves messages with no schema_version -> treated as 1."""
    old = dict(LIVE_MESSAGE)
    answer = {"messages": [old, {"id": 753, "at": "t", "from": "a", "to": "b",
                                 "text": "plain"}]}
    msgs, err = mailbox_schema.read_inbox(answer)
    assert err == "" and [m["id"] for m in msgs] == [752, 753]
    assert msgs[0] is old                    # the answer's own dicts, not model dumps


def test_read_inbox_rejects_a_future_message_version():
    answer = {"messages": [{"id": 42, "at": "t", "from": "a", "to": "b", "text": "t",
                            "schema_version": 3}]}
    msgs, err = mailbox_schema.read_inbox(answer)
    assert msgs == []
    assert "42" in err and "schema_version 3" in err and err.startswith("hub answer invalid:")


def test_read_inbox_rejects_a_non_list():
    msgs, err = mailbox_schema.read_inbox({"messages": "oops"})
    assert msgs == [] and err.startswith("hub answer invalid: messages:")


def test_send_request_rejects_bad_sender():
    err = mailbox_schema.validate_send({"from": "Not A Name", "to": "x", "text": "t"})
    assert err.startswith("from:")


def test_send_request_rejects_oversize_text():
    err = mailbox_schema.validate_send({"from": "claude-cloud", "to": "x",
                                        "text": "x" * (mailbox_schema.MAX_TEXT + 1)})
    assert "text" in err


def test_send_request_accepts_overflow_text_within_the_body_cap():
    """A long send's wire shape: the <=4000 head in `text`, the full body in
    `overflow_text` (cap MAX_BODY = 100000); over the cap is refused loudly."""
    ok = mailbox_schema.validate_send(
        {"from": "claude-cloud", "to": "x", "text": "x" * 3500,
         "overflow_text": "x" * mailbox_schema.MAX_BODY})
    assert ok == ""
    err = mailbox_schema.validate_send(
        {"from": "claude-cloud", "to": "x", "text": "x" * 3500,
         "overflow_text": "x" * (mailbox_schema.MAX_BODY + 1)})
    assert "overflow_text" in err


def test_a_stored_message_may_carry_an_overflow_ref():
    """The ref is extra to MailMessage's declared shape (unsigned, verified at
    read-overflow time by length+sha256, not by the signature): the boundary model
    ignores it like any other forward-compatible key."""
    msg = dict(LIVE_MESSAGE)
    msg["overflow"] = {"sha256": "0" * 64, "length": 6000}
    assert mailbox_schema.validate_message(msg) == ""


def test_mailbox_message_schema_matches_generated():
    generated = json.dumps(mailbox_schema.MailMessage.model_json_schema(),
                           indent=2, sort_keys=True) + "\n"
    checked_in = Path(__file__).resolve().parents[3] / "docs" / "schemas" / \
        "mailbox-message.schema.json"
    assert checked_in.read_text(encoding="utf-8") == generated, (
        "docs/schemas/mailbox-message.schema.json is stale - regenerate it: "
        "uv run python .devin-scratch/generate_boundary_schemas.py")


def test_mailbox_send_request_schema_matches_generated():
    generated = json.dumps(mailbox_schema.SendRequest.model_json_schema(),
                           indent=2, sort_keys=True) + "\n"
    checked_in = Path(__file__).resolve().parents[3] / "docs" / "schemas" / \
        "mailbox-send-request.schema.json"
    assert checked_in.read_text(encoding="utf-8") == generated, (
        "docs/schemas/mailbox-send-request.schema.json is stale - regenerate it: "
        "uv run python .devin-scratch/generate_boundary_schemas.py")
