"""Route one mail record to a handler label (Mailbox_Evals_Directive).

route() is a pure function of (rec, actors): the same record twice gives the
same answer, callers dedupe on `mid`, and nothing is sent, folded or approved
here - a label only names who handles the message. Every doubt ends at
`needs-model`, never a guess: the check order is the directive's numbered list,
so a block that is malformed AND forged reports the earliest failure.
"""

from __future__ import annotations

from agentflow_loop import mail_block

#: The fallback handler: a human or a model reads the whole message.
NEEDS_MODEL = "needs-model"


def route(rec, actors) -> tuple[str, str]:
    """(handler_label, reason) for one store record - "ok" on a route, else the
    fallback reason: no-block, unterminated, multiple-blocks, version-skew,
    oversize, invalid, kind-mismatch, sender. `rec["text"]` is never edited and
    no block value is ever evaluated - the label comes from `type` alone."""
    rec = rec if isinstance(rec, dict) else {}
    block = mail_block.parse(str(rec.get("text") or ""))
    if block is None:
        return NEEDS_MODEL, "no-block"
    problem = mail_block.validate(block)
    if problem:
        return NEEDS_MODEL, problem
    spec = mail_block.REGISTRY[block.type]
    if str(rec.get("kind") or "").strip().lower() != spec.kind:
        return NEEDS_MODEL, "kind-mismatch"
    if str(rec.get("from") or "") not in set(actors or ()) \
            or rec.get("verified") is False:
        return NEEDS_MODEL, "sender"
    return mail_block.HANDLERS[block.type], "ok"
